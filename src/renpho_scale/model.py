"""Public data types. Device identifiers never expose the native BLE address."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Device:
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class Measurement:
    device: Device
    weight_kg: float
    impedance_ohm: int | None
    measured_at: datetime

    @property
    def weight_lb(self) -> float:
        return round(self.weight_kg / 0.45359237, 2)
