#!/usr/bin/env python3
"""
Renpho R-A009 Mini Smart Body Fat Scale — BLE Weight Listener

Captures weight measurements from a Renpho R-A009 scale via BLE on macOS.
Uses bleak for BLE communication (CoreBluetooth backend).

Protocol: ES-26BB / ESCS20M variant (55 AA framing over service 0x1A10)
  Based on openScale RenphoES26BBHandler.kt and ESCS20MHandler.kt

  Packet format: [55 AA] [cmd] [sub] [payload_len] [payload...] [checksum]
  Checksum: sum(all preceding bytes) & 0xFF

  Commands (Scale -> App):
    0x10 = Generic op callback (byte[5]: 0x01=success, 0x00=fail)
    0x11 = Control/status (payload[0]: 0x01=measuring, 0x00=done)
           Also carries: unit, precision, offline count, battery
    0x14 = LIVE weight measurement
           payload[0]: type (0x00=unstable, 0x01/0x11=final/stable)
           payload[1:3] or [1:5]: weight BE / 100 -> kg
           payload[-2:]: impedance BE uint16
    0x15 = Stored/offline measurement
           payload[0:4]: weight BE uint32 / 100 -> kg
           payload[4:6]: impedance BE uint16
           payload[6:10]: seconds ago BE uint32

  Commands (App -> Scale):
    0x90 = START MEASUREMENT: 55 AA 90 00 04 01 00 00 00 94
    0x95 = ACK stored measurement: 55 AA 95 00 01 01 96

  Also supports legacy QN protocol (service 0xFFE0, no 55 AA framing)
  for older Renpho ES-26R / FitIndex models.

Usage:
    python3 scripts/renpho_ble_listener.py discover
    python3 scripts/renpho_ble_listener.py listen --mac <UUID> [--timeout 120]
"""

import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import signal
import struct
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from bleak import BleakClient, BleakScanner

# Default console logging (overridden in watch mode with file handler)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("renpho-ble")

# Constants
KG_TO_LBS = 2.20462
SCALE_EPOCH_OFFSET = 946684800  # 2000-01-01 UTC
DATA_DIR = Path(__file__).resolve().parent / "data" / "weight"

# ── 55 AA protocol commands (ES-26BB / ESCS20M / R-A009) ──
CMD_CALLBACK = 0x10  # Generic op callback
CMD_CONTROL = 0x11   # Control/status (measuring/done)
CMD_LIVE = 0x14      # Live weight measurement
CMD_STORED = 0x15    # Stored/offline measurement
CMD_START = 0x90     # Start measurement (App -> Scale)
CMD_ACK_STORED = 0x95  # ACK stored data (App -> Scale)

# Pre-built commands (checksum = sum of all preceding bytes & 0xFF)
START_CMD = bytes([0x55, 0xAA, 0x90, 0x00, 0x04, 0x01, 0x00, 0x00, 0x00, 0x94])
ACK_STORED_CMD = bytes([0x55, 0xAA, 0x95, 0x00, 0x01, 0x01, 0x96])

# Legacy QN protocol packet IDs (no 55 AA framing, service 0xFFE0)
LEGACY_PACKET_WEIGHT = 0x10
LEGACY_PACKET_FIRST = 0x12
LEGACY_PACKET_SECOND = 0x14
LEGACY_INIT = bytes([0x13, 0x09, 0x15, 0x01, 0x10, 0x00, 0x00, 0x00, 0x42])
LEGACY_STOP = bytes([0x1F, 0x05, 0x15, 0x10, 0x49])


class CaptureError(Exception):
    """Raised when a capture session fails (timeout, no data, no characteristic)."""
    pass


# Resend START every N seconds to keep measurement mode active
START_RESEND_INTERVAL = 5.0


def make_long_uuid(short: str) -> str:
    return f"0000{short}-0000-1000-8000-00805f9b34fb"


SERVICE_PROFILES = [
    {
        "name": "R-A009 / ES-26BB (1a10)",
        "service": make_long_uuid("1a10"),
        "notify": make_long_uuid("2a10"),
        "write": make_long_uuid("2a11"),
        "protocol": "55aa",
    },
    {
        "name": "QN-Scale classic (ffe0)",
        "service": make_long_uuid("ffe0"),
        "notify": make_long_uuid("ffe1"),
        "write": make_long_uuid("ffe3"),
        "protocol": "legacy",
    },
]


# ── Checksum & packet building ──

def checksum_55aa(data: bytes) -> int:
    """Additive checksum: sum(all bytes) & 0xFF."""
    return sum(data) & 0xFF


def build_55aa_packet(cmd: int, sub: int, payload: bytes) -> bytes:
    """Build a 55 AA framed packet with additive checksum."""
    header = bytes([0x55, 0xAA, cmd, sub, len(payload)])
    pkt = header + payload
    cs = sum(pkt) & 0xFF
    return pkt + bytes([cs])


def parse_55aa_packet(data: bytes) -> dict | None:
    """Parse a 55 AA framed packet. Returns dict with cmd, sub, payload, or None."""
    if len(data) < 6 or data[0] != 0x55 or data[1] != 0xAA:
        return None
    cmd = data[2]
    sub = data[3]
    payload_len = data[4]
    if len(data) < 5 + payload_len + 1:
        return None
    payload = data[5 : 5 + payload_len]
    checksum = data[5 + payload_len]
    expected = sum(data[: 5 + payload_len]) & 0xFF
    if checksum != expected:
        log.debug(f"Checksum mismatch: got 0x{checksum:02x}, expected 0x{expected:02x}")
    return {"cmd": cmd, "sub": sub, "payload": payload, "checksum": checksum, "raw": data}


# ── Payload parsers ──

def parse_live_weight(payload: bytes) -> dict | None:
    """Parse a 0x14 live weight payload.

    Variable length:
      3 bytes:  [type] [weight_hi] [weight_lo]
      5 bytes:  [type] [w3] [w2] [w1] [w0]  (uint32)
      7 bytes:  [type] [w3] [w2] [w1] [w0] [imp_hi] [imp_lo]
      Other:    try uint16 at [1:3], impedance at [-2:]
    """
    if len(payload) < 3:
        return None

    ptype = payload[0]
    # final = type is 0x01 or 0x11 (stable reading)
    is_final = ptype in (0x01, 0x11)

    # Extract weight — try uint32 if payload is long enough, else uint16
    if len(payload) >= 5:
        weight_raw = struct.unpack(">I", payload[1:5])[0]
    else:
        weight_raw = struct.unpack(">H", payload[1:3])[0]

    weight_kg = weight_raw / 100.0
    if weight_kg <= 0 or weight_kg > 300:
        return None

    # Extract impedance if present (last 2 bytes after weight)
    impedance = 0
    if len(payload) >= 7:
        impedance = struct.unpack(">H", payload[5:7])[0]
    elif len(payload) >= 5 and len(payload) < 7:
        # 5 bytes = type + uint32 weight, no impedance
        pass

    return {
        "weight_kg": weight_kg,
        "weight_lbs": round(weight_kg * KG_TO_LBS, 1),
        "impedance": impedance,
        "is_final": is_final,
        "type": ptype,
    }


def parse_stored_weight(payload: bytes) -> dict | None:
    """Parse a 0x15 stored/offline weight payload.

    Layout (from RenphoES26BBHandler):
      payload[0:4]  = weight uint32 BE / 100 -> kg
      payload[4:6]  = impedance uint16 BE
      payload[6:10] = seconds ago uint32 BE

    Also handles the legacy 12-byte layout from earlier attempts:
      payload[0:2]  = flags (00 00)
      payload[2:4]  = weight uint16 BE / 100
      payload[4:6]  = impedance1
      payload[6:8]  = counter
      payload[8:10] = impedance2
    """
    if len(payload) < 6:
        return None

    # Try the standard layout first (weight as uint32 at offset 0)
    if len(payload) >= 10:
        weight_raw = struct.unpack(">I", payload[0:4])[0]
        weight_kg = weight_raw / 100.0
        impedance = struct.unpack(">H", payload[4:6])[0]
        seconds_ago = struct.unpack(">I", payload[6:10])[0]

        if 10 < weight_kg < 300:
            measured_at = datetime.now() - timedelta(seconds=seconds_ago)
            return {
                "weight_kg": weight_kg,
                "weight_lbs": round(weight_kg * KG_TO_LBS, 1),
                "impedance": impedance,
                "seconds_ago": seconds_ago,
                "measured_at": measured_at.strftime("%Y-%m-%d %H:%M"),
            }

    # Fallback: legacy 12-byte layout (flags + uint16 weight + counter)
    if len(payload) >= 12:
        weight_raw = (payload[2] << 8) | payload[3]
        weight_kg = weight_raw / 100.0
        impedance1 = (payload[4] << 8) | payload[5]
        counter = (payload[6] << 8) | payload[7]
        impedance2 = (payload[8] << 8) | payload[9]

        if 10 < weight_kg < 300:
            return {
                "weight_kg": weight_kg,
                "weight_lbs": round(weight_kg * KG_TO_LBS, 1),
                "impedance": impedance1,
                "seconds_ago": 0,
                "measured_at": f"counter={counter}",
                "counter": counter,
                "impedance2": impedance2,
            }

    # Last resort: try uint16 at offset 0
    weight_raw = struct.unpack(">H", payload[0:2])[0]
    weight_kg = weight_raw / 100.0
    impedance = struct.unpack(">H", payload[2:4])[0] if len(payload) >= 4 else 0
    if 10 < weight_kg < 300:
        return {
            "weight_kg": weight_kg,
            "weight_lbs": round(weight_kg * KG_TO_LBS, 1),
            "impedance": impedance,
            "seconds_ago": 0,
            "measured_at": "unknown",
        }

    return None


# ── Legacy QN protocol helpers ──

def build_legacy_timestamp() -> bytes:
    now_unix = int(time.time())
    scale_ts = now_unix - SCALE_EPOCH_OFFSET
    ts_bytes = struct.pack(">I", scale_ts)
    return bytes([0x20, 0x08, 0x15]) + ts_bytes + bytes([0x00])


# ── File I/O ──

def save_measurement(weight_kg: float, weight_lbs: float, source_note: str = "",
                     impedance: int = 0) -> Path:
    now = datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M:%S")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    filepath = DATA_DIR / f"{date_str}.json"

    measurement = {
        "date": date_str,
        "time": time_str,
        "weight_kg": round(weight_kg, 2),
        "weight_lbs": round(weight_lbs, 1),
        "source": "renpho-ble",
    }
    if impedance > 0:
        measurement["impedance"] = impedance
    if source_note:
        measurement["note"] = source_note

    if filepath.exists():
        with open(filepath) as f:
            existing = json.load(f)
        if isinstance(existing, dict) and "measurements" not in existing:
            existing = {"measurements": [existing]}
        elif not isinstance(existing, dict):
            existing = {"measurements": []}

        # Deduplicate: skip if last measurement is within ±0.2 kg and <5 min old
        measurements = existing.get("measurements", [])
        if measurements:
            last = measurements[-1]
            try:
                last_time = datetime.strptime(f"{last['date']} {last['time']}", "%Y-%m-%d %H:%M:%S")
                time_diff = (now - last_time).total_seconds()
                weight_diff = abs(last["weight_kg"] - round(weight_kg, 2))
                if time_diff < 300 and weight_diff < 0.2:
                    log.info(
                        f"Duplicate detected: {round(weight_kg, 2)} kg vs last {last['weight_kg']} kg "
                        f"({time_diff:.0f}s ago, Δ{weight_diff:.2f} kg). Skipping."
                    )
                    return filepath
            except (KeyError, ValueError):
                pass  # Malformed last entry — save anyway

        existing.setdefault("measurements", []).append(measurement)
    else:
        existing = {"measurements": [measurement]}

    with open(filepath, "w") as f:
        json.dump(existing, f, indent=2)

    log.info(f"Saved measurement to {filepath}")
    return filepath


# ── Device discovery ──

async def discover_devices(timeout: float = 10.0) -> None:
    log.info(f"Scanning for BLE devices ({timeout}s)...")
    devices = await BleakScanner.discover(timeout=timeout)
    if not devices:
        log.warning("No BLE devices found. Is Bluetooth on?")
        return

    print(f"\n{'='*60}")
    print(f"Found {len(devices)} BLE device(s):")
    print(f"{'='*60}")
    for d in sorted(devices, key=lambda x: x.name or "zzz"):
        name = d.name or "(unknown)"
        print(f"  Name: {name:<30}  UUID: {d.address}")
    print(f"{'='*60}")
    print("\nLook for 'R-A009', 'QN-Scale', or similar Renpho name.")


# ── Main listener ──

async def listen_for_weight(mac: str, timeout: float = 120.0) -> None:
    """Connect to the Renpho scale and listen for weight data."""
    log.info(f"Waiting for scale {mac} to become available...")

    # State
    live_weights: list[dict] = []
    stored_weights: list[dict] = []
    final_weight: dict | None = None
    measurement_done = asyncio.Event()
    write_char_uuid: str | None = None
    detected_protocol: str | None = None
    packet_count = 0
    start_sent_count = 0

    async def send_start_cmd(client: BleakClient) -> None:
        """Send the START MEASUREMENT command (0x90)."""
        nonlocal start_sent_count
        if not write_char_uuid:
            return
        try:
            await client.write_gatt_char(write_char_uuid, START_CMD, response=True)
            start_sent_count += 1
            log.info(f"Sent START_CMD (0x90) #{start_sent_count}: {START_CMD.hex()}")
        except Exception as e:
            log.error(f"START_CMD write failed: {e}")

    async def send_ack_stored(client: BleakClient) -> None:
        """Send ACK for stored measurement (0x95) to clear it from scale memory."""
        if not write_char_uuid:
            return
        try:
            await client.write_gatt_char(write_char_uuid, ACK_STORED_CMD)
            log.debug(f"Sent ACK_STORED (0x95): {ACK_STORED_CMD.hex()}")
        except Exception as e:
            log.error(f"ACK_STORED write failed: {e}")

    async def handle_notification(client: BleakClient, char_uuid, data: bytearray) -> None:
        nonlocal final_weight, detected_protocol, packet_count

        raw = bytes(data)
        packet_count += 1
        log.debug(f"[{char_uuid}] raw({len(raw)}): {raw.hex()}")

        # ── 55 AA framed protocol (R-A009 / ES-26BB / ESCS20M) ──
        pkt = parse_55aa_packet(raw)
        if pkt:
            detected_protocol = "55aa"
            cmd = pkt["cmd"]
            payload = pkt["payload"]

            if cmd == CMD_CALLBACK:
                # Generic op callback
                success = payload[0] == 0x01 if len(payload) > 0 else False
                log.info(f"Callback: {'OK' if success else 'FAIL'} | hex={raw.hex()}")

            elif cmd == CMD_CONTROL:
                # Control/status packet
                is_measuring = payload[0] == 0x01 if len(payload) > 0 else False
                extra = ""
                if len(payload) >= 5:
                    unit = payload[1]
                    precision = payload[2]
                    offline_count = payload[3]
                    battery = payload[4]
                    extra = f" unit={unit} prec={precision} offline={offline_count} batt={battery}%"
                log.info(
                    f"Control: {'MEASURING' if is_measuring else 'DONE'}{extra}"
                    f" | hex={raw.hex()}"
                )

                if not is_measuring and (live_weights or final_weight):
                    log.info("Scale reports measurement complete.")
                    measurement_done.set()

            elif cmd == CMD_LIVE:
                # LIVE weight measurement
                meas = parse_live_weight(payload)
                if meas:
                    w = meas["weight_kg"]
                    w_lbs = meas["weight_lbs"]
                    imp = meas["impedance"]

                    if meas["is_final"]:
                        final_weight = meas
                        log.info(
                            f"FINAL: {w:.2f} kg / {w_lbs:.1f} lbs"
                            f" | imp={imp} type=0x{meas['type']:02x}"
                            f" | hex={raw.hex()}"
                        )
                    else:
                        live_weights.append(meas)
                        log.info(
                            f"Live: {w:.2f} kg / {w_lbs:.1f} lbs"
                            f" | imp={imp} type=0x{meas['type']:02x}"
                            f" | hex={raw.hex()}"
                        )
                else:
                    log.info(f"Live (0x14) unparseable: {raw.hex()}")

            elif cmd == CMD_STORED:
                # Stored/offline measurement
                meas = parse_stored_weight(payload)
                if meas:
                    w = meas["weight_kg"]
                    w_lbs = meas["weight_lbs"]
                    imp = meas["impedance"]
                    when = meas["measured_at"]
                    stored_weights.append(meas)
                    log.info(
                        f"Stored: {w:.2f} kg / {w_lbs:.1f} lbs"
                        f" | imp={imp} when={when}"
                        f" | hex={raw.hex()}"
                    )
                    # ACK the stored measurement so scale clears it
                    await send_ack_stored(client)
                else:
                    log.info(f"Stored (0x15) unparseable: {raw.hex()}")

            else:
                log.info(f"Unknown 55AA cmd=0x{cmd:02x}: {raw.hex()}")
            return

        # ── Legacy QN protocol (no 55 AA framing) ──
        if len(raw) < 2:
            log.debug(f"Short packet: {raw.hex()}")
            return

        packet_id = raw[0]

        if packet_id == LEGACY_PACKET_FIRST:
            detected_protocol = "legacy"
            log.info("Legacy handshake 1/2: 0x12 -- sending init")
            if write_char_uuid:
                try:
                    await client.write_gatt_char(write_char_uuid, LEGACY_INIT)
                    log.info(f"   Sent: {LEGACY_INIT.hex()}")
                except Exception as e:
                    log.error(f"   Init write failed: {e}")

        elif packet_id == LEGACY_PACKET_SECOND:
            log.info("Legacy handshake 2/2: 0x14 -- sending timestamp")
            if write_char_uuid:
                try:
                    ts = build_legacy_timestamp()
                    await client.write_gatt_char(write_char_uuid, ts)
                    log.info(f"   Sent: {ts.hex()}")
                except Exception as e:
                    log.error(f"   Timestamp write failed: {e}")

        elif packet_id == LEGACY_PACKET_WEIGHT:
            if len(raw) >= 6:
                weight_kg = ((raw[3] << 8) + raw[4]) / 100.0
                weight_lbs = round(weight_kg * KG_TO_LBS, 1)
                is_final = raw[5] == 1

                if is_final:
                    final_weight = {
                        "weight_kg": weight_kg,
                        "weight_lbs": weight_lbs,
                        "impedance": 0,
                        "is_final": True,
                        "type": 0x01,
                    }
                    log.info(f"FINAL (legacy): {weight_kg:.2f} kg / {weight_lbs:.1f} lbs")
                    if write_char_uuid:
                        try:
                            await client.write_gatt_char(write_char_uuid, LEGACY_STOP)
                        except Exception:
                            pass
                    measurement_done.set()
                else:
                    live_weights.append({
                        "weight_kg": weight_kg,
                        "weight_lbs": weight_lbs,
                        "impedance": 0,
                        "is_final": False,
                        "type": 0x00,
                    })
                    log.info(f"Live (legacy): {weight_kg:.2f} kg / {weight_lbs:.1f} lbs")
        else:
            log.info(f"Unknown packet 0x{packet_id:02x}: {raw.hex()}")

    # ── Scan for device ──
    device = None
    scan_start = asyncio.get_event_loop().time()

    while device is None:
        elapsed = asyncio.get_event_loop().time() - scan_start
        if elapsed > timeout:
            log.error(f"Timeout after {timeout}s waiting for scale.")
            raise CaptureError(f"Timeout after {timeout}s waiting for scale")

        remaining = timeout - elapsed
        scan_time = min(5.0, remaining)
        log.info(f"Scanning... ({elapsed:.0f}s elapsed, {remaining:.0f}s remaining)")

        devices = await BleakScanner.discover(timeout=scan_time)
        for d in devices:
            if d.address.upper() == mac.upper() or (d.name and mac.lower() in d.name.lower()):
                device = d
                break

        if device is None:
            await asyncio.sleep(0.5)

    log.info(f"Found scale: {device.name} ({device.address})")
    log.info("Connecting...")

    try:
        async with BleakClient(device, timeout=20.0) as client:
            log.info("Connected!")

            # Find service profile
            notify_uuid = None
            profile_name = None
            profile_protocol = None

            for profile in SERVICE_PROFILES:
                for service in client.services:
                    if service.uuid.lower() == profile["service"].lower():
                        char_uuids = [c.uuid.lower() for c in service.characteristics]
                        if profile["notify"].lower() in char_uuids and profile["write"].lower() in char_uuids:
                            notify_uuid = profile["notify"]
                            write_char_uuid = profile["write"]
                            profile_name = profile["name"]
                            profile_protocol = profile["protocol"]
                            break
                if notify_uuid:
                    break

            if not notify_uuid:
                log.warning("No known service profile matched. Enumerating all chars...")
                for service in client.services:
                    log.info(f"Service: {service.uuid}")
                    for char in service.characteristics:
                        props = ", ".join(char.properties)
                        log.info(f"  Char: {char.uuid} | {props}")
                        if "notify" in char.properties and notify_uuid is None:
                            notify_uuid = char.uuid
                        if "write" in char.properties and write_char_uuid is None:
                            write_char_uuid = char.uuid
            else:
                log.info(f"Using profile: {profile_name} (protocol={profile_protocol})")

            log.info(f"  Notify: {notify_uuid}")
            log.info(f"  Write:  {write_char_uuid}")

            if not notify_uuid:
                log.error("No notifiable characteristic found.")
                raise CaptureError("No notifiable characteristic found")

            # Subscribe to primary notify characteristic
            await client.start_notify(
                notify_uuid,
                lambda sender, data: asyncio.ensure_future(
                    handle_notification(client, str(sender), data)
                ),
            )
            log.info("Subscribed to notifications.")

            # Also subscribe to additional notifiable chars
            extra_notify_count = 0
            for service in client.services:
                for char in service.characteristics:
                    if "notify" in char.properties and char.uuid.lower() != notify_uuid.lower():
                        try:
                            await client.start_notify(
                                char.uuid,
                                lambda sender, data, cuuid=char.uuid: asyncio.ensure_future(
                                    handle_notification(client, cuuid, data)
                                ),
                            )
                            extra_notify_count += 1
                            log.info(f"Also subscribed to: {char.uuid}")
                        except Exception as e:
                            log.debug(f"Could not subscribe to {char.uuid}: {e}")

            # ── Send START command immediately for 55 AA protocol ──
            if profile_protocol == "55aa" and write_char_uuid:
                log.info("Sending START_CMD to initiate measurement mode...")
                await send_start_cmd(client)

            log.info(
                f"STEP ON THE SCALE NOW! Listening for data..."
                f" (notify chars: {1 + extra_notify_count})"
            )

            # ── Main loop: wait for data, resend START periodically ──
            listen_start = asyncio.get_event_loop().time()
            last_start_time = listen_start
            prev_packet_count = 0
            silence_seconds = 0

            while not measurement_done.is_set():
                await asyncio.sleep(1)
                now = asyncio.get_event_loop().time()
                elapsed = now - listen_start

                if elapsed > timeout:
                    log.info("Timeout reached.")
                    break

                # Resend START periodically if no live data yet (keeps scale in measurement mode)
                if (profile_protocol == "55aa"
                    and not final_weight
                    and not live_weights
                    and now - last_start_time >= START_RESEND_INTERVAL):
                    await send_start_cmd(client)
                    last_start_time = now

                # Detect when data flow stops (5s of silence after receiving some data)
                if packet_count > 0 and packet_count == prev_packet_count:
                    silence_seconds += 1
                    if silence_seconds >= 5 and (live_weights or final_weight or stored_weights):
                        log.info("No new data for 5s -- capture complete.")
                        break
                else:
                    silence_seconds = 0
                prev_packet_count = packet_count

    except Exception as e:
        log.error(f"Connection error: {e}")
        if not live_weights and not final_weight and not stored_weights:
            raise CaptureError(f"Connection error with no data: {e}") from e

    # ── Results ──
    print(f"\n{'='*60}")
    print(f"  Capture Summary")
    print(f"{'='*60}")
    print(f"  Protocol: {detected_protocol or 'unknown'}")
    print(f"  Total packets: {packet_count}")
    print(f"  START commands sent: {start_sent_count}")

    if stored_weights:
        print(f"\n  Stored measurements ({len(stored_weights)}):")
        for m in stored_weights:
            when = m.get("measured_at", "?")
            print(f"     {m['weight_kg']:.2f} kg / {m['weight_lbs']:.1f} lbs"
                  f"  (imp: {m['impedance']}, when: {when})")

    if live_weights:
        print(f"\n  Live weights ({len(live_weights)}):")
        for m in live_weights:
            print(f"     {m['weight_kg']:.2f} kg / {m['weight_lbs']:.1f} lbs"
                  f"  (imp: {m['impedance']})")

    if final_weight:
        print(f"\n  Final stable reading:")
        print(f"     {final_weight['weight_kg']:.2f} kg / {final_weight['weight_lbs']:.1f} lbs"
              f"  (imp: {final_weight['impedance']})")

    # Determine best result
    result_kg = None
    result_imp = 0
    source_note = ""

    if final_weight:
        result_kg = final_weight["weight_kg"]
        result_imp = final_weight["impedance"]
        source_note = "final stable reading"
    elif live_weights:
        recent = live_weights[-3:]
        result_kg = sum(m["weight_kg"] for m in recent) / len(recent)
        result_imp = recent[-1]["impedance"]
        source_note = f"avg of last {len(recent)} live readings"
    elif stored_weights:
        # Most recent stored = smallest seconds_ago (or lowest counter)
        most_recent = min(stored_weights, key=lambda m: m.get("seconds_ago", m.get("counter", 0)))
        result_kg = most_recent["weight_kg"]
        result_imp = most_recent["impedance"]
        source_note = f"most recent stored ({most_recent.get('measured_at', '?')})"

    if result_kg:
        result_lbs = round(result_kg * KG_TO_LBS, 1)
        print(f"\n  RESULT: {result_kg:.2f} kg / {result_lbs:.1f} lbs")
        if source_note:
            print(f"     ({source_note})")
        print(f"{'='*60}\n")
        save_measurement(result_kg, result_lbs, source_note, result_imp)

        result = {
            "weight_kg": round(result_kg, 2),
            "weight_lbs": result_lbs,
            "source": source_note,
            "impedance": result_imp,
            "stored_count": len(stored_weights),
            "live_count": len(live_weights),
            "has_final": final_weight is not None,
            "protocol": detected_protocol or "unknown",
        }
        print(json.dumps(result))
    else:
        print(f"\n  No weight data captured.")
        print(f"{'='*60}\n")
        raise CaptureError("No weight data captured")


def load_mac_from_config() -> str | None:
    env_mac = os.environ.get("RENPHO_SCALE_MAC")
    if env_mac:
        return env_mac
    config_path = DATA_DIR / "config.json"
    if config_path.exists():
        try:
            with open(config_path) as f:
                config = json.load(f)
            return config.get("mac") or config.get("uuid")
        except (json.JSONDecodeError, KeyError):
            pass
    return None


# ── Watch mode (persistent daemon) ──

async def watch_mode(mac: str, start_hour: int = 5, end_hour: int = 10,
                     capture_timeout: float = 120.0, debug: bool = False) -> None:
    """Persistent BLE watcher that runs from start_hour to end_hour.

    Passively scans for the scale's BLE advertisement. When detected,
    connects and captures weight data using the existing listen_for_weight flow.
    After capture (or timeout), resumes scanning. Exits cleanly when the
    time window closes.

    This is NOT a polling loop — it uses BleakScanner's detection callback
    for event-driven discovery, sleeping between scan windows to save power.
    """
    # ── Set up rotating file log for daemon mode ──
    log_dir = Path.home() / ".local" / "share" / "renpho-ble-scale" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "renpho-weight.log",
        maxBytes=2 * 1024 * 1024,  # 2 MB
        backupCount=3,
    )
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    log.addHandler(file_handler)

    # ── SIGTERM handler for clean launchd shutdown ──
    shutdown_event = asyncio.Event()
    # Will hold ref to per-iteration scale_found event so SIGTERM can break the scan
    _active_scan_event = [None]

    def _handle_sigterm(signum, frame):
        log.info(f"Received signal {signum}. Shutting down gracefully...")
        shutdown_event.set()
        # Break out of any active BLE scan wait
        evt = _active_scan_event[0]
        if evt is not None:
            evt.set()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)

    # ── Health check file — touched each scan loop ──
    health_file = log_dir / "renpho-weight.alive"

    log.info(f"Watch mode: persistent BLE listener for {mac}")
    log.info(f"Active window: {start_hour:02d}:00 - {end_hour:02d}:00")
    log.info(f"Capture timeout per session: {capture_timeout}s")

    captures_today = 0
    last_capture_date = None

    def _in_window() -> bool:
        """Check if current time is within the active window."""
        now = datetime.now()
        return start_hour <= now.hour < end_hour

    def _time_until_window_end() -> float:
        """Seconds until the active window ends."""
        now = datetime.now()
        end = now.replace(hour=end_hour, minute=0, second=0, microsecond=0)
        if end <= now:
            return 0.0
        return (end - now).total_seconds()

    while True:
        # Check for shutdown signal
        if shutdown_event.is_set():
            log.info("Shutdown requested. Exiting watch mode.")
            return

        # Wait for window to open
        if not _in_window():
            now = datetime.now()
            if now.hour >= end_hour:
                log.info(f"Past {end_hour}:00. Window closed for today. Exiting.")
                return
            # Before window — sleep until it opens
            wake_at = now.replace(hour=start_hour, minute=0, second=0, microsecond=0)
            if wake_at <= now:
                wake_at += timedelta(days=1)
            sleep_secs = (wake_at - now).total_seconds()
            log.info(f"Before window. Sleeping {sleep_secs:.0f}s until {wake_at.strftime('%H:%M')}...")
            # Sleep interruptibly — check shutdown every 30s
            slept = 0
            while slept < sleep_secs and not shutdown_event.is_set():
                chunk = min(30, sleep_secs - slept)
                await asyncio.sleep(chunk)
                slept += chunk
            if shutdown_event.is_set():
                log.info("Shutdown requested during pre-window sleep. Exiting.")
                return
            continue

        # Reset daily counter
        today = datetime.now().strftime("%Y-%m-%d")
        if last_capture_date != today:
            captures_today = 0
            last_capture_date = today

        remaining = _time_until_window_end()
        log.info(f"Scanning for scale... ({remaining:.0f}s left in window, {captures_today} captures today)")

        # Touch health check file
        health_file.touch()

        # Passive scan: use detection callback for instant response
        scale_found = asyncio.Event()
        found_device = [None]  # mutable container for callback
        _active_scan_event[0] = scale_found  # let SIGTERM break this wait

        def on_detection(device, advertising_data):
            if device.address.upper() == mac.upper():
                found_device[0] = device
                scale_found.set()

        scanner = BleakScanner(detection_callback=on_detection)
        await scanner.start()

        try:
            # Wait for scale or window end, whichever comes first
            scan_timeout = min(remaining, 300.0)  # check window every 5 min max
            try:
                await asyncio.wait_for(scale_found.wait(), timeout=scan_timeout)
            except asyncio.TimeoutError:
                pass
        finally:
            await scanner.stop()
            _active_scan_event[0] = None

        # Check shutdown after scan (SIGTERM may have fired during scan wait)
        if shutdown_event.is_set():
            log.info("Shutdown requested. Exiting watch mode.")
            return

        if not _in_window():
            log.info("Window closed during scan. Exiting.")
            return

        if found_device[0] is None:
            # No scale seen — loop back and scan again
            continue

        # Scale detected! Run capture.
        device = found_device[0]
        log.info(f"Scale detected: {device.name} ({device.address}) — starting capture...")

        try:
            await listen_for_weight(mac=mac, timeout=capture_timeout)
            captures_today += 1
            log.info(f"Capture #{captures_today} complete. Resuming scan...")
        except CaptureError as e:
            log.info(f"Capture session ended ({e}). Resuming scan...")
        except Exception as e:
            log.error(f"Capture error: {e}. Resuming scan in 10s...")
            await asyncio.sleep(10)

        # Brief cooldown before resuming scan (avoid re-triggering on same broadcast)
        await asyncio.sleep(5)


def main():
    parser = argparse.ArgumentParser(description="Renpho R-A009 BLE Weight Scale Listener")
    subparsers = parser.add_subparsers(dest="command", required=True)

    discover_parser = subparsers.add_parser("discover", help="Scan for BLE devices")
    discover_parser.add_argument("--timeout", type=float, default=10.0)

    listen_parser = subparsers.add_parser("listen", help="Listen for weight measurements")
    listen_parser.add_argument("--mac", type=str, default=None)
    listen_parser.add_argument("--timeout", type=float, default=120.0)
    listen_parser.add_argument("--debug", action="store_true")

    watch_parser = subparsers.add_parser("watch", help="Persistent daemon: scan for scale within a time window")
    watch_parser.add_argument("--mac", type=str, default=None)
    watch_parser.add_argument("--start-hour", type=int, default=5, help="Window start hour (24h, default: 5)")
    watch_parser.add_argument("--end-hour", type=int, default=10, help="Window end hour (24h, default: 10)")
    watch_parser.add_argument("--capture-timeout", type=float, default=120.0,
                              help="Timeout per capture session (seconds)")
    watch_parser.add_argument("--debug", action="store_true")

    args = parser.parse_args()

    if hasattr(args, "debug") and args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.command == "discover":
        asyncio.run(discover_devices(timeout=args.timeout))
    elif args.command == "listen":
        mac = args.mac or load_mac_from_config()
        if not mac:
            log.error("No scale MAC/UUID. Use --mac, set RENPHO_SCALE_MAC, or create data/weight/config.json")
            sys.exit(1)
        try:
            asyncio.run(listen_for_weight(mac=mac, timeout=args.timeout))
        except CaptureError:
            sys.exit(1)
    elif args.command == "watch":
        mac = args.mac or load_mac_from_config()
        if not mac:
            log.error("No scale MAC/UUID. Use --mac, set RENPHO_SCALE_MAC, or create data/weight/config.json")
            sys.exit(1)
        asyncio.run(watch_mode(
            mac=mac,
            start_hour=args.start_hour,
            end_hour=args.end_hour,
            capture_timeout=args.capture_timeout,
            debug=args.debug,
        ))


if __name__ == "__main__":
    main()
