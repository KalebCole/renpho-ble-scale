"""Public data types. Device identifiers never expose the native BLE address."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

MAX_WEIGHT_KG = 300


@dataclass(frozen=True, slots=True)
class Device:
    id: str
    name: str
    rssi_dbm: int | None = None
    distance_m_estimate: float | None = None
    proximity: Literal["immediate", "near", "far"] | None = None


@dataclass(frozen=True, slots=True)
class Measurement:
    device: Device
    weight_kg: float
    impedance_ohm: int | None
    measured_at: datetime
    source: Literal["live_lock", "stored", "extended", "settled"] = "live_lock"

    @property
    def weight_lb(self) -> float:
        return round(self.weight_kg / 0.45359237, 2)


@dataclass(frozen=True, slots=True)
class FrameEvent:
    """A wire event timed from the start of one connection attempt."""

    session: int
    direction: Literal["rx", "tx"]
    elapsed_ms: float
    hex: str
