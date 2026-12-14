"""Schedule Bluetooth listening and file imports around local quiet hours."""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Literal

from .. import api
from ..errors import ScaleError
from ..model import Device, FrameEvent, Measurement
from ..stored import StoredRecords
from ..transport import Transport
from .config import Config
from .exporter import export_jsonl
from .importer import import_jsonl
from .store import Clock, Counts, Store, utc_now
from .sync import SyncSink, SyncWorker

LOG = logging.getLogger(__name__)
WATCH_SECONDS = 30 * 60
MAX_BACKOFF = 5 * 60


@dataclass
class RunCounts:
    live: Counts = field(default_factory=Counts)
    history: Counts = field(default_factory=Counts)
    imports: Counts = field(default_factory=Counts)


async def _until_stopped(
    work: Coroutine[None, None, None], stop: asyncio.Event
) -> None:
    running = asyncio.create_task(work)
    stopping = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait(
            (running, stopping), return_when=asyncio.FIRST_COMPLETED
        )
        if running in done:
            await running
        else:
            running.cancel()
            with suppress(asyncio.CancelledError):
                await running
    finally:
        for task in (running, stopping):
            task.cancel()
        await asyncio.gather(running, stopping, return_exceptions=True)


class Daemon:
    def __init__(
        self,
        config: Config,
        store: Store,
        *,
        clock: Clock = utc_now,
        transport: Transport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        sinks: Iterable[SyncSink] = (),
    ):
        self.config = config
        self.store = store
        self.clock = clock
        self.transport = transport
        self.sleep = sleep
        self.worker = SyncWorker(
            store,
            sinks,
            backfill_days={sink.name: sink.backfill_days for sink in config.sinks},
            clock=clock,
        )

    def _quiet(self) -> tuple[bool, float | None]:
        return self.config.quiet_window.status(self.clock(), self.config.timezone)

    def _export(self) -> None:
        settings = self.config.jsonl_export
        if settings.enabled and settings.path is not None:
            try:
                export_jsonl(
                    settings.path,
                    self.store,
                    import_path=self.config.import_config.path,
                )
            except (OSError, ScaleError, RuntimeError, ValueError):
                LOG.warning("daemon_export_failed")

    def _save_reading(
        self, reading: Measurement, origin: Literal["live", "history"]
    ) -> bool:
        inserted = self.store.insert_measurement(reading, origin)
        if inserted:
            self._export()
        return inserted

    async def backfill(self, timeout: float = 60) -> Counts:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ScaleError(
                "invalid_request", "Timeout must be a positive, finite number."
            )
        quiet, boundary = self._quiet()
        if quiet:
            raise ScaleError("quiet_window")
        if boundary is not None:
            timeout = min(timeout, boundary)
        try:
            records = await api.history(
                timeout,
                device=self.config.device,
                unit=self.config.unit,
                transport=self.transport,
                clock=self.clock,
            )
        except ScaleError as error:
            raise ScaleError(error.code) from None
        counts = Counts()
        for reading in records:
            counts.record(self._save_reading(reading, "history"))
        return counts

    async def _listen(self, timeout: float, counts: RunCounts) -> None:
        session = None
        records = None

        @contextmanager
        def session_scope(index: int, device: Device) -> Iterator[None]:
            nonlocal session, records
            session, records = index, StoredRecords(device)
            try:
                yield
            finally:
                # The live reading has priority over a matching stored frame.
                # Flush even when stopping or when the connection failed.
                for reading in sorted(records.records, key=lambda row: row.measured_at):
                    counts.history.record(self._save_reading(reading, "history"))
                session, records = None, None

        def on_frame(frame: FrameEvent) -> None:
            if (
                frame.direction == "rx"
                and frame.session == session
                and records is not None
            ):
                records.feed(bytes.fromhex(frame.hex), self.clock())

        async with aclosing(
            api.watch(
                timeout,
                device=self.config.device,
                unit=self.config.unit,
                transport=self.transport,
                on_frame=on_frame,
                session_scope=session_scope,
                live_only=True,
            )
        ) as stream:
            async for reading in stream:
                reading = replace(reading, measured_at=self.clock())
                counts.live.record(self._save_reading(reading, "live"))

    def _import(self, counts: RunCounts) -> None:
        settings = self.config.import_config
        if settings.path is not None:
            try:
                counts.imports.add(
                    import_jsonl(settings.path, self.store, settings.weight_unit)
                )
            except (OSError, ScaleError, RuntimeError, ValueError):
                LOG.warning("daemon_import_failed")

    async def _quiet_hours(self, stop: asyncio.Event, counts: RunCounts) -> None:
        interval = self.config.import_config.interval_seconds
        while not stop.is_set():
            self._import(counts)
            quiet, remaining = self._quiet()
            if not quiet or remaining is None:
                return
            delay = (
                remaining
                if self.config.import_config.path is None
                else min(interval, remaining)
            )
            await self.sleep(delay)

    async def run(self, stop_event: asyncio.Event) -> RunCounts:
        if not stop_event.is_set():
            self._export()
        if not self.worker.sinks:
            return await self._collect(stop_event)
        async with asyncio.TaskGroup() as tasks:
            sync = tasks.create_task(self.worker.run(stop_event))
            try:
                return await self._collect(stop_event)
            finally:
                sync.cancel()

    async def _collect(self, stop_event: asyncio.Event) -> RunCounts:
        counts = RunCounts()
        backoff = 1
        while not stop_event.is_set():
            quiet, boundary = self._quiet()
            if quiet:
                await _until_stopped(self._quiet_hours(stop_event, counts), stop_event)
                backoff = 1
                continue
            timeout = (
                WATCH_SECONDS if boundary is None else min(WATCH_SECONDS, boundary)
            )
            try:
                await _until_stopped(self._listen(timeout, counts), stop_event)
            except ScaleError as error:
                if stop_event.is_set():
                    break
                LOG.warning("%s", error.code)
                quiet, boundary = self._quiet()
                if not quiet:
                    delay = backoff if boundary is None else min(backoff, boundary)
                    await _until_stopped(self._pause(delay), stop_event)
                backoff = min(backoff * 2, MAX_BACKOFF)
            else:
                backoff = 1
        return counts

    async def _pause(self, delay: float) -> None:
        await self.sleep(delay)
