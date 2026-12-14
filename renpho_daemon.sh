#!/bin/bash
# Renpho R-A009 BLE Weight Daemon
# Runs via launchd. Uses persistent watch mode - stays alive from 5-10 AM,
# passively scanning BLE for the scale. When scale broadcasts, connects,
# captures weight, saves to data/weight/, then resumes scanning.
#
# The Python script handles all timing/windowing internally.
# launchd just needs to start it and restart if it crashes.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCALE_MAC="${RENPHO_SCALE_MAC:-YOUR_SCALE_UUID_HERE}"
LOG_DIR="$HOME/.local/share/renpho-ble-scale/logs"

mkdir -p "$LOG_DIR"

cd "$SCRIPT_DIR"

exec python3 renpho_ble_listener.py watch \
    --mac "$SCALE_MAC" \
    --start-hour 5 \
    --end-hour 10 \
    --capture-timeout 120
