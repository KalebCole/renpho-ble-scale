# renpho-scale

Read weight from a **Renpho R-A009 Mini** over Bluetooth LE on
macOS or Linux. The CLI emits JSON by default, the Python API is async, and
`decode` works offline. See the [55 AA protocol spec](docs/PROTOCOL.md) for wire
layouts, the handshake, and what still needs a hardware capture.

The R-A009 live test passed on Dec 13, 2026, using macOS CoreBluetooth.
It confirmed the lb start selector, live and stored packet layouts,
checksums, periodic start acknowledgments and a `live_lock` result.
See the [verified session timeline](docs/PROTOCOL.md#verified-session-timeline).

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
renpho-scale devices --watch --timeout 30 --json
renpho-scale measure --timeout 60 --unit lb --json
renpho-scale watch --timeout 120 --json
renpho-scale history --timeout 60 --json
renpho-scale decode '55 AA 90 00 04 01 00 00 00 94' --json
```

| Command | Result |
| --- | --- |
| `version` or `--version` | Installed package version. |
| `doctor` | Checks whether the default Bluetooth adapter can start a scan. Reports the backend, adapter, Linux controller names if available, and a permissions hint. |
| `devices` or `discover` | List matching advertisers with opaque IDs, RSSI and approximate distance. The default scan takes 10 seconds. Add `--watch` to stream observations until a deadline or signal. |
| `measure` | Return one reading. `--timeout` defaults to 60 seconds for discovery and measurement. Accepts `--unit kg\|lb` and `--raw`. |
| `watch` | Stream readings as JSON lines. Optional `--timeout` in seconds ends the entire stream; otherwise runs until SIGTERM or Ctrl-C. Accepts `--unit kg\|lb` and `--raw`. |
| `history` | Read stored measurements, oldest first, without clearing the scale. Defaults to a 60-second overall timeout. Accepts `--unit kg\|lb`. |
| `capture --output FILE` | Record one GATT session to a new JSONL file through disconnect or deadline, even after a reading. Defaults to a 60-second overall timeout. Accepts `--unit kg\|lb`. |
| `decode HEX` | Decode a single checksummed frame. Hex may be contiguous or quoted with spaces. |
| `spec` | Protocol summary, GATT UUIDs, and full spec link. |

For `devices`, `measure`, `watch`, `history` and `capture`, `--device` overrides
`RENPHO_SCALE_DEVICE`. Use an opaque ID from `devices`, an exact advertised
name (case insensitive), or a native ID supplied locally. With neither
override, session commands connect to the first matching advertisement;
specify an opaque ID if multiple scales are nearby. Native IDs are not printed.
The same physical scale can have different opaque IDs on different hosts.
`watch` suppresses readings from the same device less than 0.20 kg apart
for five minutes after the matching result was emitted. Suppressed readings
do not extend that window. Deduplication is in memory within one invocation.

Every command accepts `--json`. A successful `measure` result, with synthetic
values:

```json
{"ok":true,"operation":"measure","result":{"device_id":"scale-example","weight":79.23,"unit":"lb","stable":true,"source":"live_lock","impedance_ohm":null,"measured_at":"2030-01-01T00:00:00+00:00"}}
```

The result's `source` tells you how the session completed: `live_lock` for
a final `0x14`, `stored` for a recent `0x15`, `extended` for `0x18`, or
`settled` if three equal settling readings were followed by shutdown,
disconnect, or timeout without a final reading. The UTC timestamp is when
the client observed the reported reading (not when a stored weight was
originally taken). Zero or unavailable impedance is `null`.

The session commands default to lb. `--unit` sets the display selector in
the start handshake and the output unit for `measure`, `watch` and `history`.
The lb handshake was verified on hardware; the kg selector remains inferred.
Live weight on the wire is in hundredths of a kilogram, even in lb mode. The package does
not calculate body composition or automatically save readings. Its only
application write is the start command.

The error envelope is
`{"ok":false,"operation":"measure","error":{"code":"timeout","message":"…","hint":"…"}}`.
Aliases use the canonical operation name. Invalid commands use `cli` when
there is no known operation, and `--help` prints plain text. Normal shutdown or timeout of `watch` or `devices --watch` returns 0
with no footer, even if no observations arrived.
On failure a stream can end with an error envelope.

| Exit | Error code | Meaning |
| --- | --- | --- |
| 0 | | Success |
| 2 | `invalid_request`, `invalid_frame` | Bad arguments or malformed frame |
| 3 | `bluetooth_unavailable` | Cannot start Bluetooth discovery |
| 4 | `device_not_found` | Discovery deadline expired before a match advertised |
| 5 | `timeout` | Found a scale, but no usable reading arrived in time |
| 6 | `session_failed`, `unsupported_gatt` | Connection, subscription or write failed; link closed before a usable reading; or expected GATT characteristics were missing |
| 7 | `output_failed` | Capture file could not be created or written |
| 9 | `internal` | Unexpected CLI error |
| 130 | | Interrupted outside a watch command |

### Signal strength and distance

`devices` returns the latest advertisement sample per matching scale.
`devices --watch` emits one JSON envelope per observation as the scale
advertises and does not connect. With no `--timeout`, it waits for new
advertisements until SIGTERM or Ctrl-C.

Each result includes `rssi_dbm`, `distance_m_estimate`, and `proximity`.
The log-distance estimate is `10 ** ((tx_power - rssi_dbm) / (10 * n))`
meters, where `--tx-power` is reference RSSI at 1 meter (default `-59` dBm)
and `--path-loss-exponent` sets `n` (default `2.0`). Buckets are
`immediate` below 0.5 m, `near` from 0.5 m up to 3 m, and `far` from 3 m.
Without a signal sample, these fields are `null`. Distance is a rough
estimate: people, walls, orientation and interference can change RSSI
without any change in distance.

### Stored history

Start `history` before stepping on to wake the scale. It collects valid
`0x15` records until the scale's reported count is met, it disconnects, or
the deadline expires. A short session can return a partial or empty list.
Records are sorted oldest first, labeled `source: "stored"`, and
deduplicated within the session. `measured_at` is the estimated UTC time
when the scale took the reading, calculated by subtracting the reported
age from the host's receive time. The command never sends the stored-record
acknowledgment or any deletion command. History contains personal data.

### Raw frames and session capture

```sh
renpho-scale measure --raw --unit lb --json
renpho-scale watch --raw --timeout 120 --json
renpho-scale capture --output ~/renpho-session.jsonl --timeout 60 --unit lb --json
```

With `measure --raw`, received notifications appear in `result.frames` on
success or at top-level `frames` on failure. With `watch --raw`, each
notification is a separate successful envelope with `result.event: "frame"`.
These frame events are emitted even for failed sessions and deduplicated
readings. A frame includes `session` (the connection attempt number, starting
at 1), `direction` (`rx`), `elapsed_ms` from the start of that connection
attempt, and `hex`. Malformed or unknown notifications are included.

The capture file starts with a format header, follows with the same frame
events (including `tx` start write attempts), and ends with a summary.
The CLI prints counts and the reading source, without printing the frame data
to the terminal. The file is created with user-only permissions and existing
files are never overwritten. Capture omits the device selector, BLE address,
peripheral UUID, opaque ID, and advertisement data. Raw payloads can still
contain weight and impedance. Keep captures outside the repo and share them
only through a private channel.

### Python API

```python
import asyncio
from contextlib import aclosing

from renpho_scale import discover, history, measure, watch


async def main():
    scales = await discover(timeout=10)
    reading = await measure(timeout=60, device=scales[0].id if scales else None)
    print(reading.weight_kg)
    records = await history(timeout=60)
    print(len(records))
    async with aclosing(watch(timeout=120)) as readings:
        async for reading in readings:
            print(reading.weight_lb)


asyncio.run(main())
```

The API exposes `Device`, `Measurement`, `FrameEvent` and `ScaleError`.
`discover()` and `watch_devices()` accept `tx_power` and
`path_loss_exponent`; `watch_devices()` is an async iterator. `history()`
returns a list of stored measurements. `measure()` and `watch()` accept a
`unit` and an optional `on_frame` callback. For offline use,
`renpho_scale.protocol` exposes `checksum`, `encode_frame`, `decode_frame`
and `decode` without initializing Bluetooth. The [fixtures](tests/fixtures/frames.json)
contain synthetic weights and recomputed checksums.

### Bluetooth setup

- **macOS:** Enable Bluetooth and allow it for your terminal under System
  Settings > Privacy & Security > Bluetooth. macOS 12.0 through 12.2 can miss
  the R-A009 because CoreBluetooth on those releases requires a service filter
  and this scale may omit its service from advertisements. Use 12.3 or later.
- **Linux:** Install and start the system Bluetooth service (5.55 or newer); power
  on the controller, for example with `bluetoothctl power on`. No pairing is
  needed. Run as your regular user in the `bluetooth` group where the
  distribution uses it, or use the distro's equivalent Bluetooth permissions policy.
- If another BLE client is connected when you step on, it may win the connection.
  To avoid competition, run the CLI when the other client is outside its scan
  window. A successful `doctor` confirms scanning, not a GATT connection.

### Migration and development

The existing `renpho_ble_listener.py` and `renpho_daemon.sh` remain available
with their original commands, config and data behavior, including the legacy
QN path. Existing launchd jobs can keep using them. The new CLI is a separate
path for weight readings; it does not use or modify the legacy config,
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
