"""Sink contracts, lazy construction, and delivery from the local outbox."""

import asyncio
import math
import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from ..errors import ScaleError
from .store import Clock, Store, SyncJob

if TYPE_CHECKING:
    from .config import Config

SINK_TYPES = {
    "memory": "renpho_scale.sinks.memory:InMemorySink",
    "sparkyfitness": "renpho_scale.sinks.sparkyfitness:SparkyFitnessSink",
}
BASE_DELAY = 30
MAX_DELAY = 3600
PUSH_TIMEOUT = 120
POLL_SECONDS = 5


@dataclass(frozen=True)
class DayReading:
    local_date: date
    metric: Literal["weight"]
    value: float = field(repr=False)
    unit: Literal["kg"]
    measured_at: datetime
    source: str
    reading_id: int


@dataclass(frozen=True)
class SyncOk:
    remote_id: str | None = None


@dataclass(frozen=True)
class SyncRetryable:
    reason: str
    retry_after: float | None = None


@dataclass(frozen=True)
class SyncPermanent:
    reason: str


SyncResult = SyncOk | SyncRetryable | SyncPermanent


@dataclass(frozen=True)
class HealthResult:
    healthy: bool
    reason: str | None = None


@runtime_checkable
class SyncSink(Protocol):
    @property
    def name(self) -> str: ...

    async def push(self, reading: DayReading) -> SyncResult: ...


def register_sink_type(name: str, path: str) -> None:
    module, separator, exported_name = path.partition(":")
    if not name or not separator or not module or not exported_name.isidentifier():
        raise ValueError("Expected a sink type and a module:Class path.")
    SINK_TYPES[name] = path


def build_sinks(config: "Config") -> list[SyncSink]:
    sinks = []
    for settings in config.sinks:
        if not settings.enabled:
            continue
        try:
            module, exported_name = SINK_TYPES[settings.type].split(":")
            factory = getattr(import_module(module), exported_name)
            options = settings.options.copy()
            if getattr(factory, "uses_daemon_timezone", False):
                options["local_timezone"] = config.timezone
            sink = factory(name=settings.name, config_dir=config.config_dir, **options)
            if not isinstance(sink, SyncSink) or sink.name != settings.name:
                raise TypeError
        except Exception:  # noqa: BLE001
            # A factory can fail with private configuration in the exception.
            raise ScaleError(
                "invalid_request",
                "Cannot initialize sink. Check its options and credentials.",
            ) from None
        sinks.append(sink)
    return sinks


async def check_health(sink: SyncSink) -> bool | None:
    try:
        health = getattr(sink, "health", None)
        if health is None:
            return None
        async with asyncio.timeout(PUSH_TIMEOUT):
            result = await health()
        return isinstance(result, HealthResult) and result.healthy is True
    except Exception:  # noqa: BLE001
        return False


@dataclass
class SyncCounts:
    synced: int = 0
    retryable: int = 0
    failed: int = 0
    superseded: int = 0


def retry_delay(attempts: int, random_value: float, retry_after: float | None) -> float:
    """Return a capped exponential delay with up to 20 percent positive jitter."""
    delay = min(
        MAX_DELAY, BASE_DELAY * 2 ** min(attempts, 7) * (1 + 0.2 * random_value)
    )
    if type(retry_after) in (int, float) and retry_after > delay:
        try:
            if math.isfinite(retry_after):
                return retry_after
        except OverflowError:
            pass
    return delay


def _exception_code(error: Exception) -> str:
    name = type(error).__name__
    return (
        name
        if name.isascii() and name.isidentifier() and len(name) <= 64
        else "exception"
    )


class SyncWorker:
    def __init__(
        self,
        store: Store,
        sinks: Iterable[SyncSink],
        *,
        backfill_days: dict[str, int] | None = None,
        clock: Clock | None = None,
        rng: Callable[[], float] = random.random,
    ):
        self.store = store
        self.sinks = tuple(sinks)
        self.backfill_days = {
            sink.name: (
                30 if backfill_days is None else backfill_days.get(sink.name, 30)
            )
            for sink in self.sinks
        }
        self.clock = store.clock if clock is None else clock
        self.rng = rng

    async def _deliver(self, sink: SyncSink, job: SyncJob) -> str:
        reading = DayReading(
            job.local_date,
            job.metric,
            job.value,
            "kg",
            job.measured_at,
            job.source,
            job.reading_id,
        )
        error_code = None
        try:
            async with asyncio.timeout(PUSH_TIMEOUT):
                result = await sink.push(reading)
        except Exception as error:  # noqa: BLE001
            error_code = _exception_code(error)
            result = SyncRetryable(error_code)

        now = self.clock()
        # Sink reasons and remote IDs may contain private data. Persist only
        # the result category or the class name of a thrown exception.
        if isinstance(result, SyncOk):
            saved = self.store.finish_sync(job, "synced", now)
            return "synced" if saved else "superseded"
        if isinstance(result, SyncPermanent):
            saved = self.store.finish_sync(job, "failed", now, error_code="permanent")
            return "failed" if saved else "superseded"
        retry_after = result.retry_after if isinstance(result, SyncRetryable) else None
        delay = retry_delay(job.attempts, self.rng(), retry_after)
        try:
            next_attempt = now + timedelta(seconds=delay)
        except OverflowError:
            next_attempt = datetime.max.replace(tzinfo=UTC)
        saved = self.store.finish_sync(
            job,
            "pending",
            now,
            next_attempt=next_attempt,
            error_code=error_code or "retryable",
        )
        return "retryable" if saved else "superseded"

    async def _drain(self, sink: SyncSink) -> SyncCounts:
        counts = SyncCounts()
        cutoff = self.clock()
        while (
            job := self.store.claim_sync(sink.name, cutoff, self.clock())
        ) is not None:
            outcome = await self._deliver(sink, job)
            setattr(counts, outcome, getattr(counts, outcome) + 1)
            # Even a synchronous test sink can yield control between jobs.
            await asyncio.sleep(0)
        return counts

    async def drain_once(self) -> dict[str, SyncCounts]:
        if not self.sinks:
            return {}
        self.store.prepare_sync(self.backfill_days, self.clock())
        results = await asyncio.gather(*(self._drain(sink) for sink in self.sinks))
        return {
            sink.name: result for sink, result in zip(self.sinks, results, strict=True)
        }

    async def _run_sink(self, sink: SyncSink, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            await self._drain(sink)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                pass

    async def run(self, stop_event: asyncio.Event) -> None:
        if not self.sinks or stop_event.is_set():
            return
        self.store.prepare_sync(self.backfill_days, self.clock())
        async with asyncio.TaskGroup() as tasks:
            for sink in self.sinks:
                tasks.create_task(self._run_sink(sink, stop_event))
