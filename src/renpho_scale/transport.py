"""Bleak transport. Only the basic start handshake can be written."""

import asyncio
import hashlib
import platform
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
)
from dataclasses import dataclass, field
from typing import Literal, Protocol

from .errors import ScaleError
from .model import Device
from .protocol import NOTIFY_UUID, SERVICE_UUID, WRITE_UUID, Unit, start_frame

CONNECT_TIMEOUT = 20.0
GATT_TIMEOUT = 15.0
SCAN_REFRESH = 60.0
START_INTERVAL = 5.0
WireObserver = Callable[[Literal["rx", "tx"], bytes], None]
MAC_HINT = "Allow Bluetooth for your terminal in System Settings > Privacy & Security."
LINUX_HINT = (
    "Start BlueZ, power on the controller and check Bluetooth group or D-Bus policy."
)


@dataclass(frozen=True, slots=True)
class Target:
    device: Device
    native: object = field(repr=False)


class Transport(Protocol):
    async def scan(
        self, timeout: float, *, selector: str | None = None, first: bool = False
    ) -> list[Target]: ...

    def advertisements(
        self, timeout: float, *, selector: str | None = None
    ) -> AsyncIterator[Target]: ...

    def notifications(
        self, target: Target, *, unit: Unit, trace: WireObserver | None = None
    ) -> AbstractAsyncContextManager[AsyncIterator[bytes]]: ...


def _address_key(address: str) -> str:
    return address.casefold().replace(":", "").replace("-", "")


def _identify(device, advertisement, selector: str | None) -> Target | None:
    name = advertisement.local_name or device.name or ""
    folded = name.casefold()
    service = any(
        uuid.casefold() in ("1a10", SERVICE_UUID)
        for uuid in advertisement.service_uuids
    )
    if not ("r-a009" in folded or folded == "es-26bb-b" or (not name and service)):
        return None
    key = _address_key(device.address)
    opaque_id = "scale-" + hashlib.sha256(key.encode()).hexdigest()[:12]
    if (
        selector
        and selector.casefold() not in (folded, opaque_id)
        and _address_key(selector) != key
    ):
        return None
    # Return model labels rather than arbitrary strings from the advertisements.
    label = "R-A009" if "r-a009" in folded else ("ES-26BB-B" if name else "Renpho 1A10")
    rssi = advertisement.rssi
    return Target(
        Device(opaque_id, label, rssi_dbm=None if rssi == 127 else rssi), device
    )


def _scanner(callback=None, *, repeated: bool = False):
    if sys.platform not in ("darwin", "linux"):
        raise ScaleError(
            "bluetooth_unavailable", "This transport requires macOS or Linux."
        )
    from bleak import BleakScanner

    version = platform.mac_ver()[0].split(".")
    services = (
        [SERVICE_UUID]
        if sys.platform == "darwin"
        and version[:2] in (["12", "0"], ["12", "1"], ["12", "2"])
        else None
    )
    bluez = (
        {"filters": {"DuplicateData": True}}
        if repeated and sys.platform == "linux"
        else {}
    )
    return BleakScanner(callback, service_uuids=services, bluez=bluez)


def _bluetooth_error() -> ScaleError:
    error = ScaleError("bluetooth_unavailable")
    error.hint = MAC_HINT if sys.platform == "darwin" else LINUX_HINT
    return error


async def doctor() -> dict:
    """Check that the OS default Bluetooth adapter can start a scan."""
    from pathlib import Path

    backend = {"darwin": "CoreBluetooth", "linux": "BlueZ"}.get(sys.platform)
    if backend is None:
        raise ScaleError(
            "bluetooth_unavailable", "This transport requires macOS or Linux."
        )
    try:
        async with asyncio.timeout(5):
            async with _scanner():
                pass
    except Exception:  # noqa: BLE001
        raise _bluetooth_error() from None
    adapters = (
        sorted(
            p.name
            for p in Path("/sys/class/bluetooth").glob("hci[0-9]*")
            if p.name[3:].isdigit()
        )
        if sys.platform == "linux"
        else []
    )
    return {
        "bluetooth_available": True,
        "backend": backend,
        "adapter": "system default",
        "linux_controllers": adapters,
        "permissions_hint": MAC_HINT if sys.platform == "darwin" else LINUX_HINT,
    }


class BleakTransport:
    async def scan(
        self, timeout: float, *, selector: str | None = None, first: bool = False
    ) -> list[Target]:
        found: dict[str, Target] = {}
        async with aclosing(self.advertisements(timeout, selector=selector)) as stream:
            async for target in stream:
                if first:
                    return [target]
                found[target.device.id] = target
        return sorted(found.values(), key=lambda target: target.device.id)

    async def advertisements(
        self, timeout: float, *, selector: str | None = None
    ) -> AsyncIterator[Target]:
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        deadline = started_at + timeout
        startup_limit = started_at + 5
        pending: asyncio.Queue[Target] = asyncio.Queue(maxsize=256)

        def detection(device, advertisement):
            target = _identify(device, advertisement, selector)
            if target:
                if pending.full():
                    pending.get_nowait()
                pending.put_nowait(target)

        try:
            async with AsyncExitStack() as stack:
                startup = asyncio.timeout_at(min(deadline, startup_limit))
                try:
                    async with startup:
                        await stack.enter_async_context(
                            _scanner(detection, repeated=True)
                        )
                except TimeoutError:
                    if startup.expired() and deadline <= startup_limit:
                        return
                    raise
                while loop.time() < deadline:
                    try:
                        async with asyncio.timeout_at(deadline):
                            target = await pending.get()
                    except TimeoutError:
                        break
                    yield target
        except ScaleError:
            raise
        except Exception:  # noqa: BLE001
            raise _bluetooth_error() from None

    @asynccontextmanager
    async def notifications(
        self, target: Target, *, unit: Unit, trace: WireObserver | None = None
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        start = start_frame(unit)
        trace_error: Exception | None = None

        def publish(direction, data):
            nonlocal trace_error
            if trace is not None and trace_error is None:
                try:
                    trace(direction, data)
                except Exception as error:  # noqa: BLE001
                    # Deliver observer errors to the session, not the event loop logger.
                    trace_error = error
                    queue.put_nowait(None)

        def receive(_characteristic, data):
            packet = bytes(data)
            publish("rx", packet)
            queue.put_nowait(packet)

        def disconnected(_client):
            queue.put_nowait(None)

        from bleak import BleakClient

        client = BleakClient(
            target.native,
            disconnected_callback=disconnected,
            services=[SERVICE_UUID],
            timeout=CONNECT_TIMEOUT,
        )

        async def send_start():
            publish("tx", start)
            if trace_error is None:
                await client.write_gatt_char(write, start, response=response)

        try:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    await client.connect()
                async with asyncio.timeout(GATT_TIMEOUT):
                    service = client.services.get_service(SERVICE_UUID)
                    notify = (
                        service.get_characteristic(NOTIFY_UUID) if service else None
                    )
                    write = service.get_characteristic(WRITE_UUID) if service else None
                    if notify is None or write is None:
                        raise ScaleError("unsupported_gatt")
                    response = "write-without-response" not in write.properties
                    if response and "write" not in write.properties:
                        raise ScaleError("unsupported_gatt")
                    await client.start_notify(notify, receive)
                    await send_start()
            except ScaleError:
                raise
            except Exception:  # noqa: BLE001
                raise ScaleError("session_failed") from None

            async def packets() -> AsyncIterator[bytes]:
                loop = asyncio.get_running_loop()
                next_start = loop.time() + START_INTERVAL
                while client.is_connected or not queue.empty():
                    # Drain a final that was already queued before honoring disconnect.
                    if not queue.empty():
                        item = queue.get_nowait()
                    elif loop.time() >= next_start:
                        try:
                            async with asyncio.timeout(GATT_TIMEOUT):
                                await send_start()
                        except Exception:  # noqa: BLE001
                            if client.is_connected:
                                raise ScaleError("session_failed") from None
                        next_start = loop.time() + START_INTERVAL
                        continue
                    else:
                        try:
                            item = await asyncio.wait_for(
                                queue.get(), next_start - loop.time()
                            )
                        except TimeoutError:
                            continue
                    if trace_error is not None:
                        raise trace_error
                    if item is None:
                        break
                    yield item

            async with aclosing(packets()) as stream:
                yield stream
        finally:
            if client.is_connected:
                try:
                    async with asyncio.timeout(5):
                        await client.disconnect()
                except Exception:  # noqa: BLE001
                    raise ScaleError("session_failed") from None
        if trace_error is not None:
            raise trace_error
