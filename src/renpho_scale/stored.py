"""Collect stored records and estimate their original measurement times."""

from collections import defaultdict
from datetime import datetime, timedelta

from .model import MAX_WEIGHT_KG, Device, Measurement
from .protocol import FrameError, decode

AGE_RESOLUTION = timedelta(seconds=1)


class StoredRecords:
    def __init__(self, device: Device):
        self.device = device
        self.expected_count: int | None = None
        self.records: list[Measurement] = []
        self._wire_keys = set()
        self._times = defaultdict(list)

    def feed(self, data: bytes, received_at: datetime) -> None:
        try:
            frame = decode(data)
        except FrameError:
            return

        if frame["kind"] == "status":
            if "stored_count" in frame:
                self.expected_count = frame["stored_count"]
            return
        if frame["kind"] != "stored":
            return

        weight, impedance, age = (
            frame["weight_kg"],
            frame["impedance_ohm"],
            frame["seconds_ago"],
        )
        if not 0 < weight <= MAX_WEIGHT_KG:
            return
        wire_key = (weight, impedance, age)
        if wire_key in self._wire_keys:
            return
        self._wire_keys.add(wire_key)
        measured_at = received_at - timedelta(seconds=age)
        times = self._times[weight, impedance]
        if any(abs(measured_at - previous) <= AGE_RESOLUTION for previous in times):
            return
        times.append(measured_at)
        self.records.append(
            Measurement(self.device, weight, impedance, measured_at, "stored")
        )

    @property
    def complete(self) -> bool:
        return (
            self.expected_count is not None and len(self.records) >= self.expected_count
        )
