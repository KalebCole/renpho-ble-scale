"""Choose a reading from the notifications in one basic Renpho session."""

from datetime import UTC, datetime

from .model import MAX_WEIGHT_KG, Device, Measurement
from .protocol import FrameError, decode

MIN_WEIGH_IN_KG = 10
STORED_MAX_AGE_SECONDS = 15 * 60
SETTLING_RUN = 3


class ReadingState:
    def __init__(self, device: Device, *, include_stored: bool = True):
        self.device = device
        self.include_stored = include_stored
        self.last_weight = 0.0
        self.run = 0
        self.settled: Measurement | None = None

    def feed(self, data: bytes) -> Measurement | None:
        try:
            frame = decode(data)
        except FrameError:
            return None

        kind = frame["kind"]
        if kind == "status" and frame["power"] == 0:
            return self.settled
        if kind not in ("live", "stored", "extended"):
            return None
        if kind == "stored" and not self.include_stored:
            return None
        weight = frame["weight_kg"]
        if not 0 < weight <= MAX_WEIGHT_KG:
            return None

        if kind == "live" and not frame["stable"]:
            if weight < MIN_WEIGH_IN_KG:
                self.last_weight, self.run = 0.0, 0
            else:
                self.run = self.run + 1 if weight == self.last_weight else 1
                self.last_weight = weight
                if self.run >= SETTLING_RUN:
                    self.settled = Measurement(
                        self.device, weight, None, datetime.now(UTC), "settled"
                    )
            return None

        if weight < MIN_WEIGH_IN_KG:
            return None
        if kind == "stored" and frame["seconds_ago"] > STORED_MAX_AGE_SECONDS:
            return None
        return Measurement(
            self.device,
            weight,
            frame["impedance_ohm"],
            datetime.now(UTC),
            "live_lock" if kind == "live" else kind,
        )
