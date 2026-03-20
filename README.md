# renpho-ble-scale

Phone-free weight tracking for Renpho smart scales on macOS.

## The Problem

Every smart scale in 2026 requires a phone app. Step on the scale, wait for Bluetooth to sync, watch an ad, dismiss a notification, scroll past upsells — just to log a number. If you forget your phone, the measurement is lost. If the app updates and breaks, tough luck.

I wanted to weigh myself every morning without ever touching my phone. Just step on the scale, step off, done. The data should appear in my system automatically.

## The Solution

A Mac mini sitting 10 feet from the scale, running a BLE listener as a background daemon. The listener passively scans for the scale's Bluetooth advertisement, connects when it detects a weigh-in, captures the weight data directly from the BLE packets, and saves it to a local JSON file.

No phone. No app. No cloud. Just a scale, a computer, and 958 lines of Python.

```
┌──────────────┐     BLE      ┌──────────────┐     JSON     ┌──────────────┐
│  Renpho      │ ──────────►  │  Mac mini     │ ──────────►  │  Local data  │
│  R-A009      │   55 AA      │  BLE listener │              │  weight/     │
│  Scale       │   protocol   │  (launchd)    │              │  YYYY-MM-DD  │
└──────────────┘              └──────────────┘              └──────────────┘
```

### How It Works

1. **launchd** starts the daemon at 4:55 AM daily
2. The listener enters **watch mode** — passively scanning BLE from 5:00–10:00 AM
3. When the Renpho scale broadcasts (you stepped on it), the listener:
   - Connects via BLE
   - Sends a START MEASUREMENT command (`0x90`)
   - Receives live weight packets (`0x14`) as you stabilize
   - Captures the FINAL measurement when the scale locks
   - Saves to `data/weight/YYYY-MM-DD.json`
4. Resumes scanning in case you weigh again
5. Exits cleanly at 10:00 AM

### Features

- **Event-driven** — no polling, uses BLE advertisement detection callbacks
- **Persistent daemon** — runs the full morning window, catches whenever you step on
- **Duplicate detection** — won't double-log if you step on twice in 5 minutes
- **Graceful shutdown** — SIGTERM exits in <1 second (clean launchd lifecycle)
- **Rotating logs** — 2 MB × 3 backups, won't fill your disk
- **Health check file** — `.alive` file touched each scan loop for monitoring
- **Protocol support** — handles the `55 AA` framed protocol (ES-26BB/ESCS20M) used by newer Renpho scales

## Supported Scales

Tested with:
- **Renpho R-A009 Mini Smart Body Fat Scale** (service UUID `00001a10`, `55 AA` protocol)

Should work with other Renpho scales using the ES-26BB/ESCS20M chipset. Scales using the older QN-Scale protocol (`0xFFE0` service) use a different packet format — PRs welcome.

## Requirements

- **macOS** (uses CoreBluetooth via [bleak](https://github.com/hbldh/bleak))
- **Python 3.11+**
- **bleak** (`pip install bleak`)
- Bluetooth enabled on your Mac
- Mac within BLE range of the scale (~30 feet)

## Quick Start

### 1. Find your scale

```bash
python3 renpho_ble_listener.py discover
```

Step on the scale, look for your device name/UUID in the output.

### 2. Test a single capture

```bash
python3 renpho_ble_listener.py listen --mac <YOUR_SCALE_UUID> --timeout 120
```

Step on the scale within 120 seconds. You should see live weight readings followed by a FINAL measurement.

### 3. Run as a persistent daemon

```bash
# Watch mode — runs from 5 AM to 10 AM, captures whenever you step on
python3 renpho_ble_listener.py watch --mac <YOUR_SCALE_UUID>
```

### 4. Set up launchd (auto-start daily)

```bash
# Edit the example plist with your paths and scale UUID
cp launchd-example.plist ~/Library/LaunchAgents/com.renpho-ble-scale.plist
# Edit paths in the plist to match your setup

# Load it
launchctl load ~/Library/LaunchAgents/com.renpho-ble-scale.plist
```

The daemon starts at 4:55 AM, enters watch mode at 5:00 AM, and exits at 10:00 AM. Adjust `--start-hour` and `--end-hour` to match your routine.

## Usage

```
renpho_ble_listener.py discover [--timeout 10]
renpho_ble_listener.py listen --mac <UUID> [--timeout 120]
renpho_ble_listener.py watch --mac <UUID> [--start-hour 5] [--end-hour 10] [--capture-timeout 120] [--debug]
```

### Commands

| Command | Description |
|---------|-------------|
| `discover` | Scan for nearby BLE devices. Step on your scale to find it. |
| `listen` | Single capture session. Connects, captures one measurement, exits. |
| `watch` | Persistent daemon mode. Scans during a time window, captures whenever the scale broadcasts. |

### Output

Weight data is saved to `data/weight/YYYY-MM-DD.json`:

```json
{
  "measurements": [
    {
      "date": "2026-03-19",
      "time": "06:32:17",
      "weight_kg": 82.35,
      "weight_lbs": 181.6,
      "source": "renpho-ble",
      "impedance": 1158,
      "note": "final stable reading"
    }
  ]
}
```

## Protocol Notes

The Renpho R-A009 uses a `55 AA` framed BLE protocol, different from the older QN-Scale format documented in most open-source projects. Key details:

- **Service UUID:** `00001a10-0000-1000-8000-00805f9b34fb`
- **Framing:** All packets start with `55 AA`, followed by command byte, length, payload, checksum
- **Commands:**
  - `0x90` — START MEASUREMENT (must be sent to initiate)
  - `0x14` — Live weight data (streaming as you stabilize)
  - `0x10` — Control/status packets
  - `0x12` — Stored/offline measurements
  - `0x95` — ACK stored measurement (clears from scale memory)
- **Weight encoding:** Big-endian uint16 at payload offset, divided by 100 = kg
- **Checksum:** Additive sum of all bytes (excluding `55 AA` header) mod 256
- **Scale broadcasts for ~20-30 seconds** after stepping on — the listener must be running first

## Project Structure

```
├── renpho_ble_listener.py   # Main script (discover, listen, watch)
├── renpho_daemon.sh         # Shell wrapper for launchd
├── launchd-example.plist    # Example launchd config
├── config-example.json      # Example scale config
├── data/
│   └── weight/
│       └── YYYY-MM-DD.json  # Daily weight measurements
└── logs/
    ├── renpho-weight.log    # Rotating daemon log (2MB × 3)
    └── renpho-weight.alive  # Health check file
```

## Acknowledgments

Protocol reverse-engineered with help from:
- [chvolkmann/renpho-ble-scale](https://github.com/chvolkmann/renpho-ble-scale) (TypeScript, FFE0 service)
- [oliexdev/openScale](https://github.com/oliexdev/openScale) (Android, QN-Scale Java impl)
- [OpenMQTTGateway community](https://community.openmqttgateway.com/t/integrate-qn-scale-with-bluetooth-ble-help-wanted/1586) (QN protocol discussion)

## License

MIT
