"""JSON-first command line for people and agents."""

import argparse
import asyncio
import json
import signal
import sys
from contextlib import aclosing
from dataclasses import asdict
from importlib.metadata import version

from . import ScaleError, discover, measure, watch
from .capture import record_capture
from .model import Measurement
from .protocol import NOTIFY_UUID, SERVICE_UUID, WRITE_UUID, FrameError, decode
from .transport import doctor

OPERATIONS = {
    "version": "version",
    "doctor": "doctor",
    "devices": "devices",
    "discover": "devices",
    "measure": "measure",
    "watch": "watch",
    "capture": "capture",
    "decode": "decode",
    "spec": "spec",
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
        if name in ("devices", "measure", "watch", "capture"):
            default = {"devices": 10, "measure": 60, "watch": None, "capture": 60}[name]
            sub.add_argument(
                "--timeout", type=float, default=default, metavar="SECONDS"
            )
            sub.add_argument(
                "--device", help="opaque device ID, advertised name or native address"
            )
        if name in ("measure", "watch", "capture"):
            sub.add_argument("--unit", choices=("kg", "lb"), default="lb")
        if name in ("measure", "watch"):
            sub.add_argument(
                "--raw", action="store_true", help="include raw notification bytes"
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


async def _watch(args) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    interrupted = False
    signals = []

    def stop():
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            task.cancel()

    def on_frame(frame):
        if frame.direction == "rx":
            _emit("watch", result={"event": "frame", **asdict(frame)})

    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop)
        signals.append(signum)
    try:
        async with aclosing(
            watch(
                args.timeout,
                device=args.device,
                unit=args.unit,
                on_frame=on_frame if args.raw else None,
            )
        ) as stream:
            async for reading in stream:
                _emit("watch", result=_measurement(reading, args.unit))
    except asyncio.CancelledError:
        if not interrupted:
            raise
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)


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
        devices = await discover(args.timeout, device=args.device)
        return [{"id": d.id, "name": d.name} for d in devices]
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
            if operation == "watch":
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
