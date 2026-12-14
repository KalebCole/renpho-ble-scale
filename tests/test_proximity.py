import asyncio
import math
from contextlib import aclosing

import pytest

from renpho_scale import Device, ScaleError, discover, watch_devices
from renpho_scale.proximity import DistanceModel
from renpho_scale.transport import Target


@pytest.mark.parametrize(
    ("rssi", "meters", "bucket"),
    [
        (-49, 10**-0.5, "immediate"),
        (-59, 1, "near"),
        (-68, 10**0.45, "near"),
        (-69, 10**0.5, "far"),
        (-79, 10, "far"),
    ],
)
def test_log_distance_model(rssi, meters, bucket):
    device = DistanceModel().estimate(Device("scale-test", "R-A009", rssi))
    assert device.distance_m_estimate == pytest.approx(meters)
    assert device.proximity == bucket


def test_custom_reference_and_exponent():
    device = DistanceModel(-65, 3).estimate(Device("scale-test", "R-A009", -95))
    assert device.distance_m_estimate == 10
    assert device.proximity == "far"


@pytest.mark.parametrize(("tx_power", "n"), [(math.nan, 2), (-59, 0), (-59, math.inf)])
def test_invalid_calibration_is_rejected(tx_power, n):
    with pytest.raises(ScaleError) as error:
        DistanceModel(tx_power, n)
    assert error.value.code == "invalid_request"


class FakeScanner:
    async def scan(self, timeout, *, selector, first=False):
        assert selector == "R-A009"
        return [Target(Device("scale-test", selector, -65), object())]

    async def advertisements(self, timeout, *, selector):
        assert selector == "R-A009"
        for rssi in (-55, -65, -75):
            yield Target(Device("scale-test", selector, rssi), object())
        await asyncio.sleep(timeout)


def test_discover_and_watch_apply_calibration_to_advertisements():
    scanner = FakeScanner()
    [device] = asyncio.run(discover(device="R-A009", tx_power=-65, transport=scanner))
    assert device.rssi_dbm == -65
    assert device.distance_m_estimate == 1

    async def collect():
        async with aclosing(
            watch_devices(0.03, device="R-A009", tx_power=-65, transport=scanner)
        ) as events:
            return [sample async for sample in events]

    samples = asyncio.run(collect())
    assert [s.rssi_dbm for s in samples] == [-55, -65, -75]
    assert [s.proximity for s in samples] == ["immediate", "near", "far"]
