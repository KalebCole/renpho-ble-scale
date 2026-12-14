<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
    <img alt="renpho-scale v0.1.0 for macOS and Linux, written in Python: a JSON-first command line and Python API for the Renpho R-A009 Mini scale. Two reading cards, a live 63.12 kg result and a dashed stored 62.88 kg result, sit beside a terminal showing a measure command and its JSON result." src="docs/assets/hero-light.svg" width="100%">
  </picture>
</p>

`renpho-scale` reads weight from a Renpho R-A009 Mini over Bluetooth LE on macOS or Linux. One Python and bleak core backs both a JSON-first command line and an async Python API, so a script or an agent can read the scale on demand and pull in readings it stored while nobody was connected.

Every command prints one JSON envelope per result, failures carry a stable error code and a hint, and `decode` works offline with no Bluetooth at all.

[Quick start](#quick-start) · [For agents](#for-agents) · [Commands](#commands) · [Output examples](#output-examples) · [Python API](#python-api) · [Platforms](#platforms) · [Architecture](#architecture) · [Protocol](#protocol) · [Privacy](#safety-and-privacy) · [Limits](#status-and-limits)

## Quick start

Requires Python 3.11 or later. Install from this repository:

```sh
pipx install git+https://github.com/KalebCole/renpho-ble-scale.git
# or
uv tool install git+https://github.com/KalebCole/renpho-ble-scale.git
```

Check that Bluetooth can scan, then take a reading. Start the command first, then step on the scale: it advertises for only a short window. Stand still until the display locks.

```sh
renpho-scale doctor
renpho-scale measure --unit kg
```

Session commands default to `lb`. Pass `--unit kg` to get kilograms. JSON is the default output, and `--json` is accepted everywhere for clarity.

## For agents

- **One envelope.** Success is `{"ok":true,"operation":"…","result":…}`. Failure is `{"ok":false,"operation":"…","error":{"code","message","hint"}}`. Each is a single compact line on stdout.
- **Stable exit codes.** One code per failure class, listed [below](#exit-codes). `watch` and `devices --watch` stream one envelope per line and exit 0 on a normal stop.
- **Read on demand.** `measure` waits for one reading and returns it. The `source` field says how it completed: `live_lock`, `stored`, `extended` or `settled`.
- **Backfill missed mornings.** Start `history`, then step on to wake the scale. It sends the records it kept, oldest first, each with an estimated `measured_at`. The command never acknowledges or deletes records, so the scale keeps them.
- **Signal first.** `devices` reports RSSI, an estimated distance and a proximity bucket without connecting, so an agent can tell whether the scale is in range before it waits on a reading.
- **Offline checks.** `decode` and `spec` never touch Bluetooth.

### Exit codes

| Exit | Error code | Meaning |
| --- | --- | --- |
| 0 | | Success |
| 2 | `invalid_request`, `invalid_frame` | Bad arguments or a malformed frame |
| 3 | `bluetooth_unavailable` | Cannot start Bluetooth discovery |
| 4 | `device_not_found` | No matching scale advertised before the deadline |
| 5 | `timeout` | Found a scale, but no usable reading arrived in time |
| 6 | `session_failed`, `unsupported_gatt` | The connection, subscription or write failed, the link closed before a usable reading, or the expected GATT characteristics were missing |
| 7 | `output_failed` | The capture file could not be created or written |
| 9 | `internal` | Unexpected CLI error |
| 130 | | Interrupted outside a watch command |

## Commands

| Command | What it does |
| --- | --- |
| `version` (or `--version`) | Print the installed package version. |
| `doctor` | Check that the default Bluetooth adapter can start a scan. Reports the backend, the adapter, Linux controller names where available, and a permissions hint. |
| `devices` (alias `discover`) | List matching scales with an opaque ID, RSSI, an estimated distance and a proximity bucket. The default scan takes 10 seconds. `--watch` streams one observation at a time until a deadline or signal, without connecting. |
| `measure` | Return one reading. `--timeout` defaults to 60 seconds and covers discovery and measurement. Accepts `--unit kg|lb` and `--raw`. |
| `watch` | Stream readings as JSON lines. `--timeout` ends the whole stream. Without it, runs until SIGTERM or Ctrl-C. Accepts `--unit` and `--raw`. |
| `history` | Read the stored records the scale reports, oldest first, without clearing the scale. 60 second overall timeout by default. Accepts `--unit`. |
| `capture --output FILE` | Record one GATT session to a new JSONL file through disconnect or deadline, even after a reading. See [Safety and privacy](#safety-and-privacy). |
| `decode HEX` | Decode one checksummed frame. Hex can be contiguous or quoted with spaces. Offline. |
| `spec` | Print the protocol summary, GATT UUIDs and the spec link. Offline. |

For `devices`, `measure`, `watch`, `history` and `capture`, `--device` overrides the `RENPHO_SCALE_DEVICE` environment variable. Use an opaque ID from `devices`, an exact advertised name (case insensitive), or a native ID you supply locally. With neither, session commands connect to the first matching advertisement, so pass an opaque ID when more than one scale is nearby. Native IDs are never printed, and the same scale can have a different opaque ID on each host.

`devices` also takes `--tx-power DBM` (reference RSSI at 1 meter, default -59) and `--path-loss-exponent N` (default 2.0) to tune the distance estimate.

## Output examples

All values below are synthetic. Real output is one compact line.

A reading, from `renpho-scale measure --unit kg`:

```json
{
  "ok": true,
  "operation": "measure",
  "result": {
    "device_id": "scale-example",
    "weight": 63.12,
    "unit": "kg",
    "stable": true,
    "source": "live_lock",
    "impedance_ohm": 500,
    "measured_at": "2030-01-01T00:00:00+00:00"
  }
}
```

`source` tells you how the session finished:

| Source | Meaning |
| --- | --- |
| `live_lock` | The scale sent a final live reading. |
| `stored` | A recent stored record arrived, for a weigh-in that happened just before the connection. |
| `extended` | The scale sent an extended frame with a usable weight. |
| `settled` | Three equal settling readings, then the scale shut down, disconnected or timed out without a final reading. |

`measured_at` is when the client observed the reading in UTC, not when a stored weight was first taken. Zero or unavailable impedance is `null`.

Signal strength, from `renpho-scale devices`. `result` is a list, and `proximity` is `immediate` below 0.5 m, `near` up to 3 m and `far` beyond. Distance is a rough log-distance estimate. People, walls and orientation change RSSI without any change in distance, and the three fields are `null` when there is no signal sample.

```json
{
  "ok": true,
  "operation": "devices",
  "result": [
    {
      "id": "scale-example",
      "name": "R-A009",
      "rssi_dbm": -62,
      "distance_m_estimate": 1.4125375446227544,
      "proximity": "near"
    }
  ]
}
```

Stored records, from `renpho-scale history --unit kg`. `measured_at` is the host receive time minus the age the scale reports:

```json
{
  "ok": true,
  "operation": "history",
  "result": [
    {
      "device_id": "scale-example",
      "weight": 62.88,
      "unit": "kg",
      "stable": true,
      "source": "stored",
      "impedance_ohm": 496,
      "measured_at": "2030-01-01T00:00:00+00:00"
    }
  ]
}
```

Decoding a frame offline, from `renpho-scale decode '55 AA 14 00 07 01 00 00 18 A8 01 F4 D0'`:

```json
{
  "ok": true,
  "operation": "decode",
  "result": {
    "command": 20,
    "kind": "live",
    "payload_length": 7,
    "checksum": 208,
    "status": 1,
    "stable": true,
    "weight_kg": 63.12,
    "impedance_ohm": 500,
    "unparsed_hex": ""
  }
}
```

A failure keeps the same shape. `error.hint` says what to try next:

```json
{
  "ok": false,
  "operation": "measure",
  "error": {
    "code": "timeout",
    "message": "No usable reading arrived before the deadline.",
    "hint": "Start the command before stepping on and stand still until the display locks."
  }
}
```

### Raw frames

Add `--raw` to `measure` or `watch` to include received notifications. `measure --raw` puts them in `result.frames` on success, or in a top-level `frames` on failure. `watch --raw` emits each notification as its own envelope with `result.event: "frame"`. A frame carries `session`, `direction`, `elapsed_ms` and `hex`.

### Repeat readings in watch

`watch` drops a reading from the same device that is within 0.20 kg of one it emitted in the last five minutes. Dropped readings do not extend that window, and the memory lasts for one invocation.

## Python API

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

The package exports `discover`, `measure`, `watch`, `history`, `watch_devices`, `Device`, `Measurement`, `FrameEvent` and `ScaleError`. `watch_devices()` is an async iterator of signal samples. `discover()` and `watch_devices()` take `tx_power` and `path_loss_exponent`. `measure()` and `watch()` take a `unit` and an optional `on_frame` callback. Failures raise `ScaleError` with the same codes as the CLI.

`renpho_scale.protocol` exposes `checksum`, `encode_frame`, `decode_frame` and `decode` for offline use, with no Bluetooth initialized.

## Platforms

| | macOS | Linux |
| --- | --- | --- |
| Code | Python 3.11+, bleak | Python 3.11+, bleak |
| Backend | CoreBluetooth | BlueZ |
| Real R-A009 Mini | Verified Dec 13, 2026 | **Not yet verified** |
| Tests | CI on macOS | CI on Ubuntu, no Bluetooth hardware |

Windows is not supported.

**macOS.** Allow Bluetooth for your terminal under System Settings, Privacy & Security, Bluetooth. macOS 12.0 through 12.2 can miss the scale because CoreBluetooth on those releases wants a service filter and the scale may not advertise its service. Use 12.3 or later.

**Linux.** Install and start the system Bluetooth service (BlueZ 5.55 or newer) and power on the controller, for example with `bluetoothctl power on`. No pairing is needed. Run as your regular user in the `bluetooth` group where your distribution uses it, or use its equivalent Bluetooth permissions policy.

On either platform, another BLE client that is connected when you step on can win the connection. A passing `doctor` confirms scanning, not a GATT connection.

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg">
    <img alt="renpho-scale architecture. A Renpho R-A009 Mini scale talks Bluetooth LE to one Python core built on bleak, through CoreBluetooth on macOS (verified on hardware) or BlueZ on Linux (not yet verified on hardware). The core holds the frame decoder, the session logic and the distance model, and feeds a Python API for your code and a JSON command line for agents and shells." src="docs/assets/architecture-light.svg" width="100%">
  </picture>
</p>

The scale advertises briefly when someone steps on. The client matches it by name, connects over GATT, writes a start command, and reads checksummed notifications. The first usable reading wins. If the scale holds a settled weight and then drops the link, the client can still return the last confirmed weight as `settled`. The only application write the package ever sends is the start command.

## Protocol

[docs/PROTOCOL.md](docs/PROTOCOL.md) documents the 55 AA frame layout, the checksum, the start handshake, every notification the decoder understands, and the session timeline. Each field is labeled as verified on hardware, verified from capture, or inferred. The live test passed on Dec 13, 2026 on an R-A009 Mini over macOS CoreBluetooth. It confirmed the lb start selector, the live and stored packet layouts, the checksums, the start acknowledgments and a `live_lock` result. The kg selector is still inferred.

Live weight on the wire is in hundredths of a kilogram, even in lb mode.

## Daemon

The daemon collects readings into a local SQLite database. It listens for live
readings outside quiet hours and collects stored records from the same
connection. It never acknowledges or clears records on the scale.

```sh
renpho-scale daemon run --config config-daemon-example.toml
renpho-scale daemon status --config config-daemon-example.toml
renpho-scale daemon import --config config-daemon-example.toml measurements.jsonl
renpho-scale daemon backfill --config config-daemon-example.toml --timeout 60
renpho-scale daemon export --config config-daemon-example.toml --once
```

See the [daemon guide](docs/DAEMON.md) for all settings, the SQLite schema,
and service setup. On macOS, copy [the LaunchAgent example](launchd-daemon-example.plist)
and replace its paths before loading it. Keep the executable in a virtual
environment pinned to one Python interpreter and grant Bluetooth permission
to the process macOS identifies. The guide also includes a Linux user service.

See [the example config](config-daemon-example.toml) for the store path, time
zone, Bluetooth unit, optional device selector, and import settings. Without
`--config`, the daemon loads `~/.config/renpho-ble-daemon/config.toml` if it
exists. The default store is
`~/.local/share/renpho-ble-daemon/readings.sqlite`. A new store and its new
directories use user-only permissions. Relative paths in the config are
relative to the config file.

Quiet hours default to 05:00 to 10:00 in `America/Los_Angeles`. They can span
midnight or be disabled. During quiet hours Bluetooth is paused, including
one-shot backfill. Use that time for another Bluetooth listener so the two
clients do not compete for the scale. If an import path is configured, the
daemon reads the file on entry, at the configured interval, and once at the
end of quiet hours.
`daemon import` can run at any time and uses the configured path if no path is
given. A JSONL measurements file has one object per line, with an offset-aware
ISO 8601 `timestamp`, numeric `weight`, and optional integer `impedance`.
The importer reads complete lines only and leaves the input file unchanged.
It resumes at the last consumed byte after checking the consumed prefix,
and rereads the file if it was replaced, shortened, or rewritten in place.

Set `[jsonl_export]` to write the same format to a separate file. Export uses
kilograms, skips imported readings, and resumes without repeating lines.
`daemon status` reports reading counts, the quiet window, import progress,
and sink status even before the store exists. It reads local state only;
add `--health` to check enabled sinks.

The store keeps kilograms, UTC timestamps, and dates in the configured time
zone. A day's counted reading is its earliest one. Live readings deduplicate
by device, weight in hundredths of a kilogram, and rounded UTC minute.
History and import skip nearby readings across all sources when weight is
within 0.05 kg and impedance matches or is absent. The time tolerance is
configurable and defaults to ten minutes. History timestamps are estimates.
The daemon commands report counts and status without printing readings.
Stop `daemon run` with Ctrl+C or SIGTERM.

## Sync sinks

Sync is optional. Add a `[[sinks]]` table to enable a destination. Each sink
has a unique `name`, a registered `type`, an optional `enabled` flag, and
`backfill_days` (30 by default, including today; 0 skips seeding existing days).
Use a new name for a new destination so it catches up independently.

```sh
renpho-scale daemon sinks --config config-daemon-example.toml
renpho-scale daemon sync --config config-daemon-example.toml --once
renpho-scale daemon retry --config config-daemon-example.toml --sink example --day 2030-01-02
```

`daemon sinks` reports health and outbox counts. `daemon sync` drains due
rows once. `daemon run` also delivers in the background, including during
Bluetooth quiet hours. Failed rows can be requeued with `daemon retry`;
omit `--day` to requeue all failed rows for that sink.

The outbox tracks the earliest reading of each local day separately for
each sink. A change to the counted reading's weight, timestamp, ID, or source
queues a correction. Retryable failures back off, and permanent failures remain
visible until the counted reading changes or you retry them. Delivery can
repeat if a worker stops after the destination accepts a push but before that
success is saved locally.

To implement a sink, provide a `name` and
`async def push(self, reading: DayReading) -> SyncResult`. Return `SyncOk`,
`SyncRetryable`, or `SyncPermanent`; an async `health()` method is optional.
Register the type with `register_sink_type("example", "example_module:ExampleSink")`
before loading the daemon config. The class constructor receives `name`,
`config_dir`, and the type-specific options as keyword arguments. The
`memory` sink is available for a dry run with its own outbox name.

For SparkyFitness, set `type = "sparkyfitness"` and supply an HTTP(S)
`base_url`. Choose exactly one credential source: `api_key_file` (a private
file, relative to the config file if the path is relative), `api_key_env`
(an environment variable name), or `keychain_service` (macOS, optionally
with `keychain_account`). The default timeout is 15 seconds and the default
`source` label is `renpho-scale`.

The sink posts one item per request to `/api/measurements/health-data`
using bearer authentication:

```json
[{"type":"weight","value":63.12,"unit":"kg","date":"2030-01-02","timestamp":"2030-01-03T01:02:00+00:00","source":"renpho-scale"}]
```

`date` is the configured local day and `timestamp` is in UTC. The sink does
not send impedance. Health checks read `/api/health`.

## Safety and privacy

- **Read only.** The package sends only the start command. It never sends the stored record acknowledgment or any deletion, profile or configuration command, so `history` leaves the scale as it found it.
- **Local storage is opt-in.** The daemon saves readings locally, and `capture` saves wire frames to the chosen file. No command calculates body composition. Impedance is passed through as a raw ohm value when the scale reports one.
- **Readings are personal data.** Weight and impedance are health-related. Treat command output and `history` results accordingly, and keep them out of shared logs.
- **No hardware identifiers in output.** Devices appear as opaque IDs. Native Bluetooth addresses and peripheral identifiers are never printed.
- **Capture is redacted but not anonymous.** `capture` omits the device selector, address, peripheral identifier, opaque ID and advertisement data. Raw payloads can still contain weight and impedance. The file is created with user-only permissions, an existing file is never overwritten, and the CLI prints only counts and the reading source. Keep captures outside the repository and share them only through a private channel.
- **Synthetic examples only.** Fixtures and docs use made-up weights. A repository check, `scripts/check_no_hardware_addresses.py`, rejects MAC addresses and peripheral UUIDs in tracked files without printing matches.

## Status and limits

- v0.1.0. Hardware verification covers one R-A009 Mini on macOS. Linux is covered by tests only.
- Targets the R-A009 Mini. Other Renpho models are untested.
- The scale advertises for a short window and sleeps. Start the command first, then step on.
- `history` can return a partial or empty list if the session is short or the scale disconnects early.
- Stored weights carry no absolute timestamp. `measured_at` is estimated from the reported age, and absolute ages were not independently checked.
- Distance is a rough estimate from RSSI.
- Not on PyPI. Install from the repository.
- `renpho_ble_listener.py` and `renpho_daemon.sh` remain with their original behavior. The new CLI is a separate path and does not read or change their config, logs or data.

## Development

```sh
python -m pip install -e '.[dev]'
ruff check .
ruff format --check .
python scripts/check_no_hardware_addresses.py
python -m pytest
```

The tests use no Bluetooth hardware.

## License

MIT. See [LICENSE](LICENSE).
