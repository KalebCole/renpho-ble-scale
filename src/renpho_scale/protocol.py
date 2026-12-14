"""Pure codec for the basic 55 AA protocol. No Bluetooth or platform dependencies."""

from dataclasses import dataclass
from typing import Literal

SERVICE_UUID = "00001a10-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "00002a10-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "00002a11-0000-1000-8000-00805f9b34fb"
MAGIC = b"\x55\xaa"
Unit = Literal["kg", "lb"]


class FrameError(ValueError):
    """The input is not a complete, checksummed frame in a supported layout."""


@dataclass(frozen=True, slots=True)
class Frame:
    command: int
    payload: bytes


def checksum(data: bytes) -> int:
    """Return the low byte of the sum of all supplied bytes."""
    return sum(data) & 0xFF


def encode_frame(command: int, payload: bytes = b"") -> bytes:
    """Build a frame; encoding a command does not send it to the scale."""
    if not 0 <= command <= 0xFF:
        raise FrameError("Command must fit in one byte.")
    if len(payload) > 0xFFFF:
        raise FrameError("Payload must fit in the two-byte length field.")
    body = MAGIC + bytes([command]) + len(payload).to_bytes(2, "big") + payload
    return body + bytes([checksum(body)])


def decode_frame(data: bytes) -> Frame:
    """Validate the header, exact frame size and checksum before reading the payload."""
    if len(data) < 6:
        raise FrameError("Frame must contain at least six bytes.")
    if not data.startswith(MAGIC):
        raise FrameError("Frame does not start with 55 AA.")
    length = int.from_bytes(data[3:5], "big")
    if len(data) != length + 6:
        raise FrameError("Frame size does not match the declared payload length.")
    if checksum(data[:-1]) != data[-1]:
        raise FrameError("Frame checksum does not match.")
    return Frame(data[2], data[5:-1])


def start_frame(unit: Unit = "lb") -> bytes:
    """Encode the fixed basic start handshake for the requested display unit."""
    return encode_frame(0x90, bytes([{"kg": 1, "lb": 2}[unit], 0, 0, 0]))


START_FRAME = start_frame("kg")


def decode(data: bytes) -> dict:
    """Decode a single frame for inspection, preserving unassigned bytes as hex."""
    frame = decode_frame(data)
    command, payload = frame.command, frame.payload

    def minimum(size: int) -> None:
        if len(payload) < size:
            raise FrameError(
                f"Command 0x{command:02x} needs at least {size} payload bytes."
            )

    def number(start: int, size: int) -> int:
        return int.from_bytes(payload[start : start + size], "big")

    def weight(start: int, resistance: int) -> dict:
        return {
            "weight_kg": number(start, 4) / 100,
            "impedance_ohm": number(resistance, 2) or None,
        }

    fields: dict = {}
    kind, used = "unknown", 0
    if command == 0x10:
        minimum(1)
        kind, used = "callback", 1
        fields = {"value": payload[0]}
    elif command == 0x11:
        minimum(1)
        kind, used = "status", min(len(payload), 5)
        names = (
            "power",
            "display_unit",
            "status_byte_2",
            "stored_count",
            "status_byte_4",
        )
        fields = dict(zip(names, payload[:used], strict=False))
    elif command == 0x14:
        minimum(7)
        kind, used = "live", 7
        status = payload[0]
        fields = {"status": status, "stable": (status & 0x0F) == 1, **weight(1, 5)}
    elif command == 0x15:
        minimum(10)
        kind, used = "stored", 10
        fields = {**weight(0, 4), "seconds_ago": number(6, 4)}
    elif command == 0x18:
        minimum(9)
        kind, used = "extended", 9
        fields = {"prefix_hex": payload[:3].hex(), **weight(3, 7)}
    elif command == 0x90:
        minimum(4)
        kind, used = "start", 4
        fields = {
            "display_unit": payload[0],
            "byte_1": payload[1],
            "mode": payload[2],
            "byte_3": payload[3],
        }
    elif command == 0x95:
        minimum(1)
        kind, used = "stored_ack", 1
        fields = {"value": payload[0]}

    return {
        "command": command,
        "kind": kind,
        "payload_length": len(payload),
        "checksum": data[-1],
        **fields,
        "unparsed_hex": payload[used:].hex(),
    }
