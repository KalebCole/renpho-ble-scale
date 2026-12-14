import asyncio
import json
from collections import deque
from contextlib import aclosing
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FRAMES
from test_api import SCALE, FakeTransport

from renpho_scale import ScaleError, api
from renpho_scale.daemon.config import Config, ImportConfig, QuietWindow
from renpho_scale.daemon.loop import Daemon
from renpho_scale.daemon.store import Counts, Store
from renpho_scale.protocol import decode_frame, encode_frame


class Clock:
    def __init__(self, value):
        self.now = datetime.fromisoformat(value)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def _packet(name, weight, *, age=None):
    frame = decode_frame(FRAMES[name])
    payload = bytearray(frame.payload)
    offset = 0 if frame.command == 0x15 else 1
    payload[offset : offset + 4] = weight.to_bytes(4, "big")
    payload[offset + 4 : offset + 6] = (500).to_bytes(2, "big")
    if age is not None:
        payload[6:10] = age.to_bytes(4, "big")
    return encode_frame(frame.command, bytes(payload))


def test_daemon_keeps_live_reading_and_collects_stored_frames_in_each_session(
    tmp_path, monkeypatch
):
    async def run(store, config, clock):
        stop = asyncio.Event()
        locked = _packet("locked", 6312)
        recent_stored = _packet("stored", 6312, age=0)
        old_stored = _packet("stored", 6412, age=900)
        unrelated_live = _packet("locked", 6512)
        # Reuse the same archived payload in two sessions. Its age estimates
        # put the records on different days, so both must be accepted.
        packets = (
            [recent_stored, locked, old_stored],
            [unrelated_live, old_stored],
        )

        class Transport(FakeTransport):
            async def scan(self, timeout, *, selector=None, first=False):
                if len(self.sessions) == 1:
                    clock.advance(24 * 3600)
                if not self.sessions:
                    stop.set()
                return await super().scan(timeout, selector=selector, first=first)

        transport = Transport(*packets)
        counts = await asyncio.wait_for(
            Daemon(config, store, clock=clock, transport=transport).run(stop), 2
        )
        assert transport.closed == 2
        assert transport.scans == [(SCALE.device.id, True)] * 3
        assert counts.live == Counts(seen=2, inserted=2)
        assert counts.history == Counts(seen=3, inserted=2, duplicate=1)

    monkeypatch.setenv("RENPHO_SCALE_DEVICE", SCALE.device.id)
    config = Config(quiet_window=QuietWindow(enabled=False))
    clock = Clock("2030-01-02T03:00:00Z")
    with Store(tmp_path / "readings.sqlite", config.timezone, clock=clock) as store:
        asyncio.run(run(store, config, clock))
        assert store.list_days() == {"2030-01-01": 2, "2030-01-02": 2}
        row = store.first_reading("2030-01-01")
        assert (row["origin"], row["source"], row["time_estimated"]) == (
            "history",
            "stored",
            1,
        )
        assert row["device_id"] == SCALE.device.id
        assert row["measured_at_utc"] == "2030-01-02T02:45:00.000000+00:00"


def test_stop_closes_blocked_transport_and_flushes_history(tmp_path):
    async def run(store, config):
        stop = asyncio.Event()
        received = asyncio.Event()

        class Transport(FakeTransport):
            def notifications(self, target, *, unit, trace=None):
                def monitor(direction, data):
                    trace(direction, data)
                    if direction == "rx" and data == stored:
                        received.set()

                return super().notifications(target, unit=unit, trace=monitor)

        stored = _packet("stored", 6312, age=7200)
        transport = Transport([stored, None])
        task = asyncio.create_task(Daemon(config, store, transport=transport).run(stop))
        await asyncio.wait_for(received.wait(), 2)
        stop.set()
        counts = await asyncio.wait_for(task, 2)
        assert counts.live.seen == 0
        assert counts.history.inserted == 1
        assert transport.closed == 1

    config = Config(quiet_window=QuietWindow(enabled=False))
    with Store(tmp_path / "readings.sqlite", config.timezone) as store:
        asyncio.run(run(store, config))
        assert store.count() == 1


def test_quiet_window_imports_on_entry_interval_and_end_before_scanning(
    tmp_path, monkeypatch
):
    source = tmp_path / "example.jsonl"
    config = Config(import_config=ImportConfig(source, interval_seconds=60))
    clock = Clock("2030-01-01T17:57:30Z")
    sleeps = []

    def append_line(day):
        with source.open("a") as file:
            file.write(
                json.dumps(
                    {"timestamp": f"2030-01-{day:02d}T12:00:00Z", "weight": 63.12}
                )
                + "\n"
            )

    async def run(store):
        stop = asyncio.Event()
        append_line(1)

        async def sleep(seconds):
            assert transport.scans == []
            sleeps.append(seconds)
            clock.advance(seconds)
            append_line(len(sleeps) + 1)

        class Transport(FakeTransport):
            async def scan(self, timeout, *, selector=None, first=False):
                assert clock() == datetime(2030, 1, 1, 18, tzinfo=UTC)
                stop.set()
                return await super().scan(timeout, selector=selector, first=first)

        transport = Transport()
        counts = await asyncio.wait_for(
            Daemon(config, store, clock=clock, transport=transport, sleep=sleep).run(
                stop
            ),
            2,
        )
        assert len(transport.scans) == 1
        assert counts.imports == Counts(seen=4, inserted=4)

    monkeypatch.delenv("RENPHO_SCALE_DEVICE", raising=False)
    with Store(tmp_path / "readings.sqlite", config.timezone, clock=clock) as store:
        asyncio.run(run(store))
    assert sleeps == [60, 60, 30]


def test_bluetooth_timeout_recycles_and_ends_at_quiet_window(tmp_path, monkeypatch):
    clock = Clock("2030-01-01T12:29:00Z")
    durations = []

    async def run(store, config):
        stop = asyncio.Event()

        async def watch(timeout, **options):
            durations.append(timeout)
            clock.advance(timeout)
            if False:
                yield

        async def sleep(seconds):
            assert seconds == 5 * 3600
            stop.set()

        monkeypatch.setattr(api, "watch", watch)
        await asyncio.wait_for(
            Daemon(config, store, clock=clock, sleep=sleep).run(stop), 2
        )

    config = Config()
    with Store(tmp_path / "readings.sqlite", config.timezone, clock=clock) as store:
        asyncio.run(run(store, config))
    assert durations == [1800, 60]


def test_bluetooth_session_errors_back_off_with_only_codes_in_logs(
    tmp_path, caplog, monkeypatch
):
    monkeypatch.delenv("RENPHO_SCALE_DEVICE", raising=False)
    waits = deque([1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300])
    count = len(waits)
    clock = Clock("2030-01-01T12:00:00Z")
    failures = [ScaleError("session_failed", "private diagnostic")] * count

    async def run(store, config):
        stop = asyncio.Event()

        async def sleep(seconds):
            assert seconds == waits.popleft()
            clock.advance(seconds)
            if not waits:
                stop.set()

        transport = FakeTransport(*failures)
        await asyncio.wait_for(
            Daemon(config, store, clock=clock, transport=transport, sleep=sleep).run(
                stop
            ),
            2,
        )
        assert transport.closed == count

    config = Config(quiet_window=QuietWindow(enabled=False))
    with Store(tmp_path / "readings.sqlite", config.timezone) as store:
        asyncio.run(run(store, config))
    assert [entry.message for entry in caplog.records] == ["session_failed"] * count


def test_one_shot_backfill_dedupes_replays_and_refuses_quiet_hours(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("RENPHO_SCALE_DEVICE", raising=False)
    clock = Clock("2030-01-02T03:00:00Z")
    config = Config()
    stored = _packet("stored", 6312, age=900)

    async def run(store):
        packet_list = [stored, stored]
        transport = FakeTransport(packet_list, packet_list)
        daemon = Daemon(config, store, clock=clock, transport=transport)
        assert await daemon.backfill() == Counts(seen=1, inserted=1)
        clock.advance(20)
        assert await daemon.backfill() == Counts(seen=1, duplicate=1)
        clock.now = datetime(2030, 1, 2, 13, tzinfo=UTC)
        with pytest.raises(ScaleError) as error:
            await daemon.backfill()
        assert error.value.code == "quiet_window"
        assert len(transport.scans) == 2

    with Store(tmp_path / "readings.sqlite", config.timezone, clock=clock) as store:
        asyncio.run(run(store))
        assert store.count() == 1


def test_opt_in_watch_returns_live_without_waiting_for_disconnect(monkeypatch):
    monkeypatch.delenv("RENPHO_SCALE_DEVICE", raising=False)
    transport = FakeTransport(
        [_packet("stored", 6412, age=30), _packet("locked", 6312), None]
    )
    events = []

    async def run():
        async with aclosing(
            api.watch(transport=transport, live_only=True, on_frame=events.append)
        ) as stream:
            reading = await asyncio.wait_for(anext(stream), 2)
            assert reading.source == "live_lock"
            assert reading.weight_kg == 63.12

    asyncio.run(run())
    assert events[0].direction == "tx"
    assert events[0].hex == FRAMES["start_lb"].hex()
    assert [event.direction for event in events] == ["tx", "rx", "rx"]
    assert transport.closed == 1
