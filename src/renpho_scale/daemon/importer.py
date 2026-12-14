"""Read complete JSONL lines without modifying or locking the input."""

import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from zoneinfo import ZoneInfo

from ..errors import ScaleError
from ..model import MAX_WEIGHT_KG
from ..protocol import Unit
from .store import Counts, ImportState, Store

MAX_IMPEDANCE = (1 << 63) - 1
HASH_CHUNK_SIZE = 64 * 1024


def check_import_path(store_path: Path, input_path: Path) -> None:
    """Reject input that aliases the database or a SQLite sidecar."""
    target = input_path.expanduser().resolve()
    db = store_path.expanduser().resolve()
    for path in (
        db,
        *(db.with_name(db.name + suffix) for suffix in ("-wal", "-shm", "-journal")),
    ):
        if target == path.resolve():
            raise ScaleError(
                "invalid_request", "Import input must be separate from the store."
            )
        try:
            if target.samefile(path):
                raise ScaleError(
                    "invalid_request", "Import input must be separate from the store."
                )
        except FileNotFoundError:
            pass


def _parse(
    line: bytes, unit: Unit, zone: ZoneInfo
) -> tuple[datetime, float, int | None]:
    row = json.loads(line.decode("utf-8"))
    if not isinstance(row, dict):
        raise TypeError
    stamp = row.get("timestamp")
    weight = row.get("weight")
    impedance = row.get("impedance")
    if not isinstance(stamp, str) or type(weight) not in (int, float):
        raise ValueError
    at = datetime.fromisoformat(stamp)
    if at.utcoffset() is None:
        raise ValueError
    at = at.astimezone(UTC)
    # Reject timestamps that cannot be represented in the store's local date.
    at.astimezone(zone)
    if impedance is not None and (
        type(impedance) is not int or not 0 <= impedance <= MAX_IMPEDANCE
    ):
        raise ValueError
    kg = float(weight) if unit == "kg" else weight * 0.45359237
    if not 0 < kg <= MAX_WEIGHT_KG:
        raise ValueError
    return at, kg, impedance or None


def _read_prefix(file: BinaryIO, limit: int):
    digest = hashlib.sha256()
    remaining = limit
    while remaining:
        chunk = file.read(min(remaining, HASH_CHUNK_SIZE))
        if not chunk:
            return None
        digest.update(chunk)
        remaining -= len(chunk)
    return digest


def import_jsonl(path: Path, store: Store, weight_unit: Unit = "kg") -> Counts:
    check_import_path(store.path, path)
    source = path.expanduser().resolve()
    counts = Counts()
    previous = store.import_state(source)
    # Nonblocking open lets us reject a pipe without waiting for a writer.
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Import requires a regular file.")
        offset = 0
        digest = hashlib.sha256()
        if (
            previous is not None
            and previous.prefix_sha256 is not None
            and (previous.device, previous.inode) == (info.st_dev, info.st_ino)
            and 0 <= previous.byte_offset <= previous.size <= info.st_size
        ):
            prefix = _read_prefix(file, previous.byte_offset)
            if prefix is not None and prefix.hexdigest() == previous.prefix_sha256:
                offset, digest = previous.byte_offset, prefix
        file.seek(offset)
        # Read only up to the size we observed at open, even if a writer appends.
        while offset < info.st_size:
            line = file.readline(info.st_size - offset)
            if not line.endswith(b"\n"):
                break
            digest.update(line)
            offset += len(line)
            try:
                at, weight, impedance = _parse(line, weight_unit, store.timezone)
            except (TypeError, ValueError, OverflowError, RecursionError):
                counts.seen += 1
                counts.invalid += 1
                continue
            counts.record(
                store.insert(
                    device_id="jsonl-import",
                    measured_at=at,
                    weight_kg=weight,
                    impedance_ohm=impedance,
                    source="import",
                    origin="import",
                )
            )
        store.save_import_state(
            source,
            ImportState(
                info.st_ino, info.st_dev, offset, info.st_size, digest.hexdigest()
            ),
        )
    return counts
