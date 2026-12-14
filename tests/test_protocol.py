import pytest
from conftest import CASES, FRAMES

from renpho_scale.protocol import (
    FrameError,
    checksum,
    decode,
    decode_frame,
    encode_frame,
)


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_wire_contract(case):
    data = bytes.fromhex(case["hex"])
    assert decode(data) == case["decoded"]
    neutral = decode_frame(data)
    assert encode_frame(neutral.command, neutral.payload) == data


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "six bytes"),
        (b"\x00" + FRAMES["locked"][1:], "55 AA"),
        (FRAMES["locked"][:-1], "declared"),
        (FRAMES["locked"] + b"\0", "declared"),
        (FRAMES["locked"][:-1] + bytes([FRAMES["locked"][-1] ^ 1]), "checksum"),
        (encode_frame(0x10), "at least 1"),
        (encode_frame(0x11), "at least 1"),
        (encode_frame(0x14, b"\0" * 5), "at least 7"),
        (encode_frame(0x15, b"\0" * 9), "at least 10"),
        (encode_frame(0x18, b"\0" * 8), "at least 9"),
        (encode_frame(0x90, b"\0" * 3), "at least 4"),
        (encode_frame(0x95), "at least 1"),
    ],
)
def test_invalid_wire_contract(data, message):
    with pytest.raises(FrameError, match=message):
        decode(data)


def test_checksum_wraps_and_length_is_big_endian():
    assert checksum(bytes.fromhex("55 aa 90 00 04 01 00 00 00")) == 0x94
    data = encode_frame(0xFE, bytes(258))
    assert data[3:5] == b"\x01\x02"
    assert decode_frame(data).payload == bytes(258)


@pytest.mark.parametrize(("cmd", "payload"), [(-1, b""), (256, b""), (1, bytes(65536))])
def test_encoder_bounds(cmd, payload):
    with pytest.raises(FrameError):
        encode_frame(cmd, payload)
