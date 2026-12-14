"""Command handlers for the local daemon."""

import asyncio
import signal
import sqlite3
from dataclasses import asdict
from datetime import date

from ..errors import ScaleError
from .config import load_config
from .exporter import check_export_path, export_jsonl
from .importer import check_import_path, import_jsonl
from .loop import Daemon
from .status import daemon_status
from .store import Store
from .sync import SyncWorker, build_sinks, check_health


async def _run_until_signal(daemon: Daemon) -> dict:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = []
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
            signals.append(signum)
        return asdict(await daemon.run(stop))
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)


async def execute(args) -> dict:
    config = load_config(args.config)
    action = args.daemon_command
    if action == "status":
        try:
            return await daemon_status(config, health=args.health)
        except (OSError, sqlite3.Error):
            raise ScaleError("daemon_store_failed") from None
    importing = action == "import"
    output = config.jsonl_export.path
    if action == "export" and output is None:
        raise ScaleError("invalid_request", "Configure a JSONL export path.")
    sinks = build_sinks(config) if action in ("run", "sync", "sinks") else []
    path = (
        args.path if importing and args.path is not None else config.import_config.path
    )
    if importing and path is None:
        raise ScaleError("invalid_request", "Configure an import path or supply PATH.")
    if path is not None:
        try:
            check_import_path(config.store_path, path)
            if importing and output is not None:
                check_export_path(output, config.store_path, path)
        except (OSError, RuntimeError, ValueError):
            raise ScaleError("daemon_import_failed") from None

    try:
        with Store(
            config.store_path,
            config.timezone,
            tolerance_seconds=config.dedupe_tolerance_seconds,
            sync_sinks=tuple(sink.name for sink in config.sinks if sink.enabled),
        ) as store:
            if action == "export":
                try:
                    return {"exported": export_jsonl(output, store, import_path=path)}
                except (OSError, RuntimeError, ValueError):
                    raise ScaleError("daemon_export_failed") from None
            if action == "sinks":
                health = await asyncio.gather(*(check_health(sink) for sink in sinks))
                checks = {
                    sink.name: result
                    for sink, result in zip(sinks, health, strict=True)
                }
                return {
                    "sinks": [
                        {
                            "name": sink.name,
                            "type": sink.type,
                            "enabled": sink.enabled,
                            "healthy": checks.get(sink.name),
                            **store.sync_status(sink.name),
                        }
                        for sink in config.sinks
                    ]
                }
            if action == "sync":
                worker = SyncWorker(
                    store,
                    sinks,
                    backfill_days={
                        sink.name: sink.backfill_days for sink in config.sinks
                    },
                )
                return {
                    name: asdict(counts)
                    for name, counts in (await worker.drain_once()).items()
                }
            if action == "retry":
                if args.sink not in {sink.name for sink in config.sinks}:
                    raise ScaleError("invalid_request", "Unknown sink name.")
                day = None
                if args.day is not None:
                    try:
                        day = date.fromisoformat(args.day)
                        if day.isoformat() != args.day:
                            raise ValueError
                    except ValueError:
                        raise ScaleError(
                            "invalid_request", "Day must use YYYY-MM-DD."
                        ) from None
                return {"sink": args.sink, "requeued": store.retry_sync(args.sink, day)}
            if importing:
                try:
                    return asdict(
                        import_jsonl(path, store, config.import_config.weight_unit)
                    )
                except (OSError, RuntimeError, ValueError):
                    raise ScaleError("daemon_import_failed") from None
            daemon = Daemon(config, store, sinks=sinks)
            if action == "backfill":
                return asdict(await daemon.backfill(args.timeout))
            return await _run_until_signal(daemon)
    except (OSError, sqlite3.Error):
        raise ScaleError("daemon_store_failed") from None
