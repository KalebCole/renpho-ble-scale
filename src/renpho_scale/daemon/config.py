"""TOML settings and local quiet hours."""

import math
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..errors import ScaleError
from ..protocol import Unit
from .exporter import check_export_path
from .sync import SINK_TYPES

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
class JsonlExportConfig:
    path: Path | None = None
    enabled: bool = False


@dataclass(frozen=True)
class SinkConfig:
    name: str
    type: str
    enabled: bool = True
    backfill_days: int = 30
    options: dict = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class Config:
    store_path: Path = DEFAULT_STORE
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo(DEFAULT_TIMEZONE))
    quiet_window: QuietWindow = QuietWindow()
    unit: Unit = "lb"
    device: str | None = None
    import_config: ImportConfig = ImportConfig()
    dedupe_tolerance_seconds: float = 600
    sinks: tuple[SinkConfig, ...] = ()
    config_dir: Path = Path(".")
    config_path: Path = DEFAULT_CONFIG
    jsonl_export: JsonlExportConfig = JsonlExportConfig()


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


def _sinks(tables: object) -> tuple[SinkConfig, ...]:
    if not isinstance(tables, list):
        raise ScaleError("invalid_request", "Expected an array of sink tables.")
    sinks = []
    names = set()
    for table in tables:
        if not isinstance(table, dict):
            raise ScaleError("invalid_request", "Expected a sink table.")
        name, kind = table.get("name"), table.get("type")
        enabled, days = table.get("enabled", True), table.get("backfill_days", 30)
        if (
            not isinstance(name, str)
            or not name
            or not all(c.isascii() and (c.isalnum() or c in "_-") for c in name)
        ):
            raise ScaleError(
                "invalid_request",
                "Sink names must use letters, digits, underscores or hyphens.",
            )
        if name in names:
            raise ScaleError("invalid_request", "Sink names must be unique.")
        if not isinstance(kind, str) or kind not in SINK_TYPES:
            raise ScaleError("invalid_request", "Unknown sink type.")
        if type(enabled) is not bool or type(days) is not int or days < 0:
            raise ScaleError(
                "invalid_request", "Invalid sink enabled or backfill_days setting."
            )
        if "api_key" in table:
            raise ScaleError(
                "invalid_request", "Inline sink credentials are not supported."
            )
        names.add(name)
        options = {
            key: value
            for key, value in table.items()
            if key not in {"name", "type", "enabled", "backfill_days"}
        }
        sinks.append(SinkConfig(name, kind, enabled, days, options))
    return tuple(sinks)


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
        export = _section(data, "jsonl_export")
        enabled = quiet.get("enabled", True)
        device = data.get("device")
        if type(enabled) is not bool or (
            device is not None and not isinstance(device, str)
        ):
            raise ValueError
        store_path = _path(data.get("store_path", str(DEFAULT_STORE)), location.parent)
        input_path = (
            _path(imports["path"], location.parent) if "path" in imports else None
        )
        output_path = (
            _path(export["path"], location.parent) if "path" in export else None
        )
        export_enabled = export.get("enabled", False)
        if type(export_enabled) is not bool:
            raise ValueError
        if export_enabled and output_path is None:
            raise ScaleError("invalid_request", "Enabled JSONL export requires a path.")
        if output_path is not None:
            check_export_path(output_path, store_path, input_path)
        return Config(
            store_path=store_path,
            timezone=ZoneInfo(data.get("timezone", DEFAULT_TIMEZONE)),
            quiet_window=QuietWindow(
                _hhmm(quiet.get("start", "05:00")),
                _hhmm(quiet.get("end", "10:00")),
                enabled,
            ),
            unit=_unit(data.get("unit", "lb")),
            device=device,
            import_config=ImportConfig(
                input_path,
                _unit(imports.get("weight_unit", "kg")),
                _seconds(imports.get("interval_seconds", 600)),
            ),
            dedupe_tolerance_seconds=_seconds(
                data.get("dedupe_tolerance_seconds", 600), allow_zero=True
            ),
            sinks=_sinks(data.get("sinks", [])),
            config_dir=location.parent,
            config_path=location,
            jsonl_export=JsonlExportConfig(output_path, export_enabled),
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
