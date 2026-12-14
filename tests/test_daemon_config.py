from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from renpho_scale import ScaleError
from renpho_scale.daemon import config
from renpho_scale.daemon.config import QuietWindow, load_config

ZONE = ZoneInfo("America/Los_Angeles")


def test_config_defaults_and_optional_file(tmp_path, monkeypatch):
    empty = tmp_path / "missing.toml"
    monkeypatch.setattr(config, "DEFAULT_CONFIG", empty)
    loaded = load_config()
    assert (
        loaded.store_path
        == Path("~/.local/share/renpho-ble-daemon/readings.sqlite").expanduser()
    )
    assert loaded.timezone == ZONE
    assert loaded.quiet_window == QuietWindow()
    assert loaded.unit == "lb"
    assert loaded.device is None
    assert loaded.import_config.path is None
    assert loaded.import_config.weight_unit == "kg"
    assert (
        loaded.import_config.interval_seconds == loaded.dedupe_tolerance_seconds == 600
    )
    with pytest.raises(ScaleError, match="Cannot load"):
        load_config(empty)


def test_config_resolves_paths_and_ignores_unknown_sections(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        """
        store_path = "state/readings.sqlite"
        unit = "kg"
        device = "scale-example"
        dedupe_tolerance_seconds = 42

        [quiet_window]
        enabled = false

        [import]
        path = "example.jsonl"
        weight_unit = "lb"
        interval_seconds = 60

        [[future_settings]]
        name = "example"
        """
    )
    loaded = load_config(path)
    assert loaded.store_path == tmp_path / "state/readings.sqlite"
    assert (loaded.unit, loaded.device, loaded.dedupe_tolerance_seconds) == (
        "kg",
        "scale-example",
        42,
    )
    assert not loaded.quiet_window.enabled
    assert loaded.import_config.path == tmp_path / "example.jsonl"
    assert (
        loaded.import_config.weight_unit,
        loaded.import_config.interval_seconds,
    ) == ("lb", 60)


@pytest.mark.parametrize(
    "text",
    [
        "timezone = 'unknown'",
        "[import]\ninterval_seconds = 0",
        "[quiet_window]\nstart = 'synthetic'",
        "[quiet_window]\nenabled = 'synthetic'",
        "dedupe_tolerance_seconds = inf",
    ],
)
def test_invalid_config_is_sanitized(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ScaleError, match="^Cannot load daemon configuration\\.$"):
        load_config(path)


@pytest.mark.parametrize(
    ("stamp", "quiet", "seconds"),
    [
        ("2030-01-01T12:59:00Z", False, 60),
        ("2030-01-01T13:00:00Z", True, 18000),
        ("2030-01-01T17:59:00Z", True, 60),
        ("2030-01-01T18:00:00Z", False, 68400),
    ],
)
def test_quiet_window_is_in_configured_local_time(stamp, quiet, seconds):
    assert QuietWindow().status(datetime.fromisoformat(stamp), ZONE) == (quiet, seconds)


def test_quiet_window_handles_midnight_and_disabled():
    window = QuietWindow(time(22), time(6))
    assert window.status(datetime.fromisoformat("2030-01-01T09:00:00Z"), ZONE) == (
        True,
        18000,
    )
    assert window.status(datetime.fromisoformat("2030-01-01T14:00:00Z"), ZONE) == (
        False,
        57600,
    )
    assert QuietWindow(enabled=False).status(
        datetime.fromisoformat("2030-01-01T13:00:00Z"), ZONE
    ) == (False, None)


def test_quiet_window_covers_both_occurrences_of_repeated_hour():
    window = QuietWindow(time(1, 15), time(1, 45))
    assert window.status(datetime.fromisoformat("2030-11-03T08:15:00Z"), ZONE) == (
        True,
        5400,
    )
    assert window.status(datetime.fromisoformat("2030-11-03T09:15:00Z"), ZONE) == (
        True,
        1800,
    )
    assert window.status(datetime.fromisoformat("2030-11-03T09:45:00Z"), ZONE) == (
        False,
        84600,
    )
