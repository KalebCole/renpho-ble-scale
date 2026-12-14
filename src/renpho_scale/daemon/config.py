"""TOML settings and local quiet hours."""

import math
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..errors import ScaleError
from ..protocol import Unit

DEFAULT_CONFIG = Path("~/.config/renpho-ble-daemon/config.toml")
DEFAULT_STORE = Path("~/.local/share/renpho-ble-daemon/readings.sqlite")
DEFAULT_TIMEZONE = "America/Los_Angeles"
DAY = timedelta(days=1)


@dataclass(frozen=True)
class QuietWindow:
    start: time = time(5)
    end: time = time(10)
    enabled: bool = True

    def status(self, now: datetime, zone: ZoneInfo) -> tuple[bool, float | None]:
        """Return whether quiet hours apply and seconds to the next change."""
        if not self.enabled or self.start == self.end:
            return False, None

        now = now.astimezone(UTC)
        today = now.astimezone(zone).date()
        intervals: list[tuple[datetime, datetime]] = []
        for day in (today - DAY, today, today + DAY):
            start = _boundary(day, self.start, zone)
            end_day = day + DAY if self.start > self.end else day
            end = _boundary(end_day, self.end, zone, end=True)
            if start >= end:
                continue
            if intervals and start <= intervals[-1][1]:
                intervals[-1] = (intervals[-1][0], max(end, intervals[-1][1]))
            else:
                intervals.append((start, end))
        for start, end in intervals:
            if now < start:
                return False, (start - now).total_seconds()
            if now < end:
                return True, (end - now).total_seconds()
        return False, None


def _boundary(day: date, at: time, zone: ZoneInfo, *, end: bool = False) -> datetime:
    wall = datetime.combine(day, at)
    first, second = (
        wall.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1)
    )
    if first.astimezone(zone).replace(tzinfo=None) != wall:
        # A skipped wall time moves forward by the size of the clock change.
        return max(first, second)
    return max(first, second) if end else min(first, second)


@dataclass(frozen=True)
class ImportConfig:
    path: Path | None = None
    weight_unit: Unit = "kg"
    interval_seconds: float = 600


@dataclass(frozen=True)
class Config:
    store_path: Path = DEFAULT_STORE
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo(DEFAULT_TIMEZONE))
    quiet_window: QuietWindow = QuietWindow()
    unit: Unit = "lb"
    device: str | None = None
    import_config: ImportConfig = ImportConfig()
    dedupe_tolerance_seconds: float = 600


def _section(data: dict, key: str) -> dict:
    section = data.get(key, {})
    if not isinstance(section, dict):
        raise TypeError
    return section


def _hhmm(value: str) -> time:
    if (
        not isinstance(value, str)
        or len(value) != 5
        or value[2] != ":"
        or not (value[:2] + value[3:]).isdigit()
    ):
        raise ValueError
    return time(int(value[:2]), int(value[3:]))


def _unit(value: str) -> Unit:
    if value not in ("kg", "lb"):
        raise ValueError
    return value


def _seconds(value: float, *, allow_zero: bool = False) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or value < 0
        or (not allow_zero and value == 0)
    ):
        raise ValueError
    return value


def _path(value: str, base: Path) -> Path:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError
    return base / Path(value).expanduser()


def load_config(path: Path | None = None) -> Config:
    """Load defaults plus known settings. Leave unknown TOML sections alone."""
    try:
        location = (DEFAULT_CONFIG if path is None else path).expanduser().absolute()
        try:
            with location.open("rb") as file:
                data = tomllib.load(file)
        except FileNotFoundError:
            if path is not None:
                raise
            data = {}

        quiet = _section(data, "quiet_window")
        imports = _section(data, "import")
        enabled = quiet.get("enabled", True)
        device = data.get("device")
        if type(enabled) is not bool or (
            device is not None and not isinstance(device, str)
        ):
            raise ValueError
        return Config(
            store_path=_path(
                data.get("store_path", str(DEFAULT_STORE)), location.parent
            ),
            timezone=ZoneInfo(data.get("timezone", DEFAULT_TIMEZONE)),
            quiet_window=QuietWindow(
                _hhmm(quiet.get("start", "05:00")),
                _hhmm(quiet.get("end", "10:00")),
                enabled,
            ),
            unit=_unit(data.get("unit", "lb")),
            device=device,
            import_config=ImportConfig(
                _path(imports["path"], location.parent) if "path" in imports else None,
                _unit(imports.get("weight_unit", "kg")),
                _seconds(imports.get("interval_seconds", 600)),
            ),
            dedupe_tolerance_seconds=_seconds(
                data.get("dedupe_tolerance_seconds", 600), allow_zero=True
            ),
        )
    except (
        OSError,
        ValueError,
        TypeError,
        ZoneInfoNotFoundError,
        RuntimeError,
        OverflowError,
    ):
        raise ScaleError(
            "invalid_request", "Cannot load daemon configuration."
        ) from None
