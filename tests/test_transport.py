import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import bleak
import pytest
from conftest import FRAMES

from renpho_scale import Device, ScaleError, history, measure, watch_devices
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
    advertisement = SimpleNamespace(local_name=name, service_uuids=services, rssi=-61)
    result = _identify(device, advertisement, selector)
    if label is None:
        assert result is None
    else:
        assert result.device.name == label
        assert result.device.rssi_dbm == -61
        assert result.device.id.startswith("scale-")
        assert "native-hidden" not in repr(result)
        assert _identify(device, advertisement, result.device.id) == result


@pytest.mark.parametrize(
    ("properties", "response", "unit", "start"),
    [
        (["write-without-response", "write"], False, "lb", "start_lb"),
        (["write"], True, "kg", "start_kg"),
    ],
)
@pytest.mark.parametrize("operation", ["measure", "history"])
def test_bleak_transport_only_sends_start_and_resends(
    monkeypatch, properties, response, unit, start, operation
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
                if operation == "history":
                    self.listener(notify, bytearray(FRAMES["history_status"]))
                self.listener(notify, bytearray(FRAMES["stored"]))
            elif operation == "history":
                self.listener(notify, bytearray(FRAMES["stored_recent"]))
            else:
                self.listener(notify, bytearray(FRAMES["locked_alt"]))
                self.listener(notify, bytearray(b"after-lock"))

        async def disconnect(self):
            calls.append("disconnect")
            self.is_connected = False

    class Transport(BleakTransport):
        async def scan(self, timeout, *, selector=None, first=False):
            return [target]

    monkeypatch.setattr(bleak, "BleakClient", Client)
    monkeypatch.setattr(module, "START_INTERVAL", 0.01)
    frames = []
    if operation == "history":
        records = asyncio.run(history(timeout=1, unit=unit, transport=Transport()))
        assert len(records) == 2
    else:
        reading = asyncio.run(
            measure(timeout=1, unit=unit, transport=Transport(), on_frame=frames.append)
        )
    expected = (FRAMES[start], response)
    assert calls == ["connect", "subscribe", expected, expected, "disconnect"]
    if operation == "history":
        return
    assert reading.weight_kg == 35.94
    assert [(event.direction, event.hex) for event in frames] == [
        ("tx", FRAMES[start].hex()),
        ("rx", FRAMES["stored"].hex()),
        ("tx", FRAMES[start].hex()),
        ("rx", FRAMES["locked_alt"].hex()),
        ("rx", b"after-lock".hex()),
    ]
    assert [event.elapsed_ms for event in frames] == sorted(
        event.elapsed_ms for event in frames
    )


def test_doctor_translates_backend_errors(monkeypatch):
    from renpho_scale import transport

    def inaccessible():
        raise OSError("private diagnostic")

    monkeypatch.setattr(transport, "_scanner", inaccessible)
    with pytest.raises(ScaleError) as error:
        asyncio.run(transport.doctor())
    assert error.value.code == "bluetooth_unavailable"
    assert "private diagnostic" not in str(error.value)


@pytest.mark.parametrize("first", [True, False])
def test_bleak_scan_keeps_first_match_or_latest_rssi_sample(monkeypatch, first):
    from renpho_scale import transport

    closed = []

    @asynccontextmanager
    async def scanner(callback, *, repeated):
        assert repeated is True
        device = SimpleNamespace(name=None, address="synthetic-native")
        for rssi in (-60, -74):
            callback(
                device,
                SimpleNamespace(local_name="R-A009", service_uuids=[], rssi=rssi),
            )
        try:
            yield
        finally:
            closed.append(True)

    monkeypatch.setattr(transport, "_scanner", scanner)
    [target] = asyncio.run(BleakTransport().scan(0.01, first=first))
    assert target.device.rssi_dbm == (-60 if first else -74)
    assert closed == [True]


@pytest.mark.parametrize(("startup_delay", "expected_samples"), [(0.2, 1), (0.65, 0)])
def test_watch_devices_deadline_includes_scanner_startup(
    monkeypatch, startup_delay, expected_samples
):
    from renpho_scale import transport

    closed = []

    @asynccontextmanager
    async def scanner(callback, *, repeated):
        try:
            await asyncio.sleep(startup_delay)
            device = SimpleNamespace(name=None, address="synthetic-native")
            sample = SimpleNamespace(local_name="R-A009", service_uuids=[], rssi=-60)
            callback(device, sample)
            yield
        finally:
            closed.append(True)

    async def collect():
        return [sample async for sample in watch_devices(0.4)]

    async def with_watchdog():
        # Leave room for scheduler jitter without allowing a fresh scan budget
        # after either slow startup.
        return await asyncio.wait_for(collect(), timeout=0.52)

    monkeypatch.setattr(transport, "_scanner", scanner)
    samples = asyncio.run(with_watchdog())
    assert len(samples) == expected_samples
    assert closed == [True]
