import json
import subprocess
import sys
from datetime import UTC, datetime

import pytest
from conftest import FRAMES

from renpho_scale import Device, Measurement, cli
from renpho_scale.model import FrameEvent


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

    async def discover(timeout, *, device, tx_power, path_loss_exponent):
        assert (timeout, device, tx_power, path_loss_exponent) == (2, "R-A009", -59, 2)
        return [Device("scale-synthetic", "R-A009")]

    async def measure(timeout, *, device, unit, on_frame):
        assert (timeout, device, unit, on_frame) == (60, "scale-synthetic", "lb", None)
        return Measurement(
            Device(device, "R-A009"), 35.94, None, datetime(2030, 1, 1, tzinfo=UTC)
        )

    monkeypatch.setattr(cli, "discover", discover)
    monkeypatch.setattr(cli, "measure", measure)
    assert cli.main(["discover", "--device", device.name, "--timeout", "2"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "operation": "devices",
        "result": [
            {
                "id": device.id,
                "name": device.name,
                "rssi_dbm": None,
                "distance_m_estimate": None,
                "proximity": None,
            }
        ],
    }
    assert cli.main(["measure", "--device", device.id, "--unit", "lb"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == {
        "device_id": device.id,
        "weight": 79.23,
        "unit": "lb",
        "stable": True,
        "source": "live_lock",
        "impedance_ohm": None,
        "measured_at": "2030-01-01T00:00:00+00:00",
    }


def test_watch_emits_one_json_line_per_lock_and_closes_on_sigterm(monkeypatch, capsys):
    import asyncio
    import os
    import signal

    closed = []

    async def watch(timeout, *, device, unit, on_frame):
        assert (timeout, device, unit, on_frame) == (None, None, "lb", None)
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


@pytest.mark.parametrize("fails", [False, True])
def test_measure_raw_frames_are_present_on_success_and_failure(
    monkeypatch, capsys, fails
):
    from renpho_scale import ScaleError

    async def measure(timeout, *, device, unit, on_frame):
        assert unit == "kg"
        on_frame(FrameEvent(1, "tx", 0.1, FRAMES["start_kg"].hex()))
        on_frame(FrameEvent(1, "rx", 1.5, "abcd"))
        if fails:
            raise ScaleError("timeout")
        return Measurement(
            Device("synthetic", "R-A009"),
            35.81,
            None,
            datetime(2030, 1, 1, tzinfo=UTC),
            "stored",
        )

    monkeypatch.setattr(cli, "measure", measure)
    assert cli.main(["measure", "--unit", "kg", "--raw"]) == (5 if fails else 0)
    envelope = json.loads(capsys.readouterr().out)
    frames = envelope["frames"] if fails else envelope["result"]["frames"]
    assert frames == [
        {"session": 1, "direction": "rx", "elapsed_ms": 1.5, "hex": "abcd"}
    ]
    if not fails:
        assert envelope["result"]["source"] == "stored"


def test_watch_raw_keeps_frames_separate_from_readings(monkeypatch, capsys):
    async def watch(timeout, *, device, unit, on_frame):
        on_frame(FrameEvent(1, "rx", 1.0, FRAMES["extended"].hex()))
        yield Measurement(
            Device("synthetic", "R-A009"),
            35.94,
            487,
            datetime(2030, 1, 1, tzinfo=UTC),
            "extended",
        )
        on_frame(FrameEvent(2, "rx", 0.0, "abcd"))

    monkeypatch.setattr(cli, "watch", watch)
    assert cli.main(["watch", "--raw"]) == 0
    frames = [
        json.loads(line)["result"] for line in capsys.readouterr().out.splitlines()
    ]
    assert frames[0]["event"] == frames[2]["event"] == "frame"
    assert frames[2]["session"] == 2
    assert frames[1]["source"] == "extended"


def test_devices_watch_streams_samples_with_calibration(monkeypatch, capsys):
    async def watch_devices(timeout, *, device, tx_power, path_loss_exponent):
        assert (timeout, device, tx_power, path_loss_exponent) == (15, "R-A009", -65, 3)
        yield Device("synthetic", "R-A009", -65, 1.0, "near")
        yield Device("synthetic", "R-A009", -95, 10.0, "far")

    monkeypatch.setattr(cli, "watch_devices", watch_devices)
    assert (
        cli.main(
            [
                "discover",
                "--watch",
                "--timeout",
                "15",
                "--tx-power",
                "-65",
                "--path-loss-exponent",
                "3",
                "--device",
                "R-A009",
                "--json",
            ]
        )
        == 0
    )
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [event["operation"] for event in events] == ["devices", "devices"]
    assert [event["result"]["distance_m_estimate"] for event in events] == [1, 10]
    assert [event["result"]["rssi_dbm"] for event in events] == [-65, -95]


def test_history_returns_json_list_with_absolute_timestamps(monkeypatch, capsys):
    async def history(timeout, *, device, unit):
        assert (timeout, device, unit) == (60, "R-A009", "kg")
        return [
            Measurement(
                Device("synthetic", "R-A009"),
                33.44,
                503,
                datetime(2030, 1, 1, tzinfo=UTC),
                "stored",
            )
        ]

    monkeypatch.setattr(cli, "history", history)
    assert cli.main(["history", "--device", "R-A009", "--unit", "kg"]) == 0
    value = json.loads(capsys.readouterr().out)
    assert value["ok"] and value["operation"] == "history"
    [record] = value["result"]
    assert record["source"] == "stored"
    assert record["weight"] == 33.44
    assert record["measured_at"] == "2030-01-01T00:00:00+00:00"
