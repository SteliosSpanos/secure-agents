import json
import time
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from app import aws_clients, locking, pdf_extraction, summarizer
from app import main as worker


def _s3_message(key="c1/uploads/j1/document.pdf", receipt="rh-1", receive_count=1):
    return {
        "ReceiptHandle": receipt,
        "Attributes": {"ApproximateReceiveCount": str(receive_count)},
        "Body": json.dumps(
            {
                "Records": [
                    {"s3": {"bucket": {"name": "bucket"}, "object": {"key": key}}}
                ]
            }
        ),
    }


def _s3_message_multi(keys, receipt="rh-1"):
    return {
        "ReceiptHandle": receipt,
        "Body": json.dumps(
            {
                "Records": [
                    {"s3": {"bucket": {"name": "bucket"}, "object": {"key": key}}}
                    for key in keys
                ]
            }
        ),
    }


def _client_error(code, operation="Converse"):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, operation)


@pytest.fixture
def driven_worker(monkeypatch):
    """Drives worker.main() through exactly one SQS message, then stops the loop."""
    fake_sqs = MagicMock()
    state = {"polls": 0, "message": _s3_message()}

    def receive_message(**kwargs):
        state["polls"] += 1
        if state["polls"] == 1:
            return {"Messages": [state["message"]]}
        worker.shutdown_flag = True
        return {"Messages": []}

    fake_sqs.receive_message.side_effect = receive_message
    fake_sqs.state = state
    monkeypatch.setattr(aws_clients, "sqs", fake_sqs)
    monkeypatch.setattr(worker, "shutdown_flag", False)
    monkeypatch.setattr(worker, "write_heartbeat", lambda: None)
    yield fake_sqs
    worker.shutdown_flag = False


@pytest.fixture
def stub_extraction(monkeypatch):
    """Lets process_document run for real (real lock extension against moto)
    with PDF extraction and SQS visibility stubbed out."""
    monkeypatch.setattr(
        pdf_extraction,
        "extract_text_from_s3_pdf",
        lambda bucket, key, job_id: "legal text",
    )
    monkeypatch.setattr(worker, "extend_sqs_visibility", lambda *a, **k: None)


def _seed_pending(table):
    table.put_item(Item={"client_id": "c1", "job_id": "j1", "status": "PENDING_UPLOAD"})


def _get(table):
    return table.get_item(Key={"client_id": "c1", "job_id": "j1"})["Item"]


def _get_job(table, client_id, job_id):
    return table.get_item(Key={"client_id": client_id, "job_id": job_id})["Item"]


def _assert_deleted(fake_sqs):
    fake_sqs.delete_message.assert_called_once_with(
        QueueUrl=worker.settings.SQS_QUEUE_URL, ReceiptHandle="rh-1"
    )


def test_receive_message_requests_receive_count(driven_worker, mock_jobs_table):
    worker.main()

    _, kwargs = driven_worker.receive_message.call_args_list[0]
    assert kwargs["MessageSystemAttributeNames"] == ["ApproximateReceiveCount"]


def test_value_error_marks_failed_and_deletes_message(driven_worker, mock_jobs_table):
    _seed_pending(mock_jobs_table)

    with patch.object(
        worker, "process_document", side_effect=ValueError("PDF is empty")
    ):
        worker.main()

    item = _get(mock_jobs_table)
    assert item["status"] == "FAILED"
    assert "Document rejected: PDF is empty" in item["result_summary"]
    _assert_deleted(driven_worker)


def test_generic_exception_reverts_to_pending_and_keeps_message(
    driven_worker, mock_jobs_table
):
    _seed_pending(mock_jobs_table)

    with patch.object(
        worker, "process_document", side_effect=RuntimeError("infra blip")
    ):
        worker.main()

    item = _get(mock_jobs_table)
    assert item["status"] == "PENDING_UPLOAD"
    assert "result_summary" not in item
    driven_worker.delete_message.assert_not_called()


def test_client_error_reverts_to_pending_and_keeps_message(
    driven_worker, mock_jobs_table
):
    _seed_pending(mock_jobs_table)

    with patch.object(
        worker, "process_document", side_effect=_client_error("ThrottlingException")
    ):
        worker.main()

    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"
    driven_worker.delete_message.assert_not_called()


def test_final_receive_attempt_marks_failed_and_leaves_message_for_dlq(
    driven_worker, mock_jobs_table
):
    _seed_pending(mock_jobs_table)
    driven_worker.state["message"] = _s3_message(
        receive_count=worker.settings.MAX_RECEIVE_COUNT
    )

    with patch.object(
        worker, "process_document", side_effect=RuntimeError("infra blip")
    ):
        worker.main()

    item = _get(mock_jobs_table)
    assert item["status"] == "FAILED"
    assert item["result_summary"] == "Processing failed after repeated attempts"
    driven_worker.delete_message.assert_not_called()


def test_malformed_bedrock_response_marks_failed_and_deletes_message(
    driven_worker, mock_jobs_table, stub_extraction, monkeypatch
):
    _seed_pending(mock_jobs_table)
    fake_bedrock = MagicMock()
    fake_bedrock.converse.return_value = {"output": {}}  # missing message/content
    monkeypatch.setattr(aws_clients, "bedrock", fake_bedrock)

    worker.main()

    item = _get(mock_jobs_table)
    assert item["status"] == "FAILED"
    assert item["result_summary"] == "Summarization failed"
    _assert_deleted(driven_worker)


@pytest.mark.parametrize("code", ["ResourceNotFoundException", "ValidationException"])
def test_permanent_bedrock_error_marks_failed_and_deletes_message(
    driven_worker, mock_jobs_table, stub_extraction, monkeypatch, code
):
    _seed_pending(mock_jobs_table)
    fake_bedrock = MagicMock()
    fake_bedrock.converse.side_effect = _client_error(code)
    monkeypatch.setattr(aws_clients, "bedrock", fake_bedrock)

    worker.main()

    item = _get(mock_jobs_table)
    assert item["status"] == "FAILED"
    assert item["result_summary"] == "Summarization failed"
    assert code not in item["result_summary"]
    _assert_deleted(driven_worker)


@pytest.mark.parametrize("code", ["ThrottlingException", "AccessDeniedException"])
def test_retryable_bedrock_error_reverts_and_keeps_message(
    driven_worker, mock_jobs_table, stub_extraction, monkeypatch, code
):
    _seed_pending(mock_jobs_table)
    fake_bedrock = MagicMock()
    fake_bedrock.converse.side_effect = _client_error(code)
    monkeypatch.setattr(aws_clients, "bedrock", fake_bedrock)

    worker.main()

    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"
    driven_worker.delete_message.assert_not_called()


def test_converse_request_has_no_top_p(monkeypatch):
    fake_bedrock = MagicMock()
    fake_bedrock.converse.return_value = {
        "output": {"message": {"content": [{"text": " a summary "}]}}
    }
    monkeypatch.setattr(aws_clients, "bedrock", fake_bedrock)

    assert summarizer.summarize("text") == "a summary"

    _, kwargs = fake_bedrock.converse.call_args
    assert kwargs["inferenceConfig"] == {"maxTokens": 512, "temperature": 0.3}


def test_bedrock_worst_case_duration_fits_inside_lease():
    attempts = aws_clients.bedrock_config.retries["total_max_attempts"]
    read_timeout = aws_clients.bedrock_config.read_timeout

    assert read_timeout * attempts < worker.settings.VISIBILITY_TIMEOUT_SECONDS


def test_happy_path_completes_job_and_deletes_message(driven_worker, mock_jobs_table):
    _seed_pending(mock_jobs_table)

    with patch.object(
        worker, "process_document", return_value=("a clean summary", False)
    ):
        worker.main()

    item = _get(mock_jobs_table)
    assert item["status"] == "COMPLETED"
    assert item["result_summary"] == "a clean summary"
    _assert_deleted(driven_worker)


def test_truncated_summary_gets_exact_prefix_with_single_space(
    driven_worker, mock_jobs_table
):
    _seed_pending(mock_jobs_table)

    with patch.object(
        worker, "process_document", return_value=("the rest of the summary", True)
    ):
        worker.main()

    item = _get(mock_jobs_table)
    assert item["status"] == "COMPLETED"
    assert item["result_summary"] == (
        f"[Note: document was truncated to {worker.settings.CHAR_LIMIT} characters] "
        "the rest of the summary"
    )


def test_truncation_log_has_job_id_not_key(monkeypatch, caplog):
    monkeypatch.setattr(locking, "extend_job_lock", lambda *a, **k: None)
    monkeypatch.setattr(worker, "extend_sqs_visibility", lambda *a, **k: None)
    monkeypatch.setattr(worker, "write_heartbeat", lambda: None)
    monkeypatch.setattr(
        pdf_extraction,
        "extract_text_from_s3_pdf",
        lambda bucket, key, job_id: "x" * (worker.settings.CHAR_LIMIT + 1),
    )
    monkeypatch.setattr(summarizer, "summarize", lambda text: "a summary")

    worker.process_document(
        "c1", "j1", "owner", "bucket", "c1/uploads/j1/secret-merger.pdf", "rh-1"
    )

    assert "Document for job j1 exceeds limit" in caplog.text
    assert "secret-merger" not in caplog.text


def test_malformed_key_log_has_part_count_not_key(caplog):
    record = {"s3": {"bucket": {"name": "bucket"}, "object": {"key": "c1/secret.pdf"}}}

    assert worker.handle_record(record, "rh-1", False) is True

    assert "Malformed S3 key with 2 part(s)" in caplog.text
    assert "secret" not in caplog.text


def test_multi_record_sqs_message_processes_both_jobs_one_delete(
    driven_worker, mock_jobs_table
):
    mock_jobs_table.put_item(
        Item={"client_id": "c1", "job_id": "j1", "status": "PENDING_UPLOAD"}
    )
    mock_jobs_table.put_item(
        Item={"client_id": "c1", "job_id": "j2", "status": "PENDING_UPLOAD"}
    )
    driven_worker.state["message"] = _s3_message_multi(
        ["c1/uploads/j1/document.pdf", "c1/uploads/j2/document.pdf"]
    )

    with patch.object(
        worker,
        "process_document",
        side_effect=[("summary 1", False), ("summary 2", False)],
    ):
        worker.main()

    item1 = _get_job(mock_jobs_table, "c1", "j1")
    item2 = _get_job(mock_jobs_table, "c1", "j2")
    assert item1["status"] == "COMPLETED"
    assert item1["result_summary"] == "summary 1"
    assert item2["status"] == "COMPLETED"
    assert item2["result_summary"] == "summary 2"
    _assert_deleted(driven_worker)


def test_job_record_missing_is_dropped_and_message_deleted(
    driven_worker, mock_jobs_table
):
    # No row seeded for c1/j1, so acquire_job_lock raises JobRecordMissingError.
    with patch.object(worker, "process_document") as mock_process:
        worker.main()

    mock_process.assert_not_called()
    _assert_deleted(driven_worker)


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED"])
def test_lock_denied_for_terminal_job_deletes_message_without_processing(
    driven_worker, mock_jobs_table, status
):
    mock_jobs_table.put_item(Item={"client_id": "c1", "job_id": "j1", "status": status})

    with patch.object(worker, "process_document") as mock_process:
        worker.main()

    mock_process.assert_not_called()
    _assert_deleted(driven_worker)
    assert _get(mock_jobs_table)["status"] == status


def test_lock_denied_for_live_lease_keeps_message_without_processing(
    driven_worker, mock_jobs_table
):
    mock_jobs_table.put_item(
        Item={
            "client_id": "c1",
            "job_id": "j1",
            "status": "PROCESSING",
            "lock_expires_at": int(time.time()) + 500,
        }
    )

    with patch.object(worker, "process_document") as mock_process:
        worker.main()

    mock_process.assert_not_called()
    driven_worker.delete_message.assert_not_called()
    # Redelivery is pushed past the remaining lease (~500s) plus the margin
    _, kwargs = driven_worker.change_message_visibility.call_args
    assert kwargs["ReceiptHandle"] == "rh-1"
    assert (
        500 + worker.LEASE_MARGIN_SECONDS - 2
        <= kwargs["VisibilityTimeout"]
        <= 500 + worker.LEASE_MARGIN_SECONDS
    )


def test_transient_lock_extension_error_reverts_and_keeps_message(
    driven_worker, mock_jobs_table, monkeypatch
):
    _seed_pending(mock_jobs_table)
    monkeypatch.setattr(worker, "extend_sqs_visibility", lambda *a, **k: None)
    monkeypatch.setattr(aws_clients, "jobs_table", _ThrottleOnExtend(mock_jobs_table))

    worker.main()

    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"
    driven_worker.delete_message.assert_not_called()


class _ThrottleOnExtend:
    """Delegates to the real table but throttles the lease-extension update."""

    def __init__(self, table):
        self._table = table

    def update_item(self, **kwargs):
        if kwargs["UpdateExpression"] == "SET lock_expires_at = :lease":
            raise _client_error("ThrottlingException", "UpdateItem")
        return self._table.update_item(**kwargs)


# Lock lease must be extended before SQS visibility, and a failed lock extension
# must abort processing rather than leave SQS visibility extended without a
# confirmed lock (duplicate-processing risk).


def test_extend_job_lock_called_before_extend_sqs_visibility(monkeypatch):
    call_order = []
    monkeypatch.setattr(
        locking,
        "extend_job_lock",
        lambda *a, **k: call_order.append("lock"),
    )
    monkeypatch.setattr(
        worker, "extend_sqs_visibility", lambda *a, **k: call_order.append("visibility")
    )
    monkeypatch.setattr(
        pdf_extraction,
        "extract_text_from_s3_pdf",
        lambda bucket, key, job_id: "legal text",
    )
    monkeypatch.setattr(summarizer, "summarize", lambda text: "a summary")

    worker.process_document("c1", "j1", "owner", "bucket", "key", "rh-1")

    assert call_order == ["lock", "visibility", "lock", "visibility"]


def test_process_document_aborts_without_extending_visibility_when_lock_lost():
    with (
        patch.object(
            locking, "extend_job_lock", side_effect=locking.LockLostError("lock lost")
        ),
        patch.object(worker, "extend_sqs_visibility") as mock_extend_visibility,
        pytest.raises(locking.LockLostError),
    ):
        worker.process_document("c1", "j1", "owner", "bucket", "key", "rh-1")

    mock_extend_visibility.assert_not_called()


def test_lock_lost_during_processing_leaves_row_and_message_untouched(
    driven_worker, mock_jobs_table
):
    _seed_pending(mock_jobs_table)

    with (
        patch.object(
            locking, "extend_job_lock", side_effect=locking.LockLostError("lock lost")
        ),
        patch.object(worker, "extend_sqs_visibility") as mock_extend_visibility,
    ):
        worker.main()

    mock_extend_visibility.assert_not_called()
    # Row stays PROCESSING: no PENDING_UPLOAD revert, since another worker may
    # already hold the lock and be actively processing it.
    assert _get(mock_jobs_table)["status"] == "PROCESSING"
    driven_worker.delete_message.assert_not_called()


# --- SIGTERM: handler only raises, rescue happens in handle_record ---


@pytest.fixture(autouse=True)
def _reset_shutdown_state(monkeypatch):
    empty = {"client_id": None, "job_id": None, "receipt_handle": None, "owner": None}
    worker.active_job.update(empty)
    monkeypatch.setattr(worker, "_shutdown_raised", False)
    monkeypatch.setattr(worker, "shutdown_flag", False)
    yield
    worker.active_job.update(empty)
    worker.shutdown_flag = False


def _set_active():
    worker.active_job.update(
        {"client_id": "c1", "job_id": "j1", "receipt_handle": "rh-1", "owner": "me"}
    )


def test_sigterm_handler_without_active_job_sets_flag_only(monkeypatch):
    fake_sqs = MagicMock()
    monkeypatch.setattr(aws_clients, "sqs", fake_sqs)

    worker.handle_sigterm()

    assert worker.shutdown_flag is True
    assert worker._shutdown_raised is False
    assert fake_sqs.mock_calls == []


def test_sigterm_handler_with_active_job_raises_once_and_makes_no_calls(monkeypatch):
    fake_sqs = MagicMock()
    monkeypatch.setattr(aws_clients, "sqs", fake_sqs)
    _set_active()

    with patch.object(locking, "update_job") as mock_update:
        with pytest.raises(worker.WorkerShutdown):
            worker.handle_sigterm()
        worker.handle_sigterm()

    assert worker.shutdown_flag is True
    mock_update.assert_not_called()
    assert fake_sqs.mock_calls == []


def test_worker_shutdown_is_not_an_exception():
    assert not issubclass(worker.WorkerShutdown, Exception)
    assert not issubclass(pdf_extraction.PDFExtractionTimeoutError, Exception)


def test_real_sigterm_during_extraction_rescues_job_and_exits_cleanly(
    driven_worker, mock_jobs_table, monkeypatch
):
    import os
    import signal

    _seed_pending(mock_jobs_table)
    monkeypatch.setattr(worker, "extend_sqs_visibility", lambda *a, **k: None)
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, worker.handle_sigterm)

    def extract_then_sigterm(bucket, key, job_id):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(2)
        return "never reached"

    monkeypatch.setattr(
        pdf_extraction, "extract_text_from_s3_pdf", extract_then_sigterm
    )

    try:
        assert worker.main() is None
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert worker.shutdown_flag is True
    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"
    driven_worker.delete_message.assert_not_called()
    driven_worker.change_message_visibility.assert_called_once_with(
        QueueUrl=worker.settings.SQS_QUEUE_URL,
        ReceiptHandle="rh-1",
        VisibilityTimeout=0,
    )
    assert worker.active_job["job_id"] is None


def test_shutdown_with_lost_lock_does_not_touch_visibility(
    driven_worker, mock_jobs_table, monkeypatch
):
    mock_jobs_table.put_item(
        Item={"client_id": "c1", "job_id": "j1", "status": "PENDING_UPLOAD"}
    )
    monkeypatch.setattr(worker, "extend_sqs_visibility", lambda *a, **k: None)

    def extract_then_lose_lock(bucket, key, job_id):
        # Another worker reclaims the job, then SIGTERM interrupts us.
        mock_jobs_table.update_item(
            Key={"client_id": "c1", "job_id": "j1"},
            UpdateExpression="SET lock_owner = :o",
            ExpressionAttributeValues={":o": "someone-else"},
        )
        worker.handle_sigterm()

    monkeypatch.setattr(
        pdf_extraction, "extract_text_from_s3_pdf", extract_then_lose_lock
    )

    worker.main()

    assert _get(mock_jobs_table)["status"] == "PROCESSING"
    driven_worker.change_message_visibility.assert_not_called()
    driven_worker.delete_message.assert_not_called()


def test_shutdown_raised_in_generic_error_revert_path_is_still_rescued(
    driven_worker, mock_jobs_table, monkeypatch
):
    _seed_pending(mock_jobs_table)
    monkeypatch.setattr(worker, "extend_sqs_visibility", lambda *a, **k: None)

    def boom(bucket, key, job_id):
        raise RuntimeError("transient")

    monkeypatch.setattr(pdf_extraction, "extract_text_from_s3_pdf", boom)

    real_update_job = locking.update_job

    def update_job_then_sigterm(client_id, job_id, status, owner, **kw):
        # SIGTERM lands while the generic-exception handler is reverting the row.
        worker.handle_sigterm()
        return real_update_job(client_id, job_id, status, owner, **kw)

    monkeypatch.setattr(locking, "update_job", update_job_then_sigterm)

    worker.main()

    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"
    driven_worker.delete_message.assert_not_called()


def test_raw_extraction_timeout_marks_failed_and_deletes_message(
    driven_worker, mock_jobs_table, monkeypatch
):
    _seed_pending(mock_jobs_table)
    monkeypatch.setattr(worker, "extend_sqs_visibility", lambda *a, **k: None)

    def timeout(bucket, key, job_id):
        raise pdf_extraction.PDFExtractionTimeoutError("late alarm")

    monkeypatch.setattr(pdf_extraction, "extract_text_from_s3_pdf", timeout)

    worker.main()

    assert _get(mock_jobs_table)["status"] == "FAILED"
    _assert_deleted(driven_worker)


def test_shutdown_during_receive_releases_message_without_processing(monkeypatch):
    fake_sqs = MagicMock()

    def receive_message(**kwargs):
        worker.shutdown_flag = True
        return {"Messages": [_s3_message(receipt="rh-9")]}

    fake_sqs.receive_message.side_effect = receive_message
    monkeypatch.setattr(aws_clients, "sqs", fake_sqs)
    monkeypatch.setattr(worker, "write_heartbeat", lambda: None)

    with patch.object(worker, "handle_record") as mock_handle:
        worker.main()

    mock_handle.assert_not_called()
    fake_sqs.change_message_visibility.assert_called_once_with(
        QueueUrl=worker.settings.SQS_QUEUE_URL,
        ReceiptHandle="rh-9",
        VisibilityTimeout=0,
    )
    fake_sqs.delete_message.assert_not_called()


def test_shutdown_flag_set_before_active_job_update_rescues_without_processing(
    driven_worker, mock_jobs_table, monkeypatch
):
    _seed_pending(mock_jobs_table)
    real_acquire = locking.acquire_job_lock

    def acquire_then_flag(client_id, job_id):
        owner = real_acquire(client_id, job_id)
        worker.shutdown_flag = True  # SIGTERM lands before active_job is populated
        return owner

    monkeypatch.setattr(locking, "acquire_job_lock", acquire_then_flag)

    with patch.object(worker, "process_document") as mock_process:
        worker.main()

    mock_process.assert_not_called()
    assert _get(mock_jobs_table)["status"] == "PENDING_UPLOAD"
    driven_worker.change_message_visibility.assert_called_once_with(
        QueueUrl=worker.settings.SQS_QUEUE_URL,
        ReceiptHandle="rh-1",
        VisibilityTimeout=0,
    )
    driven_worker.delete_message.assert_not_called()
