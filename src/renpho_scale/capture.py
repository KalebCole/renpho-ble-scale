"""Write a diagnostic trace without device or host identifiers in JSONL metadata."""

import asyncio
import json
import os
from dataclasses import asdict

from .api import _validate_timeout, capture_session
from .errors import ScaleError
from .protocol import Unit


async def record_capture(
    path: str, timeout: float, *, device: str | None, unit: Unit
) -> dict:
    _validate_timeout(timeout)
    count = 0

    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:

            def write(record):
                print(
                    json.dumps(record, separators=(",", ":"), allow_nan=False),
                    file=file,
                    flush=True,
                )

            def on_frame(frame):
                nonlocal count
                write({"event": "frame", **asdict(frame)})
                count += 1

            write(
                {
                    "event": "start",
                    "format_version": 1,
                    "unit": unit,
                    "device_identifiers": "omitted",
                }
            )
            try:
                result = await capture_session(
                    timeout, device=device, unit=unit, on_frame=on_frame
                )
            except ScaleError as error:
                write(
                    {
                        "event": "end",
                        "reason": "error",
                        "code": error.code,
                        "frames": count,
                    }
                )
                raise
            except asyncio.CancelledError:
                write({"event": "end", "reason": "interrupted", "frames": count})
                raise
            summary = {
                "reason": result.reason,
                "frames": count,
                "source": result.reading.source if result.reading else None,
            }
            write({"event": "end", **summary})
            return summary
    except OSError:
        raise ScaleError("output_failed") from None
