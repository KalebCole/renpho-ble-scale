# renpho-scale

Read a fresh weight lock from a **Renpho R-A009 Mini** over Bluetooth LE on
macOS or Linux. The CLI emits JSON by default, the Python API is async, and
`decode` works offline. See the [55 AA protocol spec](docs/PROTOCOL.md) for wire
layouts, the handshake, and what still needs a hardware capture.

Requires Python 3.11 or later. Install from this repository:

```sh
pipx install git+https://github.com/KalebCole/renpho-ble-scale.git
# Or:
uv tool install git+https://github.com/KalebCole/renpho-ble-scale.git
```

Run `doctor` first. Start discovery or measurement before stepping on the
scale; it advertises for only a short window. Stand still until the display
locks.

```sh
renpho-scale doctor --json
renpho-scale devices --timeout 15 --json
renpho-scale measure --timeout 60 --unit lb --json
renpho-scale watch --timeout 120 --json
renpho-scale decode '55 AA 90 00 04 01 00 00 00 94' --json
```

| Command | Result |
| --- | --- |
| `version` or `--version` | Installed package version. |
| `doctor` | Checks whether the default Bluetooth adapter can start a scan. Reports the backend, adapter, Linux controller names if available, and a permissions hint. |
| `devices` or `discover` | List matching advertisers, with opaque IDs. `--timeout` defaults to 10 seconds. An empty list means no match. |
| `measure` | Return the first live final lock. `--timeout` defaults to 60 seconds for discovery and measurement. `--unit kg\|lb` defaults to kg. |
| `watch` | Stream one JSON line per final lock. Optional `--timeout` in seconds ends the entire stream; otherwise runs until SIGTERM or Ctrl-C. Accepts the same `--unit`. |
| `decode HEX` | Decode a single checksummed frame. Hex may be contiguous or quoted with spaces. |
| `spec` | Protocol summary, GATT UUIDs, and full spec link. |

For `devices`, `measure` and `watch`, `--device` overrides
`RENPHO_SCALE_DEVICE`. Use an opaque ID from `devices`, an exact advertised
name (case insensitive), or a native ID supplied locally. With neither
override, `measure` and `watch` connect to the first matching advertisement;
specify an opaque ID if multiple scales are nearby. Native IDs are not printed.
The same physical scale can have different opaque IDs on different hosts.
`watch` suppresses readings from the same device less than 0.20 kg apart
for five minutes after the matching result was emitted. Suppressed readings
do not extend that window. Deduplication is in memory within one invocation.

Every command accepts `--json`. A successful `measure` result, with synthetic
values:

```json
{"ok":true,"operation":"measure","result":{"device_id":"scale-example","weight":35.94,"unit":"kg","stable":true,"impedance_ohm":null,"measured_at":"2030-01-01T00:00:00+00:00"}}
```

The timestamp is when the client received the lock, in UTC. Zero impedance
on the wire becomes `null`. The package does not calculate body composition
or save readings. Its only application write is the start command, which
may switch the scale's display to kg. The CLI's `--unit` only changes output.

The error envelope is
`{"ok":false,"operation":"measure","error":{"code":"timeout","message":"…","hint":"…"}}`.
Aliases use the canonical operation name. Invalid commands use `cli` when
there is no known operation, and `--help` prints plain text. A normal `watch`
shutdown or deadline returns 0 with no footer, even if no readings arrived.
On failure a stream can end with an error envelope.

| Exit | Error code | Meaning |
| --- | --- | --- |
| 0 | | Success |
| 2 | `invalid_request`, `invalid_frame` | Bad arguments or malformed frame |
| 3 | `bluetooth_unavailable` | Cannot start Bluetooth discovery |
| 4 | `device_not_found` | Measurement deadline expired before a match advertised |
| 5 | `timeout` | Found a scale, but no final lock arrived in time |
| 6 | `session_failed`, `unsupported_gatt` | Connection, subscription or write failed; link closed before a lock; or expected GATT characteristics were missing |
| 9 | `internal` | Unexpected CLI error |
| 130 | | Interrupted outside `watch` |

### Python API

```python
import asyncio
from contextlib import aclosing

from renpho_scale import discover, measure, watch


async def main():
    scales = await discover(timeout=10)
    reading = await measure(timeout=60, device=scales[0].id if scales else None)
    print(reading.weight_kg)
    async with aclosing(watch(timeout=120)) as readings:
        async for reading in readings:
            print(reading.weight_lb)


asyncio.run(main())
```

The API exposes `Device`, `Measurement` and `ScaleError`. For offline use,
`renpho_scale.protocol` exposes `checksum`, `encode_frame`, `decode_frame`
and `decode` without loading Bleak. The [fixtures](tests/fixtures/frames.json)
contain synthetic weights and recomputed checksums.

### Bluetooth setup

- **macOS:** Enable Bluetooth and allow it for your terminal under System
  Settings > Privacy & Security > Bluetooth. macOS 12.0 through 12.2 can miss
  the R-A009 because CoreBluetooth on those releases requires a service filter
  and this scale may omit its service from advertisements. Use 12.3 or later.
- **Linux:** Install and start BlueZ (Bleak requires BlueZ 5.55 or newer); power
  on the controller, for example with `bluetoothctl power on`. No pairing is
  needed. Run as your regular user in the `bluetooth` group where the
  distribution uses it, or use the distro's equivalent BlueZ D-Bus policy.
- If another BLE client is connected when you step on, it may win the connection.
  To avoid competition, run the CLI when the other client is outside its scan
  window. A successful `doctor` confirms scanning, not a GATT connection.

### Migration and development

The existing `renpho_ble_listener.py` and `renpho_daemon.sh` remain available
with their original commands, config and data behavior, including the legacy
QN path. Existing launchd jobs can keep using them. The new CLI is a separate
path for live lock readings; it does not use or modify the legacy config,
logs, or saved data. New device selection uses `RENPHO_SCALE_DEVICE`.

```sh
python -m pip install -e '.[dev]'
ruff check .
ruff format --check .
python scripts/check_no_hardware_addresses.py
python -m pytest
```

The tests use no Bluetooth hardware. The repository check rejects MAC
addresses and peripheral UUIDs without printing matches. Use synthetic
values when sharing examples or adding fixtures.
