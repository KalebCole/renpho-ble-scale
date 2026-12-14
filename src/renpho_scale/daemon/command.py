"""Command handlers for the local daemon."""

import asyncio
import signal
import sqlite3
from dataclasses import asdict

from ..errors import ScaleError
from .config import load_config
from .importer import check_import_path, import_jsonl
from .loop import Daemon
from .store import Store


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
    importing = args.daemon_command == "import"
    path = (
        args.path if importing and args.path is not None else config.import_config.path
    )
    if importing and path is None:
        raise ScaleError("invalid_request", "Configure an import path or supply PATH.")
    if path is not None:
        try:
            check_import_path(config.store_path, path)
        except (OSError, RuntimeError, ValueError):
            raise ScaleError("daemon_import_failed") from None

    try:
        with Store(
            config.store_path,
            config.timezone,
            tolerance_seconds=config.dedupe_tolerance_seconds,
        ) as store:
            if importing:
                try:
                    return asdict(
                        import_jsonl(path, store, config.import_config.weight_unit)
                    )
                except (OSError, RuntimeError, ValueError):
                    raise ScaleError("daemon_import_failed") from None
            daemon = Daemon(config, store)
            if args.daemon_command == "backfill":
                return asdict(await daemon.backfill(args.timeout))
            return await _run_until_signal(daemon)
    except (OSError, sqlite3.Error):
        raise ScaleError("daemon_store_failed") from None
