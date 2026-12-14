"""Send counted weight readings to a configured SparkyFitness instance."""

import asyncio
import json
import math
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, tzinfo
from decimal import Decimal, DecimalException
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..daemon.sync import (
    DayReading,
    HealthResult,
    SyncOk,
    SyncPermanent,
    SyncResult,
    SyncRetryable,
)
from ..errors import ScaleError

MAX_RESPONSE_BYTES = 1024 * 1024
BEARER = re.compile(r"\bBearer\s+[^\s,;]+", re.IGNORECASE)
PLAIN_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def redact(text: str, key: str) -> str:
    """Remove authorization values and standalone occurrences of the key."""
    text = BEARER.sub("Bearer [redacted]", text)
    return text.replace(key, "[redacted]") if key else text


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _config_error(message: str) -> ScaleError:
    return ScaleError("invalid_request", message)


def _base_url(value: str) -> str:
    try:
        if not isinstance(value, str) or any(c.isspace() or ord(c) < 33 for c in value):
            raise ValueError
        parts = urlsplit(value)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.query
            or parts.fragment
            or parts.port == 0
            or "?" in value
            or "#" in value
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise _config_error(
            "Sink base_url must be an HTTP(S) URL without credentials, query or fragment."
        ) from None
    return value.rstrip("/")


def _read_file(path: Path) -> str:
    try:
        with os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NONBLOCK), encoding="utf-8"
        ) as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & 0o044:
                raise ValueError
            return file.read(MAX_RESPONSE_BYTES + 1)
    except (OSError, ValueError):
        raise _config_error(
            "Cannot read the credential file. Use a private regular file."
        ) from None


def _load_key(
    *,
    config_dir: Path,
    api_key_file: str | None,
    api_key_env: str | None,
    keychain_service: str | None,
    keychain_account: str | None,
    runner: Callable,
    platform: str,
    timeout: float,
) -> str:
    sources = (api_key_file, api_key_env, keychain_service)
    if sum(value is not None for value in sources) != 1 or any(
        not isinstance(value, str) or not value or "\0" in value
        for value in (*sources, keychain_account)
        if value is not None
    ):
        raise _config_error("Configure exactly one credential source.")
    if keychain_account is not None and keychain_service is None:
        raise _config_error("A keychain account requires a keychain service.")

    if api_key_file is not None:
        try:
            path = config_dir / Path(api_key_file).expanduser()
        except (RuntimeError, ValueError):
            raise _config_error("Cannot resolve the credential file.") from None
        raw = _read_file(path)
    elif api_key_env is not None:
        raw = os.environ.get(api_key_env, "")
    else:
        if platform != "darwin":
            raise _config_error("Keychain credentials require macOS.")
        args = ["security", "find-generic-password", "-s", keychain_service]
        if keychain_account is not None:
            args.extend(["-a", keychain_account])
        args.append("-w")
        try:
            raw = runner(
                args, capture_output=True, text=True, check=True, timeout=timeout
            ).stdout
        except Exception:  # noqa: BLE001
            raise _config_error("Cannot read the keychain credential.") from None
    if not isinstance(raw, str):
        raise _config_error("Credential is missing or invalid.")
    key = raw.strip()
    if (
        not key
        or len(key) > MAX_RESPONSE_BYTES
        or not all(33 <= ord(c) <= 126 for c in key)
    ):
        raise _config_error("Credential is missing or invalid.")
    return key


def _retry_after(value: str | None, now: datetime) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.utcoffset() is None:
                stamp = stamp.replace(tzinfo=UTC)
            seconds = (stamp - now).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _contains(items: object, payload: dict) -> bool:
    return isinstance(items, list) and any(
        isinstance(item, dict)
        and item.get("type") == payload["type"]
        and all(
            key not in item or item[key] == payload[key] for key in ("date", "value")
        )
        for item in items
    )


def _matches_entry_date(
    value: object, expected_day: str, local_timezone: tzinfo | None = None
) -> bool:
    if not isinstance(value, str):
        return False
    if PLAIN_DAY.fullmatch(value):
        return value == expected_day
    if len(value) < 12 or not PLAIN_DAY.fullmatch(value[:10]) or value[10] not in "Tt ":
        return False
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return False
    if stamp.date().isoformat() == expected_day:
        return True
    if stamp.utcoffset() is None:
        return False
    for zone in (UTC, local_timezone):
        if zone is None:
            continue
        try:
            if stamp.astimezone(zone).date().isoformat() == expected_day:
                return True
        except OverflowError:
            continue
    return False


def _matches_weight(value: object, expected_kg: float) -> bool:
    if type(value) not in (int, float, str):
        return False
    try:
        weight = Decimal(str(value))
        return weight.is_finite() and abs(
            weight - Decimal(str(expected_kg))
        ) <= Decimal("0.01")
    except (DecimalException, ValueError):
        return False


def _processed_weight(
    item: object, payload: dict, local_timezone: tzinfo | None
) -> bool:
    if not isinstance(item, dict) or set(item) != {"type", "status", "data"}:
        return False
    if item["type"] != "weight" or item["status"] != "success":
        return False
    row = item["data"]
    return (
        isinstance(row, dict)
        and ("weight" not in row or _matches_weight(row["weight"], payload["value"]))
        and (
            "entry_date" not in row
            or _matches_entry_date(row["entry_date"], payload["date"], local_timezone)
        )
    )


def _write_error(error: object) -> bool:
    if isinstance(error, dict):
        error = error.get("error") or error.get("message")
    return isinstance(error, str) and error.startswith("Failed to process entry")


class SparkyFitnessSink:
    uses_daemon_timezone = True

    def __init__(
        self,
        name: str,
        *,
        base_url: str,
        config_dir: Path = Path("."),
        api_key_file: str | None = None,
        api_key_env: str | None = None,
        keychain_service: str | None = None,
        keychain_account: str | None = None,
        timeout_seconds: float = 15,
        source: str = "renpho-scale",
        runner: Callable = subprocess.run,
        platform: str | None = None,
        clock: Callable[[], datetime] | None = None,
        local_timezone: tzinfo | None = None,
    ):
        self.name = name
        self._url = _base_url(base_url)
        if (
            type(timeout_seconds) not in (int, float)
            or not 0 < timeout_seconds < math.inf
            or not isinstance(source, str)
            or not source
        ):
            raise _config_error("Invalid sink timeout or source.")
        self._timeout = timeout_seconds
        self._source = source
        self._clock = clock or (lambda: datetime.now(UTC))
        self._local_timezone = local_timezone
        self._key = _load_key(
            config_dir=config_dir,
            api_key_file=api_key_file,
            api_key_env=api_key_env,
            keychain_service=keychain_service,
            keychain_account=keychain_account,
            runner=runner,
            platform=sys.platform if platform is None else platform,
            timeout=self._timeout,
        )
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def __repr__(self) -> str:
        return redact("<SparkyFitnessSink>", self._key)

    def _json(self, request: Request) -> object:
        with self._opener.open(request, timeout=self._timeout) as response:
            if response.status != 200:
                return None
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                return None
            return json.loads(body)

    def _retry(self, reason: str, retry_after: float | None = None) -> SyncRetryable:
        return SyncRetryable(redact(reason, self._key), retry_after)

    def _permanent(self, reason: str) -> SyncPermanent:
        return SyncPermanent(redact(reason, self._key))

    def _push(self, reading: DayReading) -> SyncResult:
        payload = {
            "type": "weight",
            "value": round(reading.value, 2),
            "unit": "kg",
            "date": reading.local_date.isoformat(),
            "timestamp": reading.measured_at.astimezone(UTC).isoformat(),
            "source": self._source,
        }
        try:
            request = Request(
                f"{self._url}/api/measurements/health-data",
                data=json.dumps([payload], allow_nan=False).encode(),
                headers={
                    "Authorization": f"Bearer {self._key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            data = self._json(request)
        except HTTPError as error:
            with error:
                status = error.code
                if status in (401, 403):
                    return self._permanent("auth rejected")
                if status == 429:
                    retry_after = (
                        error.headers.get("Retry-After")
                        if error.headers is not None
                        else None
                    )
                    return self._retry(
                        "rate limited",
                        _retry_after(retry_after, self._clock()),
                    )
                if status == 408 or 500 <= status <= 599:
                    return self._retry("server unavailable")
                return self._permanent("request rejected")
        except (URLError, OSError, HTTPException, OverflowError):
            return self._retry("connection unavailable")
        except (ValueError, RecursionError):
            return self._retry("invalid response")

        if not isinstance(data, dict):
            return self._retry("invalid response")
        errors = data.get("errors", [])
        if not isinstance(errors, list):
            return self._retry("invalid response")
        if errors:
            if all(_write_error(error) for error in errors):
                return self._retry("server write failed")
            return self._permanent("entry rejected")
        processed, skipped = data.get("processed", []), data.get("skipped", [])
        if not isinstance(processed, list) or not isinstance(skipped, list):
            return self._retry("unexpected response")
        if processed:
            if (
                not skipped
                and len(processed) == 1
                and _processed_weight(processed[0], payload, self._local_timezone)
            ):
                return SyncOk()
            return self._retry("unexpected response")
        if _contains(skipped, payload):
            return self._permanent("entry skipped")
        return self._retry("unexpected response")

    async def push(self, reading: DayReading) -> SyncResult:
        try:
            return await asyncio.to_thread(self._push, reading)
        except Exception as error:  # noqa: BLE001
            return self._retry(type(error).__name__)

    def _health(self) -> HealthResult:
        try:
            data = self._json(Request(f"{self._url}/api/health", method="GET"))
        except HTTPError as error:
            with error:
                return HealthResult(False, redact("health request failed", self._key))
        except (
            URLError,
            OSError,
            HTTPException,
            ValueError,
            RecursionError,
            OverflowError,
        ):
            return HealthResult(False, redact("health request failed", self._key))
        return HealthResult(isinstance(data, dict) and data.get("status") == "UP")

    async def health(self) -> HealthResult:
        try:
            return await asyncio.to_thread(self._health)
        except Exception:  # noqa: BLE001
            return HealthResult(False, redact("health request failed", self._key))
