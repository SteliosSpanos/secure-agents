import hashlib
import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("API_KEYS_TABLE", "test-api-keys")
os.environ.setdefault("ORIGIN_SECRET", "super-secret-origin-value")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import authorizer


def _event(headers):
    return {"headers": headers}


@pytest.fixture(autouse=True)
def fake_table(monkeypatch):
    table = MagicMock()
    monkeypatch.setattr(authorizer, "api_keys_table", table)
    return table


def test_missing_origin_header_denied(fake_table):
    result = authorizer.lambda_handler(_event({}), None)

    assert result == {"isAuthorized": False}
    fake_table.query.assert_not_called()


def test_wrong_origin_header_denied(fake_table):
    result = authorizer.lambda_handler(_event({"x-origin-verify": "wrong-value"}), None)

    assert result == {"isAuthorized": False}
    fake_table.query.assert_not_called()


def test_empty_origin_header_denied(fake_table):
    result = authorizer.lambda_handler(_event({"x-origin-verify": ""}), None)

    assert result == {"isAuthorized": False}


def test_correct_origin_but_missing_api_key_denied(fake_table):
    result = authorizer.lambda_handler(
        _event({"x-origin-verify": "super-secret-origin-value"}), None
    )

    assert result == {"isAuthorized": False}


def test_correct_origin_and_valid_active_key_authorized(fake_table):
    fake_table.query.return_value = {
        "Items": [{"client_id": "client-1", "active": True}]
    }

    result = authorizer.lambda_handler(
        _event(
            {
                "x-origin-verify": "super-secret-origin-value",
                "x-api-key": "some-key",
            }
        ),
        None,
    )

    assert result == {
        "isAuthorized": True,
        "context": {"client_id": "client-1", "viewer_address": "unknown"},
    }
    fake_table.query.assert_called_once_with(
        IndexName="ApiKeyIndex",
        KeyConditionExpression=Key("api_key").eq(
            hashlib.sha256(b"some-key").hexdigest()
        ),
        Limit=1,
    )


def test_correct_origin_but_inactive_key_denied(fake_table):
    fake_table.query.return_value = {
        "Items": [{"client_id": "client-1", "active": False}]
    }

    result = authorizer.lambda_handler(
        _event(
            {
                "x-origin-verify": "super-secret-origin-value",
                "x-api-key": "some-key",
            }
        ),
        None,
    )

    assert result == {"isAuthorized": False}


def test_uses_constant_time_comparison(monkeypatch, fake_table):
    calls = []
    real_compare = authorizer.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(authorizer.hmac, "compare_digest", spy)

    authorizer.lambda_handler(
        _event({"x-origin-verify": "super-secret-origin-value"}), None
    )

    assert calls == [(b"super-secret-origin-value", b"super-secret-origin-value")]


def test_non_ascii_origin_header_denied_without_error(fake_table):
    result = authorizer.lambda_handler(
        _event({"x-origin-verify": "sécret-välue"}), None
    )

    assert result == {"isAuthorized": False}
    fake_table.query.assert_not_called()


def _valid_headers_event():
    return _event(
        {
            "x-origin-verify": "super-secret-origin-value",
            "x-api-key": "some-key",
        }
    )


@pytest.mark.parametrize(
    "item",
    [
        {"client_id": "client-1", "active": Decimal(1)},
        {"client_id": "client-1", "active": "false"},
        {"client_id": "client-1"},
    ],
    ids=["decimal", "false-string", "missing"],
)
def test_non_boolean_true_active_flag_denied(fake_table, item):
    """Only a DynamoDB boolean true authorizes; truthy look-alikes do not."""
    fake_table.query.return_value = {"Items": [item]}

    result = authorizer.lambda_handler(_valid_headers_event(), None)

    assert result == {"isAuthorized": False}


@pytest.mark.parametrize(
    "header,expected",
    [
        ("203.0.113.7:51234", "203.0.113.7:51234"),
        ("", "unknown"),
        (None, "unknown"),
        (123, "unknown"),
    ],
    ids=["present", "empty", "none", "non-string"],
)
def test_viewer_address_passed_in_context(fake_table, header, expected):
    fake_table.query.return_value = {
        "Items": [{"client_id": "client-1", "active": True}]
    }
    event = _valid_headers_event()
    event["headers"]["cloudfront-viewer-address"] = header

    result = authorizer.lambda_handler(event, None)

    assert result == {
        "isAuthorized": True,
        "context": {"client_id": "client-1", "viewer_address": expected},
    }


def test_unknown_api_key_denied(fake_table):
    fake_table.query.return_value = {"Items": []}

    result = authorizer.lambda_handler(_valid_headers_event(), None)

    assert result == {"isAuthorized": False}
    fake_table.query.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException"}}, "Query"
        ),
        BotoCoreError(),
        RuntimeError("boom"),
    ],
    ids=["client-error", "botocore-error", "non-aws-error"],
)
def test_query_failure_denied(fake_table, error):
    fake_table.query.side_effect = error

    result = authorizer.lambda_handler(_valid_headers_event(), None)

    assert result == {"isAuthorized": False}
    fake_table.query.assert_called_once()


def _assert_no_unexpected_error(caplog):
    assert "Unexpected error in authorizer." not in caplog.messages


def _assert_security_alert(caplog):
    assert any(
        r.levelname == "CRITICAL" and r.getMessage().startswith("SECURITY ALERT")
        for r in caplog.records
    )


@pytest.mark.parametrize("headers", [None, {}, ["x-origin-verify"], "str"])
def test_missing_or_malformed_headers_denied(fake_table, caplog, headers):
    assert authorizer.lambda_handler({"headers": headers}, None) == {
        "isAuthorized": False
    }
    assert authorizer.lambda_handler({}, None) == {"isAuthorized": False}
    fake_table.query.assert_not_called()
    _assert_no_unexpected_error(caplog)


def test_lone_surrogate_origin_header_denied(fake_table, caplog):
    result = authorizer.lambda_handler(_event({"x-origin-verify": "\ud800"}), None)

    assert result == {"isAuthorized": False}
    fake_table.query.assert_not_called()
    _assert_security_alert(caplog)
    _assert_no_unexpected_error(caplog)


def test_lone_surrogate_api_key_denied(fake_table, caplog):
    fake_table.query.return_value = {"Items": []}

    result = authorizer.lambda_handler(
        _event({"x-origin-verify": "super-secret-origin-value", "x-api-key": "\udc80"}),
        None,
    )

    assert result == {"isAuthorized": False}
    fake_table.query.assert_called_once()
    _assert_no_unexpected_error(caplog)


@pytest.mark.parametrize("key", [123, ["k"]])
def test_non_string_values_denied(fake_table, caplog, key):
    assert authorizer.lambda_handler(_event({"x-origin-verify": key}), None) == {
        "isAuthorized": False
    }
    _assert_security_alert(caplog)
    result = authorizer.lambda_handler(
        _event({"x-origin-verify": "super-secret-origin-value", "x-api-key": key}),
        None,
    )
    assert result == {"isAuthorized": False}
    fake_table.query.assert_not_called()
    _assert_no_unexpected_error(caplog)


def test_unexpected_exception_in_authorize_denied(monkeypatch):
    def boom(event):
        raise RuntimeError("boom")

    monkeypatch.setattr(authorizer, "_authorize", boom)

    assert authorizer.lambda_handler(_event({}), None) == {"isAuthorized": False}
