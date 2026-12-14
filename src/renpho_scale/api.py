"""Async discovery and sessions shared by the library and CLI."""

import asyncio
import math
import os
import sys
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, AsyncExitStack, aclosing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime

from .errors import ScaleError
from .model import Device, FrameEvent, Measurement
from .protocol import Unit
from .proximity import DEFAULT_PATH_LOSS_EXPONENT, DEFAULT_TX_POWER, DistanceModel
from .session import ReadingState
from .stored import StoredRecords
from .transport import SCAN_REFRESH, BleakTransport, Target, Transport

DEDUP_SECONDS = 300
READ_TIMEOUT = 45
# CoreBluetooth may coalesce repeat advertisements within a scan. Start fresh
# short scans for RSSI so the stream does not stall after its first sample.
RSSI_SCAN_REFRESH = 2.0 if sys.platform == "darwin" else SCAN_REFRESH
FrameObserver = Callable[[FrameEvent], None]


def _validate_timeout(timeout: float | None) -> None:
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise ScaleError(
            "invalid_request", "Timeout must be a positive, finite number."
        )


def _selector(device: str | None) -> str | None:
    return device or os.environ.get("RENPHO_SCALE_DEVICE") or None


async def discover(
    timeout: float = 10,
    *,
    device: str | None = None,
    tx_power: float = DEFAULT_TX_POWER,
    path_loss_exponent: float = DEFAULT_PATH_LOSS_EXPONENT,
    transport: Transport | None = None,
) -> list[Device]:
    """List matching advertisers during a scan without opening a connection."""
    _validate_timeout(timeout)
    model = DistanceModel(tx_power, path_loss_exponent)
    active = transport or BleakTransport()
    try:
        async with asyncio.timeout(timeout + 5):
            targets = await active.scan(timeout, selector=_selector(device))
    except TimeoutError:
        raise ScaleError(
            "bluetooth_unavailable", "Bluetooth discovery stopped responding."
        ) from None

    return [model.estimate(target.device) for target in targets]


async def watch_devices(
    timeout: float | None = None,
    *,
    device: str | None = None,
    tx_power: float = DEFAULT_TX_POWER,
    path_loss_exponent: float = DEFAULT_PATH_LOSS_EXPONENT,
    transport: Transport | None = None,
) -> AsyncIterator[Device]:
    """Stream signal observations as advertisements arrive, without connecting."""
    _validate_timeout(timeout)
    model = DistanceModel(tx_power, path_loss_exponent)
    active = transport or BleakTransport()
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    selector = _selector(device)
    while deadline is None or loop.time() < deadline:
        duration = (
            RSSI_SCAN_REFRESH
            if deadline is None
            else min(RSSI_SCAN_REFRESH, deadline - loop.time())
        )
        async with aclosing(
            active.advertisements(duration, selector=selector)
        ) as samples:
            async for target in samples:
                yield model.estimate(target.device)
        await asyncio.sleep(0)


def _validate_unit(unit: Unit) -> None:
    if unit not in ("kg", "lb"):
        raise ScaleError("invalid_request", "Unit must be kg or lb.")


async def _find_target(
    active: Transport, selector: str | None, deadline: float | None
) -> Target:
    try:
        async with asyncio.timeout_at(deadline):
            while True:
                targets = await active.scan(SCAN_REFRESH, selector=selector, first=True)
                if targets:
                    return targets[0]
                await asyncio.sleep(0)
    except TimeoutError:
        raise ScaleError("device_not_found") from None


@dataclass(frozen=True, slots=True)
class SessionResult:
    reading: Measurement | None
    reason: str


def _frame_trace(index: int, on_frame: FrameObserver | None):
    if on_frame is None:
        return None
    loop = asyncio.get_running_loop()
    origin = loop.time()

    def trace(direction, data):
        on_frame(
            FrameEvent(
                index, direction, round((loop.time() - origin) * 1000, 3), data.hex()
            )
        )

    return trace


async def _run_session(
    active: Transport,
    target: Target,
    deadline: float | None,
    unit: Unit,
    on_frame: FrameObserver | None,
    *,
    index: int = 1,
    keep_open: bool = False,
) -> SessionResult:
    state = ReadingState(target.device)
    reading = None
    reason = "disconnect"

    try:
        async with asyncio.timeout_at(deadline):
            async with active.notifications(
                target, unit=unit, trace=_frame_trace(index, on_frame)
            ) as packets:
                async with asyncio.timeout(None if keep_open else READ_TIMEOUT):
                    async for data in packets:
                        if reading is None:
                            reading = state.feed(data)
                            if reading is not None and not keep_open:
                                return SessionResult(reading, "reading")
    except TimeoutError:
        reason = "timeout"
    except ScaleError as error:
        if (
            keep_open
            or error.code != "session_failed"
            or not (reading or state.settled)
        ):
            raise
        reason = "session_failed"
    return SessionResult(reading or state.settled, reason)


async def measure(
    timeout: float = 60,
    *,
    device: str | None = None,
    unit: Unit = "lb",
    transport: Transport | None = None,
    on_frame: FrameObserver | None = None,
) -> Measurement:
    """Wait for a complete reading within the discovery and session deadline."""
    _validate_timeout(timeout)
    _validate_unit(unit)
    active = transport or BleakTransport()
    deadline = asyncio.get_running_loop().time() + timeout
    target = await _find_target(active, _selector(device), deadline)
    result = await _run_session(active, target, deadline, unit, on_frame)
    if result.reading is not None:
        return result.reading
    if result.reason == "timeout":
        raise ScaleError("timeout")
    raise ScaleError(
        "session_failed", "The scale disconnected before a usable reading."
    )


async def history(
    timeout: float = 60,
    *,
    device: str | None = None,
    unit: Unit = "lb",
    transport: Transport | None = None,
    clock: Callable[[], datetime] | None = None,
) -> list[Measurement]:
    """Read stored records without acknowledging them; return oldest first."""
    _validate_timeout(timeout)
    _validate_unit(unit)
    active = transport or BleakTransport()
    deadline = asyncio.get_running_loop().time() + timeout
    target = await _find_target(active, _selector(device), deadline)
    stored = StoredRecords(target.device)
    try:
        async with asyncio.timeout_at(deadline):
            async with active.notifications(target, unit=unit) as packets:
                async for data in packets:
                    stored.feed(data, datetime.now(UTC) if clock is None else clock())
                    if stored.complete:
                        break
    except TimeoutError:
        pass
    return sorted(stored.records, key=lambda record: record.measured_at)


async def capture_session(
    timeout: float = 60,
    *,
    device: str | None = None,
    unit: Unit = "lb",
    transport: Transport | None = None,
    on_frame: FrameObserver,
) -> SessionResult:
    """Trace one connection until disconnect or deadline, even after a reading."""
    _validate_timeout(timeout)
    _validate_unit(unit)
    active = transport or BleakTransport()
    deadline = asyncio.get_running_loop().time() + timeout
    target = await _find_target(active, _selector(device), deadline)
    return await _run_session(active, target, deadline, unit, on_frame, keep_open=True)


class _Recent:
    def __init__(self):
        self.entries: deque[tuple[float, str, int]] = deque()

    def accept(self, now: float, reading: Measurement) -> bool:
        while self.entries and now - self.entries[0][0] >= DEDUP_SECONDS:
            self.entries.popleft()
        weight = round(reading.weight_kg * 100)
        if any(
            device == reading.device.id and abs(weight - recent) < 20
            for _, device, recent in self.entries
        ):
            return False
        self.entries.append((now, reading.device.id, weight))
        return True


async def _watch_live_session(
    active: Transport,
    target: Target,
    deadline: float | None,
    unit: Unit,
    index: int,
    on_frame: FrameObserver | None,
) -> AsyncIterator[Measurement]:
    state = ReadingState(target.device, include_stored=False)
    reading = None
    loop = asyncio.get_running_loop()
    limit = loop.time() + READ_TIMEOUT
    deadline = limit if deadline is None else min(limit, deadline)
    if loop.time() >= deadline:
        return
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout_at(deadline):
                packets = await stack.enter_async_context(
                    active.notifications(
                        target, unit=unit, trace=_frame_trace(index, on_frame)
                    )
                )
            while loop.time() < deadline:
                # The timeout belongs to the task awaiting this packet. Leave
                # its scope before yielding control to the caller.
                async with asyncio.timeout_at(deadline):
                    data = await anext(packets, None)
                if data is None:
                    break
                if reading is None:
                    reading = state.feed(data)
                    if reading is not None:
                        yield reading
        except TimeoutError:
            pass
    if reading is None and state.settled is not None:
        yield state.settled


async def watch(
    timeout: float | None = None,
    *,
    device: str | None = None,
    unit: Unit = "lb",
    transport: Transport | None = None,
    on_frame: FrameObserver | None = None,
    session_scope: Callable[[int, Device], AbstractContextManager[None]] | None = None,
    live_only: bool = False,
) -> AsyncIterator[Measurement]:
    """Continuously scan and yield usable readings, omitting repeats within five minutes.

    With live_only, stored frames are only reported to on_frame. The connection
    stays open after a live reading until disconnect or timeout, and session
    errors propagate to the caller. session_scope can track each connection's
    device and lifetime, including sessions that do not yield a reading.
    """
    _validate_timeout(timeout)
    _validate_unit(unit)
    active = transport or BleakTransport()
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    selector = _selector(device)
    recent = _Recent()
    index = 0
    while deadline is None or loop.time() < deadline:
        try:
            target = await _find_target(active, selector, deadline)
        except ScaleError as error:
            if error.code == "device_not_found":
                return
            raise
        index += 1
        with (
            nullcontext()
            if session_scope is None
            else session_scope(index, target.device)
        ):
            if live_only:
                async with aclosing(
                    _watch_live_session(active, target, deadline, unit, index, on_frame)
                ) as stream:
                    async for reading in stream:
                        if recent.accept(loop.time(), reading):
                            yield reading
                await asyncio.sleep(0)
                continue
            try:
                result = await _run_session(
                    active, target, deadline, unit, on_frame, index=index
                )
            except ScaleError as error:
                if error.code != "session_failed":
                    raise
                await asyncio.sleep(0)
                continue
        if result.reading and recent.accept(loop.time(), result.reading):
            yield result.reading
        else:
            await asyncio.sleep(0)
