import plistlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_daemon_launch_agent_uses_placeholders():
    data = plistlib.loads((ROOT / "launchd-daemon-example.plist").read_bytes())
    assert data["Label"] == "com.example.renpho-scale-daemon"
    executable, group, command, option, config = data["ProgramArguments"]
    assert executable.startswith("/path/to/") and executable.endswith("/renpho-scale")
    assert (group, command, option) == ("daemon", "run", "--config")
    assert config.startswith("/path/to/") and config.endswith(".toml")
    assert data["RunAtLoad"] is data["KeepAlive"] is True
    assert data["ThrottleInterval"] > 0
    assert data["StandardOutPath"].startswith("/path/to/logs/")
    assert data["StandardErrorPath"].startswith("/path/to/logs/")
    assert data["EnvironmentVariables"] == {"PATH": "/usr/bin:/bin"}


def test_legacy_launch_agent_home_is_a_placeholder():
    data = plistlib.loads((ROOT / "launchd-example.plist").read_bytes())
    assert data["EnvironmentVariables"]["HOME"] == "/path/to/home"
    assert data["ProgramArguments"][1].startswith("/path/to/")
    assert data["StartCalendarInterval"] == {"Hour": 4, "Minute": 55}
