import ast
import hashlib
import hmac
import http.client
import io
import json
import logging
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import urllib.response
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import BotoCoreError, ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("API_KEYS_TABLE", "test-api-keys")
os.environ.setdefault("JOBS_TABLE", "test-jobs")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import webhook_consumer as wc


def _addrinfo(*ips):
    return [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 443, 0, 0))
        if ":" in ip
        else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
        for ip in ips
    ]


def _validate(url):
    return wc._validate_webhook_url(url, time.monotonic() + 5)


def test_rejects_non_https_scheme():
    with pytest.raises(wc.WebhookRejectedError):
        _validate("http://example.com/hook")


def test_rejects_missing_host():
    with pytest.raises(wc.WebhookRejectedError):
        _validate("https:///hook")


@pytest.mark.parametrize(
    "ip",
    [
        "169.254.169.254",  # cloud metadata
        "127.0.0.1",  # loopback
        "10.0.0.5",  # RFC1918
        "192.168.1.1",  # RFC1918
        "0.0.0.0",  # unspecified
        "224.0.0.1",  # multicast
        "100.64.0.1",  # carrier-grade NAT (not globally routable)
        "::1",  # IPv6 loopback
        "fc00::1",  # IPv6 unique local
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "64:ff9b::7f00:1",  # NAT64-embedded loopback
        "64:ff9b::a9fe:a9fe",  # NAT64-embedded metadata address
        "::127.0.0.1",  # IPv4-compatible loopback
        "::a9fe:a9fe",  # IPv4-compatible metadata address
        "::ffff:0:7f00:1",  # SIIT-translated loopback
        "::ffff:0:a9fe:a9fe",  # SIIT-translated metadata address
    ],
)
def test_rejects_literal_disallowed_ips(ip):
    with pytest.raises(wc.WebhookRejectedError):
        _validate(f"https://{ip}/hook")


def test_accepts_literal_public_ip():
    _validate("https://8.8.8.8/hook")


def test_rejects_hostname_resolving_to_private_ip():
    with (
        patch.object(wc.socket, "getaddrinfo", return_value=_addrinfo("10.1.2.3")),
        pytest.raises(wc.WebhookRejectedError),
    ):
        _validate("https://internal.example.com/hook")


def test_rejects_hostname_when_any_resolved_ip_is_disallowed():
    with (
        patch.object(
            wc.socket,
            "getaddrinfo",
            return_value=_addrinfo("8.8.8.8", "169.254.169.254"),
        ),
        pytest.raises(wc.WebhookRejectedError),
    ):
        _validate("https://mixed.example.com/hook")


def test_accepts_hostname_resolving_to_public_ips():
    with patch.object(
        wc.socket, "getaddrinfo", return_value=_addrinfo("8.8.8.8", "1.1.1.1")
    ):
        _validate("https://public.example.com/hook")


def test_rejects_unresolvable_hostname():
    with (
        patch.object(
            wc.socket,
            "getaddrinfo",
            side_effect=socket.gaierror(socket.EAI_NONAME, "no such host"),
        ),
        pytest.raises(wc.WebhookRejectedError),
    ):
        _validate("https://nowhere.example.com/hook")


def test_transient_dns_failure_propagates_for_retry():
    with (
        patch.object(
            wc.socket,
            "getaddrinfo",
            side_effect=socket.gaierror(socket.EAI_AGAIN, "try again"),
        ),
        pytest.raises(socket.gaierror),
    ):
        _validate("https://flaky.example.com/hook")


def test_no_redirect_handler_blocks_redirects():
    handler = wc._NoRedirectHandler()
    assert (
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example")
        is None
    )


# --- get_webhook_config ---


def _ddb(item=None):
    """A low-level DynamoDB client whose get_item returns item in wire format"""
    client = MagicMock()
    serialize = TypeSerializer().serialize
    client.get_item.return_value = (
        {} if item is None else {"Item": {k: serialize(v) for k, v in item.items()}}
    )
    return client


def test_get_webhook_config_returns_config_for_active_client():
    client = _ddb(
        {
            "client_id": "c1",
            "active": True,
            "webhook_url": "https://example.com/hook",
            "webhook_secret": "shh",
        }
    )

    config = wc.get_webhook_config(client, "c1")

    assert config == {
        "webhook_url": "https://example.com/hook",
        "webhook_secret": "shh",
    }
    client.get_item.assert_called_once_with(
        TableName=wc.API_KEYS_TABLE_NAME,
        Key={"client_id": {"S": "c1"}},
        ConsistentRead=True,
    )


def test_get_webhook_config_returns_none_for_inactive_client():
    client = _ddb({"client_id": "c1", "active": False, "webhook_url": "https://x"})

    assert wc.get_webhook_config(client, "c1") is None


@pytest.mark.parametrize(
    "flag",
    [{"active": "false"}, {"active": "true"}, {"active": Decimal(1)}, {}],
    ids=["false-string", "true-string", "number", "missing"],
)
def test_get_webhook_config_requires_boolean_true_active_flag(flag):
    client = _ddb(
        {
            "client_id": "c1",
            "webhook_url": "https://example.com/hook",
            "webhook_secret": "shh",
            **flag,
        }
    )

    assert wc.get_webhook_config(client, "c1") is None


def test_get_webhook_config_returns_none_when_missing():
    assert wc.get_webhook_config(_ddb(), "c1") is None


@pytest.mark.parametrize(
    "error",
    [
        ClientError(
            {"Error": {"Code": "InternalServerError", "Message": "boom"}}, "GetItem"
        ),
        BotoCoreError(),
        RuntimeError("unexpected"),
    ],
    ids=["client-error", "botocore-error", "generic"],
)
@pytest.mark.parametrize(
    "read",
    [
        lambda client: wc.get_webhook_config(client, "c1"),
        lambda client: wc.get_job_summary(client, "c1", "j1"),
    ],
    ids=["config", "summary"],
)
def test_dynamodb_errors_propagate(read, error):
    client = _ddb()
    client.get_item.side_effect = error

    with pytest.raises(type(error)):
        read(client)


# --- get_job_summary ---


def test_get_job_summary_returns_summary_when_present():
    client = _ddb({"client_id": "c1", "job_id": "j1", "result_summary": "the summary"})

    assert wc.get_job_summary(client, "c1", "j1") == "the summary"
    client.get_item.assert_called_once_with(
        TableName=wc.JOBS_TABLE_NAME,
        Key={"client_id": {"S": "c1"}, "job_id": {"S": "j1"}},
        ConsistentRead=True,
    )


def test_get_job_summary_falls_back_when_summary_missing():
    client = _ddb({"client_id": "c1", "job_id": "j1"})

    assert wc.get_job_summary(client, "c1", "j1") == "No summary available"


def test_get_job_summary_returns_none_when_item_absent():
    assert wc.get_job_summary(_ddb(), "c1", "j1") is None


# --- lambda_handler ---


def _record(client_id="c1", job_id="j1", message_id="m1"):
    return {
        "messageId": message_id,
        "body": json.dumps({"client_id": client_id, "job_id": job_id}),
    }


def _fail_for(*client_ids):
    """A send_webhook_notification stand-in that does not depend on thread ordering"""

    def send(url, secret, client_id, job_id, summary):
        if client_id in client_ids:
            raise RuntimeError("delivery failed")

    return send


def test_lambda_handler_skips_malformed_message_no_failure():
    event = {"Records": [{"messageId": "m1", "body": json.dumps({"client_id": "c1"})}]}

    with (
        patch.object(wc, "get_webhook_config") as mock_config,
        patch.object(wc, "get_job_summary") as mock_summary,
        patch.object(wc, "send_webhook_notification") as mock_send,
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    mock_config.assert_not_called()
    mock_summary.assert_not_called()
    mock_send.assert_not_called()


def test_lambda_handler_skips_when_no_webhook_config():
    event = {"Records": [_record()]}

    with (
        patch.object(wc, "get_webhook_config", return_value=None),
        patch.object(wc, "get_job_summary") as mock_summary,
        patch.object(wc, "send_webhook_notification") as mock_send,
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    mock_summary.assert_not_called()
    mock_send.assert_not_called()


def test_lambda_handler_skips_when_missing_webhook_url_or_secret():
    event = {"Records": [_record()]}

    with (
        patch.object(
            wc,
            "get_webhook_config",
            return_value={"webhook_url": None, "webhook_secret": "shh"},
        ),
        patch.object(wc, "get_job_summary") as mock_summary,
        patch.object(wc, "send_webhook_notification") as mock_send,
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    mock_summary.assert_not_called()
    mock_send.assert_not_called()


def test_lambda_handler_skips_when_summary_missing():
    event = {"Records": [_record()]}

    with (
        patch.object(
            wc,
            "get_webhook_config",
            return_value={
                "webhook_url": "https://example.com/hook",
                "webhook_secret": "shh",
            },
        ),
        patch.object(wc, "get_job_summary", return_value=None),
        patch.object(wc, "send_webhook_notification") as mock_send,
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    mock_send.assert_not_called()


def test_lambda_handler_success_path_calls_send():
    event = {"Records": [_record()]}

    with (
        patch.object(
            wc,
            "get_webhook_config",
            return_value={
                "webhook_url": "https://example.com/hook",
                "webhook_secret": "shh",
            },
        ),
        patch.object(wc, "get_job_summary", return_value="a summary"),
        patch.object(wc, "send_webhook_notification") as mock_send,
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    mock_send.assert_called_once_with(
        "https://example.com/hook", "shh", "c1", "j1", "a summary"
    )


def test_lambda_handler_collaborator_exception_yields_batch_item_failure():
    event = {"Records": [_record(message_id="m-err")]}

    with (
        patch.object(
            wc,
            "get_webhook_config",
            return_value={
                "webhook_url": "https://example.com/hook",
                "webhook_secret": "shh",
            },
        ),
        patch.object(wc, "get_job_summary", return_value="a summary"),
        patch.object(
            wc, "send_webhook_notification", side_effect=RuntimeError("delivery failed")
        ),
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-err"}]}


def test_lambda_handler_dynamodb_error_yields_batch_item_failure():
    event = {"Records": [_record(message_id="m-ddb")]}
    err = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}},
        "GetItem",
    )

    with (
        patch.object(wc, "get_webhook_config", side_effect=err),
        patch.object(wc, "send_webhook_notification") as mock_send,
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-ddb"}]}
    mock_send.assert_not_called()


def test_lambda_handler_url_validation_error_is_not_a_batch_failure():
    event = {"Records": [_record(message_id="m-ssrf")]}

    with (
        patch.object(
            wc,
            "get_webhook_config",
            return_value={
                "webhook_url": "https://10.0.0.5/hook",
                "webhook_secret": "shh",
            },
        ),
        patch.object(wc, "get_job_summary", return_value="a summary"),
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}


def test_lambda_handler_multi_record_partial_failure():
    event = {
        "Records": [
            _record(client_id="c1", job_id="j1", message_id="m-ok"),
            _record(client_id="c2", job_id="j2", message_id="m-fail"),
        ]
    }

    with (
        patch.object(
            wc,
            "get_webhook_config",
            return_value={
                "webhook_url": "https://example.com/hook",
                "webhook_secret": "shh",
            },
        ),
        patch.object(wc, "get_job_summary", return_value="a summary"),
        patch.object(wc, "send_webhook_notification", side_effect=_fail_for("c2")),
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-fail"}]}


# --- send_webhook_notification ---


class _FakeHTTPResponse:
    def __init__(self, status):
        self._status = status

    def getcode(self):
        return self._status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class _FakeOpener:
    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc
        self.last_request = None

    def open(self, req, timeout=None):
        self.last_request = req
        if self._exc is not None:
            raise self._exc
        return self._response


def test_send_webhook_notification_success_sends_correct_signature():
    fake_opener = _FakeOpener(response=_FakeHTTPResponse(200))

    with (
        patch.object(wc.urllib.request, "build_opener", return_value=fake_opener),
        patch.object(wc.time, "time", return_value=1_700_000_000.9),
    ):
        result = wc.send_webhook_notification(
            "https://8.8.8.8/hook", "secret123", "c1", "j1", "a summary"
        )

    assert result is True
    sent_req = fake_opener.last_request
    expected_v1 = hmac.new(b"secret123", sent_req.data, hashlib.sha256).hexdigest()
    expected_v2 = hmac.new(
        b"secret123", b"1700000000." + sent_req.data, hashlib.sha256
    ).hexdigest()
    assert sent_req.get_header("X-secureagents-signature") == expected_v1
    assert sent_req.get_header("X-secureagents-timestamp") == "1700000000"
    assert sent_req.get_header("X-secureagents-signature-v2") == expected_v2
    assert sent_req.get_header("X-webhook-delivery-id") == "evt_j1"
    assert json.loads(sent_req.data) == {
        "event": "JOB_COMPLETED",
        "client_id": "c1",
        "job_id": "j1",
        "status": "COMPLETED",
        "summary": "a summary",
    }


def _http_error(code):
    return urllib.error.HTTPError(
        "https://8.8.8.8/hook", code, "msg", {}, io.BytesIO(b"")
    )


@pytest.mark.parametrize("code", [400, 401, 403, 404, 410, 422, 301, 302])
def test_send_webhook_notification_permanent_http_status_raises_rejected(code):
    fake_opener = _FakeOpener(exc=_http_error(code))

    with (
        patch.object(wc.urllib.request, "build_opener", return_value=fake_opener),
        pytest.raises(wc.WebhookRejectedError),
    ):
        wc.send_webhook_notification(
            "https://8.8.8.8/hook", "secret123", "c1", "j1", "a summary"
        )


@pytest.mark.parametrize("code", [408, 429, 500, 502, 503])
def test_send_webhook_notification_transient_http_status_reraises(code):
    fake_opener = _FakeOpener(exc=_http_error(code))

    with (
        patch.object(wc.urllib.request, "build_opener", return_value=fake_opener),
        pytest.raises(wc.WebhookTransientError) as exc_info,
    ):
        wc.send_webhook_notification(
            "https://8.8.8.8/hook", "secret123", "c1", "j1", "a summary"
        )

    assert str(exc_info.value) == f"Webhook receiver returned HTTP {code}"


@pytest.mark.parametrize(
    "exc", [urllib.error.URLError("refused"), TimeoutError("timed out")]
)
def test_send_webhook_notification_network_errors_reraise(exc):
    fake_opener = _FakeOpener(exc=exc)

    with (
        patch.object(wc.urllib.request, "build_opener", return_value=fake_opener),
        pytest.raises(type(exc)),
    ):
        wc.send_webhook_notification(
            "https://8.8.8.8/hook", "secret123", "c1", "j1", "a summary"
        )


class _FakeHTTPSHandler(urllib.request.BaseHandler):
    """Stands in for the pinned HTTPS handler so the rest of the urllib chain
    (HTTPErrorProcessor, redirect handler) runs for real."""

    # Lower than the default HTTPSHandler (500) so this opener never touches the network.
    handler_order = 100

    def __init__(self, code, headers=None):
        self._code = code
        self._headers = headers or {}

    def https_open(self, req):
        resp = urllib.response.addinfourl(
            io.BytesIO(b""), http.client.HTTPMessage(), req.full_url, self._code
        )
        resp.msg = "x"
        for k, v in self._headers.items():
            resp.headers[k] = v
        return resp


@pytest.mark.parametrize(
    "code,headers,expected",
    [
        (500, {}, wc.WebhookTransientError),
        (302, {"Location": "https://evil.example/"}, wc.WebhookRejectedError),
        (404, {}, wc.WebhookRejectedError),
    ],
)
def test_real_urllib_chain_raises_http_error_for_non_2xx(code, headers, expected):
    real_build_opener = urllib.request.build_opener

    def build(*handlers):
        return real_build_opener(
            wc._NoRedirectHandler, _FakeHTTPSHandler(code, headers)
        )

    with (
        patch.object(wc.urllib.request, "build_opener", side_effect=build),
        pytest.raises(expected),
    ):
        wc.send_webhook_notification(
            "https://8.8.8.8/hook", "secret123", "c1", "j1", "a summary"
        )


def test_real_urllib_chain_2xx_succeeds():
    real_build_opener = urllib.request.build_opener

    with patch.object(
        wc.urllib.request,
        "build_opener",
        side_effect=lambda *h: real_build_opener(_FakeHTTPSHandler(204)),
    ):
        assert wc.send_webhook_notification(
            "https://8.8.8.8/hook", "secret123", "c1", "j1", "a summary"
        )


def test_send_webhook_notification_validation_failure_skips_build_opener():
    with (
        patch.object(wc.urllib.request, "build_opener") as mock_build_opener,
        pytest.raises(wc.WebhookRejectedError),
    ):
        wc.send_webhook_notification(
            "https://10.0.0.5/hook", "secret123", "c1", "j1", "a summary"
        )

    mock_build_opener.assert_not_called()


def test_send_webhook_notification_pins_connection_to_validated_ip_dns_rebinding():
    """Regression test for the DNS-rebinding TOCTOU: the hostname must be
    resolved exactly once, and the raw TCP connect must target the IP that
    was actually validated - not whatever a second, independent resolution
    at connect time might return (e.g. an attacker flipping DNS to a
    private/link-local address between validation and connect)."""
    with (
        patch.object(
            wc.socket,
            "getaddrinfo",
            side_effect=[_addrinfo("8.8.8.8"), _addrinfo("169.254.169.254")],
        ) as mock_getaddrinfo,
        patch.object(
            wc.socket,
            "create_connection",
            side_effect=RuntimeError("stop before real network I/O"),
        ) as mock_create_connection,
        pytest.raises(RuntimeError),
    ):
        wc.send_webhook_notification(
            "https://rebind.example.com/hook", "secret123", "c1", "j1", "a summary"
        )

    mock_getaddrinfo.assert_called_once()
    mock_create_connection.assert_called_once()
    connect_address = mock_create_connection.call_args[0][0]
    assert connect_address[0] == "8.8.8.8"


# --- handler: permanent vs transient delivery failures ---

_CONFIG = {"webhook_url": "https://example.com/hook", "webhook_secret": "shh"}


def test_lambda_handler_permanent_http_rejection_is_not_a_batch_failure():
    event = {"Records": [_record(message_id="m-404")]}

    with (
        patch.object(wc, "get_webhook_config", return_value=_CONFIG),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(
            wc, "send_webhook_notification", side_effect=wc.WebhookRejectedError("x")
        ),
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}


@pytest.mark.parametrize(
    "exc", [_http_error(503), urllib.error.URLError("down"), TimeoutError("t")]
)
def test_lambda_handler_transient_delivery_failure_is_a_batch_failure(exc):
    event = {"Records": [_record(message_id="m-503")]}

    with (
        patch.object(wc, "get_webhook_config", return_value=_CONFIG),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(wc, "send_webhook_notification", side_effect=exc),
    ):
        result = wc.lambda_handler(event, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-503"}]}


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "[]",
        "null",
        '"s"',
        json.dumps({"client_id": 5, "job_id": "j"}),
        json.dumps({"client_id": "c", "job_id": ["j"]}),
        json.dumps({"client_id": "", "job_id": "j"}),
        json.dumps({"client_id": None, "job_id": "j"}),
        json.dumps({"job_id": "j"}),
        None,
    ],
)
def test_lambda_handler_malformed_bodies_are_dropped(body):
    record = {"messageId": "m1"}
    if body is not None:
        record["body"] = body
    else:
        record["body"] = None

    with (
        patch.object(wc, "get_webhook_config") as mock_config,
        patch.object(wc, "send_webhook_notification") as mock_send,
    ):
        result = wc.lambda_handler({"Records": [record]}, None)

    assert result == {"batchItemFailures": []}
    mock_config.assert_not_called()
    mock_send.assert_not_called()


def test_lambda_handler_missing_body_key_is_dropped():
    with patch.object(wc, "get_webhook_config") as mock_config:
        result = wc.lambda_handler({"Records": [{"messageId": "m1"}]}, None)

    assert result == {"batchItemFailures": []}
    mock_config.assert_not_called()


# --- logs must not carry URL secrets ---


def test_validation_failure_logs_do_not_leak_url_secrets(caplog):
    event = {"Records": [_record()]}
    cfg = {
        "webhook_url": "http://hooks.example.com/T0KEN123?sig=abc",
        "webhook_secret": "shh",
    }

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(wc, "get_webhook_config", return_value=cfg),
        patch.object(wc, "get_job_summary", return_value="s"),
    ):
        wc.lambda_handler(event, None)

    assert "T0KEN123" not in caplog.text
    assert "sig=abc" not in caplog.text


@pytest.mark.parametrize(
    "exc,detail",
    [
        (_http_error(500), "HTTP 500"),
        (http.client.BadStatusLine("T0KEN123"), "BadStatusLine"),
        (http.client.InvalidURL("bad /T0KEN123?sig=abc"), "InvalidURL"),
        (urllib.error.URLError("refused"), "URLError"),
        (TimeoutError("slow"), "TimeoutError"),
    ],
    ids=["http-status", "bad-response", "invalid-url", "connect", "timeout"],
)
def test_retry_log_names_the_client_and_cause_but_not_the_url(caplog, exc, detail):
    cfg = {
        "webhook_url": "https://hooks.example.com/T0KEN123?sig=abc",
        "webhook_secret": "shh",
    }

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(wc, "get_webhook_config", return_value=cfg),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(wc, "_validate_webhook_url", return_value=["8.8.8.8"]),
        patch.object(
            wc.urllib.request, "build_opener", return_value=_FakeOpener(exc=exc)
        ),
    ):
        result = wc.lambda_handler({"Records": [_record(client_id="client-7")]}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert len(caplog.records) == 1
    assert "(client client-7)" in caplog.records[0].getMessage()
    assert detail in caplog.text
    assert "T0KEN123" not in caplog.text
    assert "sig=abc" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pw@8.8.8.8/hook",
        "https://user@8.8.8.8/hook",
        "https://8.8.8.8:notaport/hook",
        "https://[bad/hook",
    ],
)
def test_rejects_userinfo_and_unparseable_urls(url):
    with pytest.raises(wc.WebhookRejectedError) as exc_info:
        _validate(url)

    assert "pw" not in str(exc_info.value)


@pytest.mark.parametrize(
    "path", ["/T0KEN123?sig=a b", "/T0KEN123\r\nX: y", "/T0KENé123", "/T0KEN\t1"]
)
def test_invalid_char_urls_dropped_without_leaking_token(caplog, path):
    cfg = {"webhook_url": f"https://8.8.8.8{path}", "webhook_secret": "shh"}

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(wc, "get_webhook_config", return_value=cfg),
        patch.object(wc, "get_job_summary", return_value="s"),
    ):
        result = wc.lambda_handler({"Records": [_record()]}, None)

    assert result == {"batchItemFailures": []}
    assert "T0KEN" not in caplog.text


def test_invalid_url_from_http_client_is_retried_without_url():
    fake_opener = _FakeOpener(exc=http.client.InvalidURL("URL can't contain /T0KEN"))

    with (
        patch.object(wc, "_validate_webhook_url", return_value=["8.8.8.8"]),
        patch.object(wc.urllib.request, "build_opener", return_value=fake_opener),
        pytest.raises(wc.WebhookTransientError) as exc_info,
    ):
        wc.send_webhook_notification("https://h.example/x", "s", "c1", "j1", "x")

    assert str(exc_info.value) == "Webhook delivery failed: InvalidURL"
    assert exc_info.value.__suppress_context__


@pytest.mark.parametrize(
    "url", ["https://8.8.8.8\\T0KEN123", "https://8.8.8.8/a\\T0KEN123"]
)
def test_backslash_urls_dropped_without_leaking_token(caplog, url):
    cfg = {"webhook_url": url, "webhook_secret": "shh"}

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(wc, "get_webhook_config", return_value=cfg),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(wc.socket, "getaddrinfo") as mock_dns,
    ):
        result = wc.lambda_handler({"Records": [_record()]}, None)

    assert result == {"batchItemFailures": []}
    assert "Webhook URL contains invalid characters" in caplog.text
    assert "T0KEN123" not in caplog.text
    mock_dns.assert_not_called()


def test_environment_proxies_are_ignored(monkeypatch):
    for name in ("https_proxy", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "http://proxy.example.com:3128")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)

    with (
        patch.object(
            wc.socket, "create_connection", side_effect=ConnectionRefusedError("stop")
        ) as mock_connect,
        pytest.raises(urllib.error.URLError),
    ):
        wc.send_webhook_notification("https://8.8.8.8/hook", "s", "c1", "j1", "x")

    mock_connect.assert_called_once()
    assert mock_connect.call_args.args[0] == ("8.8.8.8", 443)


# --- boto configuration ---


def test_aws_client_retry_budget():
    config = wc.dynamodb.meta.config

    assert config.retries["total_max_attempts"] == 3
    assert config.retries["mode"] == "standard"
    assert config.connect_timeout == 2
    assert config.read_timeout == 3


# --- handler: parallel records ---


def _batch(*ids):
    return {"Records": [_record(client_id=i, message_id=f"m-{i}") for i in ids]}


def test_lambda_handler_processes_records_concurrently():
    # Only passes if all five deliveries are in flight at once
    barrier = threading.Barrier(5, timeout=5)

    with (
        patch.object(wc, "get_webhook_config", return_value=_CONFIG),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(
            wc, "send_webhook_notification", side_effect=lambda *a: barrier.wait()
        ),
    ):
        result = wc.lambda_handler(_batch("a", "b", "c", "d", "e"), None)

    assert result == {"batchItemFailures": []}


def test_lambda_handler_reports_failures_in_record_order_and_isolates_them():
    last_failed = threading.Event()
    delivered = []

    def send(url, secret, client_id, job_id, summary):
        if client_id == "a":
            assert last_failed.wait(5)
            raise RuntimeError("fails last")
        if client_id == "c":
            last_failed.set()
            raise RuntimeError("fails first")
        delivered.append(client_id)

    with (
        patch.object(wc, "get_webhook_config", return_value=_CONFIG),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(wc, "send_webhook_notification", side_effect=send),
    ):
        result = wc.lambda_handler(_batch("a", "b", "c"), None)

    assert result == {
        "batchItemFailures": [{"itemIdentifier": "m-a"}, {"itemIdentifier": "m-c"}]
    }
    assert delivered == ["b"]


@pytest.mark.parametrize("event", [{}, {"Records": []}])
def test_lambda_handler_accepts_an_empty_batch(event):
    assert wc.lambda_handler(event, None) == {"batchItemFailures": []}


# --- dropped delivery marker ---


@pytest.mark.parametrize(
    "url,opener",
    [
        ("https://10.0.0.5/T0KEN123?sig=abc", None),
        ("https://8.8.8.8/T0KEN123?sig=abc", _FakeOpener(exc=_http_error(404))),
    ],
    ids=["validation-error", "rejected-error"],
)
def test_dropped_delivery_logs_marker_without_url_path(caplog, url, opener):
    cfg = {"webhook_url": url, "webhook_secret": "shh"}

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(wc, "get_webhook_config", return_value=cfg),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(wc.urllib.request, "build_opener", return_value=opener),
    ):
        result = wc.lambda_handler({"Records": [_record()]}, None)

    assert result == {"batchItemFailures": []}
    assert "WEBHOOK_DELIVERY_DROPPED: record m1 (client c1)" in caplog.text
    assert "T0KEN123" not in caplog.text
    assert "sig=abc" not in caplog.text


# --- pinned IPs ---


def test_validate_returns_literal_ip_as_list():
    assert _validate("https://8.8.8.8/hook") == ["8.8.8.8"]


def test_validate_orders_ipv4_first_and_dedupes():
    answers = _addrinfo(
        "2606:4700:4700::1111", "8.8.8.8", "1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"
    )

    with patch.object(wc.socket, "getaddrinfo", return_value=answers) as mock_dns:
        ips = _validate("https://dual.example.com:8443/hook")

    assert ips == ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"]
    mock_dns.assert_called_once_with("dual.example.com", 8443, type=socket.SOCK_STREAM)


def test_validate_rejects_host_with_a_blocked_ipv6_answer():
    with (
        patch.object(
            wc.socket, "getaddrinfo", return_value=_addrinfo("8.8.8.8", "fc00::1")
        ),
        pytest.raises(wc.WebhookRejectedError),
    ):
        _validate("https://mixed.example.com/hook")


def test_connect_falls_back_to_next_validated_ip_without_re_resolving():
    with (
        patch.object(
            wc.socket, "getaddrinfo", return_value=_addrinfo("8.8.8.8", "1.1.1.1")
        ) as mock_dns,
        patch.object(
            wc.socket,
            "create_connection",
            side_effect=[
                ConnectionRefusedError("first"),
                ConnectionRefusedError("second"),
            ],
        ) as mock_connect,
        pytest.raises(urllib.error.URLError) as exc_info,
    ):
        wc.send_webhook_notification(
            "https://multi.example.com/hook", "secret123", "c1", "j1", "s"
        )

    assert str(exc_info.value.reason) == "second"
    assert [c.args[0] for c in mock_connect.call_args_list] == [
        ("8.8.8.8", 443),
        ("1.1.1.1", 443),
    ]
    mock_dns.assert_called_once()


def test_connect_uses_the_first_ip_that_accepts():
    sock = MagicMock()
    context = MagicMock()
    conn = wc._PinnedHTTPSConnection(
        "multi.example.com",
        pinned_ips=["8.8.8.8", "1.1.1.1"],
        deadline=time.monotonic() + 5,
        context=context,
    )

    with patch.object(
        wc.socket, "create_connection", side_effect=[OSError("down"), sock]
    ):
        conn.connect()

    context.wrap_socket.assert_called_once_with(
        sock, server_hostname="multi.example.com"
    )
    assert conn.sock is context.wrap_socket.return_value
    assert conn.sock._deadline == conn._deadline


def test_connect_with_no_pinned_ips_never_dials_the_hostname():
    conn = wc._PinnedHTTPSConnection(
        "multi.example.com", pinned_ips=[], deadline=time.monotonic() + 5
    )

    with (
        patch.object(wc.socket, "create_connection") as mock_connect,
        pytest.raises(OSError),
    ):
        conn.connect()

    mock_connect.assert_not_called()


# --- delivery deadline ---


def test_remaining_returns_time_left_and_raises_once_expired():
    with patch.object(wc.time, "monotonic", return_value=100.0):
        assert wc._remaining(104.0) == 4.0
        for deadline in (100.0, 99.0):
            with pytest.raises(TimeoutError):
                wc._remaining(deadline)


def test_hanging_dns_lookup_is_a_batch_failure_without_leaking_url(caplog):
    release = threading.Event()

    def hang(*args, **kwargs):
        release.wait(5)
        return _addrinfo("8.8.8.8")

    cfg = {
        "webhook_url": "https://slow.example.com/T0KEN123?sig=abc",
        "webhook_secret": "shh",
    }
    try:
        with (
            caplog.at_level(logging.DEBUG),
            patch.object(wc, "DELIVERY_TIMEOUT_SECONDS", 0.2),
            patch.object(wc.socket, "getaddrinfo", side_effect=hang),
            patch.object(wc, "get_webhook_config", return_value=cfg),
            patch.object(wc, "get_job_summary", return_value="s"),
            patch.object(wc.urllib.request, "build_opener") as mock_build_opener,
        ):
            result = wc.lambda_handler({"Records": [_record()]}, None)
    finally:
        release.set()

    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    mock_build_opener.assert_not_called()
    assert "TimeoutError" in caplog.text
    assert "T0KEN123" not in caplog.text
    assert "sig=abc" not in caplog.text


def test_deadline_socket_refuses_io_after_the_deadline():
    sock = wc._DeadlineSSLSocket.__new__(wc._DeadlineSSLSocket)
    sock._deadline = time.monotonic() - 1

    with (
        patch.object(ssl.SSLSocket, "recv") as mock_recv,
        patch.object(ssl.SSLSocket, "recv_into") as mock_recv_into,
        patch.object(ssl.SSLSocket, "send") as mock_send,
    ):
        with pytest.raises(TimeoutError):
            sock.recv(10)
        with pytest.raises(TimeoutError):
            sock.recv_into(bytearray(10))
        with pytest.raises(TimeoutError):
            sock.send(b"x")

    mock_recv.assert_not_called()
    mock_recv_into.assert_not_called()
    mock_send.assert_not_called()


def test_deadline_socket_shrinks_timeout_before_io():
    sock = wc._DeadlineSSLSocket.__new__(wc._DeadlineSSLSocket)
    sock._deadline = time.monotonic() + 5

    with (
        patch.object(ssl.SSLSocket, "settimeout") as mock_settimeout,
        patch.object(ssl.SSLSocket, "recv", return_value=b"ok"),
        patch.object(ssl.SSLSocket, "recv_into", return_value=2),
        patch.object(ssl.SSLSocket, "send", return_value=1),
    ):
        assert sock.recv(10) == b"ok"
        assert sock.recv_into(bytearray(10)) == 2
        assert sock.send(b"x") == 1

    assert mock_settimeout.call_count == 3
    assert all(0 < c.args[0] <= 5 for c in mock_settimeout.call_args_list)


def test_ssl_context_keeps_certificate_verification():
    assert wc._SSL_CONTEXT.check_hostname is True
    assert wc._SSL_CONTEXT.verify_mode == ssl.CERT_REQUIRED
    assert wc._SSL_CONTEXT.sslsocket_class is wc._DeadlineSSLSocket


def test_connect_gives_each_ip_a_share_so_a_blackholed_ip_cannot_starve_the_next():
    clock = [100.0]
    timeouts = []
    sock = MagicMock()

    def connect(address, timeout, source_address):
        timeouts.append((address[0], timeout))
        if len(timeouts) == 1:
            clock[0] += timeout
            raise TimeoutError("blackholed")
        clock[0] += 1
        return sock

    conn = wc._PinnedHTTPSConnection(
        "multi.example.com",
        pinned_ips=["8.8.8.8", "1.1.1.1"],
        deadline=110.0,
        context=MagicMock(),
    )

    with (
        patch.object(wc.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(wc.socket, "create_connection", side_effect=connect),
    ):
        conn.connect()

    assert timeouts == [("8.8.8.8", 5.0), ("1.1.1.1", 5.0)]
    sock.settimeout.assert_called_once_with(4.0)


# --- receiver- and tenant-controlled text ---

_MARKER = "WEBHOOK_DELIVERY_DROPPED"
_FORGED = f"{_MARKER}: forged"


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.HTTPError("https://8.8.8.8/T0KEN", 503, _FORGED, {}, None),
        http.client.BadStatusLine(_FORGED),
        http.client.UnknownProtocol(_FORGED),
        http.client.RemoteDisconnected(_FORGED),
    ],
    ids=["reason-phrase", "bad-status-line", "unknown-protocol", "disconnected"],
)
def test_receiver_text_never_reaches_logs_and_is_retried(caplog, exc):
    cfg = {"webhook_url": "https://8.8.8.8/T0KEN", "webhook_secret": "shh"}

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(wc, "get_webhook_config", return_value=cfg),
        patch.object(wc, "get_job_summary", return_value="s"),
        patch.object(
            wc.urllib.request, "build_opener", return_value=_FakeOpener(exc=exc)
        ),
    ):
        result = wc.lambda_handler({"Records": [_record()]}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert "WebhookTransientError" in caplog.text
    assert "forged" not in caplog.text
    assert not any(r.getMessage().startswith(_MARKER) for r in caplog.records)
    assert "T0KEN" not in caplog.text


@pytest.mark.parametrize(
    "config,summary,send_error",
    [
        (None, "s", None),
        ({"webhook_url": None, "webhook_secret": None}, "s", None),
        (_CONFIG, None, None),
        (_CONFIG, "s", None),
        (_CONFIG, "s", RuntimeError(_FORGED)),
    ],
    ids=["no-config", "no-secret", "no-job", "delivered", "unexpected-error"],
)
def test_forged_text_cannot_start_a_non_drop_message(
    caplog, config, summary, send_error
):
    record = _record(client_id=_FORGED, job_id=_FORGED, message_id=_FORGED)

    with (
        caplog.at_level(logging.DEBUG),
        patch.object(wc, "get_webhook_config", return_value=config),
        patch.object(wc, "get_job_summary", return_value=summary),
        patch.object(wc, "send_webhook_notification", side_effect=send_error),
    ):
        wc.lambda_handler({"Records": [record, {"messageId": _FORGED}]}, None)

    assert len(caplog.records) == 2
    assert not any(r.getMessage().startswith(_MARKER) for r in caplog.records)


def test_every_log_format_string_starts_with_fixed_text():
    with open(wc.__file__) as source:
        tree = ast.parse(source.read())
    formats = [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "logger"
        and node.func.attr in {"debug", "info", "warning", "error", "exception"}
    ]

    assert formats
    assert all(f[:1].isalpha() for f in formats)
    assert sum(f.startswith(_MARKER) for f in formats) == 1


@pytest.mark.parametrize(
    "host",
    ["a..b", "a" * 64 + ".example.com", ".example.com"],
    ids=["empty-label", "long-label", "leading-dot"],
)
def test_unencodable_hostname_is_rejected_not_retried(host):
    with pytest.raises(wc.WebhookRejectedError) as exc_info:
        _validate(f"https://{host}/hook")

    assert str(exc_info.value) == "Webhook URL host is invalid"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__


def test_malformed_redirect_location_is_rejected_without_receiver_text():
    real_build_opener = urllib.request.build_opener
    handler = _FakeHTTPSHandler(302, {"Location": "https://[bad"})

    with (
        patch.object(
            wc.urllib.request,
            "build_opener",
            side_effect=lambda *h: real_build_opener(wc._NoRedirectHandler, handler),
        ),
        pytest.raises(wc.WebhookRejectedError) as exc_info,
    ):
        wc.send_webhook_notification("https://8.8.8.8/hook", "s", "c1", "j1", "x")

    assert str(exc_info.value) == "Webhook request or receiver response is invalid"
    assert exc_info.value.__suppress_context__


@pytest.mark.parametrize(
    "exc", [ssl.SSLCertVerificationError("bad cert"), TimeoutError("slow")]
)
def test_os_errors_that_may_be_transient_keep_their_type(exc):
    with (
        patch.object(
            wc.urllib.request, "build_opener", return_value=_FakeOpener(exc=exc)
        ),
        pytest.raises(type(exc)),
    ):
        wc.send_webhook_notification("https://8.8.8.8/hook", "s", "c1", "j1", "x")


# --- loopback TLS ---


@pytest.fixture(scope="module")
def localhost_cert(tmp_path_factory):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is not installed")
    directory = tmp_path_factory.mktemp("tls")
    cert, key = str(directory / "cert.pem"), str(directory / "key.pem")
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"]
        + ["-keyout", key, "-out", cert],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest.fixture
def tls_server(localhost_cert, monkeypatch):
    """Serves one connection on loopback, trickling the response headers"""
    cert, key = localhost_cert
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, key)
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(5)
    stop = threading.Event()

    def serve():
        try:
            raw, _ = listener.accept()
            raw.settimeout(5)
            with server_context.wrap_socket(raw, server_side=True) as conn:
                conn.recv(65536)
                for byte in b"HTTP/1.1 204 No Content\r\n\r\n":
                    if stop.wait(0.2):
                        return
                    conn.sendall(bytes([byte]))
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setattr(wc, "_SSL_CONTEXT", wc._create_ssl_context(cafile=cert))
    monkeypatch.setattr(
        wc, "_validate_webhook_url", lambda url, deadline: ["127.0.0.1"]
    )
    monkeypatch.setattr(wc, "DELIVERY_TIMEOUT_SECONDS", 1)
    yield listener.getsockname()[1]
    stop.set()
    thread.join(5)
    listener.close()


def test_tls_trickled_response_headers_hit_the_total_deadline(tls_server):
    started = time.monotonic()

    with pytest.raises(TimeoutError):
        wc.send_webhook_notification(
            f"https://localhost:{tls_server}/hook", "s", "c1", "j1", "x"
        )

    assert 0.9 <= time.monotonic() - started < 3


def test_tls_wrong_hostname_fails_certificate_verification(tls_server):
    with pytest.raises(urllib.error.URLError) as exc_info:
        wc.send_webhook_notification(
            f"https://wrong.example.com:{tls_server}/hook", "s", "c1", "j1", "x"
        )

    assert isinstance(exc_info.value.reason, ssl.SSLCertVerificationError)
    assert "Hostname mismatch" in str(exc_info.value.reason)
