import logging
import time
import uuid

from botocore.exceptions import BotoCoreError, ClientError

from . import aws_clients
from .config import settings

logger = logging.getLogger(__name__)

RECORD_TTL_SECONDS = 30 * 24 * 60 * 60


class JobRecordMissingError(Exception):
    pass


class LockLostError(Exception):
    pass


class JobLockBusyError(Exception):
    """Another worker holds a live lease on the job."""

    def __init__(self, message: str, lease_remaining_seconds: int = 0):
        super().__init__(message)
        self.lease_remaining_seconds = lease_remaining_seconds


def update_job(
    client_id: str,
    job_id: str,
    status_val: str,
    owner: str,
    result_summary: str | None = None,
) -> bool:
    """Writes a status (and optional summary) only while this worker still owns the
    PROCESSING lock. Returns False if the job was reclaimed by another worker."""
    update_expr = "SET #s = :s, expires_at = :ttl"
    expr_values = {
        ":s": status_val.upper(),
        ":ttl": int(time.time()) + RECORD_TTL_SECONDS,
        ":processing": "PROCESSING",
        ":owner": owner,
    }

    if result_summary:
        update_expr += ", result_summary = :r"
        expr_values[":r"] = result_summary

    try:
        aws_clients.jobs_table.update_item(
            Key={"client_id": client_id, "job_id": job_id},
            UpdateExpression=update_expr,
            ConditionExpression="#s = :processing AND lock_owner = :owner",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=expr_values,
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    except BotoCoreError:
        logger.exception(f"AWS SDK Transport Error for job {job_id}.")
        raise


def acquire_job_lock(client_id: str, job_id: str) -> str | None:
    """Claims a job using a lock-lease and returns the owner token that must be
    presented on every later write. Returns None if the job is already in a
    terminal state. Raises JobLockBusyError if another worker holds a live lease
    and JobRecordMissingError if there is no job record."""
    now = int(time.time())
    owner = uuid.uuid4().hex

    try:
        aws_clients.jobs_table.update_item(
            Key={"client_id": client_id, "job_id": job_id},
            UpdateExpression=(
                "SET #s = :processing, lock_expires_at = :lease, "
                "lock_owner = :owner, expires_at = :ttl"
            ),
            ConditionExpression=(
                "#s = :pending OR (#s = :processing AND "
                "(attribute_not_exists(lock_expires_at) OR lock_expires_at <= :now))"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":processing": "PROCESSING",
                ":pending": "PENDING_UPLOAD",
                ":lease": now + settings.VISIBILITY_TIMEOUT_SECONDS,
                ":owner": owner,
                ":ttl": now + RECORD_TTL_SECONDS,
                ":now": now,
            },
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
        return owner
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        item = e.response.get("Item")
        if item is None:
            raise JobRecordMissingError(
                f"No job record for client {client_id}, job {job_id}."
            ) from e
        if item.get("status", {}).get("S") == "PROCESSING":
            lease_end = int(item.get("lock_expires_at", {}).get("N", now))
            raise JobLockBusyError(
                f"Job {job_id} is held by another worker with a live lease.",
                lease_remaining_seconds=max(lease_end - now, 0),
            ) from e
        return None
    except BotoCoreError:
        logger.exception(f"AWS SDK Transport Error acquiring lock for job {job_id}.")
        raise


def extend_job_lock(client_id: str, job_id: str, owner: str) -> None:
    """Pushes the lock lease forward. Must succeed before the SQS visibility
    timeout is extended; if the lease can't be confirmed as extended, the caller
    can no longer be sure it exclusively holds the job and must stop processing."""
    new_lease = int(time.time()) + settings.VISIBILITY_TIMEOUT_SECONDS

    try:
        aws_clients.jobs_table.update_item(
            Key={"client_id": client_id, "job_id": job_id},
            UpdateExpression="SET lock_expires_at = :lease",
            ConditionExpression="#s = :processing AND lock_owner = :owner",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":lease": new_lease,
                ":processing": "PROCESSING",
                ":owner": owner,
            },
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        logger.warning(
            f"Could not extend lock lease for job {job_id}; lock no longer owned."
        )
        raise LockLostError(f"Lock lease for job {job_id} is no longer held.") from e
