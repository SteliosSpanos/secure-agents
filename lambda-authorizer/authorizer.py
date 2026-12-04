import hashlib
import hmac
import logging
import os

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

aws_config = Config(
    retries={
        "total_max_attempts": 2,
        "mode": "standard",
    },  # Standardized retry rules with exponential backoff + jitter
    connect_timeout=1,
    read_timeout=2,
)


dynamodb = boto3.resource("dynamodb", config=aws_config)

TABLE_NAME = os.environ.get("API_KEYS_TABLE")
EXPECTED_ORIGIN_SECRET = os.environ.get("ORIGIN_SECRET")
if not TABLE_NAME or not EXPECTED_ORIGIN_SECRET:
    raise RuntimeError("Critical environment variables are missing.")

api_keys_table = dynamodb.Table(TABLE_NAME)


def lambda_handler(event, context):
    """Verifies the API key before the request hits the ALB"""
    try:
        return _authorize(event)
    except Exception:
        # An escaped exception becomes a 500 from API Gateway rather than a clean deny
        logger.exception("Unexpected error in authorizer.")
        return {"isAuthorized": False}


def _authorize(event):
    headers = event.get("headers", {})
    if not isinstance(headers, dict):
        logger.warning("Request headers are not a mapping.")
        return {"isAuthorized": False}

    origin_header = headers.get("x-origin-verify")

    if not origin_header or not isinstance(origin_header, str):
        logger.critical(
            "SECURITY ALERT: Request bypassed CloudFront/WAF. Missing or invalid X-Origin-Verify header."
        )
        return {"isAuthorized": False}

    # surrogatepass: a lone surrogate (e.g. "\ud800") makes strict utf-8 encoding
    # raise, which would otherwise surface as a 500 instead of a deny.
    if not hmac.compare_digest(
        origin_header.encode("utf-8", "surrogatepass"),
        EXPECTED_ORIGIN_SECRET.encode("utf-8"),
    ):
        logger.critical(
            "SECURITY ALERT: Request bypassed CloudFront/WAF. Missing or invalid X-Origin-Verify header."
        )
        return {"isAuthorized": False}

    api_key = headers.get("x-api-key")

    if not api_key or not isinstance(api_key, str):
        logger.warning("Request missing x-api-key header.")
        return {"isAuthorized": False}

    # surrogatepass for the same reason as the origin header above.
    hashed_key = hashlib.sha256(api_key.encode("utf-8", "surrogatepass")).hexdigest()

    try:
        response = api_keys_table.query(
            IndexName="ApiKeyIndex",
            KeyConditionExpression=Key("api_key").eq(hashed_key),
            Limit=1,
        )
        items = response.get("Items", [])

        if not items:
            logger.warning("Access denied: Key hash %s...", hashed_key[:8])
            return {"isAuthorized": False}

        item = items[0]
        is_active = item.get("active", False)

        if is_active is True:
            client_id = item.get("client_id", "unknown_client")
            logger.info("Authorized client: %s.", client_id)

            # Only for the API Gateway access log, never part of the auth decision
            viewer_address = headers.get("cloudfront-viewer-address")
            if not viewer_address or not isinstance(viewer_address, str):
                viewer_address = "unknown"

            return {
                "isAuthorized": True,
                "context": {"client_id": client_id, "viewer_address": viewer_address},
            }

        logger.warning("Invalid or inactive API key: %s...", hashed_key[:8])
        return {"isAuthorized": False}
    except (ClientError, BotoCoreError):
        logger.exception("AWS Infrastructure error occurred during authorization.")
        return {"isAuthorized": False}
