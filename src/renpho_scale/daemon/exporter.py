"""Append individual local readings to a dedicated JSONL file."""

import json
import os
import sqlite3
import stat
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from ..errors import ScaleError
from .store import ExportState, Store


def _protected_paths(store_path: Path, import_path: Path | None) -> tuple[Path, ...]:
    database = store_path.expanduser().resolve()
    paths = (
        database,
        *(
            database.with_name(database.name + suffix)
            for suffix in ("-wal", "-shm", "-journal")
        ),
    )
    return paths if import_path is None else (*paths, import_path.expanduser())


def _check_destination(
    path: Path, protected: tuple[Path, ...], info: os.stat_result | None
) -> None:
    for source in protected:
        same = path == source.resolve()
        if info is not None and not same:
            try:
                same = os.path.samestat(info, source.stat())
            except FileNotFoundError:
                pass
        if same:
            raise ScaleError(
                "invalid_request",
                "Export must be separate from the import file and store.",
            )


def check_export_path(path: Path, store_path: Path, import_path: Path | None) -> None:
    target = path.expanduser().resolve()
    try:
        info = target.stat()
    except FileNotFoundError:
        info = None
    _check_destination(target, _protected_paths(store_path, import_path), info)


def _line(reading: sqlite3.Row) -> bytes:
    stamp = datetime.fromisoformat(reading["measured_at_utc"]).astimezone(UTC)
    row = {
        "timestamp": stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "weight": round(float(reading["weight_kg"]), 2),
    }
    impedance = reading["impedance_ohm"]
    if impedance is not None:
        row["impedance"] = impedance
    return (json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _initial_state(path: Path, file: BinaryIO, info: os.stat_result) -> ExportState:
    if info.st_size:
        file.seek(info.st_size - 1)
        if file.read(1) != b"\n":
            raise ScaleError(
                "daemon_export_failed", "Export file must end with a complete line."
            )
    _sync_directory(path.parent)
    return ExportState(info.st_ino, info.st_dev, info.st_size)


def _append_line(
    file: BinaryIO, store: Store, path: Path, state: ExportState, reading: sqlite3.Row
) -> ExportState:
    payload = _line(reading)
    offset = state.byte_offset
    size = os.fstat(file.fileno()).st_size
    if state.pending_reading_id is None:
        if size != offset:
            raise ScaleError(
                "daemon_export_failed", "Export file changed outside the daemon."
            )
        # Commit the append intent before touching the destination.
        store.save_export_state(path, replace(state, pending_reading_id=reading["id"]))
        saved = b""
    else:
        if state.pending_reading_id != reading[
            "id"
        ] or not offset <= size <= offset + len(payload):
            raise ScaleError(
                "daemon_export_failed", "Cannot recover the pending export line."
            )
        file.seek(offset)
        saved = file.read(size - offset)
        if len(saved) != size - offset or not payload.startswith(saved):
            raise ScaleError(
                "daemon_export_failed", "Cannot recover the pending export line."
            )

    # A previous attempt can have written none, some, or all of these bytes.
    if len(saved) < len(payload):
        file.seek(0, os.SEEK_END)
        file.write(payload[len(saved) :])
    file.flush()
    os.fsync(file.fileno())
    done = replace(
        state,
        byte_offset=offset + len(payload),
        last_reading_id=reading["id"],
        pending_reading_id=None,
    )
    store.save_export_state(path, done)
    return done


def export_jsonl(path: Path, store: Store, *, import_path: Path | None = None) -> int:
    """Finish pending appends and export subsequent non-import readings in ID order."""
    import fcntl

    path = path.expanduser().resolve()
    check_export_path(path, store.path, import_path)
    state = store.export_state(path)
    if (
        store.next_export_reading(state.last_reading_id if state is not None else 0)
        is None
    ):
        return 0

    flags = os.O_RDWR | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW
    if state is None:
        flags |= os.O_CREAT
    with os.fdopen(os.open(path, flags, 0o600), "a+b") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ScaleError("daemon_export_failed", "Export requires a regular file.")
        _check_destination(path, _protected_paths(store.path, import_path), info)
        # Serialize exporters across processes without ever locking the input.
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = store.export_state(path)
        if state is None:
            state = _initial_state(path, file, os.fstat(file.fileno()))
        elif (state.inode, state.device) != (info.st_ino, info.st_dev):
            raise ScaleError("daemon_export_failed", "Export file was replaced.")

        count = 0
        while (reading := store.next_export_reading(state.last_reading_id)) is not None:
            state = _append_line(file, store, path, state, reading)
            count += 1
        return count
