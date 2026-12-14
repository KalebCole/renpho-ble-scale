"""Public errors with stable codes and messages safe to display."""

ERRORS = {
    "invalid_request": (2, "Invalid command or arguments.", "Run renpho-scale --help."),
    "invalid_frame": (2, "Invalid 55 AA frame.", "Pass one complete frame as hex."),
    "bluetooth_unavailable": (
        3,
        "Bluetooth scanning is unavailable.",
        "Check Bluetooth power and the OS permissions reported by doctor.",
    ),
    "device_not_found": (
        4,
        "No matching scale advertised in time.",
        "Start the command, then step on the scale to wake it.",
    ),
    "timeout": (
        5,
        "No usable reading arrived before the deadline.",
        "Start the command before stepping on and stand still until the display locks.",
    ),
    "session_failed": (
        6,
        "The Bluetooth session could not be completed.",
        "Move closer, wake the scale and check for another BLE client.",
    ),
    "unsupported_gatt": (
        6,
        "The peripheral lacks the expected Renpho GATT characteristics.",
        "Select the R-A009 Mini with --device.",
    ),
    "output_failed": (
        7,
        "Cannot write the capture file.",
        "Choose a new path in a writable directory.",
    ),
    "daemon_import_failed": (
        7,
        "Cannot read the JSONL measurements file.",
        "Check the configured input path and read permissions.",
    ),
    "daemon_export_failed": (
        7,
        "Cannot append to the JSONL export file.",
        "Check the configured output, its permissions and any changes to the file.",
    ),
    "daemon_store_failed": (
        7,
        "Cannot open or update the daemon store.",
        "Check the store path, write permissions and schema version.",
    ),
    "quiet_window": (
        2,
        "Bluetooth is paused during the configured quiet window.",
        "Run backfill outside quiet hours.",
    ),
    "internal": (
        9,
        "An unexpected error occurred.",
        "Retry or report the command and version.",
    ),
}


class ScaleError(Exception):
    """An expected discovery or session failure."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.exit_code, default, self.hint = ERRORS[code]
        super().__init__(message or default)
