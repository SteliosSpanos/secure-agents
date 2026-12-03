import json
import logging
import os

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


aws_config = Config(
    retries={"total_max_attempts": 3, "mode": "standard"},
    connect_timeout=2,
    read_timeout=3,
)

sqs = boto3.client("sqs", config=aws_config)
WEBHOOK_QUEUE_URL = os.environ.get("WEBHOOK_QUEUE_URL")
if not WEBHOOK_QUEUE_URL:
    raise RuntimeError("Critical environment variables are missing.")

# Must cover one worst-case send_message call: 3 attempts x (2s connect + 3s read) plus
# up to 3s of backoff = 18s, assuming each attempt tries a single connect IP
MIN_REMAINING_TIME_MS = 20000


def lambda_handler(event, context):
    """Triggers from DynamoDB stream when a new job is completed and sends a message to SQS for the webhook service"""
    records_processed = 0
    batch_item_failures = []
    for record in event.get("Records", []):
        if (
            context is not None
            and context.get_remaining_time_in_millis() < MIN_REMAINING_TIME_MS
        ):
            logger.warning(
                "Not enough time left to process record: %s", record.get("eventID")
            )
            # We break to have at-least-once delivery of records
            _mark_failed(record, batch_item_failures)
            break

        try:
            if record.get("eventName") != "MODIFY":
                continue

            dynamodb_data = record.get("dynamodb", {})
            new_image = dynamodb_data.get("NewImage", {})
            old_image = dynamodb_data.get("OldImage", {})

            new_status = new_image.get("status", {}).get("S")
            old_status = old_image.get("status", {}).get("S")

            if new_status == "COMPLETED" and old_status != "COMPLETED":
                client_id = new_image.get("client_id", {}).get("S")
                job_id = new_image.get("job_id", {}).get("S")

                if not client_id or not job_id:
                    logger.error(
                        "Malformed record: missing client_id or job_id (eventID = %s)",
                        record.get("eventID"),
                    )
                    continue

                logger.info(
                    "Job %s for client %s is COMPLETED. Triggering webhook.",
                    job_id,
                    client_id,
                )

                message_body = {
                    "event": "job_completed",
                    "client_id": client_id,
                    "job_id": job_id,
                    "timestamp": int(
                        dynamodb_data.get("ApproximateCreationDateTime", 0)
                    ),
                }

                sqs.send_message(
                    QueueUrl=WEBHOOK_QUEUE_URL,
                    MessageBody=json.dumps(message_body),
                    MessageAttributes={
                        "MessageType": {
                            "DataType": "String",
                            "StringValue": "JobCompletionNotification",
                        }
                    },
                )

                records_processed += 1
        except (ClientError, BotoCoreError):
            logger.exception(
                "AWS SDK error while processing record: %s", record.get("eventID")
            )
            _mark_failed(record, batch_item_failures)
            break
        except Exception:
            logger.exception(
                "Unexpected error while processing record: %s", record.get("eventID")
            )
            _mark_failed(record, batch_item_failures)
            break

    logger.info(
        "Processed %d job completion events, %d record(s) reported for retry.",
        records_processed,
        len(batch_item_failures),
    )
    # Return the failures to the Event Source Mapping (ESM)
    return {"batchItemFailures": batch_item_failures}


def _mark_failed(record, batch_item_failures):
    """Report a stream record back to the ESM for retry via partial batch response.

    Raises if the record cannot be reported, so the whole batch is retried instead of
    the record being silently dropped.
    """
    sequence_number = record.get("dynamodb", {}).get("SequenceNumber")
    if not sequence_number:
        raise RuntimeError(
            f"Cannot report record for retry: missing SequenceNumber "
            f"(eventID = {record.get('eventID')})"
        )
    batch_item_failures.append({"itemIdentifier": sequence_number})
