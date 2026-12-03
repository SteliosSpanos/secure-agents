import hashlib
import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import client_script as cs

WEBHOOK = "https://hooks.example.com/x"


def _client_error(code="ConditionalCheckFailedException"):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "PutItem")


def _sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture(autouse=True)
def fake_table(monkeypatch):
    table = MagicMock()
    monkeypatch.setattr(cs, "api_keys_table", table)
    return table


@pytest.mark.parametrize(
    "client_id,ok",
    [
        ("abc", True),
        ("a-b_C9", True),
        ("a" * 128, True),
        ("a" * 129, False),
        ("abc\n", False),
        ("", False),
        ("a b", False),
        ("a/b", False),
    ],
)
def test_is_valid_client_id(client_id, ok):
    assert cs.is_valid_client_id(client_id) is ok


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://hooks.example.com/x",
        "https://user:pw@hooks.example.com/x",
        "https:///x",
        "https://10.0.0.1/x",
        "https://[::1]/x",
        "https://169.254.169.254/x",
        "https://[::ffff:10.0.0.1]/x",
        "https://[64:ff9b::a00:1]/x",
        "https://hooks.example.com:notaport/x",
        "https://hooks.example.com/a b",
        "https://hooks.example.com/a\tb",
        "https://hooks.example.com/é",
        "https://hooks.example.com\\x",
        "https://hooks.example.com/a\\b",
        "https://hooks.example.com/a\x7fb",
        "https://example.com/" + "a" * 2048,
    ],
)
def test_validate_webhook_url_rejects(url):
    with pytest.raises(ValueError):
        cs.validate_webhook_url(url)


@pytest.mark.parametrize(
    "url", [WEBHOOK, "https://api.example.com/hooks/catch", "https://8.8.8.8/x"]
)
def test_validate_webhook_url_accepts(url):
    cs.validate_webhook_url(url)


def test_generate_is_conditional_and_stores_hash(fake_table):
    creds = cs.generate_client_key("c1", WEBHOOK)
    kwargs = fake_table.put_item.call_args.kwargs
    assert kwargs["ConditionExpression"] == "attribute_not_exists(client_id)"
    assert kwargs["Item"]["api_key"] == _sha256(creds["raw_key"])
    assert kwargs["Item"]["webhook_secret"] == creds["webhook_secret"]
    assert creds["raw_key"] not in kwargs["Item"].values()


def test_generate_existing_client_raises_client_exists(fake_table):
    fake_table.put_item.side_effect = _client_error()
    with pytest.raises(cs.ClientExistsError, match="--rotate"):
        cs.generate_client_key("c1")


def test_generate_other_client_error_is_runtime_error(fake_table):
    fake_table.put_item.side_effect = _client_error("InternalServerError")
    with pytest.raises(RuntimeError):
        cs.generate_client_key("c1")


def test_rotate_without_webhook_keeps_webhook_attributes(fake_table):
    creds = cs.rotate_client_key("c1")
    kwargs = fake_table.update_item.call_args.kwargs
    assert kwargs["ConditionExpression"] == "attribute_exists(client_id)"
    assert kwargs["Key"] == {"client_id": "c1"}
    assert kwargs["UpdateExpression"].endswith("REMOVE expires_at")
    assert "webhook" not in kwargs["UpdateExpression"]
    assert kwargs["ExpressionAttributeValues"] == {
        ":h": _sha256(creds["raw_key"]),
        ":t": True,
    }
    assert creds["webhook_secret"] is None


def test_rotate_with_webhook_sets_url_and_new_secret(fake_table):
    creds = cs.rotate_client_key("c1", WEBHOOK)
    kwargs = fake_table.update_item.call_args.kwargs
    assert "webhook_url = :u" in kwargs["UpdateExpression"]
    assert kwargs["ExpressionAttributeValues"][":u"] == WEBHOOK
    assert kwargs["ExpressionAttributeValues"][":s"] == creds["webhook_secret"]
    assert creds["webhook_secret"].startswith("whsec_")


def test_rotate_missing_client_raises_not_found(fake_table):
    fake_table.update_item.side_effect = _client_error()
    with pytest.raises(cs.ClientNotFoundError):
        cs.rotate_client_key("c1")


def test_deactivate_is_conditioned_on_key_hash(fake_table):
    fake_table.query.return_value = {"Items": [{"client_id": "c1"}]}
    assert cs.deactivate_key("ak_live_x") == (True, "c1")
    kwargs = fake_table.update_item.call_args.kwargs
    assert kwargs["ConditionExpression"] == (
        "attribute_exists(client_id) AND api_key = :h"
    )
    assert kwargs["ExpressionAttributeValues"][":h"] == _sha256("ak_live_x")


def test_deactivate_condition_failure_returns_false(fake_table):
    fake_table.query.return_value = {"Items": [{"client_id": "c1"}]}
    fake_table.update_item.side_effect = _client_error()
    assert cs.deactivate_key("ak_live_x") == (False, "")


@pytest.mark.parametrize("action", ["--generate", "--rotate"])
def test_cli_rejects_empty_webhook_url(action):
    # Exits during argument validation, before any AWS call.
    result = subprocess.run(
        [
            sys.executable,
            os.path.join(SCRIPT_DIR, "client_script.py"),
            action,
            "--client-id",
            "c1",
            "--webhook-url",
            "",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 2
    assert "--webhook-url" in result.stderr
