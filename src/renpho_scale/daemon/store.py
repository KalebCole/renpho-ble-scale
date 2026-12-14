"""SQLite storage and deduplication for daemon readings."""

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo

from ..model import Measurement

Clock = Callable[[], datetime]
Origin = Literal["live", "history", "import"]
Source = Literal["live_lock", "stored", "extended", "settled", "import"]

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
    ("ALTER TABLE import_state ADD COLUMN prefix_sha256 TEXT",),
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_text(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("An offset is required.")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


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
    ):
        self.path = path.expanduser().resolve()
        self.timezone = timezone
        self.tolerance_seconds = tolerance_seconds
        self.clock = clock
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
