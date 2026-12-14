import asyncio
import json
import secrets
import socket
import subprocess
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from urllib.error import URLError
from zoneinfo import ZoneInfo

import pytest

from renpho_scale import ScaleError, cli
from renpho_scale.daemon.config import Config, SinkConfig
from renpho_scale.daemon.sync import (
    DayReading,
    HealthResult,
    SyncOk,
    SyncPermanent,
    SyncRetryable,
    SyncSink,
    build_sinks,
)
from renpho_scale.sinks.sparkyfitness import SparkyFitnessSink, redact

TODAY = date(2030, 1, 2)
NOW = datetime(2030, 1, 3, 1, 2, tzinfo=UTC)
READING = DayReading(TODAY, "weight", 63.123, "kg", NOW, "stored", 17)
ENV = "EXAMPLE_SYNC_CREDENTIAL"
PROCESSED = {
    "processed": [
        {
            "type": "weight",
            "status": "success",
            "data": {
                "id": "example-row",
                "entry_date": TODAY.isoformat(),
                "weight": "63.12",
            },
        }
    ]
}


@dataclass
class Reply:
    status: int = 200
    response: object = field(default_factory=lambda: PROCESSED)
    headers: dict = field(default_factory=dict)
    wait: Event | None = None


@pytest.fixture
def endpoint():
    reply = Reply()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            length = int(self.headers.get("Content-Length", 0))
            content = self.rfile.read(length)
            requests.append((self.command, self.path, dict(self.headers), content))
            if reply.wait is not None:
                reply.wait.wait(2)
            payload = reply.response
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode()
            try:
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                # The client may have timed out by the time the test releases us.
                pass

        do_POST = respond
        do_GET = respond

        def log_message(self, *_args):
            pass

    # No public network or fixed address: the OS supplies a loopback socket.
    _, _, _, _, address = socket.getaddrinfo(
        None, 0, socket.AF_INET, socket.SOCK_STREAM
    )[0]
    with ThreadingHTTPServer(address, Handler) as server:
        thread = Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            host, port = server.server_address
            yield f"http://{host}:{port}", reply, requests
        finally:
            if reply.wait is not None:
                reply.wait.set()
            server.shutdown()
            thread.join(timeout=2)


@pytest.fixture
def credential(monkeypatch):
    key = secrets.token_urlsafe(24)
    monkeypatch.setenv(ENV, key)
    return key


def _sink(endpoint, **kwargs):
    return SparkyFitnessSink(
        "example", base_url=endpoint[0], api_key_env=ENV, clock=lambda: NOW, **kwargs
    )


def test_push_shape_has_weight_only_and_uses_local_day(endpoint, credential):
    sink = _sink(endpoint, source="example-source")
    assert isinstance(sink, SyncSink)
    assert asyncio.run(sink.push(READING)) == SyncOk()
    [(method, path, headers, body)] = endpoint[2]
    assert (method, path) == ("POST", "/api/measurements/health-data")
    assert headers["Authorization"] == f"Bearer {credential}"
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body) == [
        {
            "type": "weight",
            "value": 63.12,
            "unit": "kg",
            "date": "2030-01-02",
            "timestamp": "2030-01-03T01:02:00+00:00",
            "source": "example-source",
        }
    ]
    assert credential not in repr(sink)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            200,
            {"errors": ["synthetic validation detail"]},
            SyncPermanent("entry rejected"),
        ),
        (
            200,
            {"errors": [{"error": "Failed to process entry: synthetic detail"}]},
            SyncRetryable("server write failed"),
        ),
        (
            200,
            {
                "errors": ["Failed to process entry"],
                "processed": PROCESSED["processed"],
            },
            SyncRetryable("server write failed"),
        ),
        (200, {"skipped": PROCESSED["processed"]}, SyncPermanent("entry skipped")),
        (
            200,
            {"processed": [{"type": "weight", "date": "2030-01-01"}]},
            SyncRetryable("unexpected response"),
        ),
        (200, {"processed": [], "errors": {}}, SyncRetryable("invalid response")),
        (200, b"not-json", SyncRetryable("invalid response")),
        (200, [], SyncRetryable("invalid response")),
        (401, {}, SyncPermanent("auth rejected")),
        (403, {}, SyncPermanent("auth rejected")),
        (400, {}, SyncPermanent("request rejected")),
        (404, {}, SyncPermanent("request rejected")),
        (422, {}, SyncPermanent("request rejected")),
        (451, {}, SyncPermanent("request rejected")),
        (408, {}, SyncRetryable("server unavailable")),
        (429, {}, SyncRetryable("rate limited")),
        (500, {}, SyncRetryable("server unavailable")),
        (503, {}, SyncRetryable("server unavailable")),
    ],
)
def test_response_mapping(endpoint, credential, status, body, expected):
    reply = endpoint[1]
    reply.status, reply.response = status, body
    assert asyncio.run(_sink(endpoint).push(READING)) == expected


@pytest.mark.parametrize(
    "row",
    [
        {"weight": "63.13", "entry_date": "2030-01-02"},
        {"weight": 63.11, "entry_date": "2030-01-02T00:00:00.000Z"},
        {"weight": "63.1200", "entry_date": "2030-01-02 12:00:00"},
        {"id": "example-row"},
    ],
)
def test_processed_weight_accepts_valid_driver_variations(endpoint, credential, row):
    endpoint[1].response = {
        "processed": [{"type": "weight", "status": "success", "data": row}]
    }
    assert asyncio.run(_sink(endpoint).push(READING)) == SyncOk()


@pytest.mark.parametrize(
    ("timestamp", "accepted"),
    [
        ("2030-01-04T23:30:00-03:00", False),
        ("2030-01-03T00:30:00+02:00", True),
        ("2030-01-02T23:30:00-03:00", True),
        ("2030-01-03T12:00:00Z", False),
        ("2030-01-03T01:00:00", False),
        ("9999-12-31T23:30:00-03:00", False),
    ],
)
def test_processed_timestamp_must_identify_the_submitted_day(
    endpoint, credential, timestamp, accepted
):
    endpoint[1].response = {
        "processed": [
            {"type": "weight", "status": "success", "data": {"entry_date": timestamp}}
        ]
    }
    expected = SyncOk() if accepted else SyncRetryable("unexpected response")
    assert asyncio.run(_sink(endpoint).push(READING)) == expected


@pytest.mark.parametrize(
    ("zone", "timestamp"),
    [
        (None, "2030-01-03T03:00:00Z"),
        ("Australia/Sydney", "2030-01-01T22:30:00Z"),
    ],
)
def test_processed_timestamp_can_match_the_daemon_timezone(
    endpoint, credential, zone, timestamp
):
    settings = SinkConfig(
        "example",
        "sparkyfitness",
        options={"base_url": endpoint[0], "api_key_env": ENV},
    )
    config = Config(sinks=(settings,))
    if zone is not None:
        config = replace(config, timezone=ZoneInfo(zone))
    (sink,) = build_sinks(config)
    endpoint[1].response = {
        "processed": [
            {"type": "weight", "status": "success", "data": {"entry_date": timestamp}}
        ]
    }
    assert asyncio.run(sink.push(READING)) == SyncOk()
    endpoint[1].response["processed"][0]["data"]["entry_date"] = timestamp[:-1]
    assert asyncio.run(sink.push(READING)) == SyncRetryable("unexpected response")


@pytest.mark.parametrize(
    "processed",
    [
        {"type": "weight", "status": "success", "data": {}},
        [None],
        [{"type": "weight", "data": {"weight": "63.12"}}],
        [{"type": "other", "status": "success", "data": {}}],
        [{"type": "weight", "status": "failed", "data": {}}],
        [{"type": "weight", "status": "success", "data": []}],
        [{"type": "weight", "status": "success"}],
        [{"type": "weight", "status": "success", "data": {}, "extra": True}],
        PROCESSED["processed"] * 2,
        [*PROCESSED["processed"], {"type": "other"}],
    ],
)
def test_unexpected_processed_shape_is_not_acknowledged(
    endpoint, credential, processed
):
    endpoint[1].response = {"processed": processed}
    assert asyncio.run(_sink(endpoint).push(READING)) == SyncRetryable(
        "unexpected response"
    )


@pytest.mark.parametrize(
    "row",
    [
        {"weight": "63.1301"},
        {"weight": 63.10},
        {"weight": "not a number"},
        {"weight": "NaN"},
        {"weight": True},
        {"weight": None},
        {"entry_date": "2030-01-03"},
        {"entry_date": "2030-01-03T00:00:00Z"},
        {"entry_date": "2030-01-03 12:00:00-03:00"},
        {"entry_date": "unknown"},
    ],
)
def test_mismatched_processed_weight_or_day_is_not_acknowledged(
    endpoint, credential, row, caplog
):
    endpoint[1].response = {
        "processed": [
            {
                "type": "weight",
                "status": "success",
                "data": {**row, "private": credential},
            }
        ]
    }
    result = asyncio.run(_sink(endpoint).push(READING))
    assert result == SyncRetryable("unexpected response")
    assert credential not in repr(result)
    assert caplog.text == ""


def test_processed_and_skipped_together_are_unexpected(endpoint, credential):
    endpoint[1].response = {**PROCESSED, "skipped": [{"type": "weight"}]}
    assert asyncio.run(_sink(endpoint).push(READING)) == SyncRetryable(
        "unexpected response"
    )


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("135", 135),
        (format_datetime(NOW + timedelta(seconds=90), usegmt=True), 90),
        (format_datetime(NOW - timedelta(seconds=90), usegmt=True), None),
        ("invalid", None),
    ],
)
def test_rate_limit_retry_after(endpoint, credential, header, seconds):
    reply = endpoint[1]
    reply.status = 429
    reply.headers["Retry-After"] = header
    assert asyncio.run(_sink(endpoint).push(READING)) == SyncRetryable(
        "rate limited", seconds
    )


def test_http_timeout_and_connection_error(endpoint, credential, monkeypatch):
    endpoint[1].wait = Event()
    sink = _sink(endpoint, timeout_seconds=0.05)
    assert asyncio.run(sink.push(READING)) == SyncRetryable("connection unavailable")
    endpoint[1].wait.set()

    def unavailable(*_args, **_kwargs):
        raise URLError(f"Bearer {credential}")

    monkeypatch.setattr(sink._opener, "open", unavailable)
    result = asyncio.run(sink.push(READING))
    assert result == SyncRetryable("connection unavailable")
    assert credential not in repr(result)

    def unexpected(*_args, **_kwargs):
        raise RuntimeError(f"Bearer {credential}")

    monkeypatch.setattr(sink._opener, "open", unexpected)
    assert asyncio.run(sink.push(READING)) == SyncRetryable("RuntimeError")


def test_does_not_forward_authorization_on_redirect(endpoint, credential):
    reply = endpoint[1]
    reply.status = 307
    reply.headers["Location"] = f"{endpoint[0]}/redirected"
    assert asyncio.run(_sink(endpoint).push(READING)) == SyncPermanent(
        "request rejected"
    )
    assert len(endpoint[2]) == 1


@pytest.mark.parametrize(
    ("response", "healthy"), [({"status": "UP"}, True), ({"status": "DOWN"}, False)]
)
def test_health_uses_get_without_credentials(endpoint, credential, response, healthy):
    endpoint[1].response = response
    assert asyncio.run(_sink(endpoint).health()) == HealthResult(healthy)
    [(method, path, headers, body)] = endpoint[2]
    assert (method, path, body) == ("GET", "/api/health", b"")
    assert "Authorization" not in headers


def test_file_credential_must_be_private_and_exist(endpoint, credential, tmp_path):
    path = tmp_path / "credential"
    kwargs = {
        "base_url": endpoint[0],
        "api_key_file": path.name,
        "config_dir": tmp_path,
    }
    with pytest.raises(ScaleError, match="credential file"):
        SparkyFitnessSink("example", **kwargs)
    path.write_text(credential + "\n")
    for mode in (0o640, 0o604):
        path.chmod(mode)
        with pytest.raises(ScaleError, match="private regular file") as error:
            SparkyFitnessSink("example", **kwargs)
        assert credential not in str(error.value)
    path.chmod(0o600)
    sink = SparkyFitnessSink("example", **kwargs)
    assert asyncio.run(sink.push(READING)) == SyncOk()
    assert endpoint[2][0][2]["Authorization"] == f"Bearer {credential}"


@pytest.mark.parametrize("account", [None, "example-account"])
def test_keychain_runner_and_private_errors(endpoint, credential, account):
    def runner(args, **kwargs):
        expected = ["security", "find-generic-password", "-s", "example-service"]
        if account is not None:
            expected.extend(["-a", account])
        assert args == [*expected, "-w"]
        assert kwargs == {
            "capture_output": True,
            "text": True,
            "check": True,
            "timeout": 15,
        }
        return subprocess.CompletedProcess(args, 0, stdout=credential + "\n")

    options = {
        "base_url": endpoint[0],
        "platform": "darwin",
        "keychain_service": "example-service",
        "keychain_account": account,
    }
    sink = SparkyFitnessSink("example", runner=runner, **options)
    assert asyncio.run(sink.push(READING)) == SyncOk()
    assert endpoint[2][0][2]["Authorization"] == f"Bearer {credential}"

    def failing(args, **_kwargs):
        raise subprocess.CalledProcessError(
            1, args, output=credential, stderr=f"Bearer {credential}"
        )

    with pytest.raises(
        ScaleError, match="Cannot read the keychain credential"
    ) as error:
        SparkyFitnessSink("example", runner=failing, **options)
    assert credential not in repr(error.value)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"api_key_env": ENV, "api_key_file": "credential"},
        {"api_key_env": ENV, "keychain_account": "example-account"},
        {"api_key_env": "EXAMPLE_MISSING_CREDENTIAL"},
        {"keychain_service": "example-service", "platform": "linux"},
    ],
)
def test_invalid_credential_sources(endpoint, credential, options):
    with pytest.raises(ScaleError) as error:
        SparkyFitnessSink("example", base_url=endpoint[0], **options)
    assert credential not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "fitness.example.invalid",
        "file:///example",
        "https://example@fitness.example.invalid",
        "https://fitness.example.invalid?example=1",
        "https://fitness.example.invalid:invalid",
    ],
)
def test_base_url_validation(credential, url):
    with pytest.raises(ScaleError, match="base_url"):
        SparkyFitnessSink("example", base_url=url, api_key_env=ENV)


def test_repeated_bearer_values_are_redacted(credential):
    other = secrets.token_urlsafe(18)
    actual = redact(f"{credential} Bearer {other}; bearer {credential}", credential)
    assert credential not in actual
    assert other not in actual


def test_server_cannot_leak_credentials_in_result_logs_or_cli_status(
    endpoint, credential, tmp_path, caplog, capsys
):
    reply = endpoint[1]
    reply.response = {"errors": [f"rejected: {credential} Bearer {credential}"]}
    sink = _sink(endpoint)
    assert asyncio.run(sink.push(READING)) == SyncPermanent("entry rejected")
    reply.response = {"status": "UP", "note": credential}
    config = tmp_path / "config.toml"
    config.write_text(
        'store_path = "readings.sqlite"\n[[sinks]]\nname = "example"\n'
        f'type = "sparkyfitness"\nbase_url = "{endpoint[0]}"\napi_key_env = "{ENV}"\n'
    )
    assert cli.main(["daemon", "sinks", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["result"]["sinks"][0]["healthy"] is True
    assert all(
        credential not in text
        for text in (repr(sink), caplog.text, captured.out, captured.err)
    )
