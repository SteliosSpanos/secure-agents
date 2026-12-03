import functools
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Total time for one webhook delivery: DNS, connect, TLS handshake, send and response
DELIVERY_TIMEOUT_SECONDS = 10


_DEFINITIVE_DNS_ERRORS = {
    socket.EAI_NONAME,
    getattr(socket, "EAI_NODATA", socket.EAI_NONAME),
}

_NAT64_NETWORK = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE_NETWORK = ipaddress.ip_network("::/96")
_SIIT_NETWORK = ipaddress.ip_network("::ffff:0:0:0/96")


class WebhookRejectedError(Exception):
    """The URL failed validation or the receiver refused it; retrying cannot help."""


class WebhookTransientError(Exception):
    """A retryable delivery failure, stripped of any receiver-controlled text"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _remaining(deadline):
    """Seconds left until the monotonic deadline; raises TimeoutError once it has passed"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Webhook delivery deadline exceeded")
    return remaining


def _resolve_with_deadline(hostname, port, deadline):
    """getaddrinfo takes no timeout, so it runs in a daemon thread that can be abandoned"""
    outcome = {}

    def resolve():
        try:
            outcome["result"] = socket.getaddrinfo(
                hostname, port, type=socket.SOCK_STREAM
            )
        except BaseException as e:  # noqa: BLE001 - re-raised on the calling thread
            outcome["error"] = e

    thread = threading.Thread(target=resolve, daemon=True)
    thread.start()
    thread.join(_remaining(deadline))
    if thread.is_alive():
        raise TimeoutError("DNS resolution exceeded the webhook delivery deadline")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


class _DeadlineSSLSocket(ssl.SSLSocket):
    """Shrinks the timeout before every read and send, so a trickling receiver cannot
    outlast the delivery deadline one socket timeout at a time"""

    _deadline = None

    def _clamp_timeout(self):
        if self._deadline is not None:
            self.settimeout(_remaining(self._deadline))

    def recv(self, buflen=1024, flags=0):
        self._clamp_timeout()
        return super().recv(buflen, flags)

    def recv_into(self, buffer, nbytes=None, flags=0):
        self._clamp_timeout()
        return super().recv_into(buffer, nbytes, flags)

    def send(self, data, flags=0):
        self._clamp_timeout()
        return super().send(data, flags)


def _create_ssl_context(cafile=None):
    context = ssl.create_default_context(cafile=cafile)
    context.set_alpn_protocols(["http/1.1"])
    context.sslsocket_class = _DeadlineSSLSocket
    return context


_SSL_CONTEXT = _create_ssl_context()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that connects to pre-validated IPs instead of re-resolving the host"""

    def __init__(self, *args, pinned_ips, deadline, **kwargs):
        self._pinned_ips = pinned_ips
        self._deadline = deadline
        super().__init__(*args, **kwargs)

    def connect(self):
        self.sock = self._connect_pinned()
        self.sock.settimeout(_remaining(self._deadline))
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
        self.sock._deadline = self._deadline

    def _connect_pinned(self):
        last_error = OSError("No validated IP address to connect to")
        for index, ip in enumerate(self._pinned_ips):
            try:
                timeout = _remaining(self._deadline) / (len(self._pinned_ips) - index)
                return socket.create_connection(
                    (ip, self.port), timeout, self.source_address
                )
            except OSError as e:
                last_error = e
        raise last_error


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ips, deadline):
        super().__init__(context=_SSL_CONTEXT)
        self._pinned_ips = pinned_ips
        self._deadline = deadline

    def https_open(self, req):
        return self.do_open(
            functools.partial(
                _PinnedHTTPSConnection,
                pinned_ips=self._pinned_ips,
                deadline=self._deadline,
            ),
            req,
            context=self._context,
        )


# Worst case per call: 3 attempts x (2s connect + 3s read) plus up to 3s of backoff
# = ~18s, assuming each attempt tries a single connect IP. Records run in parallel, so the
# consumer timeout in terraform/sqs.tf must cover one: 2 GetItem calls + one delivery
aws_config = Config(
    retries={"total_max_attempts": 3, "mode": "standard"},
    connect_timeout=2,
    read_timeout=3,
)


# A low-level client because, unlike resources, it is safe to share between threads
dynamodb = boto3.client("dynamodb", config=aws_config)
_deserializer = TypeDeserializer()

API_KEYS_TABLE_NAME = os.environ.get("API_KEYS_TABLE")
JOBS_TABLE_NAME = os.environ.get("JOBS_TABLE")
if not API_KEYS_TABLE_NAME or not JOBS_TABLE_NAME:
    raise RuntimeError("Critical environment variables are missing.")


def lambda_handler(event, context):
    """
    Processes SQS messages containing job completion info.
    Fetches client webhook URL and job summary, then sends a POST request.
    """
    records = event.get("Records", [])
    with ThreadPoolExecutor(max_workers=len(records) or 1) as executor:
        failed_ids = list(executor.map(_process_record, records))

    return {
        "batchItemFailures": [
            {"itemIdentifier": message_id}
            for message_id in failed_ids
            if message_id is not None
        ]
    }


def _process_record(record):
    """Handles one SQS record. Returns its messageId if SQS must redeliver it, else None.

    Log format strings must start with fixed text: the metric filter in
    terraform/cloudwatch.tf counts any message that starts with WEBHOOK_DELIVERY_DROPPED.
    """
    message_id = record.get("messageId")
    client_id = None
    try:
        parsed_message = _parse_message(record.get("body"))
        if parsed_message is None:
            logger.error(
                "Malformed message: invalid body or missing client_id/job_id. MessageID: %s",
                message_id,
            )
            return None
        client_id, job_id = parsed_message

        webhook_config = get_webhook_config(dynamodb, client_id)
        if not webhook_config:
            logger.warning(
                "No active webhook configuration found for client %s. Skipping notification.",
                client_id,
            )
            return None

        webhook_url = webhook_config.get("webhook_url")
        webhook_secret = webhook_config.get("webhook_secret")

        if not webhook_url or not webhook_secret:
            logger.warning(
                "Missing webhook_url or webhook_secret for client %s. Skipping notification.",
                client_id,
            )
            return None

        summary = get_job_summary(dynamodb, client_id, job_id)
        if summary is None:
            logger.warning(
                "Job %s not found for client %s. Skipping notification.",
                job_id,
                client_id,
            )
            return None

        send_webhook_notification(
            webhook_url, webhook_secret, client_id, job_id, summary
        )

        logger.info("Successfully notified client %s for job %s.", client_id, job_id)

    except WebhookRejectedError as e:
        logger.error(
            "WEBHOOK_DELIVERY_DROPPED: record %s (client %s); not retrying: %s",
            message_id,
            client_id,
            e,
        )
    except Exception:
        logger.exception(
            "Unexpected error processing SQS record: %s (client %s).",
            message_id,
            client_id,
        )
        return message_id

    return None


def _parse_message(body):
    """Returns (client_id, job_id), or None for a body that can never be processed.

    A poison message must be dropped here; raising would retry it into the DLQ.
    """
    if not isinstance(body, str):
        return None
    try:
        message = json.loads(body)
    except ValueError:
        return None
    if not isinstance(message, dict):
        return None
    client_id = message.get("client_id")
    job_id = message.get("job_id")
    if not isinstance(client_id, str) or not client_id:
        return None
    if not isinstance(job_id, str) or not job_id:
        return None
    return client_id, job_id


def _get_item(client, table_name, key):
    """Strongly consistent get_item on string keys; returns plain Python values or None"""
    response = client.get_item(
        TableName=table_name,
        Key={name: {"S": value} for name, value in key.items()},
        ConsistentRead=True,
    )
    item = response.get("Item")
    if not item:
        return None
    return {name: _deserializer.deserialize(value) for name, value in item.items()}


def get_webhook_config(client, client_id):
    """Retrieves the webhook_url for a specific client_id using get_item"""
    item = _get_item(client, API_KEYS_TABLE_NAME, {"client_id": client_id})

    if item and item.get("active") is True:
        return {
            "webhook_url": item.get("webhook_url"),
            "webhook_secret": item.get("webhook_secret"),
        }

    return None


def get_job_summary(client, client_id, job_id):
    """Retrieves the result_summary for a specific job. AWS errors propagate."""
    item = _get_item(
        client, JOBS_TABLE_NAME, {"client_id": client_id, "job_id": job_id}
    )

    if item:
        return item.get("result_summary", "No summary available")

    return None


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for any IP that shouldn't be reachable from a webhook call"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not ip.is_global
        or ip.is_multicast
        or ip in _NAT64_NETWORK
        or ip in _IPV4_COMPATIBLE_NETWORK
        or ip in _SIIT_NETWORK
    )


def _validate_webhook_url(url: str, deadline: float) -> list[str]:
    """Validates a client-configured webhook URL before it is called, to block SSRF against internal infrastructure.

    Returns the validated IPs the connection must be pinned to, IPv4 first.
    """
    if not all("!" <= ch <= "~" and ch != "\\" for ch in url):
        raise WebhookRejectedError("Webhook URL contains invalid characters")
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        port = parsed.port  # raises ValueError on a bad port
    except ValueError as e:
        raise WebhookRejectedError("Webhook URL is unparseable") from e

    if parsed.scheme != "https":
        raise WebhookRejectedError("Webhook URL must use https")

    if not hostname:
        raise WebhookRejectedError("Webhook URL has no host")

    if parsed.username or parsed.password:
        raise WebhookRejectedError("Webhook URL must not contain credentials")

    try:
        resolved = _resolve_with_deadline(hostname, port or 443, deadline)
    except UnicodeError:
        raise WebhookRejectedError("Webhook URL host is invalid") from None
    except socket.gaierror as e:
        if e.errno not in _DEFINITIVE_DNS_ERRORS:
            raise
        raise WebhookRejectedError(
            f"Could not resolve webhook host {hostname}: {e}"
        ) from e

    validated = []
    for _family, _type, _proto, _canonname, sockaddr in resolved:
        resolved_ip = ipaddress.ip_address(sockaddr[0])
        if _is_blocked_ip(resolved_ip):
            raise WebhookRejectedError(
                f"Webhook host {hostname} resolves to a disallowed IP: {resolved_ip}"
            )
        validated.append(resolved_ip)

    unique = dict.fromkeys(validated)
    return [str(ip) for ip in sorted(unique, key=lambda ip: ip.version)]


def _is_permanent_http_status(code: int) -> bool:
    return 300 <= code < 500 and code not in (408, 429)


def send_webhook_notification(url, secret_key, client_id, job_id, summary):
    """Sends a POST request to the client's webhook URL"""
    deadline = time.monotonic() + DELIVERY_TIMEOUT_SECONDS
    pinned_ips = _validate_webhook_url(url, deadline)

    payload = {
        "event": "JOB_COMPLETED",
        "client_id": client_id,
        "job_id": job_id,
        "status": "COMPLETED",
        "summary": summary,
    }

    data = json.dumps(payload).encode("utf-8")

    key = secret_key.encode("utf-8")
    signature = hmac.new(key, data, hashlib.sha256).hexdigest()
    # Timestamp is per attempt so the receiver can reject stale replays.
    # V1 (body-only) stays for existing receivers, V2 binds the timestamp into the MAC.
    timestamp = str(int(time.time()))
    signature_v2 = hmac.new(
        key, f"{timestamp}.".encode() + data, hashlib.sha256
    ).hexdigest()

    headers = {
        "Content-Type": "application/json",
        "X-SecureAgents-Signature": signature,
        "X-SecureAgents-Timestamp": timestamp,
        "X-SecureAgents-Signature-V2": signature_v2,
        "X-Webhook-Delivery-ID": f"evt_{job_id}",
    }

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")

    # The empty ProxyHandler disables environment proxies, which would bypass IP pinning
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler,
        _PinnedHTTPSHandler(pinned_ips, deadline),
    )

    try:
        with opener.open(req, timeout=DELIVERY_TIMEOUT_SECONDS):
            return True
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        if _is_permanent_http_status(code):
            raise WebhookRejectedError(
                f"Webhook receiver rejected delivery with HTTP {code}"
            ) from None
        raise WebhookTransientError(f"Webhook receiver returned HTTP {code}") from None
    except http.client.HTTPException as e:
        raise WebhookTransientError(
            f"Webhook delivery failed: {type(e).__name__}"
        ) from None
    except OSError:
        raise
    except ValueError:
        raise WebhookRejectedError(
            "Webhook request or receiver response is invalid"
        ) from None
