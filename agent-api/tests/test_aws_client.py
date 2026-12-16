import base64
import json
import time
from unittest.mock import patch

import pytest
from app import aws_client
from app.config import settings
from botocore.exceptions import BotoCoreError, ClientError

CLIENT_ID = "client-1"
JOB_ID = "job-1"


@pytest.mark.parametrize(
    "filename,expected_suffix",
    [
        ("report.pdf", "report.pdf"),
        ("Report.PDF", "Report.pdf"),
        ("my report (1).PDF", "my_report__1_.pdf"),
    ],
)
def test_build_object_key_accepts_and_normalizes(filename, expected_suffix):
    key = aws_client.build_object_key(CLIENT_ID, JOB_ID, filename)

    assert key == f"{CLIENT_ID}/uploads/{JOB_ID}/{expected_suffix}"
    assert key.endswith(".pdf")
    assert not key.endswith(".PDF")


@pytest.mark.parametrize(
    "filename",
    [
        "reportpdf",
        "report.txt",
        ".pdf",
    ],
)
def test_build_object_key_rejects_invalid_filenames(filename):
    with pytest.raises(aws_client.UserInputError):
        aws_client.build_object_key(CLIENT_ID, JOB_ID, filename)


def test_get_job_status_calls_dynamodb_with_str_job_id():
    """DynamoDB's Key mapping must receive a plain str, never a UUID object."""
    fake_item = {
        "status": "PROCESSING",
        "created_at": "2024-01-01T00:00:00+00:00",
        "result_summary": None,
    }
    job_id = "11111111-1111-1111-1111-111111111111"

    with patch.object(aws_client, "jobs_table") as mock_table:
        mock_table.get_item.return_value = {"Item": fake_item}
        result = aws_client.get_job_status("client-1", job_id)

    _, kwargs = mock_table.get_item.call_args
    assert isinstance(kwargs["Key"]["job_id"], str)
    assert kwargs["Key"] == {"client_id": "client-1", "job_id": job_id}
    assert result["status"] == "PROCESSING"


def test_get_job_status_returns_none_when_missing():
    with patch.object(aws_client, "jobs_table") as mock_table:
        mock_table.get_item.return_value = {}
        result = aws_client.get_job_status("client-1", "does-not-exist")

    assert result is None


def test_init_job_record_sets_ttl_to_initial_days_from_now():
    before = int(time.time())

    with patch.object(aws_client, "jobs_table") as mock_table:
        aws_client.init_job_record(CLIENT_ID, JOB_ID, "s3://bucket/key.pdf")

    after = int(time.time())
    _, kwargs = mock_table.put_item.call_args
    expected_ttl_seconds = settings.JOB_INITIAL_TTL_DAYS * 24 * 60 * 60

    expires_at = kwargs["Item"]["expires_at"]
    assert before + expected_ttl_seconds <= expires_at <= after + expected_ttl_seconds


# --- generate_presigned_upload ---


def test_generate_presigned_upload_policy_conditions():
    """This is a pure local SigV4 signing operation - no network call - so we
    exercise the real function and inspect the base64-encoded policy it
    produces."""
    object_key = f"{CLIENT_ID}/uploads/{JOB_ID}/report.pdf"

    result = aws_client.generate_presigned_upload(CLIENT_ID, JOB_ID, object_key)

    assert result["object_key"] == object_key
    assert "url" in result
    assert "fields" in result

    policy_b64 = result["fields"]["policy"]
    policy = json.loads(base64.b64decode(policy_b64))
    conditions = policy["conditions"]

    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    assert ["content-length-range", 1, max_bytes] in conditions
    assert {"x-amz-server-side-encryption": "aws:kms"} in conditions
    assert {
        "x-amz-server-side-encryption-aws-kms-key-id": settings.KMS_KEY_ARN
    } in conditions
    assert ["starts-with", "$Content-Type", "application/pdf"] in conditions


def test_generate_presigned_upload_raises_aws_storage_error_on_client_error():
    with patch.object(aws_client, "s3_client") as mock_s3:
        mock_s3.generate_presigned_post.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}},
            "GeneratePresignedPost",
        )

        with pytest.raises(aws_client.AWSStorageError):
            aws_client.generate_presigned_upload(
                CLIENT_ID, JOB_ID, f"{CLIENT_ID}/uploads/{JOB_ID}/report.pdf"
            )


def test_build_object_key_overlong_key_raises_user_input_error():
    with pytest.raises(aws_client.UserInputError, match="too long"):
        aws_client.build_object_key(CLIENT_ID, JOB_ID, "a" * 1100 + ".pdf")


def test_build_object_key_filename_log_is_escaped(caplog):
    with pytest.raises(aws_client.UserInputError):
        aws_client.build_object_key(CLIENT_ID, JOB_ID, "evil\nINJECTED.txt")

    assert "evil\nINJECTED" not in caplog.text
    assert "evil\\nINJECTED" in caplog.text


def _client_error(code):
    return ClientError({"Error": {"Code": code, "Message": "boom"}}, "Operation")


@pytest.mark.parametrize(
    "error,expected",
    [
        (_client_error("AccessDenied"), aws_client.AWSDatabaseError),
        (BotoCoreError(), aws_client.AWSDatabaseError),
        (ValueError("boom"), RuntimeError),
    ],
)
def test_get_job_status_error_mapping(error, expected):
    with patch.object(aws_client, "jobs_table") as mock_table:
        mock_table.get_item.side_effect = error

        with pytest.raises(expected):
            aws_client.get_job_status(CLIENT_ID, JOB_ID)


@pytest.mark.parametrize(
    "error,expected,message",
    [
        (
            _client_error("ConditionalCheckFailedException"),
            aws_client.AWSDatabaseError,
            "collision",
        ),
        (_client_error("AccessDenied"), aws_client.AWSDatabaseError, "Failed to"),
        (BotoCoreError(), aws_client.AWSDatabaseError, "AWS service error"),
        (ValueError("boom"), RuntimeError, "unexpected"),
    ],
)
def test_init_job_record_error_mapping(error, expected, message):
    with patch.object(aws_client, "jobs_table") as mock_table:
        mock_table.put_item.side_effect = error

        with pytest.raises(expected, match=message):
            aws_client.init_job_record(CLIENT_ID, JOB_ID, "key.pdf")


def test_generate_presigned_upload_wraps_unexpected_error():
    with patch.object(aws_client, "s3_client") as mock_s3:
        mock_s3.generate_presigned_post.side_effect = ValueError("boom")

        with pytest.raises(RuntimeError, match="unexpected"):
            aws_client.generate_presigned_upload(CLIENT_ID, JOB_ID, "key.pdf")


def test_presigned_upload_uses_regional_s3_host():
    """The global S3 host redirects POSTs to new buckets, which breaks uploads."""
    upload = aws_client.generate_presigned_upload(CLIENT_ID, JOB_ID, "a/b.pdf")

    assert upload["url"] == (
        f"https://{settings.S3_BUCKET_NAME}.s3.{settings.AWS_REGION}.amazonaws.com/"
    )
