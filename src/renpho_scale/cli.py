"""JSON-first command line for people and agents."""

import argparse
import asyncio
import json
import signal
import sys
from contextlib import aclosing, asynccontextmanager
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

from . import ScaleError, discover, history, measure, watch, watch_devices
from .capture import record_capture
from .daemon import command as daemon_command
from .model import Measurement
from .protocol import NOTIFY_UUID, SERVICE_UUID, WRITE_UUID, FrameError, decode
from .proximity import DEFAULT_PATH_LOSS_EXPONENT, DEFAULT_TX_POWER
from .transport import doctor

OPERATIONS = {
    "version": "version",
    "doctor": "doctor",
    "devices": "devices",
    "discover": "devices",
    "measure": "measure",
    "watch": "watch",
    "capture": "capture",
    "history": "history",
    "decode": "decode",
    "spec": "spec",
    "daemon": "daemon",
}
SPEC_URL = "https://github.com/KalebCole/renpho-ble-scale/blob/main/docs/PROTOCOL.md"


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse errors can echo supplied device addresses and arbitrary hex.
        raise ScaleError("invalid_request")


def _parser() -> Parser:
    parser = Parser(
        prog="renpho-scale",
        description="Read the Renpho R-A009 Mini over BLE.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="store_true", help="alias for the version command"
    )
    parser.add_argument("--json", action="store_true", help="emit JSON (the default)")
    commands = parser.add_subparsers(dest="command")
    for name in dict.fromkeys(OPERATIONS.values()):
        aliases = ["discover"] if name == "devices" else []
        sub = commands.add_parser(name, aliases=aliases, allow_abbrev=False)
        sub.add_argument("--json", action="store_true", help="emit JSON (the default)")
        if name in ("devices", "measure", "watch", "capture", "history"):
            default = {
                "devices": None,
                "measure": 60,
                "watch": None,
                "capture": 60,
                "history": 60,
            }[name]
            sub.add_argument(
                "--timeout", type=float, default=default, metavar="SECONDS"
            )
            sub.add_argument(
                "--device", help="opaque device ID, advertised name or native address"
            )
        if name in ("measure", "watch", "capture", "history"):
            sub.add_argument("--unit", choices=("kg", "lb"), default="lb")
        if name in ("measure", "watch"):
            sub.add_argument(
                "--raw", action="store_true", help="include raw notification bytes"
            )
        if name == "devices":
            sub.add_argument(
                "--watch", action="store_true", help="stream advertisement readings"
            )
            sub.add_argument(
                "--tx-power",
                type=float,
                default=DEFAULT_TX_POWER,
                metavar="DBM",
                help="reference RSSI at 1 meter (default: -59 dBm)",
            )
            sub.add_argument(
                "--path-loss-exponent",
                type=float,
                default=DEFAULT_PATH_LOSS_EXPONENT,
                metavar="N",
                help="distance model exponent (default: 2.0)",
            )
        if name == "capture":
            sub.add_argument(
                "--output",
                "--out",
                required=True,
                metavar="FILE",
                help="new JSONL file (device identifiers omitted)",
            )
        if name == "decode":
            sub.add_argument(
                "hex", help="one frame as contiguous or space-separated hex"
            )
        if name == "daemon":
            actions = sub.add_subparsers(dest="daemon_command", required=True)
            for action in (
                "run",
                "import",
                "backfill",
                "sync",
                "sinks",
                "retry",
                "status",
                "export",
            ):
                command = actions.add_parser(action, allow_abbrev=False)
                command.add_argument("--config", type=Path, metavar="FILE")
                command.add_argument(
                    "--json", action="store_true", help="emit JSON (the default)"
                )
                if action == "import":
                    command.add_argument("path", nargs="?", type=Path, metavar="PATH")
                if action == "backfill":
                    command.add_argument(
                        "--timeout", type=float, default=60, metavar="SECONDS"
                    )
                if action == "sync":
                    command.add_argument(
                        "--once",
                        action="store_true",
                        help="drain due rows once (the default)",
                    )
                if action == "export":
                    command.add_argument(
                        "--once",
                        action="store_true",
                        help="append available readings once (the default)",
                    )
                if action == "retry":
                    command.add_argument("--sink", required=True, metavar="NAME")
                    command.add_argument("--day", metavar="YYYY-MM-DD")
                if action == "status":
                    command.add_argument(
                        "--health",
                        action="store_true",
                        help="also check configured sink health",
                    )
    return parser


def _emit(
    operation: str, *, result=None, error: ScaleError | None = None, frames=None
) -> None:
    if error is None:
        envelope = {"ok": True, "operation": operation, "result": result}
    else:
        envelope = {
            "ok": False,
            "operation": operation,
            "error": {"code": error.code, "message": str(error), "hint": error.hint},
        }
    if frames is not None:
        envelope["frames"] = frames
    print(json.dumps(envelope, separators=(",", ":"), allow_nan=False), flush=True)


def _measurement(reading: Measurement, unit: str) -> dict:
    return {
        "device_id": reading.device.id,
        "weight": reading.weight_kg if unit == "kg" else reading.weight_lb,
        "unit": unit,
        "stable": True,
        "source": reading.source,
        "impedance_ohm": reading.impedance_ohm,
        "measured_at": reading.measured_at.isoformat(),
    }


@asynccontextmanager
async def _until_signal():
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    interrupted = False
    signals = []

    def stop():
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            task.cancel()

    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop)
        signals.append(signum)
    try:
        yield
    except asyncio.CancelledError:
        if not interrupted:
            raise
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)


async def _watch(args) -> None:
    def on_frame(frame):
        if frame.direction == "rx":
            _emit("watch", result={"event": "frame", **asdict(frame)})

    async with (
        _until_signal(),
        aclosing(
            watch(
                args.timeout,
                device=args.device,
                unit=args.unit,
                on_frame=on_frame if args.raw else None,
            )
        ) as stream,
    ):
        async for reading in stream:
            _emit("watch", result=_measurement(reading, args.unit))


async def _devices(args):
    options = {
        "device": args.device,
        "tx_power": args.tx_power,
        "path_loss_exponent": args.path_loss_exponent,
    }
    if args.watch:
        async with (
            _until_signal(),
            aclosing(watch_devices(args.timeout, **options)) as stream,
        ):
            async for device in stream:
                _emit("devices", result=asdict(device))
        return None
    devices = await discover(10 if args.timeout is None else args.timeout, **options)
    return [asdict(device) for device in devices]


def _spec() -> dict:
    return {
        "model": "Renpho R-A009 Mini",
        "frame": "55 AA | command | payload length (u16 BE) | payload | checksum",
        "checksum": "sum of preceding bytes modulo 256",
        "service_uuid": SERVICE_UUID,
        "notify_uuid": NOTIFY_UUID,
        "write_uuid": WRITE_UUID,
        "stable_notification": "0x14 with status low nibble equal to 1",
        "fallbacks": ["stored", "extended", "settled"],
        "weight_encoding": "u32 BE in 0.01 kg",
        "protocol_url": SPEC_URL,
    }


async def _live(operation: str, args, frames):
    if operation == "doctor":
        return await doctor()
    if operation == "devices":
        return await _devices(args)
    if operation == "history":
        records = await history(args.timeout, device=args.device, unit=args.unit)
        return [_measurement(record, args.unit) for record in records]
    if operation == "capture":
        return await record_capture(
            args.output, args.timeout, device=args.device, unit=args.unit
        )
    if operation == "measure":

        def on_frame(frame):
            if frame.direction == "rx":
                frames.append(asdict(frame))

        reading = await measure(
            args.timeout,
            device=args.device,
            unit=args.unit,
            on_frame=on_frame if frames is not None else None,
        )
        result = _measurement(reading, args.unit)
        if frames is not None:
            result["frames"] = frames
        return result
    await _watch(args)
    return None


def main(argv: list[str] | None = None) -> int:
    words = sys.argv[1:] if argv is None else argv
    first = next((word for word in words if word != "--json"), "")
    operation = "version" if first == "--version" else OPERATIONS.get(first, "cli")
    frames = None
    try:
        args = _parser().parse_args(words)
        if args.version and args.command is not None:
            raise ScaleError("invalid_request")
        if args.version or operation == "version":
            result = {"version": version("renpho-scale")}
        elif operation == "spec":
            result = _spec()
        elif operation == "daemon":
            operation = f"daemon.{args.daemon_command}"
            result = asyncio.run(daemon_command.execute(args))
        elif operation == "decode":
            try:
                result = decode(bytes.fromhex(args.hex))
            except FrameError as error:
                raise ScaleError("invalid_frame", str(error)) from None
            except ValueError:
                raise ScaleError("invalid_frame", "Input is not valid hex.") from None
        elif args.command:
            if operation == "measure" and args.raw:
                frames = []
            result = asyncio.run(_live(operation, args, frames))
            if operation == "watch" or (operation == "devices" and args.watch):
                return 0
        else:
            raise ScaleError("invalid_request")
        _emit(operation, result=result)
        return 0
    except ScaleError as error:
        _emit(operation, error=error, frames=frames)
        return error.exit_code
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except Exception:  # noqa: BLE001
        error = ScaleError("internal")
        _emit(operation, error=error, frames=frames)
        return error.exit_code
