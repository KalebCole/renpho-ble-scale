import json
import subprocess
import sys
from datetime import UTC, datetime

import pytest
from conftest import FRAMES

from renpho_scale import Device, Measurement, cli


@pytest.mark.parametrize(
    ("args", "operation"),
    [
        (["version", "--json"], "version"),
        (["--json", "--version"], "version"),
        (["spec", "--json"], "spec"),
        (["decode", FRAMES["locked"].hex(), "--json"], "decode"),
    ],
)
def test_offline_cli_envelope(args, operation):
    run = subprocess.run(
        [sys.executable, "-m", "renpho_scale", *args],
        capture_output=True,
        check=True,
        text=True,
    )
    parsed = json.loads(run.stdout)
    assert run.stderr == ""
    assert set(parsed) == {"ok", "operation", "result"}
    assert parsed["ok"] is True
    assert parsed["operation"] == operation


@pytest.mark.parametrize(
    ("args", "operation", "code"),
    [
        (["decode", "not hex"], "decode", "invalid_frame"),
        (["decode", "55aa"], "decode", "invalid_frame"),
        (["never-echo-me"], "cli", "invalid_request"),
        (["measure", "--unit", "never-echo-me"], "measure", "invalid_request"),
        (["watch", "--timeout", "nan"], "watch", "invalid_request"),
    ],
)
def test_json_errors(args, operation, code, capsys):
    assert cli.main(args) == 2
    output = capsys.readouterr()
    assert output.err == ""
    assert "never-echo-me" not in output.out
    result = json.loads(output.out)
    assert result["ok"] is False
    assert result["operation"] == operation
    assert set(result["error"]) == {"code", "message", "hint"}
    assert result["error"]["code"] == code


def test_device_alias_and_measure_unit(monkeypatch, capsys):
    device = Device("scale-synthetic", "R-A009")

    async def discover(timeout, *, device):
        assert (timeout, device) == (2, "R-A009")
        return [Device("scale-synthetic", "R-A009")]

    async def measure(timeout, *, device):
        assert (timeout, device) == (60, "scale-synthetic")
        return Measurement(
            Device(device, "R-A009"), 35.94, None, datetime(2030, 1, 1, tzinfo=UTC)
        )

    monkeypatch.setattr(cli, "discover", discover)
    monkeypatch.setattr(cli, "measure", measure)
    assert cli.main(["discover", "--device", device.name, "--timeout", "2"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "operation": "devices",
        "result": [{"id": device.id, "name": device.name}],
    }
    assert cli.main(["measure", "--device", device.id, "--unit", "lb"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == {
        "device_id": device.id,
        "weight": 79.23,
        "unit": "lb",
        "stable": True,
        "impedance_ohm": None,
        "measured_at": "2030-01-01T00:00:00+00:00",
    }


def test_watch_emits_one_json_line_per_lock_and_closes_on_sigterm(monkeypatch, capsys):
    import asyncio
    import os
    import signal

    closed = []

    async def watch(timeout, *, device):
        assert (timeout, device) == (None, None)
        reading = Measurement(
            Device("scale-synthetic", "R-A009"),
            35.94,
            None,
            datetime(2030, 1, 1, tzinfo=UTC),
        )
        try:
            yield reading
            yield reading
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    monkeypatch.setattr(cli, "watch", watch)
    assert cli.main(["watch", "--json"]) == 0
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(output) == 2
    assert all(line["ok"] and line["operation"] == "watch" for line in output)
    assert closed == [True]
