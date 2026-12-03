import json
import os
import sys
from unittest.mock import MagicMock, call

import pytest
from botocore.exceptions import EndpointConnectionError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault(
    "WEBHOOK_QUEUE_URL",
    "https://sqs.eu-central-1.amazonaws.com/123456789012/webhook-queue",
)
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import webhook_trigger


def _completed_record(job_id, seq="100000000000000000001"):
    return {
        "eventID": f"evt-{job_id}",
        "eventName": "MODIFY",
        "dynamodb": {
            "SequenceNumber": seq,
            "ApproximateCreationDateTime": 1700000000,
            "NewImage": {
                "status": {"S": "COMPLETED"},
                "client_id": {"S": "client-1"},
                "job_id": {"S": job_id},
            },
            "OldImage": {"status": {"S": "PROCESSING"}},
        },
    }


@pytest.fixture(autouse=True)
def fake_sqs(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(webhook_trigger, "sqs", client)
    return client


def test_all_success_returns_no_failures(fake_sqs):
    event = {"Records": [_completed_record("job-a"), _completed_record("job-b", "2")]}

    result = webhook_trigger.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    assert fake_sqs.send_message.call_count == 2
    fake_sqs.send_message.assert_has_calls(
        [
            call(
                QueueUrl=webhook_trigger.WEBHOOK_QUEUE_URL,
                MessageBody=json.dumps(
                    {
                        "event": "job_completed",
                        "client_id": "client-1",
                        "job_id": "job-a",
                        "timestamp": 1700000000,
                    }
                ),
                MessageAttributes={
                    "MessageType": {
                        "DataType": "String",
                        "StringValue": "JobCompletionNotification",
                    }
                },
            ),
            call(
                QueueUrl=webhook_trigger.WEBHOOK_QUEUE_URL,
                MessageBody=json.dumps(
                    {
                        "event": "job_completed",
                        "client_id": "client-1",
                        "job_id": "job-b",
                        "timestamp": 1700000000,
                    }
                ),
                MessageAttributes={
                    "MessageType": {
                        "DataType": "String",
                        "StringValue": "JobCompletionNotification",
                    }
                },
            ),
        ]
    )


def test_partial_failure_only_reports_failed_record(fake_sqs):
    good = _completed_record("job-good", "seq-good")
    bad = _completed_record("job-bad", "seq-bad")

    def send(*args, **kwargs):
        if "job-bad" in kwargs["MessageBody"]:
            raise RuntimeError("SQS unavailable")

    fake_sqs.send_message.side_effect = send

    result = webhook_trigger.lambda_handler({"Records": [good, bad]}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-bad"}]}


@pytest.mark.parametrize(
    "error",
    [RuntimeError("boom"), EndpointConnectionError(endpoint_url="https://sqs")],
)
def test_failure_without_sequence_number_raises(fake_sqs, error):
    bad = _completed_record("job-bad")
    del bad["dynamodb"]["SequenceNumber"]
    fake_sqs.send_message.side_effect = error

    with pytest.raises(RuntimeError, match="missing SequenceNumber"):
        webhook_trigger.lambda_handler(
            {"Records": [bad, _completed_record("job-good")]}, None
        )

    assert fake_sqs.send_message.call_count == 1


def test_non_completed_records_are_skipped(fake_sqs):
    record = _completed_record("job-x")
    record["dynamodb"]["NewImage"]["status"]["S"] = "PROCESSING"

    result = webhook_trigger.lambda_handler({"Records": [record]}, None)

    assert result == {"batchItemFailures": []}
    fake_sqs.send_message.assert_not_called()


def _context(remaining_ms):
    context = MagicMock()
    context.get_remaining_time_in_millis.return_value = remaining_ms
    return context


def test_stops_after_first_reported_failure(fake_sqs):
    records = [
        _completed_record("job-a", "seq-a"),
        _completed_record("job-b", "seq-b"),
        _completed_record("job-c", "seq-c"),
    ]
    fake_sqs.send_message.side_effect = [None, RuntimeError("boom"), None]

    result = webhook_trigger.lambda_handler({"Records": records}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-b"}]}
    assert fake_sqs.send_message.call_count == 2


def test_low_remaining_time_reports_record_without_sending(fake_sqs):
    records = [_completed_record("job-a", "seq-a"), _completed_record("job-b", "seq-b")]
    context = _context(webhook_trigger.MIN_REMAINING_TIME_MS - 1)

    result = webhook_trigger.lambda_handler({"Records": records}, context)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-a"}]}
    fake_sqs.send_message.assert_not_called()


def test_time_running_out_mid_batch_reports_next_record(fake_sqs):
    records = [_completed_record("job-a", "seq-a"), _completed_record("job-b", "seq-b")]
    context = MagicMock()
    context.get_remaining_time_in_millis.side_effect = [
        webhook_trigger.MIN_REMAINING_TIME_MS,
        webhook_trigger.MIN_REMAINING_TIME_MS - 1,
    ]

    result = webhook_trigger.lambda_handler({"Records": records}, context)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-b"}]}
    assert fake_sqs.send_message.call_count == 1


def test_ample_remaining_time_processes_all_records(fake_sqs):
    records = [_completed_record("job-a", "seq-a"), _completed_record("job-b", "seq-b")]

    result = webhook_trigger.lambda_handler({"Records": records}, _context(30000))

    assert result == {"batchItemFailures": []}
    assert fake_sqs.send_message.call_count == 2


def test_low_remaining_time_without_sequence_number_raises(fake_sqs):
    record = _completed_record("job-a")
    del record["dynamodb"]["SequenceNumber"]

    with pytest.raises(RuntimeError):
        webhook_trigger.lambda_handler({"Records": [record]}, _context(0))

    fake_sqs.send_message.assert_not_called()


def test_worst_case_send_fits_time_guard():
    config = webhook_trigger.aws_config
    attempts = config.retries["total_max_attempts"]
    max_backoff_s = 3

    assert attempts == 3
    assert config.connect_timeout == 2
    assert config.read_timeout == 3
    worst_case_ms = (
        attempts * (config.connect_timeout + config.read_timeout) + max_backoff_s
    ) * 1000
    assert worst_case_ms <= webhook_trigger.MIN_REMAINING_TIME_MS < 30000
