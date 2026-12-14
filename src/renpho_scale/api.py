"""Async discovery and sessions shared by the library and CLI."""

import asyncio
import math
import os
from collections import deque
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from .errors import ScaleError
from .model import Device, Measurement
from .protocol import FrameError, decode
from .transport import SCAN_REFRESH, BleakTransport, Target, Transport

DEDUP_SECONDS = 300
READ_TIMEOUT = 45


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
    transport: Transport | None = None,
) -> list[Device]:
    """List matching advertisers during a scan without opening a connection."""
    _validate_timeout(timeout)
    active = transport or BleakTransport()
    try:
        async with asyncio.timeout(timeout + 5):
            return [
                target.device
                for target in await active.scan(timeout, selector=_selector(device))
            ]
    except TimeoutError:
        raise ScaleError(
            "bluetooth_unavailable", "Bluetooth discovery stopped responding."
        ) from None


async def _next_lock(transport: Transport, target: Target) -> Measurement | None:
    async with transport.notifications(target) as notifications:
        async with asyncio.timeout(READ_TIMEOUT):
            async for data in notifications:
                try:
                    frame = decode(data)
                except FrameError:
                    continue
                if (
                    frame["kind"] == "live"
                    and frame["stable"]
                    and 0 < frame["weight_kg"] <= 300
                ):
                    return Measurement(
                        target.device,
                        frame["weight_kg"],
                        frame["impedance_ohm"],
                        datetime.now(UTC),
                    )
    return None


async def measure(
    timeout: float = 60,
    *,
    device: str | None = None,
    transport: Transport | None = None,
) -> Measurement:
    """Wait for a live final lock. Timeout covers both discovery and the session."""
    _validate_timeout(timeout)
    active = transport or BleakTransport()
    target = None
    try:
        async with asyncio.timeout(timeout):
            while target is None:
                targets = await active.scan(
                    min(timeout, SCAN_REFRESH), selector=_selector(device), first=True
                )
                if targets:
                    target = targets[0]
            reading = await _next_lock(active, target)
            if reading is not None:
                return reading
            raise ScaleError(
                "session_failed", "The scale disconnected before a final weight lock."
            )
    except TimeoutError:
        raise ScaleError("device_not_found" if target is None else "timeout") from None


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


async def watch(
    timeout: float | None = None,
    *,
    device: str | None = None,
    transport: Transport | None = None,
) -> AsyncIterator[Measurement]:
    """Continuously scan and yield final locks, omitting repeats within five minutes."""
    _validate_timeout(timeout)
    active = transport or BleakTransport()
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    selector = _selector(device)
    recent = _Recent()
    while deadline is None or loop.time() < deadline:
        reading = None
        try:
            # Leave the timeout context before yielding to the caller.
            async with asyncio.timeout_at(deadline):
                targets = await active.scan(SCAN_REFRESH, selector=selector, first=True)
                if targets:
                    try:
                        reading = await _next_lock(active, targets[0])
                    except TimeoutError:
                        pass
                    except ScaleError as error:
                        if error.code != "session_failed":
                            raise
        except TimeoutError:
            return
        if reading and recent.accept(loop.time(), reading):
            yield reading
        else:
            await asyncio.sleep(0)
