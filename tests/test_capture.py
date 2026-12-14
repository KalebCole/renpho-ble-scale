import json
from datetime import UTC, datetime

from conftest import FRAMES

from renpho_scale import Device, Measurement, ScaleError, cli
from renpho_scale import capture as module
from renpho_scale.api import SessionResult
from renpho_scale.model import FrameEvent


def test_capture_writes_identifier_free_trace_and_does_not_overwrite(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "capture.jsonl"

    async def capture(timeout, *, device, unit, on_frame):
        assert (timeout, device, unit) == (60, "private-selector", "lb")
        on_frame(FrameEvent(1, "tx", 0.1, FRAMES["start_lb"].hex()))
        on_frame(FrameEvent(1, "rx", 2.5, FRAMES["stored_recent"].hex()))
        reading = Measurement(
            Device("private-id", "private-name"),
            33.44,
            503,
            datetime(2030, 1, 1, tzinfo=UTC),
            "stored",
        )
        return SessionResult(reading, "timeout")

    monkeypatch.setattr(module, "capture_session", capture)
    args = ["capture", "--output", str(path), "--device", "private-selector", "--json"]
    assert cli.main(args) == 0
    text = path.read_text()
    assert "private" not in text
    assert path.stat().st_mode & 0o777 == 0o600
    start, tx, rx, end = [json.loads(line) for line in text.splitlines()]
    assert start["device_identifiers"] == "omitted"
    assert tx["hex"] == FRAMES["start_lb"].hex()
    assert rx["hex"] == FRAMES["stored_recent"].hex()
    assert end == {"event": "end", "reason": "timeout", "frames": 2, "source": "stored"}
    assert json.loads(capsys.readouterr().out)["result"] == {
        "reason": "timeout",
        "frames": 2,
        "source": "stored",
    }
    assert cli.main(args) == 7
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "output_failed"
    assert path.read_text() == text


def test_capture_keeps_partial_trace_on_session_error(monkeypatch, tmp_path, capsys):
    path = tmp_path / "partial.jsonl"

    async def capture(timeout, *, device, unit, on_frame):
        on_frame(FrameEvent(1, "rx", 0.3, "abcd"))
        raise ScaleError("session_failed")

    monkeypatch.setattr(module, "capture_session", capture)
    assert cli.main(["capture", "--output", str(path)]) == 6
    end = json.loads(path.read_text().splitlines()[-1])
    assert end == {
        "event": "end",
        "reason": "error",
        "code": "session_failed",
        "frames": 1,
    }
    assert json.loads(capsys.readouterr().out)["ok"] is False
