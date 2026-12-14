import ast
import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from renpho_scale import ScaleError, cli
from renpho_scale.daemon import command
from renpho_scale.daemon.config import Config, QuietWindow, load_config
from renpho_scale.daemon.importer import import_jsonl
from renpho_scale.daemon.loop import Daemon
from renpho_scale.daemon.store import MIGRATIONS, Counts, Store
from renpho_scale.daemon.sync import (
    SINK_TYPES,
    DayReading,
    SyncPermanent,
    SyncRetryable,
    SyncSink,
    SyncWorker,
    build_sinks,
    register_sink_type,
)
from renpho_scale.sinks.memory import InMemorySink

ZONE = ZoneInfo("UTC")
NOW = datetime(2030, 1, 25, 12, tzinfo=UTC)
DAY = NOW.date().isoformat()
EXAMPLE_WEIGHT = 63.12


class Clock:
    now = NOW

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def save(store, at=NOW, weight=EXAMPLE_WEIGHT, origin="live"):
    return store.insert(
        device_id="scale-example",
        measured_at=at,
        weight_kg=weight,
        impedance_ohm=500,
        source="stored" if origin == "history" else "live_lock",
        origin=origin,
        time_estimated=origin == "history",
    )


def fetch(path, query):
    with sqlite3.connect(path) as db:
        return db.execute(query).fetchall()


def test_v1_store_migrates_with_existing_readings(tmp_path):
    path = tmp_path / "readings.sqlite"
    with sqlite3.connect(path) as db:
        for stmt in MIGRATIONS[0]:
            db.execute(stmt)
        db.execute(
            """
            INSERT INTO readings (
                device_id, measured_at_utc, local_date, weight_kg, source,
                origin, time_estimated, dedupe_key, created_at
            ) VALUES ('scale-example', ?, ?, ?, 'live_lock', 'live', 0, 'example', ?)
            """,
            (NOW.isoformat(), DAY, EXAMPLE_WEIGHT, NOW.isoformat()),
        )
        db.execute("PRAGMA user_version=1")
    db.close()
    with Store(path, ZONE, clock=lambda: NOW) as store:
        sink = InMemorySink("example")
        result = asyncio.run(SyncWorker(store, (sink,)).drain_once())
        assert result["example"].synced == 1
        assert sink.pushes[0].value == EXAMPLE_WEIGHT
        assert store.count() == 1
    assert fetch(path, "PRAGMA user_version") == [(4,)]


@pytest.mark.parametrize(
    ("old_sync", "shifted"),
    [(False, False), (True, False), (True, True)],
    ids=["core-v2", "sync-v2", "sync-v2-with-uncorrected-reading"],
)
def test_v2_stores_upgrade_preserving_checkpoints_and_delivery(
    tmp_path, old_sync, shifted
):
    source = (tmp_path / "example.jsonl").resolve()
    timestamp = NOW.isoformat()
    contents = (
        json.dumps({"timestamp": timestamp, "weight": EXAMPLE_WEIGHT}) + "\n"
    ).encode()
    source.write_bytes(contents)
    stats = source.stat()
    digest = hashlib.sha256(contents).hexdigest()

    path = tmp_path / "readings.sqlite"
    with sqlite3.connect(path) as db:
        for stmt in MIGRATIONS[0] + MIGRATIONS[2 if old_sync else 1]:
            db.execute(stmt)
        db.execute("PRAGMA user_version=2")
        reading = db.execute(
            """
            INSERT INTO readings (
                device_id, measured_at_utc, local_date, weight_kg, source,
                origin, time_estimated, dedupe_key, created_at
            ) VALUES ('jsonl-import', ?, ?, ?, 'import', 'import', 0, 'example', ?)
            """,
            (timestamp, DAY, EXAMPLE_WEIGHT, timestamp),
        )
        db.execute(
            """
            INSERT INTO import_state (path, inode, device, byte_offset, size, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(source),
                stats.st_ino,
                stats.st_dev,
                stats.st_size,
                stats.st_size,
                timestamp,
            ),
        )
        if old_sync:
            db.execute(
                """
                INSERT INTO sync_outbox (
                    sink, local_date, metric, reading_id, value, status, attempts,
                    synced_value, updated_at
                ) VALUES ('example', ?, 'weight', ?, ?, 'synced', 1, ?, ?)
                """,
                (
                    DAY,
                    reading.lastrowid,
                    EXAMPLE_WEIGHT,
                    str(EXAMPLE_WEIGHT),
                    (NOW + timedelta(seconds=1)).isoformat() if shifted else timestamp,
                ),
            )
            db.execute(
                """
                INSERT INTO sync_log (sink, local_date, metric, outcome, ts)
                VALUES ('example', ?, 'weight', 'synced', ?)
                """,
                (DAY, timestamp),
            )
        else:
            db.execute("UPDATE import_state SET prefix_sha256 = ?", (digest,))
    db.close()

    with Store(path, ZONE, clock=lambda: NOW) as store:
        checkpoint = store.import_state(source)
        assert checkpoint.byte_offset == stats.st_size
        assert checkpoint.prefix_sha256 == (None if old_sync else digest)
        assert import_jsonl(source, store) == (
            Counts(seen=1, duplicate=1) if old_sync else Counts()
        )
        assert store.import_state(source).prefix_sha256 == digest
        assert store.count() == 1
        sink = InMemorySink("example")
        result = asyncio.run(SyncWorker(store, (sink,)).drain_once())
        assert result["example"].synced == (0 if old_sync and not shifted else 1)
        assert store.sync_status("example") == {"pending": 0, "synced": 1, "failed": 0}
    assert fetch(path, "PRAGMA user_version") == [(4,)]
    assert fetch(path, "SELECT outcome FROM sync_log") == [("synced",)] * (
        2 if shifted else 1
    )


def test_core_does_not_import_adapter_at_import_or_config_validation(tmp_path):
    root = Path(__file__).parents[1] / "src" / "renpho_scale"
    for path in [*(root / "daemon").glob("*.py"), root / "cli.py"]:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all("sinks" not in name.name.split(".") for name in node.names)
            if isinstance(node, ast.ImportFrom):
                assert "sinks" not in (node.module or "").split(".")
                assert all(name.name != "sparkyfitness" for name in node.names)
    config = tmp_path / "config.toml"
    config.write_text('[[sinks]]\nname = "example"\ntype = "sparkyfitness"\n')
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path; import renpho_scale.cli; "
                "from renpho_scale.daemon.config import load_config; "
                "load_config(Path(sys.argv[1])); "
                "assert 'renpho_scale.sinks.sparkyfitness' not in sys.modules"
            ),
            str(config),
        ],
        check=True,
    )


def test_registered_sink_loads_lazily_and_disabled_sink_is_not_built(
    tmp_path, monkeypatch
):
    launched = []

    class Factory(InMemorySink):
        def __init__(self, *, name, config_dir, message):
            launched.append((name, config_dir, message))
            super().__init__(name)

    monkeypatch.setattr(sys.modules[__name__], "ExampleFactory", Factory, raising=False)
    monkeypatch.delitem(SINK_TYPES, "scripted", raising=False)
    register_sink_type("scripted", f"{__name__}:ExampleFactory")
    try:
        path = tmp_path / "config.toml"
        path.write_text(
            """
            [[sinks]]
            name = "example"
            type = "scripted"
            message = "ok"

            [[sinks]]
            name = "off"
            type = "scripted"
            enabled = false
            """
        )
        config = load_config(path)
        assert not launched
        (sink,) = build_sinks(config)
        assert isinstance(sink, SyncSink)
        assert launched == [("example", tmp_path, "ok")]
    finally:
        SINK_TYPES.pop("scripted")


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ('[[sinks]]\nname = "test"\ntype = "unsupported"', "Unknown sink type"),
        (
            '[[sinks]]\nname = "test"\ntype = "memory"\n[[sinks]]\nname = "test"\ntype = "memory"',
            "unique",
        ),
        (
            '[[sinks]]\nname = "test"\ntype = "memory"\napi_key = "synthetic-inline-value"',
            "Inline",
        ),
        (
            '[[sinks]]\nname = "test"\ntype = "memory"\nbackfill_days = -1',
            "backfill_days",
        ),
    ],
)
def test_config_rejects_invalid_sinks(tmp_path, config, message):
    path = tmp_path / "config.toml"
    path.write_text(config)
    with pytest.raises(ScaleError, match=message):
        load_config(path)


def test_outbox_seeds_each_sink_and_resends_same_weight_with_an_earlier_timestamp(
    tmp_path,
):
    path = tmp_path / "readings.sqlite"
    with Store(path, ZONE, clock=lambda: NOW) as store:
        assert save(store, NOW - timedelta(days=35))
        assert save(store, NOW - timedelta(days=3))
        assert save(store, NOW + timedelta(hours=2), 64.12)
        assert save(store)
        first = InMemorySink("first")
        worker = SyncWorker(store, (first,))
        assert asyncio.run(worker.drain_once())["first"].synced == 2
        assert first.pushes[-1].value == EXAMPLE_WEIGHT
        assert isinstance(first.pushes[-1], DayReading)
        assert first.pushes[-1].measured_at == NOW

        second = InMemorySink("second")
        worker = SyncWorker(store, (first, second), backfill_days={"second": 1})
        result = asyncio.run(worker.drain_once())
        assert (result["first"].synced, result["second"].synced) == (0, 1)
        earlier = NOW - timedelta(hours=1)
        assert save(store, earlier, EXAMPLE_WEIGHT, "history")
        assert store.sync_status("first")["pending"] == 1
        assert store.sync_status("second")["pending"] == 1
        result = asyncio.run(worker.drain_once())
        assert (result["first"].synced, result["second"].synced) == (1, 1)
        assert first.pushes[-1].value == second.pushes[-1].value == EXAMPLE_WEIGHT
        assert first.pushes[-1].measured_at == second.pushes[-1].measured_at == earlier
        assert first.pushes[-1].reading_id != first.pushes[-2].reading_id
        assert first.pushes[-1].source == second.pushes[-1].source == "stored"
        result = asyncio.run(worker.drain_once())
        assert (result["first"].synced, result["second"].synced) == (0, 0)
        assert save(store, NOW - timedelta(hours=2), 62.12, "history")
        result = asyncio.run(worker.drain_once())
        assert (result["first"].synced, result["second"].synced) == (1, 1)
        assert first.pushes[-1].value == second.pushes[-1].value == 62.12
        assert first.pushes[-1].source == "stored"
        assert store.sync_status("first") == {"pending": 0, "synced": 2, "failed": 0}
        assert store.sync_status("second") == {"pending": 0, "synced": 1, "failed": 0}
    assert fetch(
        path,
        "SELECT sink, local_date, metric FROM sync_outbox ORDER BY sink, local_date",
    ) == [
        ("first", "2030-01-22", "weight"),
        ("first", DAY, "weight"),
        ("second", DAY, "weight"),
    ]


@pytest.mark.parametrize("change", ["source", "measured_at_utc"])
def test_outbox_requeues_changed_payload_at_same_reading_id(tmp_path, change):
    path = tmp_path / "readings.sqlite"
    with Store(path, ZONE, clock=lambda: NOW) as store:
        assert save(store)
        store.prepare_sync({"example": 30}, NOW)
        job = store.claim_sync("example", NOW, NOW)
        assert job is not None

        with closing(sqlite3.connect(path)) as db, db:
            if change == "source":
                db.execute(
                    "UPDATE readings SET source = 'stored' WHERE id = ?",
                    (job.reading_id,),
                )
            else:
                db.execute(
                    "UPDATE readings SET measured_at_utc = ? WHERE id = ?",
                    ((NOW - timedelta(minutes=5)).isoformat(), job.reading_id),
                )
        store.prepare_sync({"example": 30}, NOW)
        assert not store.finish_sync(job, "synced", NOW)
        assert store.sync_status("example")["pending"] == 1

        sink = InMemorySink("example")
        worker = SyncWorker(store, (sink,))
        assert asyncio.run(worker.drain_once())["example"].synced == 1
        pushed = sink.pushes[0]
        assert pushed.reading_id == job.reading_id
        assert pushed.value == job.value
        if change == "source":
            assert pushed.source == "stored"
        else:
            assert pushed.measured_at == NOW - timedelta(minutes=5)
        query = "SELECT payload_fingerprint, updated_at, attempts FROM sync_outbox"
        current = fetch(path, query)
        assert current[0][0] != job.payload_fingerprint
        assert asyncio.run(worker.drain_once())["example"].synced == 0
        assert fetch(path, query) == current


def test_retry_delay_honors_clock_jitter_and_server_delay(tmp_path):
    clock = Clock()
    path = tmp_path / "readings.sqlite"
    with Store(path, ZONE, clock=clock) as store:
        assert save(store)
        sink = InMemorySink(
            "retry",
            results=[
                SyncRetryable("private response"),
                SyncRetryable("try later", retry_after=4000),
                *(SyncRetryable("private response") for _ in range(7)),
            ],
        )
        worker = SyncWorker(store, (sink,), rng=lambda: 0.5)
        for wait in (33, 4000, 132, 264, 528, 1056, 2112, 3600, 3600):
            assert asyncio.run(worker.drain_once())["retry"].retryable == 1
            due = fetch(path, "SELECT next_attempt_at, last_error FROM sync_outbox")
            assert due == [
                (
                    (clock() + timedelta(seconds=wait)).isoformat(
                        timespec="microseconds"
                    ),
                    "retryable",
                )
            ]
            clock.advance(wait - 1)
            assert asyncio.run(worker.drain_once())["retry"].retryable == 0
            clock.advance(1)
        assert asyncio.run(worker.drain_once())["retry"].synced == 1
        assert fetch(
            path, "SELECT COUNT(*) FROM sync_log WHERE outcome = 'retryable'"
        ) == [(9,)]


def test_slow_sink_does_not_block_another_and_obsolete_result_cannot_win(tmp_path):
    clock = Clock()
    path = tmp_path / "readings.sqlite"

    async def run(store):
        started = asyncio.Event()
        fast_done = asyncio.Event()
        release = asyncio.Event()

        class Slow(InMemorySink):
            async def push(self, reading):
                started.set()
                await release.wait()
                return await super().push(reading)

        class Fast(InMemorySink):
            async def push(self, reading):
                fast_done.set()
                return await super().push(reading)

        slow, fast = Slow("slow"), Fast("fast")
        worker = SyncWorker(store, (slow, fast))
        task = asyncio.create_task(worker.drain_once())
        try:
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(fast_done.wait(), 2)
            assert store.sync_status("fast")["synced"] == 1
            clock.advance(1)
            assert save(store, NOW - timedelta(hours=1), 62.12, "history")
            with Store(path, ZONE, clock=clock) as another:
                other_sink = InMemorySink("slow")
                assert (await SyncWorker(another, (other_sink,)).drain_once())[
                    "slow"
                ].synced == 0
        finally:
            release.set()
        result = await asyncio.wait_for(task, 2)
        assert result["slow"].superseded == 1
        assert store.sync_status("slow")["pending"] == 1
        assert (await worker.drain_once())["slow"].synced == 1
        assert [reading.value for reading in slow.pushes] == [63.12, 62.12]

    with Store(path, ZONE, clock=clock) as store:
        assert save(store)
        asyncio.run(run(store))


def test_daemon_delivers_during_quiet_hours_without_bluetooth(tmp_path):
    class NoBluetooth:
        async def scan(self, *_args, **_kwargs):
            pytest.fail("Bluetooth used during quiet hours")

    async def run(store):
        stop = asyncio.Event()

        class Sink(InMemorySink):
            async def push(self, reading):
                stop.set()
                return await super().push(reading)

        config = Config(timezone=ZONE, quiet_window=QuietWindow(time(11), time(13)))
        sink = Sink("quiet")
        daemon = Daemon(
            config, store, clock=lambda: NOW, sinks=(sink,), transport=NoBluetooth()
        )
        await asyncio.wait_for(daemon.run(stop), 2)
        assert store.sync_status("quiet")["synced"] == 1

    with Store(tmp_path / "readings.sqlite", ZONE, clock=lambda: NOW) as store:
        assert save(store)
        asyncio.run(run(store))


def test_sink_exception_saves_class_only(tmp_path, caplog):
    class Broken(InMemorySink):
        async def push(self, reading):
            raise RuntimeError("private diagnostic")

    path = tmp_path / "readings.sqlite"
    with Store(path, ZONE, clock=lambda: NOW) as store:
        assert save(store)
        counts = asyncio.run(SyncWorker(store, (Broken("broken"),)).drain_once())
        assert counts["broken"].retryable == 1
        assert fetch(path, "SELECT last_error FROM sync_outbox") == [("RuntimeError",)]
    assert "private diagnostic" not in caplog.text


def test_failed_payload_stays_failed_until_changed_and_no_seed_skips_history(tmp_path):
    with Store(tmp_path / "readings.sqlite", ZONE, clock=lambda: NOW) as store:
        assert save(store, NOW - timedelta(days=1))
        sink = InMemorySink("example", results=[SyncPermanent("rejected")])
        worker = SyncWorker(store, (sink,), backfill_days={"example": 0})
        assert asyncio.run(worker.drain_once())["example"].synced == 0
        assert sink.pushes == []

        assert save(store)
        assert asyncio.run(worker.drain_once())["example"].failed == 1
        assert asyncio.run(worker.drain_once())["example"].synced == 0
        assert store.sync_status("example")["failed"] == 1
        earlier = NOW - timedelta(hours=1)
        assert save(store, earlier, EXAMPLE_WEIGHT, "history")
        assert asyncio.run(worker.drain_once())["example"].synced == 1
        assert save(store, NOW - timedelta(hours=2), 62.12, "history")
        assert asyncio.run(worker.drain_once())["example"].synced == 1
        assert [reading.value for reading in sink.pushes] == [63.12, 63.12, 62.12]
        assert sink.pushes[1].measured_at == earlier


def test_cli_sync_sinks_and_retry_use_counts_and_dates_only(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "readings.sqlite"
    config = tmp_path / "config.toml"
    config.write_text(
        'store_path = "readings.sqlite"\ntimezone = "UTC"\n'
        '[[sinks]]\nname = "example"\ntype = "memory"\n'
        '[[sinks]]\nname = "off"\ntype = "memory"\nenabled = false\n'
    )
    actions = [SyncPermanent("private diagnostic"), SyncPermanent("another diagnostic")]

    def build(_config):
        return [InMemorySink("example", results=actions)]

    def fixed_store(*args, **kwargs):
        return Store(*args, clock=lambda: NOW, **kwargs)

    monkeypatch.setattr(command, "build_sinks", build)
    monkeypatch.setattr(command, "Store", fixed_store)
    with fixed_store(path, ZONE) as store:
        assert save(store, NOW - timedelta(days=1))
        assert save(store)

    def cli_result(*args):
        assert cli.main(["daemon", *args, "--config", str(config)]) == 0
        output = capsys.readouterr()
        assert output.err == ""
        assert "diagnostic" not in output.out
        assert str(EXAMPLE_WEIGHT) not in output.out
        return json.loads(output.out)["result"]

    assert cli_result("sync", "--once")["example"]["failed"] == 2
    assert cli_result("sync")["example"]["failed"] == 0
    assert cli_result("sinks")["sinks"] == [
        {
            "name": "example",
            "type": "memory",
            "enabled": True,
            "healthy": None,
            "pending": 0,
            "synced": 0,
            "failed": 2,
        },
        {
            "name": "off",
            "type": "memory",
            "enabled": False,
            "healthy": None,
            "pending": 0,
            "synced": 0,
            "failed": 0,
        },
    ]
    assert cli_result("retry", "--sink", "example", "--day", DAY) == {
        "sink": "example",
        "requeued": 1,
    }
    actions.clear()
    assert cli_result("sync")["example"]["synced"] == 1
    assert cli_result("retry", "--sink", "example")["requeued"] == 1
    assert cli_result("sync")["example"]["synced"] == 1
