import asyncio
from collections import deque
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime

import pytest
from conftest import FRAMES

from renpho_scale import Device, Measurement, ScaleError, discover, measure, watch
from renpho_scale.api import _Recent
from renpho_scale.transport import Target

SCALE = Target(Device("scale-one", "R-A009"), object())
SCALE_TWO = Target(Device("scale-two", "R-A009"), object())


class FakeTransport:
    def __init__(self, *sessions, targets=(SCALE,)):
        self.targets = targets
        self.sessions = deque(sessions)
        self.scans = []
        self.closed = 0

    async def scan(self, timeout, *, selector=None, first=False):
        self.scans.append((selector, first))
        if not self.targets or (first and not self.sessions):
            await asyncio.Event().wait()
        matches = [
            t for t in self.targets if selector in (None, t.device.id, t.device.name)
        ]
        return matches[:1] if first else matches

    @asynccontextmanager
    async def notifications(self, target):
        packets = self.sessions.popleft()

        async def frames():
            if packets is None:
                await asyncio.Event().wait()
            if isinstance(packets, Exception):
                raise packets
            for packet in packets:
                yield packet

        try:
            async with aclosing(frames()) as source:
                yield source
        finally:
            self.closed += 1


def test_discover_and_selection_precedence(monkeypatch):
    transport = FakeTransport([FRAMES["locked"]], targets=(SCALE, SCALE_TWO))
    monkeypatch.delenv("RENPHO_SCALE_DEVICE", raising=False)
    assert asyncio.run(discover(transport=transport)) == [
        SCALE.device,
        SCALE_TWO.device,
    ]
    monkeypatch.setenv("RENPHO_SCALE_DEVICE", SCALE_TWO.device.id)
    assert asyncio.run(discover(transport=transport)) == [SCALE_TWO.device]
    reading = asyncio.run(measure(device=SCALE.device.id, transport=transport))
    assert reading.device == SCALE.device
    assert transport.scans == [
        (None, False),
        (SCALE_TWO.device.id, False),
        (SCALE.device.id, True),
    ]


def test_measure_skips_non_final_packets_and_cleans_up():
    transport = FakeTransport(
        [
            b"bad",
            FRAMES["stored"],
            FRAMES["extended"],
            FRAMES["settling"],
            FRAMES["zero_lock"],
            FRAMES["unknown_phase"],
            FRAMES["locked"],
        ]
    )
    reading = asyncio.run(measure(transport=transport))
    assert (reading.weight_kg, reading.weight_lb, reading.impedance_ohm) == (
        35.94,
        79.23,
        487,
    )
    assert reading.measured_at.tzinfo is UTC
    assert transport.closed == 1


@pytest.mark.parametrize(
    ("transport", "code", "closed"),
    [
        (FakeTransport(targets=()), "device_not_found", 0),
        (FakeTransport(None), "timeout", 1),
        (
            FakeTransport([FRAMES["settling"], FRAMES["status_short"]]),
            "session_failed",
            1,
        ),
    ],
)
def test_measure_without_a_final(transport, code, closed):
    with pytest.raises(ScaleError) as error:
        asyncio.run(measure(0.03, transport=transport))
    assert error.value.code == code
    assert transport.closed == closed


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_timeout_validation(timeout):
    with pytest.raises(ScaleError) as error:
        asyncio.run(discover(timeout, transport=FakeTransport()))
    assert error.value.code == "invalid_request"


def test_watch_reconnects_deduplicates_and_ends_on_timeout():
    transport = FakeTransport(
        [FRAMES["settling"]],
        ScaleError("session_failed"),
        [FRAMES["locked"]],
        [FRAMES["locked_alt"]],
    )

    async def collect():
        return [reading async for reading in watch(0.05, transport=transport)]

    [result] = asyncio.run(collect())
    assert result.weight_kg == 35.94
    assert transport.closed == 4


def test_watch_cancellation_cleans_up_session():
    transport = FakeTransport(None)

    async def cancel():
        async with aclosing(watch(transport=transport)) as stream:
            task = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(cancel())
    assert transport.closed == 1


def test_dedupe_uses_per_device_weight_tolerance_and_expiry():
    recent = _Recent()

    def reading(weight, device=SCALE.device):
        return Measurement(device, weight, None, datetime.now(UTC))

    assert recent.accept(0, reading(35.94))
    assert not recent.accept(10, reading(36.13))
    assert recent.accept(11, reading(36.14))
    assert recent.accept(12, reading(35.94, SCALE_TWO.device))
    assert not recent.accept(299, reading(35.94))
    assert recent.accept(300, reading(35.94))
