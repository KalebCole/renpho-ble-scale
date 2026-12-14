import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from renpho_scale import Device, Measurement
from renpho_scale.daemon.store import Store

ZONE = ZoneInfo("America/Los_Angeles")
AT = datetime(2030, 1, 1, 12, tzinfo=UTC)
DEVICE = Device("scale-example", "R-A009")


def _reading(at=AT, *, weight=63.12, impedance=500, device=DEVICE):
    return Measurement(device, weight, impedance, at)


def test_store_migrates_reopens_and_creates_private_files(tmp_path):
    path = tmp_path / "outer" / "state" / "readings.sqlite"
    with Store(path, ZONE) as store:
        assert store.insert_measurement(_reading(), "live")
        with sqlite3.connect(path) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (5,)
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700

    with Store(path, ZONE) as store:
        assert store.count() == 1
        assert not store.insert_measurement(_reading(), "live")


def test_store_does_not_open_a_newer_schema(tmp_path):
    path = tmp_path / "readings.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=6")
    db.close()
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported"):
        Store(path, ZONE)


def test_live_dedupe_uses_device_hundredths_and_nearest_minute(tmp_path):
    with Store(tmp_path / "readings.sqlite", ZONE) as store:
        assert store.insert_measurement(_reading(), "live")
        assert not store.insert_measurement(
            _reading(AT + timedelta(seconds=29), weight=63.121), "live"
        )
        assert store.insert_measurement(_reading(AT + timedelta(seconds=30)), "live")
        assert store.insert_measurement(_reading(weight=63.13), "live")
        assert store.insert_measurement(
            _reading(device=Device("scale-other", "R-A009")), "live"
        )
        assert store.count() == 4


def test_history_dedupe_inclusive_weight_time_and_nullable_impedance(tmp_path):
    with Store(tmp_path / "readings.sqlite", ZONE, tolerance_seconds=60) as store:
        assert store.insert_measurement(_reading(), "live")
        assert not store.insert_measurement(
            _reading(AT + timedelta(seconds=60), weight=63.17, impedance=None),
            "history",
        )
        assert store.insert_measurement(_reading(impedance=501), "history")
        assert store.insert_measurement(_reading(weight=63.18), "history")
        later = _reading(AT + timedelta(seconds=61))
        assert store.insert_measurement(later, "history")
        assert not store.insert_measurement(later, "history")
        assert store.count() == 4


def test_first_reading_uses_local_midnight_and_utc_order_in_repeated_hour(tmp_path):
    with Store(tmp_path / "readings.sqlite", ZONE) as store:
        for index, stamp in enumerate(
            (
                "2030-11-03T08:50:00Z",
                "2030-11-03T07:00:00Z",
                "2030-11-03T06:59:00Z",
                "2030-11-03T09:10:00Z",
                "2030-11-04T08:00:00Z",
            )
        ):
            at = datetime.fromisoformat(stamp)
            assert store.insert_measurement(_reading(at, weight=63.12 + index), "live")
        assert store.list_days() == {"2030-11-02": 1, "2030-11-03": 3, "2030-11-04": 1}
        assert store.first_reading("2030-11-03")["measured_at_utc"].startswith(
            "2030-11-03T07:00"
        )
        assert store.first_reading("2030-11-05") is None

    with Store(tmp_path / "fold.sqlite", ZONE) as store:
        for stamp in ("2030-11-03T09:10:00Z", "2030-11-03T08:50:00Z"):
            assert store.insert_measurement(
                _reading(datetime.fromisoformat(stamp)), "live"
            )
        assert store.first_reading("2030-11-03")["measured_at_utc"].startswith(
            "2030-11-03T08:50"
        )
