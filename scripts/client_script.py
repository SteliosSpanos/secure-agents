# client_id is the hash_key of the DynamoDB table
# --generate refuses to overwrite an existing client (use --rotate to replace a key), --deactivate revokes one.

import argparse
import hashlib
import ipaddress
import logging
import os
import re
import secrets
import sys
import time
from urllib.parse import urlsplit

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

region = os.environ.get("AWS_REGION", "eu-central-1")
table_name = os.environ.get("API_KEYS_TABLE", "agents_APIKeys")

session = boto3.Session(region_name=region)
dynamodb = session.resource("dynamodb")
api_keys_table = dynamodb.Table(table_name)


class ClientExistsError(Exception):
    pass


class ClientNotFoundError(Exception):
    pass


CLIENT_ID_MAX_LENGTH = 128
WEBHOOK_URL_MAX_LENGTH = 2048

_NAT64_NETWORK = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE_NETWORK = ipaddress.ip_network("::/96")
_SIIT_NETWORK = ipaddress.ip_network("::ffff:0:0:0/96")


def is_valid_client_id(client_id: str) -> bool:
    return len(client_id) <= CLIENT_ID_MAX_LENGTH and bool(
        re.fullmatch(r"[a-zA-Z0-9_\-]+", client_id)
    )


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # Kept in sync with lambda-webhook-consumer/webhook_consumer.py::_is_blocked_ip;
    # the consumer is authoritative (it also resolves DNS and pins the connection).
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not ip.is_global
        or ip.is_multicast
        or ip in _NAT64_NETWORK
        or ip in _IPV4_COMPATIBLE_NETWORK
        or ip in _SIIT_NETWORK
    )


def validate_webhook_url(url: str) -> None:
    """Early, offline sanity check so operators learn about a bad URL now rather than
    from silently dropped deliveries later. No DNS lookup is done here."""
    if len(url) > WEBHOOK_URL_MAX_LENGTH:
        raise ValueError(f"webhook URL longer than {WEBHOOK_URL_MAX_LENGTH} characters")
    if not url.isascii() or any(
        ch.isspace() or ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url
    ):
        raise ValueError(
            "webhook URL contains whitespace, control or non-ASCII characters"
        )
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        _ = parts.port
    except ValueError as e:
        raise ValueError("webhook URL is not parseable") from e
    if parts.scheme != "https":
        raise ValueError("webhook URL must use https")
    if not hostname:
        raise ValueError("webhook URL has no host")
    if parts.username or parts.password:
        raise ValueError("webhook URL must not contain credentials")
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if _is_blocked_ip(literal_ip):
        raise ValueError("webhook URL host is a non-public IP address")


def generate_client_key(client_name: str, webhook_url: str | None = None) -> dict:
    """Generates a secure API key, hashes it and saves it to DynamoDB"""
    raw_key = "ak_live_" + secrets.token_urlsafe(32)
    hashed_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    item = {"api_key": hashed_key, "client_id": client_name, "active": True}

    raw_webhook_secret = None
    if webhook_url:
        item["webhook_url"] = webhook_url
        raw_webhook_secret = "whsec_" + secrets.token_urlsafe(32)
        item["webhook_secret"] = (
            raw_webhook_secret  # Stored in plain text for Lambda to read
        )

    try:
        # client_id is the hash key: an unconditional put would silently replace an
        # existing client's key and webhook config.
        api_keys_table.put_item(
            Item=item, ConditionExpression="attribute_not_exists(client_id)"
        )

        return {
            "client_id": client_name,
            "raw_key": raw_key,
            "webhook_url": webhook_url,
            "webhook_secret": raw_webhook_secret,
        }
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise ClientExistsError(
                "client already exists; use --rotate or deactivate"
            ) from e
        logger.exception("AWS Infrastructure Error.")
        raise RuntimeError("AWS database operation failed.") from e
    except BotoCoreError as e:
        logger.exception("AWS Infrastructure Error.")
        raise RuntimeError("AWS database operation failed.") from e


def rotate_client_key(client_name: str, webhook_url: str | None = None) -> dict:
    """Issues a new API key for an existing client and re-activates it"""
    raw_key = "ak_live_" + secrets.token_urlsafe(32)
    hashed_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    update_expression = "SET api_key = :h, active = :t"
    values = {":h": hashed_key, ":t": True}

    raw_webhook_secret = None
    if webhook_url:
        raw_webhook_secret = "whsec_" + secrets.token_urlsafe(32)
        update_expression += ", webhook_url = :u, webhook_secret = :s"
        values[":u"] = webhook_url
        values[":s"] = raw_webhook_secret
    update_expression += " REMOVE expires_at"

    try:
        # attribute_exists: update_item would otherwise create a half-empty row.
        api_keys_table.update_item(
            Key={"client_id": client_name},
            UpdateExpression=update_expression,
            ExpressionAttributeValues=values,
            ConditionExpression="attribute_exists(client_id)",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise ClientNotFoundError(
                "client does not exist; use --generate to create it"
            ) from e
        logger.exception("AWS Infrastructure Error.")
        raise RuntimeError("AWS database operation failed.") from e
    except BotoCoreError as e:
        logger.exception("AWS Infrastructure Error.")
        raise RuntimeError("AWS database operation failed.") from e

    return {
        "client_id": client_name,
        "raw_key": raw_key,
        "webhook_url": webhook_url,
        "webhook_secret": raw_webhook_secret,
    }


def deactivate_key(raw_api_key) -> tuple[bool, str]:
    """Safely revokes an API key and schedules it for deletion in 90 days"""
    hashed_key = hashlib.sha256(raw_api_key.encode("utf-8")).hexdigest()
    expiration = int(time.time()) + (90 * 24 * 60 * 60)

    try:
        response = api_keys_table.query(
            IndexName="ApiKeyIndex",
            KeyConditionExpression=Key("api_key").eq(hashed_key),
            Limit=1,
        )

        items = response.get("Items", [])
        if not items:
            logger.warning("Deactivation targeted an API key that doesn't exist.")
            return False, ""

        client_id = items[0]["client_id"]

        api_keys_table.update_item(
            Key={"client_id": client_id},
            UpdateExpression="SET active = :val, expires_at = :ttl",
            ExpressionAttributeValues={
                ":val": False,
                ":ttl": expiration,
                ":h": hashed_key,
            },
            # The ApiKeyIndex GSI is eventually consistent: re-check the key still
            # belongs to this client so a concurrent --rotate isn't deactivated by a
            # stale lookup.
            ConditionExpression="attribute_exists(client_id) AND api_key = :h",
        )

        return True, client_id
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.warning("Client was removed or its key rotated during deactivation.")
            return False, ""
        logger.exception("AWS API Error during key deactivation.")
        raise RuntimeError("AWS transaction update failed.") from e
    except BotoCoreError:
        logger.exception("BotoCore SDK Error.")
        raise RuntimeError("AWS transmission path dropped.")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stderr,
    )

    parser = argparse.ArgumentParser(description="SecureAgents API Key Manager")

    action_group = parser.add_mutually_exclusive_group(required=True)
    action_group.add_argument(
        "--generate", action="store_true", help="Generate a new API key"
    )
    action_group.add_argument(
        "--deactivate", action="store_true", help="Deactivate an existing key"
    )
    action_group.add_argument(
        "--rotate",
        action="store_true",
        help="Issue a new key for an existing client and re-activate it",
    )

    parser.add_argument(
        "--client-id",
        type=str,
        help="Client ID (required for --generate and --rotate)",
    )
    parser.add_argument(
        "--key", type=str, help="Raw API key string (required for --deactivate)"
    )
    parser.add_argument(
        "--webhook-url",
        type=str,
        help="Optional webhook URL (with --rotate, replaces the stored URL and secret)",
    )

    args = parser.parse_args()

    try:
        if args.generate or args.rotate:
            flag = "--generate" if args.generate else "--rotate"
            if not args.client_id:
                parser.error(f"--client-id is required when using {flag}")

            if not is_valid_client_id(args.client_id):
                parser.error(
                    "--client-id must be at most 128 characters of letters, digits, '_' or '-'"
                )

            if args.webhook_url is not None:
                try:
                    validate_webhook_url(args.webhook_url)
                except ValueError as e:
                    parser.error(f"--webhook-url: {e}")

            if args.generate:
                creds = generate_client_key(args.client_id, args.webhook_url)
                heading = "API Key Generated and Saved"
            else:
                creds = rotate_client_key(args.client_id, args.webhook_url)
                heading = "API Key Rotated and Saved"

            print(f"\n--- {heading} ---")
            print(f"Client ID: {creds['client_id']}")
            print(f"Raw API Key: {creds['raw_key']}")
            if creds["webhook_url"]:
                print(f"Webhook URL: {creds['webhook_url']}")
                print(f"Webhook Secret: {creds['webhook_secret']}")
            print("----------------------------------\n")
            sys.exit(0)

        elif args.deactivate:
            if not args.key:
                parser.error("--key is required when using --deactivate")

            success, client_id = deactivate_key(args.key)
            if success:
                print(f"SUCCESS: Deactivated API key for client: {client_id}")
                sys.exit(0)
            else:
                print(
                    "ERROR: API key not found or deactivation failed.", file=sys.stderr
                )
                sys.exit(1)
    except (ClientExistsError, ClientNotFoundError) as e:
        print(f"\nERROR: {e}\n", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        logger.exception(
            "A fatal top-level runtime failure dropped processing threads."
        )
        print(f"\nCRITICAL: {e}\n", file=sys.stderr)
        sys.exit(1)
