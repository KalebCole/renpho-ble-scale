# Daemon operations

The daemon runs in the foreground with `renpho-scale daemon run --config /path/to/config.toml`.
Use [the example config](../config-daemon-example.toml) as a starting point.
Run it interactively before giving the command to a service manager.

## macOS LaunchAgent

1. Create a virtual environment using a Python interpreter at a stable
   absolute path. Install this repository into that environment. Keep the
   environment and its base Python at the same paths across restarts:

   ```sh
   /path/to/python3.13 -m venv /path/to/venv
   /path/to/venv/bin/python -m pip install /path/to/renpho-ble-scale
   ```

2. From the account that will run the agent, try
   `/path/to/venv/bin/renpho-scale doctor` and grant Bluetooth access if macOS
   prompts. Check System Settings > Privacy & Security > Bluetooth for the
   process macOS identifies. An interactive launch can be attributed to the
   terminal; if the agent cannot scan, check the grant for the Python interpreter
   that runs it. Pin that interpreter and the installed command in the virtual
   environment so an upgrade does not silently swap the executable that has
   the grant.
3. Edit a copy of [the LaunchAgent example](../launchd-daemon-example.plist).
   Replace the executable, config, and both log paths with absolute paths and
   create the private log directory first. The plist does not expand shell
   variables. It starts the daemon at load and restarts it after an exit.
4. Save the edited file as
   `~/Library/LaunchAgents/com.example.renpho-scale-daemon.plist` and load it
   from the logged-in account:

   ```sh
   launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.example.renpho-scale-daemon.plist"
   launchctl print "gui/$(id -u)/com.example.renpho-scale-daemon"
   ```

   To unload it, use
   `launchctl bootout "gui/$(id -u)/com.example.renpho-scale-daemon"`.
   Unload and bootstrap again after editing the plist. If the daemon restarts
   repeatedly, check the configured error log and use `daemon status` with
   the same config path.

## Linux user service

Use a virtual environment at an absolute path, and verify that the account
can access its Bluetooth adapter. Save the following as
`~/.config/systemd/user/renpho-scale-daemon.service` after replacing the paths:

```ini
[Unit]
Description=Renpho scale daemon

[Service]
Type=simple
ExecStart=/path/to/venv/bin/renpho-scale daemon run --config /path/to/config.toml
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now renpho-scale-daemon.service
systemctl --user status renpho-scale-daemon.service
journalctl --user -u renpho-scale-daemon.service
```

Stop and disable it with
`systemctl --user disable --now renpho-scale-daemon.service`.

## Config reference

A command without `--config` uses `~/.config/renpho-ble-daemon/config.toml`
if it exists. Relative paths in a config file are relative to that file.
Unknown sections can coexist with the settings below.

| Key | Default | Meaning |
| --- | --- | --- |
| `store_path` | `~/.local/share/renpho-ble-daemon/readings.sqlite` | Local SQLite store. |
| `timezone` | `America/Los_Angeles` | Time zone for quiet hours and local calendar dates. |
| `unit` | `lb` | Scale session unit, `kg` or `lb`. The store uses kilograms. |
| `device` | Unset | Device selector. If unset, uses `RENPHO_SCALE_DEVICE` when present. |
| `dedupe_tolerance_seconds` | `600` | Time tolerance for history and import matching. |
| `quiet_window.enabled` | `true` | Whether quiet hours apply. |
| `quiet_window.start` | `05:00` | Inclusive start, as local `HH:MM`. |
| `quiet_window.end` | `10:00` | Exclusive end, as local `HH:MM`. An earlier end spans midnight; equal times disable the window. |
| `import.path` | Unset | A JSONL measurements file to read during quiet hours. |
| `import.weight_unit` | `kg` | Input unit, `kg` or `lb`. |
| `import.interval_seconds` | `600` | Seconds between automatic imports while quiet. |
| `jsonl_export.path` | Unset | Separate JSONL output file. Its parent directory must exist. |
| `jsonl_export.enabled` | `false` | Automatically export on daemon start and after inserting a live or history reading. Requires a path. |
| `sinks[].name` | Required | Unique sink identifier. Use a new name for a new destination. |
| `sinks[].type` | Required | Registered adapter type. Use `memory` for a dry run. |
| `sinks[].enabled` | `true` | Whether to build and run the sink. |
| `sinks[].backfill_days` | `30` | Recent local days to seed, including today. Use `0` to skip seeding. |

The HTTP sink also accepts:

| Key under `[[sinks]]` | Default | Meaning |
| --- | --- | --- |
| `base_url` | Required | HTTP(S) base URL. |
| `api_key_file` | Unset | Path to a private regular file containing the credential. |
| `api_key_env` | Unset | Name of the environment variable containing the credential. |
| `keychain_service` | Unset | macOS Keychain service name. |
| `keychain_account` | Unset | Optional account name for the Keychain lookup. |
| `timeout_seconds` | `15` | HTTP request timeout. |
| `source` | `renpho-scale` | Source label included in the request. |

Choose exactly one of `api_key_file`, `api_key_env`, or `keychain_service`.
The LaunchAgent example only sets `PATH`; a private credential file or
Keychain entry avoids relying on the terminal's environment.

## Quiet hours and JSONL files

During quiet hours the daemon does not connect to the scale. Set the window
to cover another listener's schedule if one also uses the scale. The daemon
imports at the start of quiet hours, at the configured interval, and once
more on leaving. Sync to configured destinations can continue during quiet
hours. Use `daemon backfill` outside the window.

A JSONL measurements file contains one JSON object per line, with an ISO 8601
`timestamp` that has an offset or `Z`, a numeric `weight`, and an optional
integer `impedance`. Zero impedance is treated as absent. The importer
only consumes complete lines, leaves the input untouched, and checks its
checkpoint before resuming. Use `daemon import [PATH]` to import at any
time; omit the path to use the configured one.

JSONL export appends one line per eligible reading in insertion order, with
kilograms rounded to two decimal places. Timestamps are UTC with milliseconds
and `Z`. The impedance field is omitted if absent:

```json
{"timestamp":"2030-01-03T01:02:00.123Z","weight":63.12,"impedance":500}
```

Use a dedicated output file. Its path must differ from the import file and
the database. The daemon creates the output with mode `0600` and never exports
imported readings. With an output path configured, `daemon export --once`
catches up even if automatic export is disabled. The exporter records the
pending append before writing, flushes it to disk, and advances its checkpoint.
After an interruption it completes the missing bytes or records the line
already present. Do not edit, truncate, or rotate the file in place while it
is configured. A different output path starts a separate export.

## SQLite and sync

The store uses WAL and versioned migrations. The current schema version is 5.

| Table | Contents |
| --- | --- |
| `readings` | Reading ID, opaque device ID, UTC timestamp, local date, kilograms, optional impedance, source, origin, timestamp estimate flag, dedupe key, and creation time. |
| `import_state` | Path, file identity, byte offset, size, consumed prefix fingerprint, and last run. |
| `sync_outbox` | One row per sink, local date, and metric: counted reading ID, value, and payload fingerprint; delivery state; retry schedule; last error code; last synced value; and lease. |
| `sync_log` | Delivery outcomes and times by sink, day, and metric. |
| `jsonl_export_state` | Per output path: file identity, byte offset, last exported reading ID, and any pending reading ID. |

Live dedupe uses the device, weight in hundredths of a kilogram, and rounded
UTC minute. History and import skip readings near an existing timestamp
when the weight is within 0.05 kg and impedance matches or is absent.
Deduplication applies across origins. A local day's counted reading is its
earliest one, even if a backfill later discovers it.

Sync sinks receive counted daily readings. They have separate outboxes, so
one destination's retries do not delay another's. If the counted reading's
weight, timestamp, ID, or source changes, sync queues a correction. Use
`daemon sync --once` to deliver due rows, `daemon sinks` to check health, and
`daemon retry --sink NAME [--day YYYY-MM-DD]` to requeue failed rows.
See [Sync sinks](../README.md#sync-sinks) for the adapter interface.

## Status and privacy

`daemon status` reads local metadata without opening Bluetooth, contacting
a sink, or creating a missing store. Add `--health` to check enabled sinks.
The status includes the latest outstanding sink error code, if any. This
example uses synthetic paths and dates:

```json
{
  "ok": true,
  "operation": "daemon.status",
  "result": {
    "version": "0.2.1",
    "config_path": "/path/to/config.toml",
    "quiet_window": {
      "timezone": "America/Los_Angeles",
      "start": "05:00",
      "end": "10:00",
      "enabled": true,
      "active": false
    },
    "store": {"path": "/path/to/readings.sqlite", "exists": true, "schema_version": 5},
    "readings": {
      "counts_by_origin": {"live": 1, "history": 0, "import": 0},
      "last_reading": {"measured_at_utc": "2030-01-03T01:02:00.123000+00:00", "local_date": "2030-01-02"}
    },
    "imports": [{"basename": "example-input.jsonl", "offset": 0, "last_run": null}],
    "sinks": [{
      "name": "example",
      "type": "memory",
      "enabled": true,
      "pending": 0,
      "synced": 1,
      "failed": 0,
      "last_success_at": "2030-01-03T01:02:01.000000+00:00",
      "last_error": null,
      "next_attempt_at": null
    }]
  }
}
```

Status and daemon errors omit measurement values and credentials. Status
does include the configured store and config paths, as well as input file
basenames. Keep the SQLite database, JSONL files, backups, logs, and
credentials private. Sync sends the counted weight only to enabled sinks;
local JSONL export can include impedance. Protect existing files and service
log directories with permissions appropriate for personal data.
