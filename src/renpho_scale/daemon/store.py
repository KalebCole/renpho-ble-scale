"""SQLite storage and deduplication for daemon readings."""

import hashlib
import json
import os
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo

from ..model import Measurement

Clock = Callable[[], datetime]
Origin = Literal["live", "history", "import"]
Source = Literal["live_lock", "stored", "extended", "settled", "import"]

IMPORT_PREFIX_MIGRATION = "ALTER TABLE import_state ADD COLUMN prefix_sha256 TEXT"
SYNC_PAYLOAD_MIGRATION = "ALTER TABLE sync_outbox ADD COLUMN payload_fingerprint TEXT"

MIGRATIONS = (
    (
        """
        CREATE TABLE readings (
            id INTEGER PRIMARY KEY,
            device_id TEXT NOT NULL,
            measured_at_utc TEXT NOT NULL,
            local_date TEXT NOT NULL,
            weight_kg REAL NOT NULL,
            impedance_ohm INTEGER,
            source TEXT NOT NULL,
            origin TEXT NOT NULL,
            time_estimated INTEGER NOT NULL,
            dedupe_key TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX readings_by_time ON readings (measured_at_utc)",
        "CREATE INDEX readings_by_day ON readings (local_date, measured_at_utc)",
        """
        CREATE TABLE import_state (
            path TEXT PRIMARY KEY,
            inode INTEGER NOT NULL,
            device INTEGER NOT NULL,
            byte_offset INTEGER NOT NULL,
            size INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
    ),
    (IMPORT_PREFIX_MIGRATION,),
    (
        """
        CREATE TABLE sync_outbox (
            sink TEXT NOT NULL,
            local_date TEXT NOT NULL,
            metric TEXT NOT NULL,
            reading_id INTEGER NOT NULL REFERENCES readings(id),
            value REAL NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'synced', 'failed')),
            attempts INTEGER NOT NULL,
            next_attempt_at TEXT,
            last_error TEXT,
            synced_value TEXT,
            updated_at TEXT NOT NULL,
            lease_until TEXT,
            claim_token TEXT,
            UNIQUE(sink, local_date, metric)
        )
        """,
        "CREATE INDEX sync_due ON sync_outbox (sink, status, next_attempt_at)",
        """
        CREATE TABLE sync_log (
            sink TEXT NOT NULL,
            local_date TEXT NOT NULL,
            metric TEXT NOT NULL,
            outcome TEXT NOT NULL,
            ts TEXT NOT NULL
        )
        """,
    ),
    (SYNC_PAYLOAD_MIGRATION,),
    (
        """
        CREATE TABLE jsonl_export_state (
            path TEXT PRIMARY KEY,
            inode INTEGER NOT NULL,
            device INTEGER NOT NULL,
            byte_offset INTEGER NOT NULL,
            last_reading_id INTEGER NOT NULL,
            pending_reading_id INTEGER REFERENCES readings(id)
        )
        """,
    ),
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_text(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("An offset is required.")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _weight_payload_fingerprint(reading: sqlite3.Row) -> str:
    payload = (
        reading["local_date"],
        "weight",
        float(reading["weight_kg"]),
        "kg",
        _utc_text(datetime.fromisoformat(reading["measured_at_utc"])),
        reading["source"],
        reading["id"],
    )
    return hashlib.sha256(
        json.dumps(payload, separators=(",", ":")).encode()
    ).hexdigest()


def _make_private_dirs(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        _make_private_dirs(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


@dataclass(frozen=True)
class ImportState:
    inode: int
    device: int
    byte_offset: int
    size: int
    prefix_sha256: str | None = None


@dataclass(frozen=True)
class ExportState:
    inode: int
    device: int
    byte_offset: int
    last_reading_id: int = 0
    pending_reading_id: int | None = None


@dataclass(frozen=True)
class SyncJob:
    sink: str
    local_date: date
    metric: Literal["weight"]
    reading_id: int
    value: float = field(repr=False)
    attempts: int
    measured_at: datetime
    source: str
    claim_token: str = field(repr=False)
    payload_fingerprint: str = field(repr=False)


@dataclass
class Counts:
    seen: int = 0
    inserted: int = 0
    duplicate: int = 0
    invalid: int = 0

    def record(self, inserted: bool) -> None:
        self.seen += 1
        self.inserted += int(inserted)
        self.duplicate += int(not inserted)

    def add(self, other: "Counts") -> None:
        self.seen += other.seen
        self.inserted += other.inserted
        self.duplicate += other.duplicate
        self.invalid += other.invalid


class Store:
    def __init__(
        self,
        path: Path,
        timezone: ZoneInfo,
        *,
        tolerance_seconds: float = 600,
        clock: Clock = utc_now,
        sync_sinks: tuple[str, ...] = (),
    ):
        self.path = path.expanduser().resolve()
        self.timezone = timezone
        self.tolerance_seconds = tolerance_seconds
        self.clock = clock
        self._sync_sinks = sync_sinks
        _make_private_dirs(self.path.parent)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)

        # Explicit transactions keep the tolerance lookup and insert atomic.
        self._db = sqlite3.connect(self.path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            # A committed export intent must survive before its file append.
            self._db.execute("PRAGMA synchronous=FULL")
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _migrate(self) -> None:
        with self._transaction():
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise sqlite3.DatabaseError("Unsupported store schema.")
            if (
                version == 2
                and self._db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'sync_outbox'"
                ).fetchone()
            ):
                # The earlier sync branch already added the outbox at version 2.
                # Bring it to version 3 by adding only the missing import column.
                self._db.execute(IMPORT_PREFIX_MIGRATION)
                self._db.execute("PRAGMA user_version=3")
                version = 3
            if (
                version == 4
                and self._db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'jsonl_export_state'"
                ).fetchone()
            ):
                # The earlier ops branch used version 4 for the exporter.
                # Preserve its checkpoints and add only the missing payload field.
                self._db.execute(SYNC_PAYLOAD_MIGRATION)
                self._db.execute("PRAGMA user_version=5")
                version = 5
            for index in range(version, len(MIGRATIONS)):
                for statement in MIGRATIONS[index]:
                    self._db.execute(statement)
                self._db.execute(f"PRAGMA user_version={index + 1}")

    def insert_measurement(
        self, reading: Measurement, origin: Literal["live", "history"]
    ) -> bool:
        return self.insert(
            device_id=reading.device.id,
            measured_at=reading.measured_at,
            weight_kg=reading.weight_kg,
            impedance_ohm=reading.impedance_ohm,
            source=reading.source,
            origin=origin,
            time_estimated=origin == "history",
        )

    def insert(
        self,
        *,
        device_id: str,
        measured_at: datetime,
        weight_kg: float,
        impedance_ohm: int | None,
        source: Source,
        origin: Origin,
        time_estimated: bool = False,
    ) -> bool:
        timestamp = _utc_text(measured_at)
        measured_at = measured_at.astimezone(UTC)
        local_day = measured_at.astimezone(self.timezone).date().isoformat()
        if origin == "live":
            minute = (
                measured_at - datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=30)
            ) // timedelta(minutes=1)
            key = (origin, device_id, round(weight_kg * 100), minute)
        else:
            key = (origin, device_id, weight_kg, impedance_ohm, timestamp)
        with self._transaction():
            if origin != "live" and self._has_match(
                measured_at, weight_kg, impedance_ohm
            ):
                return False
            cursor = self._db.execute(
                """
                INSERT INTO readings (
                    device_id, measured_at_utc, local_date, weight_kg, impedance_ohm,
                    source, origin, time_estimated, dedupe_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO NOTHING
                """,
                (
                    device_id,
                    timestamp,
                    local_day,
                    weight_kg,
                    impedance_ohm,
                    source,
                    origin,
                    int(time_estimated),
                    json.dumps(key),
                    _utc_text(self.clock()),
                ),
            )
            if cursor.rowcount and self._sync_sinks:
                first = self.first_reading(local_day)
                now = _utc_text(self.clock())
                for sink in self._sync_sinks:
                    self._queue_day(sink, first, now)
            return cursor.rowcount == 1

    def _has_match(
        self, measured_at: datetime, weight: float, impedance: int | None
    ) -> bool:
        def bound(seconds: float) -> str:
            try:
                at = measured_at + timedelta(seconds=seconds)
            except OverflowError:
                at = (datetime.min if seconds < 0 else datetime.max).replace(tzinfo=UTC)
            return _utc_text(at)

        return (
            self._db.execute(
                """
            SELECT 1 FROM readings
            WHERE measured_at_utc BETWEEN ? AND ?
                AND ABS(weight_kg - ?) <= 0.050000000001
                AND (impedance_ohm IS NULL OR ? IS NULL OR impedance_ohm = ?)
            LIMIT 1
            """,
                (
                    bound(-self.tolerance_seconds),
                    bound(self.tolerance_seconds),
                    weight,
                    impedance,
                    impedance,
                ),
            ).fetchone()
            is not None
        )

    def first_reading(self, local_date: date | str) -> sqlite3.Row | None:
        return self._db.execute(
            """
            SELECT * FROM readings WHERE local_date = ?
            ORDER BY measured_at_utc, id LIMIT 1
            """,
            (str(local_date),),
        ).fetchone()

    def list_days(self) -> dict[str, int]:
        """Return local dates and reading counts, ordered from oldest to newest."""
        return dict(
            self._db.execute(
                "SELECT local_date, COUNT(*) FROM readings GROUP BY local_date ORDER BY local_date"
            ).fetchall()
        )

    def count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM readings").fetchone()[0]

    def next_export_reading(self, after: int) -> sqlite3.Row | None:
        return self._db.execute(
            """
            SELECT id, measured_at_utc, weight_kg, impedance_ohm
            FROM readings WHERE id > ? AND origin != 'import'
            ORDER BY id LIMIT 1
            """,
            (after,),
        ).fetchone()

    def export_state(self, path: Path) -> ExportState | None:
        row = self._db.execute(
            """
            SELECT inode, device, byte_offset, last_reading_id, pending_reading_id
            FROM jsonl_export_state WHERE path = ?
            """,
            (str(path),),
        ).fetchone()
        return ExportState(*row) if row is not None else None

    def save_export_state(self, path: Path, state: ExportState) -> None:
        self._db.execute(
            """
            INSERT INTO jsonl_export_state (
                path, inode, device, byte_offset, last_reading_id, pending_reading_id
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                inode = excluded.inode, device = excluded.device,
                byte_offset = excluded.byte_offset, last_reading_id = excluded.last_reading_id,
                pending_reading_id = excluded.pending_reading_id
            """,
            (
                str(path),
                state.inode,
                state.device,
                state.byte_offset,
                state.last_reading_id,
                state.pending_reading_id,
            ),
        )

    def prepare_sync(self, sinks: dict[str, int], now: datetime) -> None:
        """Enable enqueue-on-insert and seed each sink's recent local days."""
        self._sync_sinks = tuple(sinks)
        today = now.astimezone(self.timezone).date()
        timestamp = _utc_text(now)
        with self._transaction():
            for sink, days in sinks.items():
                # Retain queued days outside the seed period and reconcile them
                # too, for example after another process backfills a reading.
                since = (
                    date.fromordinal(max(1, today.toordinal() - (days - 1))).isoformat()
                    if days
                    else ""
                )
                rows = self._db.execute(
                    """
                    SELECT local_date FROM readings
                    WHERE ? != '' AND local_date BETWEEN ? AND ?
                    UNION SELECT local_date FROM sync_outbox WHERE sink = ?
                    """,
                    (since, since, today.isoformat(), sink),
                ).fetchall()
                for (day,) in rows:
                    self._queue_day(sink, self.first_reading(day), timestamp)

    def _queue_day(self, sink: str, reading: sqlite3.Row, now: str) -> None:
        day = reading["local_date"]
        fingerprint = _weight_payload_fingerprint(reading)
        current = self._db.execute(
            """
            SELECT reading_id, value, status, updated_at, payload_fingerprint
            FROM sync_outbox WHERE sink = ? AND local_date = ? AND metric = 'weight'
            """,
            (sink, day),
        ).fetchone()
        if current is not None:
            if current["payload_fingerprint"] == fingerprint:
                return
            if (
                current["payload_fingerprint"] is None
                and current["reading_id"] == reading["id"]
                and current["value"] == reading["weight_kg"]
                and not self._legacy_payload_changed(sink, day, current)
            ):
                # Adopt the current payload for an unchanged pre-migration row.
                self._db.execute(
                    """
                    UPDATE sync_outbox SET payload_fingerprint = ?
                    WHERE sink = ? AND local_date = ? AND metric = 'weight'
                    """,
                    (fingerprint, sink, day),
                )
                return
        self._db.execute(
            """
            INSERT INTO sync_outbox (
                sink, local_date, metric, reading_id, value, status, attempts,
                next_attempt_at, updated_at, payload_fingerprint
            ) VALUES (?, ?, 'weight', ?, ?, 'pending', 0, ?, ?, ?)
            ON CONFLICT(sink, local_date, metric) DO UPDATE SET
                reading_id = excluded.reading_id,
                value = excluded.value,
                status = 'pending',
                attempts = 0,
                next_attempt_at = excluded.next_attempt_at,
                last_error = NULL,
                updated_at = excluded.updated_at,
                payload_fingerprint = excluded.payload_fingerprint
            """,
            (sink, day, reading["id"], reading["weight_kg"], now, now, fingerprint),
        )

    def _legacy_payload_changed(
        self, sink: str, day: str, current: sqlite3.Row
    ) -> bool:
        if current["status"] not in ("synced", "failed"):
            return False
        last_attempt = self._db.execute(
            """
            SELECT MAX(ts) FROM sync_log
            WHERE sink = ? AND local_date = ? AND metric = 'weight' AND outcome = ?
            """,
            (sink, day, current["status"]),
        ).fetchone()[0]
        # Older stores moved the reading ID without requeuing same-weight
        # corrections. An update newer than the recorded outcome needs delivery.
        return last_attempt is not None and current["updated_at"] > last_attempt

    def claim_sync(self, sink: str, cutoff: datetime, now: datetime) -> SyncJob | None:
        """Lease one due row so another worker cannot push it concurrently."""
        with self._transaction():
            row = self._db.execute(
                """
                SELECT o.*, r.measured_at_utc, r.source
                FROM sync_outbox AS o JOIN readings AS r ON r.id = o.reading_id
                WHERE o.sink = ? AND o.status = 'pending' AND o.next_attempt_at <= ?
                    AND (o.lease_until IS NULL OR o.lease_until <= ?)
                ORDER BY o.next_attempt_at, o.local_date, o.metric LIMIT 1
                """,
                (sink, _utc_text(cutoff), _utc_text(now)),
            ).fetchone()
            if row is None:
                return None
            token = secrets.token_urlsafe(16)
            self._db.execute(
                """
                UPDATE sync_outbox SET lease_until = ?, claim_token = ?
                WHERE sink = ? AND local_date = ? AND metric = ?
                """,
                (
                    _utc_text(now + timedelta(minutes=5)),
                    token,
                    sink,
                    row["local_date"],
                    row["metric"],
                ),
            )
            return SyncJob(
                sink,
                date.fromisoformat(row["local_date"]),
                row["metric"],
                row["reading_id"],
                row["value"],
                row["attempts"],
                datetime.fromisoformat(row["measured_at_utc"]),
                row["source"],
                token,
                row["payload_fingerprint"],
            )

    def finish_sync(
        self,
        job: SyncJob,
        status: Literal["pending", "synced", "failed"],
        now: datetime,
        *,
        next_attempt: datetime | None = None,
        error_code: str | None = None,
    ) -> bool:
        key = (job.sink, job.local_date.isoformat(), job.metric)
        timestamp = _utc_text(now)
        with self._transaction():
            # A backfill can change the counted reading while push is in flight.
            # Keep the newer row pending when that happens.
            changed = (
                self._db.execute(
                    """
                UPDATE sync_outbox SET
                    status = ?, attempts = attempts + 1, next_attempt_at = ?, last_error = ?,
                    synced_value = CASE WHEN ? = 'synced' THEN ? ELSE synced_value END,
                    updated_at = ?
                WHERE sink = ? AND local_date = ? AND metric = ?
                    AND payload_fingerprint = ? AND claim_token = ?
                """,
                    (
                        status,
                        None if next_attempt is None else _utc_text(next_attempt),
                        error_code,
                        status,
                        str(job.value),
                        timestamp,
                        *key,
                        job.payload_fingerprint,
                        job.claim_token,
                    ),
                ).rowcount
                == 1
            )
            self._db.execute(
                """
                UPDATE sync_outbox SET lease_until = NULL, claim_token = NULL
                WHERE sink = ? AND local_date = ? AND metric = ? AND claim_token = ?
                """,
                (*key, job.claim_token),
            )
            outcome = {"pending": "retryable", "synced": "synced", "failed": "failed"}
            self._db.execute(
                "INSERT INTO sync_log (sink, local_date, metric, outcome, ts) VALUES (?, ?, ?, ?, ?)",
                (*key, outcome[status] if changed else "superseded", timestamp),
            )
            return changed

    def sync_status(self, sink: str) -> dict[str, int]:
        counts = dict.fromkeys(("pending", "synced", "failed"), 0)
        counts.update(
            self._db.execute(
                "SELECT status, COUNT(*) FROM sync_outbox WHERE sink = ? GROUP BY status",
                (sink,),
            )
        )
        return counts

    def retry_sync(self, sink: str, day: date | None = None) -> int:
        local_date = None if day is None else day.isoformat()
        now = _utc_text(self.clock())
        with self._transaction():
            rows = self._db.execute(
                """
                UPDATE sync_outbox SET
                    status = 'pending', attempts = 0, next_attempt_at = ?,
                    last_error = NULL, updated_at = ?
                WHERE sink = ? AND status = 'failed' AND (? IS NULL OR local_date = ?)
                RETURNING local_date, metric
                """,
                (now, now, sink, local_date, local_date),
            ).fetchall()
            self._db.executemany(
                "INSERT INTO sync_log (sink, local_date, metric, outcome, ts) VALUES (?, ?, ?, 'requeued', ?)",
                [(sink, day, metric, now) for day, metric in rows],
            )
            return len(rows)

    def import_state(self, path: Path) -> ImportState | None:
        row = self._db.execute(
            "SELECT inode, device, byte_offset, size, prefix_sha256 FROM import_state WHERE path = ?",
            (str(path),),
        ).fetchone()
        return ImportState(*row) if row is not None else None

    def save_import_state(self, path: Path, state: ImportState) -> None:
        self._db.execute(
            """
            INSERT INTO import_state (
                path, inode, device, byte_offset, size, updated_at, prefix_sha256
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                inode = excluded.inode, device = excluded.device,
                byte_offset = excluded.byte_offset, size = excluded.size,
                updated_at = excluded.updated_at,
                prefix_sha256 = excluded.prefix_sha256
            """,
            (
                str(path),
                state.inode,
                state.device,
                state.byte_offset,
                state.size,
                _utc_text(self.clock()),
                state.prefix_sha256,
            ),
        )
