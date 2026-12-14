"""A read-only view of daemon metadata."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

from ..errors import ScaleError
from .config import Config, SinkConfig
from .store import Clock, utc_now
from .sync import build_sinks, check_health

SAFE_SYNC_ERRORS = frozenset(
    {
        "permanent",
        "retryable",
        "exception",
        "TimeoutError",
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "OSError",
        "RuntimeError",
        "ValueError",
        "TypeError",
        "HTTPError",
        "URLError",
    }
)


def _sink_status(db: sqlite3.Connection, sinks: list[dict], tables: set[str]) -> None:
    for sink in sinks:
        params = (sink["name"],)
        if "sync_outbox" in tables:
            sink.update(
                db.execute(
                    """
                SELECT status, COUNT(*) FROM sync_outbox
                WHERE sink = ? AND status IN ('pending', 'synced', 'failed')
                GROUP BY status
                """,
                    params,
                ).fetchall()
            )
            sink["next_attempt_at"] = db.execute(
                "SELECT MIN(next_attempt_at) FROM sync_outbox WHERE sink = ? AND status = 'pending'",
                params,
            ).fetchone()[0]
            error = db.execute(
                """
                SELECT last_error FROM sync_outbox WHERE sink = ? AND last_error IS NOT NULL
                ORDER BY updated_at DESC, local_date DESC LIMIT 1
                """,
                params,
            ).fetchone()
            if error is not None:
                sink["last_error"] = (
                    error[0] if error[0] in SAFE_SYNC_ERRORS else "sink error"
                )
        if "sync_log" in tables:
            sink["last_success_at"] = db.execute(
                "SELECT MAX(ts) FROM sync_log WHERE sink = ? AND outcome = 'synced'",
                params,
            ).fetchone()[0]


def _snapshot(config: Config) -> dict:
    path = config.store_path.expanduser().resolve()
    store = {"path": str(path), "exists": path.exists(), "schema_version": None}
    counts = dict.fromkeys(("live", "history", "import"), 0)
    import_path = config.import_config.path
    configured = import_path.expanduser().resolve() if import_path is not None else None
    imports = []
    last = None
    sinks = [
        {
            "name": sink.name,
            "type": sink.type,
            "enabled": sink.enabled,
            "pending": 0,
            "synced": 0,
            "failed": 0,
            "last_success_at": None,
            "last_error": None,
            "next_attempt_at": None,
        }
        for sink in config.sinks
    ]
    if store["exists"]:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            store["schema_version"] = db.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                name
                for (name,) in db.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'"
                )
            }
            if "readings" in tables:
                counts.update(
                    db.execute(
                        """
                    SELECT origin, COUNT(*) FROM readings
                    WHERE origin IN ('live', 'history', 'import') GROUP BY origin
                    """
                    ).fetchall()
                )
                row = db.execute(
                    """
                    SELECT measured_at_utc, local_date FROM readings
                    ORDER BY measured_at_utc DESC, id DESC LIMIT 1
                    """
                ).fetchone()
                if row is not None:
                    last = {"measured_at_utc": row[0], "local_date": row[1]}
            if "import_state" in tables:
                for source, offset, updated in db.execute(
                    "SELECT path, byte_offset, updated_at FROM import_state ORDER BY updated_at DESC, path"
                ):
                    source = Path(source)
                    imports.append(
                        {"basename": source.name, "offset": offset, "last_run": updated}
                    )
                    if source == configured:
                        configured = None
            _sink_status(db, sinks, tables)
    if configured is not None:
        imports.append({"basename": configured.name, "offset": 0, "last_run": None})
    return {
        "store": store,
        "readings": {"counts_by_origin": counts, "last_reading": last},
        "imports": imports,
        "sinks": sinks,
    }


async def _health(config: Config, settings: SinkConfig) -> bool | None:
    if not settings.enabled:
        return None
    try:
        (sink,) = build_sinks(replace(config, sinks=(settings,)))
    except ScaleError:
        return False
    return await check_health(sink)


async def daemon_status(
    config: Config, *, health: bool = False, clock: Clock | None = None
) -> dict:
    """Read diagnostics without creating a store, migrating it, or scanning."""
    window = config.quiet_window
    active, _ = window.status((clock or utc_now)(), config.timezone)
    result = {
        "version": version("renpho-scale"),
        "config_path": str(config.config_path.expanduser().absolute()),
        "quiet_window": {
            "timezone": config.timezone.key,
            "start": window.start.isoformat(timespec="minutes"),
            "end": window.end.isoformat(timespec="minutes"),
            "enabled": window.enabled,
            "active": active,
        },
        **_snapshot(config),
    }
    if health:
        checks = await asyncio.gather(*(_health(config, sink) for sink in config.sinks))
        for sink, check in zip(result["sinks"], checks, strict=True):
            sink["healthy"] = check
    return result
