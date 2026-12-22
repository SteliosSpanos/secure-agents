import json
import logging
import signal
import time
from urllib.parse import unquote_plus

from botocore.exceptions import BotoCoreError, ClientError

from . import aws_clients, locking, pdf_extraction, summarizer
from .config import settings

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("worker_daemon")


LEASE_MARGIN_SECONDS = 5
SQS_MAX_VISIBILITY = 43200

shutdown_flag = False
active_job = {"client_id": None, "job_id": None, "receipt_handle": None, "owner": None}


def write_heartbeat() -> None:
    """Drops a liveness timestamp for the ECS container health check to read"""
    try:
        with open(settings.HEARTBEAT_FILE_PATH, "w") as heartbeat_file:
            heartbeat_file.write(str(time.time()))
    except OSError:
        logger.exception("Failed to write heartbeat file.")


class WorkerShutdown(BaseException):
    """Raised out of the SIGTERM handler to unwind an in-flight job.

    BaseException so the `except Exception` blocks around processing (and inside
    botocore/pypdf) cannot swallow it.
    """


_shutdown_raised = False


def handle_sigterm(*args):
    global shutdown_flag, _shutdown_raised
    shutdown_flag = True

    # Raise at most once so a repeated signal can't interrupt the rescue itself.
    if active_job["job_id"] and not _shutdown_raised:
        _shutdown_raised = True
        raise WorkerShutdown()


def _rescue_active_job(
    client_id: str, job_id: str, owner: str, receipt_handle: str
) -> None:
    """Hands a job interrupted by SIGTERM back to the queue"""
    logger.info(f"SIGTERM received. Reverting job {job_id} to PENDING_UPLOAD.")
    try:
        # Only revert if this worker still owns the PROCESSING lock
        reverted = locking.update_job(client_id, job_id, "PENDING_UPLOAD", owner)

        if reverted:
            # Make the SQS message visible immediately so another worker can pick it up
            aws_clients.sqs.change_message_visibility(
                QueueUrl=settings.SQS_QUEUE_URL,
                ReceiptHandle=receipt_handle,
                VisibilityTimeout=0,
            )
            logger.info("Rescue complete.")
        else:
            logger.info(
                f"Job {job_id} already left PROCESSING, leaving the SQS message alone."
            )
    except (ClientError, BotoCoreError):
        logger.exception(f"AWS SDK error during rescue of {job_id}.")
    except Exception:
        logger.exception("Failed to rescue job during SIGTERM.")


signal.signal(signal.SIGTERM, handle_sigterm)
signal.signal(signal.SIGINT, handle_sigterm)


def extend_sqs_visibility(
    receipt_handle: str, timeout: int = settings.VISIBILITY_TIMEOUT_SECONDS
):
    """Extends the SQS visibility timeout to prevent other workers from taking this job"""
    try:
        aws_clients.sqs.change_message_visibility(
            QueueUrl=settings.SQS_QUEUE_URL,
            ReceiptHandle=receipt_handle,
            VisibilityTimeout=timeout,
        )
        logger.info(f"Extended visibility by {timeout}s.")
    except (ClientError, BotoCoreError):
        logger.warning("Job may become visible to other workers if processing is slow.")
    except Exception:
        logger.exception("Unexpected heartbeat failure.")


def process_document(
    client_id: str,
    job_id: str,
    owner: str,
    bucket: str,
    key: str,
    receipt_handle: str,
) -> tuple[str, bool]:
    """Extracts text and asks Bedrock to summarize it"""
    locking.extend_job_lock(client_id, job_id, owner)
    extend_sqs_visibility(receipt_handle)

    document_text = pdf_extraction.extract_text_from_s3_pdf(bucket, key, job_id)
    write_heartbeat()

    if not document_text:
        raise ValueError("PDF contained no readable text.")

    char_limit = settings.CHAR_LIMIT
    is_truncated = len(document_text) > char_limit
    if is_truncated:
        logger.warning(
            f"Document for job {job_id} exceeds limit. Truncating to {char_limit} chars."
        )
        document_text = document_text[:char_limit]

    locking.extend_job_lock(client_id, job_id, owner)
    extend_sqs_visibility(receipt_handle)

    logger.info("Text extracted. Invoking Agent...")

    summary = summarizer.summarize(document_text)
    write_heartbeat()
    return summary, is_truncated


def handle_record(record: dict, receipt_handle: str, final_attempt: bool) -> bool:
    """Processes one S3 event record. Returns True if the record is finished and
    the SQS message may be deleted, False if the message must stay in the queue."""
    if "s3" not in record:
        return True

    bucket = record["s3"]["bucket"]["name"]
    key = record["s3"]["object"]["key"]

    parts = unquote_plus(key).split("/")
    if len(parts) < 3:
        logger.warning(f"Malformed S3 key with {len(parts)} part(s); skipping.")
        return True
    client_id = parts[0]
    job_id = parts[2]

    try:
        owner = locking.acquire_job_lock(client_id, job_id)
    except locking.JobRecordMissingError:
        logger.error(f"Job record missing for {client_id}/{job_id}; dropping message.")
        return True
    except locking.JobLockBusyError as e:
        delay = min(
            e.lease_remaining_seconds + LEASE_MARGIN_SECONDS, SQS_MAX_VISIBILITY
        )
        logger.info(f"Job {job_id} is held by another worker; retry in {delay}s.")
        extend_sqs_visibility(receipt_handle, delay)
        return False

    if owner is None:
        logger.info(f"Job {job_id} already finished; skipping.")
        return True

    try:
        active_job.update(
            {
                "client_id": client_id,
                "job_id": job_id,
                "receipt_handle": receipt_handle,
                "owner": owner,
            }
        )

        try:
            global _shutdown_raised
            if shutdown_flag:
                _shutdown_raised = True
                raise WorkerShutdown()
            try:
                summary, is_truncated = process_document(
                    client_id, job_id, owner, bucket, key, receipt_handle
                )

                final_summary = summary
                if is_truncated:
                    final_summary = (
                        f"[Note: document was truncated to {settings.CHAR_LIMIT} characters] "
                        + summary
                    )

                if locking.update_job(
                    client_id, job_id, "COMPLETED", owner, result_summary=final_summary
                ):
                    logger.info(
                        f"Job {job_id} successfully completed for client {client_id}."
                    )
                else:
                    logger.warning(
                        f"Job {job_id} was reclaimed by another worker "
                        "before COMPLETED could be written; leaving it alone."
                    )
                return True
            except locking.LockLostError:
                logger.warning(
                    f"Lost the lock on job {job_id}; leaving row and message."
                )
                return False
            except (ValueError, pdf_extraction.PDFExtractionTimeoutError) as e:
                logger.warning(f"Job {job_id} rejected: {e}")
                _mark_failed(client_id, job_id, owner, f"Document rejected: {e}")
                return True
            except summarizer.PermanentProcessingError:
                logger.exception(f"Permanent processing failure for job {job_id}.")
                _mark_failed(client_id, job_id, owner, "Summarization failed")
                return True
            except Exception:
                logger.exception(f"Error processing job {job_id}.")
                if final_attempt:
                    _mark_failed(
                        client_id,
                        job_id,
                        owner,
                        "Processing failed after repeated attempts",
                    )
                else:
                    locking.update_job(client_id, job_id, "PENDING_UPLOAD", owner)
                return False
        except WorkerShutdown:
            _rescue_active_job(client_id, job_id, owner, receipt_handle)
            raise
    finally:
        active_job.update(
            {"client_id": None, "job_id": None, "receipt_handle": None, "owner": None}
        )


def _mark_failed(client_id: str, job_id: str, owner: str, reason: str) -> None:
    if not locking.update_job(
        client_id, job_id, "FAILED", owner, result_summary=reason
    ):
        logger.warning(
            f"Job {job_id} was reclaimed by another worker "
            "before FAILED could be written; leaving it alone."
        )


def main():
    logger.info("Worker daemon started. Listening for SQS messages...")

    try:
        _poll_loop()
    except WorkerShutdown:
        # The job was already rescued in handle_record.
        pass

    logger.info("Worker shut down successfully.")


def _poll_loop():
    while not shutdown_flag:
        write_heartbeat()
        try:
            response = aws_clients.sqs.receive_message(
                QueueUrl=settings.SQS_QUEUE_URL,
                MaxNumberOfMessages=1,
                WaitTimeSeconds=20,
                MessageSystemAttributeNames=["ApproximateReceiveCount"],
            )

            if shutdown_flag:
                _release_messages(response.get("Messages", []))
                break

            for msg in response.get("Messages", []):
                receipt_handle = msg["ReceiptHandle"]
                receive_count = int(
                    msg.get("Attributes", {}).get("ApproximateReceiveCount", 1)
                )
                final_attempt = receive_count >= settings.MAX_RECEIVE_COUNT
                try:
                    body = json.loads(msg["Body"])
                    results = [
                        handle_record(record, receipt_handle, final_attempt)
                        for record in body.get("Records", [])
                    ]
                    if all(results):
                        aws_clients.sqs.delete_message(
                            QueueUrl=settings.SQS_QUEUE_URL,
                            ReceiptHandle=receipt_handle,
                        )
                except (ClientError, BotoCoreError):
                    logger.warning(
                        "AWS error occurred. Message left in queue for retry."
                    )
                except Exception:
                    logger.exception(
                        "Unexpected error processing message body; leaving message for redrive."
                    )
        except (ClientError, BotoCoreError):
            logger.exception("Critical SQS Polling error.")
            time.sleep(10)
        except Exception:
            logger.exception("Unexpected worker crash. Restarting loop...")
            time.sleep(5)


def _release_messages(messages: list) -> None:
    for msg in messages:
        try:
            aws_clients.sqs.change_message_visibility(
                QueueUrl=settings.SQS_QUEUE_URL,
                ReceiptHandle=msg["ReceiptHandle"],
                VisibilityTimeout=0,
            )
        except Exception:
            logger.exception("Failed to release message during shutdown.")


if __name__ == "__main__":
    main()
