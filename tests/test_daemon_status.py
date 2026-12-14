import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from renpho_scale import ScaleError, cli
from renpho_scale.daemon import status
from renpho_scale.daemon.config import load_config
from renpho_scale.daemon.store import MIGRATIONS, ImportState, Store
from renpho_scale.daemon.sync import (
    HealthResult,
    SyncOk,
    SyncPermanent,
    SyncRetryable,
    SyncWorker,
)
from renpho_scale.sinks.memory import InMemorySink

NOW = datetime(2030, 1, 25, 13, 30, tzinfo=UTC)


def _config(tmp_path):
    path = tmp_path / "example.toml"
    path.write_text(
        """
        store_path = "state/readings.sqlite"
        timezone = "America/Los_Angeles"

        [import]
        path = "input-dir/example.jsonl"

        [[sinks]]
        name = "example"
        type = "memory"
        api_key_env = "EXAMPLE_STATUS_KEY"

        [[sinks]]
        name = "disabled"
        type = "memory"
        enabled = false
        """
    )
    return path


def test_status_missing_store_is_local_and_reports_active_quiet_hours(
    tmp_path, capsys, monkeypatch
):
    def no_sink(_config):
        raise AssertionError("plain status must not load a sink")

    monkeypatch.setattr(status, "build_sinks", no_sink)
    monkeypatch.setattr(status, "utc_now", lambda: NOW)
    path = _config(tmp_path)
    assert cli.main(["daemon", "status", "--config", str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    envelope = json.loads(captured.out)
    assert envelope["ok"] is True
    assert envelope["operation"] == "daemon.status"
    result = envelope["result"]
    assert result["version"]
    assert result["config_path"] == str(path)
    assert result["store"] == {
        "path": str(path.parent.resolve() / "state/readings.sqlite"),
        "exists": False,
        "schema_version": None,
    }
    assert result["quiet_window"] == {
        "timezone": "America/Los_Angeles",
        "start": "05:00",
        "end": "10:00",
        "enabled": True,
        "active": True,
    }
    assert result["readings"] == {
        "counts_by_origin": {"live": 0, "history": 0, "import": 0},
        "last_reading": None,
    }
    assert result["imports"] == [
        {"basename": "example.jsonl", "offset": 0, "last_run": None}
    ]
    assert result["sinks"][0] == {
        "name": "example",
        "type": "memory",
        "enabled": True,
        "pending": 0,
        "synced": 0,
        "failed": 0,
        "last_success_at": None,
        "last_error": None,
        "next_attempt_at": None,
    }
    assert "EXAMPLE_STATUS_KEY" not in captured.out
    assert not (tmp_path / "state").exists()


def test_status_reports_reading_and_sync_metadata_without_values(
    tmp_path, capsys, monkeypatch
):
    path = _config(tmp_path)
    config = load_config(path)
    at = NOW + timedelta(hours=5)
    monkeypatch.setattr(status, "utc_now", lambda: at)
    stamp = at.isoformat(timespec="microseconds")
    secret = "synthetic-private-diagnostic"
    with Store(config.store_path, config.timezone, clock=lambda: at) as store:
        for index, (origin, source) in enumerate(
            (
                ("import", "import"),
                ("live", "live_lock"),
                ("history", "stored"),
            )
        ):
            assert store.insert(
                device_id="scale-example",
                measured_at=at - timedelta(days=2 - index),
                weight_kg=63.12,
                impedance_ohm=500,
                origin=origin,
                source=source,
            )
        store.save_import_state(
            config.import_config.path.resolve(), ImportState(1, 2, 150, 200)
        )
        sink = InMemorySink(
            "example",
            results=[
                SyncOk(remote_id=secret),
                SyncRetryable(secret),
                SyncPermanent(secret),
            ],
        )
        asyncio.run(SyncWorker(store, (sink,), rng=lambda: 0).drain_once())

    def run_status():
        assert cli.main(["daemon", "status", "--config", str(path)]) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        for private in (
            secret,
            "EXAMPLE_STATUS_KEY",
            "63.12",
            "500",
            "input-dir",
            "scale-example",
        ):
            assert private not in captured.out
        return json.loads(captured.out)["result"]

    result = run_status()
    assert result["store"]["exists"]
    assert result["store"]["schema_version"] == len(MIGRATIONS)
    assert result["quiet_window"]["active"] is False
    assert result["readings"] == {
        "counts_by_origin": {"live": 1, "history": 1, "import": 1},
        "last_reading": {"measured_at_utc": stamp, "local_date": "2030-01-25"},
    }
    assert result["imports"] == [
        {"basename": "example.jsonl", "offset": 150, "last_run": stamp}
    ]
    assert result["sinks"][0] == {
        "name": "example",
        "type": "memory",
        "enabled": True,
        "pending": 1,
        "synced": 1,
        "failed": 1,
        "last_success_at": stamp,
        "last_error": "permanent",
        "next_attempt_at": (at + timedelta(seconds=30)).isoformat(
            timespec="microseconds"
        ),
    }

    with closing(sqlite3.connect(config.store_path)) as db, db:
        db.execute(
            "UPDATE sync_outbox SET last_error = ? WHERE status = 'failed'",
            (f"63.12 {secret}",),
        )
    assert run_status()["sinks"][0]["last_error"] == "sink error"


def test_status_health_builds_only_enabled_sinks_and_reports_failed_setup(
    tmp_path, capsys, monkeypatch
):
    path = _config(tmp_path)
    with path.open("a") as file:
        file.write('\n[[sinks]]\nname = "broken"\ntype = "memory"\n')
    built = []

    class Healthy(InMemorySink):
        async def health(self):
            return HealthResult(True, "synthetic private detail")

    def build(config):
        (sink,) = config.sinks
        built.append(sink.name)
        if sink.name == "broken":
            raise ScaleError("invalid_request", "synthetic private detail")
        return [Healthy(sink.name)]

    monkeypatch.setattr(status, "build_sinks", build)
    assert cli.main(["daemon", "status", "--config", str(path), "--health"]) == 0
    output = capsys.readouterr().out
    assert "synthetic private detail" not in output
    assert set(built) == {"example", "broken"}
    assert {
        item["name"]: item["healthy"] for item in json.loads(output)["result"]["sinks"]
    } == {"example": True, "disabled": None, "broken": False}
    assert not (tmp_path / "state").exists()


def test_status_does_not_migrate_old_database(tmp_path, capsys):
    path = _config(tmp_path)
    config = load_config(path)
    config.store_path.parent.mkdir()
    with closing(sqlite3.connect(config.store_path)) as db, db:
        for statement in MIGRATIONS[0]:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
    assert cli.main(["daemon", "status", "--config", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["store"]["schema_version"] == 1
    with closing(sqlite3.connect(config.store_path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'sync_outbox'"
        ).fetchone()
