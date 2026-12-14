"""Rough log-distance model for signal-strength samples."""

import math
from dataclasses import dataclass, replace

from .errors import ScaleError
from .model import Device

DEFAULT_TX_POWER = -59.0
DEFAULT_PATH_LOSS_EXPONENT = 2.0


@dataclass(frozen=True, slots=True)
class DistanceModel:
    tx_power: float = DEFAULT_TX_POWER
    path_loss_exponent: float = DEFAULT_PATH_LOSS_EXPONENT

    def __post_init__(self):
        if not math.isfinite(self.tx_power):
            raise ScaleError("invalid_request", "TX power at one meter must be finite.")
        if not math.isfinite(self.path_loss_exponent) or self.path_loss_exponent <= 0:
            raise ScaleError(
                "invalid_request", "Path loss exponent must be positive and finite."
            )

    def estimate(self, device: Device) -> Device:
        if device.rssi_dbm is None:
            return device
        try:
            exponent = (
                (self.tx_power - device.rssi_dbm) / 10
            ) / self.path_loss_exponent
            distance = 10.0**exponent
        except OverflowError:
            raise ScaleError(
                "invalid_request", "Calibration produces an out-of-range distance."
            ) from None
        if not math.isfinite(distance):
            raise ScaleError(
                "invalid_request", "Calibration produces an out-of-range distance."
            )
        proximity = "immediate" if distance < 0.5 else "near" if distance < 3 else "far"
        return replace(device, distance_m_estimate=distance, proximity=proximity)
