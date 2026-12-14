import asyncio
import json
import os
import signal
from datetime import UTC, datetime

import pytest

from renpho_scale import Device, Measurement, ScaleError, api, cli
from renpho_scale.daemon.loop import Daemon, RunCounts


@pytest.fixture
def config(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        'store_path = "state/readings.sqlite"\n[quiet_window]\nenabled = false\n'
    )
    return config


def test_cli_import_envelope_contains_counts_only(config, capsys):
    source = config.parent / "example.jsonl"
    source.write_text(
        '{"timestamp":"2030-01-01T12:00:00Z","weight":63.12,"impedance":500}\ninvalid\n'
    )
    assert cli.main(["daemon", "import", "--config", str(config), str(source)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "ok": True,
        "operation": "daemon.import",
        "result": {"seen": 2, "inserted": 1, "duplicate": 0, "invalid": 1},
    }


def test_cli_import_with_store_as_input_is_rejected_before_opening(config, capsys):
    input_path = config.parent / "state" / "readings.sqlite"
    input_path.parent.mkdir()
    original = b'{"timestamp":"2030-01-01T12:00:00Z","weight":63.12}\n'
    input_path.write_bytes(original)
    assert cli.main(["daemon", "import", "--config", str(config), str(input_path)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_request"
    assert input_path.read_bytes() == original
    assert list(input_path.parent.iterdir()) == [input_path]


@pytest.mark.parametrize("fails", [False, True])
def test_cli_backfill_envelope_and_sanitized_error(config, capsys, monkeypatch, fails):
    async def history(timeout, *, device, unit, transport, clock):
        assert (timeout, device, unit, transport) == (2, None, "lb", None)
        assert clock().utcoffset().total_seconds() == 0
        if fails:
            raise ScaleError("session_failed", "private diagnostic")
        return [
            Measurement(
                Device("scale-example", "R-A009"),
                63.12,
                500,
                datetime(2030, 1, 1, tzinfo=UTC),
                "stored",
            )
        ]

    monkeypatch.setattr(api, "history", history)
    code = cli.main(["daemon", "backfill", "--config", str(config), "--timeout", "2"])
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert captured.err == ""
    assert parsed["operation"] == "daemon.backfill"
    assert parsed["ok"] is not fails
    if fails:
        assert code == 6
        assert parsed["error"]["code"] == "session_failed"
        assert "private diagnostic" not in captured.out
    else:
        assert code == 0
        assert parsed["result"] == {
            "seen": 1,
            "inserted": 1,
            "duplicate": 0,
            "invalid": 0,
        }


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_cli_run_exits_zero_on_signal(config, capsys, monkeypatch, signum):
    async def run(self, stop_event):
        os.kill(os.getpid(), signum)
        await asyncio.wait_for(stop_event.wait(), 2)
        return RunCounts()

    monkeypatch.setattr(Daemon, "run", run)
    assert cli.main(["daemon", "run", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    empty = {"seen": 0, "inserted": 0, "duplicate": 0, "invalid": 0}
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "ok": True,
        "operation": "daemon.run",
        "result": {"live": empty, "history": empty, "imports": empty},
    }
