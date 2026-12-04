import time
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from app import aws_clients, locking
from app import main as worker

KEY = {"client_id": "c1", "job_id": "j1"}


def _put(table, status, **extra):
    table.put_item(Item={**KEY, "status": status, **extra})


def _get(table):
    return table.get_item(Key=KEY)["Item"]


# --- Unit-level: verify the exact shape of the DynamoDB calls we build ---


def test_acquire_job_lock_builds_expected_condition_and_values():
    with patch.object(aws_clients, "jobs_table") as mock_table:
        owner = locking.acquire_job_lock("client-1", "job-1")

    assert isinstance(owner, str) and owner
    _, kwargs = mock_table.update_item.call_args
    assert kwargs["Key"] == {"client_id": "client-1", "job_id": "job-1"}
    assert kwargs["ConditionExpression"] == (
        "#s = :pending OR (#s = :processing AND "
        "(attribute_not_exists(lock_expires_at) OR lock_expires_at <= :now))"
    )
    assert "attribute_not_exists(#s)" not in kwargs["ConditionExpression"]
    assert kwargs["ExpressionAttributeNames"] == {"#s": "status"}

    values = kwargs["ExpressionAttributeValues"]
    assert values[":processing"] == "PROCESSING"
    assert values[":pending"] == "PENDING_UPLOAD"
    assert values[":owner"] == owner
    assert (
        values[":lease"] - values[":now"] == locking.settings.VISIBILITY_TIMEOUT_SECONDS
    )


def test_extend_job_lock_builds_expected_condition():
    with patch.object(aws_clients, "jobs_table") as mock_table:
        locking.extend_job_lock("client-1", "job-1", "owner-1")

    _, kwargs = mock_table.update_item.call_args
    assert kwargs["Key"] == {"client_id": "client-1", "job_id": "job-1"}
    assert kwargs["UpdateExpression"] == "SET lock_expires_at = :lease"
    assert kwargs["ConditionExpression"] == "#s = :processing AND lock_owner = :owner"
    assert kwargs["ExpressionAttributeNames"] == {"#s": "status"}
    assert kwargs["ExpressionAttributeValues"][":processing"] == "PROCESSING"
    assert kwargs["ExpressionAttributeValues"][":owner"] == "owner-1"


def test_update_job_requires_processing_status_and_owner():
    with patch.object(aws_clients, "jobs_table") as mock_table:
        locking.update_job("c1", "j1", "COMPLETED", "owner-1")

    _, kwargs = mock_table.update_item.call_args
    assert kwargs["ConditionExpression"] == "#s = :processing AND lock_owner = :owner"
    assert kwargs["ExpressionAttributeValues"][":processing"] == "PROCESSING"
    assert kwargs["ExpressionAttributeValues"][":owner"] == "owner-1"


# --- Terminal-state writes must not clobber a job that was reclaimed by
# --- another worker mid-flight.


def test_completed_write_denied_when_job_no_longer_processing(mock_jobs_table):
    _put(mock_jobs_table, "PENDING_UPLOAD", lock_owner="me")

    completed = locking.update_job("c1", "j1", "COMPLETED", "me", result_summary="done")

    assert completed is False
    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"


def test_completed_write_succeeds_when_still_owned(mock_jobs_table):
    _put(mock_jobs_table, "PROCESSING", lock_owner="me")

    completed = locking.update_job("c1", "j1", "COMPLETED", "me", result_summary="done")

    assert completed is True
    assert _get(mock_jobs_table)["status"] == "COMPLETED"


def test_stale_owner_cannot_complete_job_reclaimed_by_another_worker(mock_jobs_table):
    _put(mock_jobs_table, "PENDING_UPLOAD")
    stale_owner = locking.acquire_job_lock("c1", "j1")
    # Lease expires and a second worker reclaims the job.
    mock_jobs_table.update_item(
        Key=KEY,
        UpdateExpression="SET lock_expires_at = :past",
        ExpressionAttributeValues={":past": int(time.time()) - 10},
    )
    new_owner = locking.acquire_job_lock("c1", "j1")
    assert new_owner and new_owner != stale_owner

    assert (
        locking.update_job("c1", "j1", "COMPLETED", stale_owner, result_summary="x")
        is False
    )
    with pytest.raises(locking.LockLostError):
        locking.extend_job_lock("c1", "j1", stale_owner)

    item = _get(mock_jobs_table)
    assert item["status"] == "PROCESSING"
    assert item["lock_owner"] == new_owner
    assert "result_summary" not in item


def test_failed_write_denied_when_job_no_longer_owned(mock_jobs_table):
    _put(mock_jobs_table, "COMPLETED", lock_owner="me")

    failed = locking.update_job(
        "c1", "j1", "FAILED", "me", result_summary="Document processing failed"
    )

    assert failed is False
    assert _get(mock_jobs_table)["status"] == "COMPLETED"


def test_failed_write_succeeds_when_still_owned(mock_jobs_table):
    _put(mock_jobs_table, "PROCESSING", lock_owner="me")

    failed = locking.update_job(
        "c1", "j1", "FAILED", "me", result_summary="Document processing failed"
    )

    assert failed is True
    assert _get(mock_jobs_table)["status"] == "FAILED"


# --- Behavioral: run the built expressions against a real DynamoDB engine (moto) ---


def test_acquire_stores_owner_token(mock_jobs_table):
    _put(mock_jobs_table, "PENDING_UPLOAD")

    owner = locking.acquire_job_lock("c1", "j1")

    item = _get(mock_jobs_table)
    assert item["status"] == "PROCESSING"
    assert item["lock_owner"] == owner


def test_second_acquire_on_fresh_lease_is_busy(mock_jobs_table):
    _put(mock_jobs_table, "PENDING_UPLOAD")

    assert locking.acquire_job_lock("c1", "j1")
    with pytest.raises(locking.JobLockBusyError):
        locking.acquire_job_lock("c1", "j1")


def test_acquire_succeeds_after_lease_aged_past_now(mock_jobs_table):
    _put(mock_jobs_table, "PROCESSING", lock_expires_at=int(time.time()) - 100)

    assert locking.acquire_job_lock("c1", "j1")


def test_acquire_busy_while_lease_still_live(mock_jobs_table):
    _put(mock_jobs_table, "PROCESSING", lock_expires_at=int(time.time()) + 500)

    with pytest.raises(locking.JobLockBusyError) as exc_info:
        locking.acquire_job_lock("c1", "j1")

    assert 498 <= exc_info.value.lease_remaining_seconds <= 500


def test_extend_job_lock_propagates_transient_errors(mock_jobs_table):
    err = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "x"}}, "UpdateItem"
    )
    with patch.object(aws_clients, "jobs_table") as mock_table:
        mock_table.update_item.side_effect = err
        with pytest.raises(ClientError):
            locking.extend_job_lock("c1", "j1", "me")


def test_acquire_treats_legacy_processing_without_lease_as_reclaimable(mock_jobs_table):
    """Records mid-flight before lease support have no lock_expires_at at all -
    they must remain reclaimable."""
    _put(mock_jobs_table, "PROCESSING")

    assert locking.acquire_job_lock("c1", "j1")


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED"])
def test_acquire_returns_none_for_terminal_job(mock_jobs_table, status):
    _put(mock_jobs_table, status)

    assert locking.acquire_job_lock("c1", "j1") is None
    assert _get(mock_jobs_table)["status"] == status


def test_acquire_raises_when_record_missing(mock_jobs_table):
    with pytest.raises(locking.JobRecordMissingError):
        locking.acquire_job_lock("c1", "does-not-exist")


def test_extend_job_lock_only_applies_while_processing(mock_jobs_table):
    _put(mock_jobs_table, "COMPLETED", lock_owner="me")

    # A record that already moved on must not be touched, and the caller
    # must be told the lock is no longer held so it stops processing.
    with pytest.raises(locking.LockLostError):
        locking.extend_job_lock("c1", "j1", "me")

    assert "lock_expires_at" not in _get(mock_jobs_table)


def test_extend_job_lock_pushes_lease_forward(mock_jobs_table):
    _put(
        mock_jobs_table,
        "PROCESSING",
        lock_owner="me",
        lock_expires_at=int(time.time()) + 10,
    )

    locking.extend_job_lock("c1", "j1", "me")

    assert (
        _get(mock_jobs_table)["lock_expires_at"]
        >= int(time.time()) + locking.settings.VISIBILITY_TIMEOUT_SECONDS - 2
    )


# --- SIGTERM rescue (the signal handler itself only raises; see test_main.py) ---


@pytest.fixture(autouse=True)
def _reset_active_job():
    empty = {"client_id": None, "job_id": None, "receipt_handle": None, "owner": None}
    worker.active_job.update(empty)
    worker._shutdown_raised = False
    yield
    worker.active_job.update(empty)
    worker._shutdown_raised = False
    worker.shutdown_flag = False


def test_rescue_leaves_completed_record_untouched_and_skips_visibility_reset(
    mock_jobs_table,
):
    _put(mock_jobs_table, "COMPLETED", lock_owner="me")

    with patch.object(aws_clients.sqs, "change_message_visibility") as mock_visibility:
        worker._rescue_active_job("c1", "j1", "me", "rh-1")

    mock_visibility.assert_not_called()
    assert _get(mock_jobs_table)["status"] == "COMPLETED"


def test_rescue_reverts_owned_processing_record_and_resets_visibility(
    mock_jobs_table,
):
    _put(mock_jobs_table, "PROCESSING", lock_owner="me")

    with patch.object(aws_clients.sqs, "change_message_visibility") as mock_visibility:
        worker._rescue_active_job("c1", "j1", "me", "rh-1")

    mock_visibility.assert_called_once_with(
        QueueUrl=worker.settings.SQS_QUEUE_URL,
        ReceiptHandle="rh-1",
        VisibilityTimeout=0,
    )
    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"


def test_rescue_does_not_revert_job_owned_by_another_worker(mock_jobs_table):
    _put(mock_jobs_table, "PROCESSING", lock_owner="someone-else")

    with patch.object(aws_clients.sqs, "change_message_visibility") as mock_visibility:
        worker._rescue_active_job("c1", "j1", "me", "rh-1")

    mock_visibility.assert_not_called()
    assert _get(mock_jobs_table)["status"] == "PROCESSING"
