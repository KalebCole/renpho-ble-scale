import asyncio
from collections import deque
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime

import pytest
from conftest import FRAMES

from renpho_scale import Device, Measurement, ScaleError, discover, measure, watch
from renpho_scale.api import _Recent, capture_session
from renpho_scale.protocol import decode_frame, encode_frame, start_frame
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
    async def notifications(self, target, *, unit, trace=None):
        packets = self.sessions.popleft()

        async def frames():
            if trace:
                trace("tx", start_frame(unit))
            if packets is None:
                await asyncio.Event().wait()
            if isinstance(packets, Exception):
                raise packets
            for packet in packets:
                if packet is None:
                    await asyncio.Event().wait()
                if trace:
                    trace("rx", packet)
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
            FRAMES["settling"],
            FRAMES["zero_lock"],
            FRAMES["locked"],
        ]
    )
    reading = asyncio.run(measure(transport=transport))
    assert (reading.weight_kg, reading.weight_lb, reading.impedance_ohm) == (
        35.94,
        79.23,
        487,
    )
    assert reading.source == "live_lock"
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


@pytest.mark.parametrize(
    ("names", "source", "expected_weight", "expected_impedance"),
    [
        (["locked_other_flags"], "live_lock", 35.94, None),
        (["stored", "stored_recent"], "stored", 33.44, 503),
        (["extended"], "extended", 35.94, 487),
        (["settling"] * 3 + ["status_short"], "settled", 35.81, None),
        (["settling"] * 3 + ["settling_alt"], "settled", 35.81, None),
        (["settling"] * 3 + [None], "settled", 35.81, None),
        (["settling"] * 3 + ["locked"], "live_lock", 35.94, 487),
    ],
)
@pytest.mark.parametrize("operation", ["measure", "watch"])
def test_production_session_paths(
    names, source, expected_weight, expected_impedance, operation
):
    transport = FakeTransport([FRAMES[name] if name else None for name in names])

    async def get_reading():
        if operation == "watch":
            async with aclosing(watch(0.03, transport=transport)) as stream:
                return await anext(stream)
        return await measure(0.03, transport=transport)

    result = asyncio.run(get_reading())
    assert (result.source, result.weight_kg, result.impedance_ohm) == (
        source,
        expected_weight,
        expected_impedance,
    )
    assert transport.closed == 1


def test_settling_requires_three_consecutive_equal_values():
    transport = FakeTransport(
        [
            FRAMES[name]
            for name in [
                "settling",
                "settling",
                "settling_under_min",
                "settling",
                "settling",
                "status_short",
            ]
        ]
    )
    with pytest.raises(ScaleError) as error:
        asyncio.run(measure(transport=transport))
    assert error.value.code == "session_failed"


def test_capture_session_traces_frames_after_completion_and_invalid_packets():
    transport = FakeTransport([FRAMES["locked"], b"broken", FRAMES["status_short"]])
    frames = []
    result = asyncio.run(
        capture_session(1, transport=transport, on_frame=frames.append)
    )
    assert result.reading.source == "live_lock"
    assert result.reason == "disconnect"
    assert [(event.direction, event.hex) for event in frames] == [
        ("tx", FRAMES["start_lb"].hex()),
        ("rx", FRAMES["locked"].hex()),
        ("rx", b"broken".hex()),
        ("rx", FRAMES["status_short"].hex()),
    ]


def test_watch_traces_sessions_without_a_reading_and_deduped_sessions():
    frames = []
    transport = FakeTransport([b"noise"], [FRAMES["locked"]], [FRAMES["locked_alt"]])

    async def collect():
        return [
            r async for r in watch(0.03, transport=transport, on_frame=frames.append)
        ]

    assert len(asyncio.run(collect())) == 1
    assert [(f.session, f.hex) for f in frames if f.direction == "rx"] == [
        (1, b"noise".hex()),
        (2, FRAMES["locked"].hex()),
        (3, FRAMES["locked_alt"].hex()),
    ]


def test_history_reads_until_reported_count_and_estimates_utc_timestamps(monkeypatch):
    from datetime import timedelta

    from renpho_scale import api, history

    observed_at = datetime(2030, 1, 1, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(tz):
            assert tz is UTC
            return observed_at

    monkeypatch.setattr(api, "datetime", Clock)
    names = ("history_status", "stored_recent", "stored_recent", "locked", "stored")
    # The trailing blocker must not be consumed once the count is met.
    transport = FakeTransport([*(FRAMES[name] for name in names), None])
    records = asyncio.run(history(1, transport=transport))
    assert [
        (r.weight_kg, r.impedance_ohm, r.measured_at, r.source) for r in records
    ] == [
        (33.44, 503, observed_at - timedelta(seconds=66051), "stored"),
        (33.44, 503, observed_at - timedelta(seconds=900), "stored"),
    ]
    assert transport.closed == 1


def test_history_dedupes_retransmissions_with_refreshed_age():
    from datetime import timedelta

    from renpho_scale.stored import StoredRecords

    at = datetime(2030, 1, 1, tzinfo=UTC)
    records = StoredRecords(SCALE.device)
    records.feed(FRAMES["stored_recent"], at)
    records.feed(FRAMES["stored_refreshed"], at + timedelta(seconds=10.4))
    records.feed(FRAMES["stored_recent"], at + timedelta(seconds=12))
    assert len(records.records) == 1
    assert records.records[0].measured_at == at - timedelta(seconds=900)


@pytest.mark.parametrize("end", [None, "status_short"])
def test_history_returns_partial_results_on_timeout_or_disconnect(end):
    from renpho_scale import history

    transport = FakeTransport(
        [
            FRAMES["history_status"],
            b"invalid",
            FRAMES["stored"],
            FRAMES[end] if end else None,
        ]
    )
    [record] = asyncio.run(history(0.03, transport=transport))
    assert record.source == "stored"
    assert transport.closed == 1


def test_history_returns_empty_when_scale_reports_no_records():
    from renpho_scale import history

    transport = FakeTransport([FRAMES["empty_history_status"], None])
    assert asyncio.run(history(1, transport=transport)) == []
    assert transport.closed == 1


def _with_weight(frame_name: str, offset: int, hundredths_kg: int) -> bytes:
    frame = decode_frame(FRAMES[frame_name])
    payload = bytearray(frame.payload)
    payload[offset : offset + 4] = hundredths_kg.to_bytes(4, "big")
    return encode_frame(frame.command, bytes(payload))


@pytest.mark.parametrize(
    ("frame_name", "offset"),
    [("locked", 1), ("stored_recent", 0), ("extended", 3), ("settling", 1)],
)
@pytest.mark.parametrize("operation", ["measure", "watch"])
def test_session_rejects_weights_over_300_kg(frame_name, offset, operation):
    packet = _with_weight(frame_name, offset, 30_001)
    packets = (
        [packet] * 3 + [FRAMES["status_short"]]
        if frame_name == "settling"
        else [packet]
    )
    transport = FakeTransport(packets)

    if operation == "measure":
        with pytest.raises(ScaleError) as error:
            asyncio.run(measure(transport=transport))
        assert error.value.code == "session_failed"
    else:

        async def collect():
            return [reading async for reading in watch(0.03, transport=transport)]

        assert asyncio.run(collect()) == []
    assert transport.closed == 1


def test_measure_accepts_exactly_300_kg():
    transport = FakeTransport([_with_weight("locked", 1, 30_000)])
    reading = asyncio.run(measure(transport=transport))
    assert (reading.source, reading.weight_kg) == ("live_lock", 300)


def test_history_skips_weights_over_300_kg():
    from renpho_scale import history

    transport = FakeTransport(
        [
            _with_weight("stored_recent", 0, 30_001),
            _with_weight("stored_recent", 0, 30_000),
        ]
    )
    records = asyncio.run(history(transport=transport))
    assert [(record.source, record.weight_kg) for record in records] == [
        ("stored", 300)
    ]
