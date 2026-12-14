import asyncio
from types import SimpleNamespace

import bleak
import pytest
from conftest import FRAMES

from renpho_scale import Device, ScaleError, measure
from renpho_scale.protocol import NOTIFY_UUID, SERVICE_UUID, WRITE_UUID
from renpho_scale.transport import BleakTransport, Target, _identify


@pytest.mark.parametrize(
    ("name", "services", "selector", "label"),
    [
        ("R-A009", [], None, "R-A009"),
        ("ES-26bb-B", [], "es-26BB-b", "ES-26BB-B"),
        ("", [SERVICE_UUID], None, "Renpho 1A10"),
        ("Other", [SERVICE_UUID], None, None),
        ("", [], None, None),
        ("R-A009", [], "scale-not-found", None),
        ("R-A009", [], "native-hidden", "R-A009"),
    ],
)
def test_advertisement_filter_and_privacy(name, services, selector, label):
    device = SimpleNamespace(name=None, address="native-hidden")
    advertisement = SimpleNamespace(local_name=name, service_uuids=services)
    result = _identify(device, advertisement, selector)
    if label is None:
        assert result is None
    else:
        assert result.device.name == label
        assert result.device.id.startswith("scale-")
        assert "native-hidden" not in repr(result)
        assert _identify(device, advertisement, result.device.id) == result


@pytest.mark.parametrize(
    ("properties", "response"),
    [
        (["write-without-response", "write"], False),
        (["write"], True),
    ],
)
def test_bleak_transport_only_sends_start_and_resends(
    monkeypatch, properties, response
):
    from renpho_scale import transport as module

    target = Target(Device("scale-test", "R-A009"), object())
    calls = []
    notify = object()
    write = SimpleNamespace(properties=properties)

    class Client:
        is_connected = False
        writes = 0

        def __init__(self, device, *, disconnected_callback, services, timeout):
            assert device is target.native
            assert services == [SERVICE_UUID]
            assert timeout == 20
            self.services = self

        async def connect(self):
            self.is_connected = True
            calls.append("connect")

        def get_service(self, uuid):
            assert uuid == SERVICE_UUID
            return self

        def get_characteristic(self, uuid):
            return {NOTIFY_UUID: notify, WRITE_UUID: write}[uuid]

        async def start_notify(self, characteristic, listener):
            assert characteristic is notify
            self.listener = listener
            calls.append("subscribe")

        async def write_gatt_char(self, characteristic, data, *, response):
            assert characteristic is write
            calls.append((data, response))
            self.writes += 1
            if self.writes == 1:
                self.listener(notify, bytearray(FRAMES["stored"]))
            else:
                self.listener(notify, bytearray(FRAMES["locked_alt"]))

        async def disconnect(self):
            calls.append("disconnect")
            self.is_connected = False

    class Transport(BleakTransport):
        async def scan(self, timeout, *, selector=None, first=False):
            return [target]

    monkeypatch.setattr(bleak, "BleakClient", Client)
    monkeypatch.setattr(module, "START_INTERVAL", 0.01)
    reading = asyncio.run(measure(timeout=1, transport=Transport()))
    expected = (FRAMES["start_kg"], response)
    assert calls == ["connect", "subscribe", expected, expected, "disconnect"]
    assert reading.weight_kg == 35.94


def test_doctor_translates_backend_errors(monkeypatch):
    from renpho_scale import transport

    def inaccessible():
        raise OSError("private diagnostic")

    monkeypatch.setattr(transport, "_scanner", inaccessible)
    with pytest.raises(ScaleError) as error:
        asyncio.run(transport.doctor())
    assert error.value.code == "bluetooth_unavailable"
    assert "private diagnostic" not in str(error.value)
