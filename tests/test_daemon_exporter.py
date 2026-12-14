import asyncio
import fcntl
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import FRAMES
from test_api import FakeTransport

from renpho_scale import ScaleError, cli
from renpho_scale.daemon.config import (
    Config,
    JsonlExportConfig,
    QuietWindow,
    load_config,
)
from renpho_scale.daemon.exporter import export_jsonl
from renpho_scale.daemon.loop import Daemon
from renpho_scale.daemon.store import MIGRATIONS, ExportState, Store

ZONE = ZoneInfo("UTC")
NOW = datetime(2030, 1, 25, 13, 30, 0, 123456, tzinfo=UTC)
FIRST_LINE = (
    b'{"timestamp":"2030-01-25T13:30:00.123Z","weight":63.12,"impedance":500}\n'
)


def _insert(store, origin="live", *, when=NOW, impedance=500):
    return store.insert(
        device_id="scale-example",
        measured_at=when,
        weight_kg=63.123,
        impedance_ohm=impedance,
        source={"live": "live_lock", "history": "stored", "import": "import"}[origin],
        origin=origin,
    )


@pytest.mark.parametrize("old_ops", [False, True], ids=["sync-v4", "ops-v4"])
def test_v4_stores_upgrade_with_both_sync_and_export(tmp_path, old_ops):
    database = tmp_path / "readings.sqlite"
    output = (tmp_path / "example-export.jsonl").resolve()
    with closing(sqlite3.connect(database)) as db, db:
        for migration in (*MIGRATIONS[:3], MIGRATIONS[4 if old_ops else 3]):
            for statement in migration:
                db.execute(statement)
        db.execute("PRAGMA user_version=4")
        reading = db.execute(
            """
            INSERT INTO readings (
                device_id, measured_at_utc, local_date, weight_kg, impedance_ohm,
                source, origin, time_estimated, dedupe_key, created_at
            ) VALUES ('scale-example', ?, ?, 63.123, 500, 'live_lock', 'live', 0, 'example', ?)
            """,
            (NOW.isoformat(), NOW.date().isoformat(), NOW.isoformat()),
        )
        if old_ops:
            output.write_bytes(FIRST_LINE)
            info = output.stat()
            db.execute(
                """
                INSERT INTO jsonl_export_state (
                    path, inode, device, byte_offset, last_reading_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(output),
                    info.st_ino,
                    info.st_dev,
                    info.st_size,
                    reading.lastrowid,
                ),
            )

    with Store(database, ZONE, clock=lambda: NOW) as store:
        assert export_jsonl(output, store) == (0 if old_ops else 1)
        assert export_jsonl(output, store) == 0
        assert output.read_bytes() == FIRST_LINE
        store.prepare_sync({"example": 30}, NOW)
        job = store.claim_sync("example", NOW, NOW)
        assert job is not None and job.payload_fingerprint
        assert store.finish_sync(job, "synced", NOW)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (5,)


def test_append_fsync_file_mode_excludes_import_and_resumes(tmp_path, monkeypatch):
    database = tmp_path / "readings.sqlite"
    output = tmp_path / "example-export.jsonl"
    original_fsync = os.fsync
    synced_sizes = []

    def fsync(fd):
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            assert output.read_bytes().endswith(b"\n")
            synced_sizes.append(info.st_size)
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with Store(database, ZONE) as store:
        assert _insert(store)
        assert _insert(store, "import", when=NOW + timedelta(days=1))
        assert export_jsonl(output, store) == 1
        assert export_jsonl(output, store) == 0
    assert output.read_bytes() == FIRST_LINE
    assert stat.S_IMODE(output.stat().st_mode) == 0o600

    with Store(database, ZONE) as store:
        assert export_jsonl(output, store) == 0
        assert _insert(store, "history", when=NOW + timedelta(days=2), impedance=None)
        assert export_jsonl(output, store) == 1
        assert export_jsonl(output, store) == 0
    first, second = output.read_bytes().splitlines()
    assert first + b"\n" == FIRST_LINE
    assert json.loads(second) == {
        "timestamp": "2030-01-27T13:30:00.123Z",
        "weight": 63.12,
    }
    assert synced_sizes == [len(FIRST_LINE), output.stat().st_size]


@pytest.mark.parametrize("bytes_written", [0, 9], ids=["intent-only", "partial-line"])
def test_restart_completes_an_interrupted_append(tmp_path, bytes_written):
    database = tmp_path / "readings.sqlite"
    output = tmp_path / "example-export.jsonl"
    initial = b'{"timestamp":"2030-01-01T00:00:00.000Z","weight":62.12}\n'
    output.write_bytes(initial + FIRST_LINE[:bytes_written])
    info = output.stat()
    with Store(database, ZONE) as store:
        assert _insert(store)
        row = store.next_export_reading(0)
        store.save_export_state(
            output.resolve(),
            ExportState(
                info.st_ino, info.st_dev, len(initial), pending_reading_id=row["id"]
            ),
        )
    with Store(database, ZONE) as store:
        assert export_jsonl(output, store) == 1
        assert store.export_state(output.resolve()).pending_reading_id is None
        assert export_jsonl(output, store) == 0
    assert output.read_bytes() == initial + FIRST_LINE


def test_restart_does_not_repeat_a_line_synced_before_checkpoint(tmp_path, monkeypatch):
    database = tmp_path / "readings.sqlite"
    output = tmp_path / "example-export.jsonl"
    with Store(database, ZONE) as store:
        assert _insert(store)
        save = store.save_export_state

        def interrupted(path, state):
            if state.pending_reading_id is None:
                raise OSError("simulated interruption")
            save(path, state)

        monkeypatch.setattr(store, "save_export_state", interrupted)
        with pytest.raises(OSError, match="simulated interruption"):
            export_jsonl(output, store)
        assert store.export_state(output.resolve()).pending_reading_id is not None
        assert output.read_bytes() == FIRST_LINE
    with Store(database, ZONE) as store:
        assert export_jsonl(output, store) == 1
        assert export_jsonl(output, store) == 0
    assert output.read_bytes() == FIRST_LINE


def test_second_writer_cannot_append_while_an_export_holds_the_file(tmp_path):
    output = tmp_path / "example-export.jsonl"
    with Store(tmp_path / "readings.sqlite", ZONE) as store:
        assert _insert(store)
        with output.open("ab") as writer:
            fcntl.flock(writer.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(BlockingIOError):
                export_jsonl(output, store)
            assert output.stat().st_size == 0
        assert export_jsonl(output, store) == 1
    assert output.read_bytes() == FIRST_LINE


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_config_refuses_import_and_export_aliases(tmp_path, alias):
    source = tmp_path / "example-input.jsonl"
    source.write_bytes(FIRST_LINE)
    output = tmp_path / "example-export.jsonl"
    if alias == "same":
        output = source
    elif alias == "symlink":
        output.symlink_to(source)
    else:
        output.hardlink_to(source)
    config = tmp_path / "example.toml"
    config.write_text(
        f'[import]\npath = "{source.name}"\n[jsonl_export]\npath = "{output.name}"\n'
    )
    with pytest.raises(ScaleError, match="Export must be separate"):
        load_config(config)
    assert source.read_bytes() == FIRST_LINE


def test_export_rejects_late_import_alias_and_incomplete_untracked_file(tmp_path):
    source = tmp_path / "example-input.jsonl"
    output = tmp_path / "example-export.jsonl"
    source.write_bytes(FIRST_LINE)
    with Store(tmp_path / "readings.sqlite", ZONE) as store:
        assert _insert(store)
        output.hardlink_to(source)
        with pytest.raises(ScaleError, match="Export must be separate"):
            export_jsonl(output, store, import_path=source)
        assert source.read_bytes() == FIRST_LINE
        output.unlink()
        output.write_bytes(FIRST_LINE[:-1])
        with pytest.raises(ScaleError, match="complete line"):
            export_jsonl(output, store, import_path=source)
        assert output.read_bytes() == FIRST_LINE[:-1]


def test_export_cli_counts_only_and_can_catch_up_after_auto_export_is_disabled(
    tmp_path, capsys
):
    config_path = tmp_path / "example.toml"
    config_path.write_text(
        'store_path = "readings.sqlite"\n[jsonl_export]\npath = "example-export.jsonl"\n'
    )
    config = load_config(config_path)
    assert not config.jsonl_export.enabled
    with Store(config.store_path, config.timezone) as store:
        assert _insert(store)
    assert not config.jsonl_export.path.exists()

    for expected in [1, 0]:
        assert (
            cli.main(["daemon", "export", "--once", "--config", str(config_path)]) == 0
        )
        capture = capsys.readouterr()
        assert capture.err == ""
        assert json.loads(capture.out) == {
            "ok": True,
            "operation": "daemon.export",
            "result": {"exported": expected},
        }
    assert config.jsonl_export.path.read_bytes() == FIRST_LINE


@pytest.mark.parametrize("enabled", [False, True])
def test_daemon_exports_new_live_and_history_readings_only_when_enabled(
    tmp_path, monkeypatch, enabled
):
    monkeypatch.delenv("RENPHO_SCALE_DEVICE", raising=False)
    output = tmp_path / "example-export.jsonl"
    config = Config(
        timezone=ZONE,
        quiet_window=QuietWindow(enabled=False),
        jsonl_export=JsonlExportConfig(output, enabled=enabled),
    )

    async def run(store):
        stop = asyncio.Event()

        class Transport(FakeTransport):
            async def scan(self, timeout, *, selector=None, first=False):
                if not self.sessions:
                    stop.set()
                return await super().scan(timeout, selector=selector, first=first)

        transport = Transport([FRAMES["locked"], FRAMES["stored"]])
        daemon = Daemon(config, store, clock=lambda: NOW, transport=transport)
        counts = await asyncio.wait_for(daemon.run(stop), 2)
        assert counts.live.inserted == counts.history.inserted == 1

    with Store(tmp_path / "readings.sqlite", ZONE, clock=lambda: NOW) as store:
        asyncio.run(run(store))
    if enabled:
        rows = [json.loads(line) for line in output.read_text().splitlines()]
        assert len(rows) == 2
        assert rows[0]["timestamp"] == "2030-01-25T13:30:00.123Z"
        assert rows[1]["timestamp"] < rows[0]["timestamp"]
    else:
        assert not output.exists()
