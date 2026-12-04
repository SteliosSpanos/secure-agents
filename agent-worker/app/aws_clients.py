import logging
import sys

import boto3
from botocore.config import Config

from .config import settings

logger = logging.getLogger(__name__)

aws_config = Config(
    region_name=settings.AWS_REGION,
    retries={"max_attempts": 3, "mode": "standard"},
    connect_timeout=5,
    read_timeout=30,  # Must be > SQS WaitTimeSeconds (20)
)

# Worst case is total_max_attempts * read_timeout (360s plus backoff), which must
# stay under VISIBILITY_TIMEOUT_SECONDS so the job lease outlives a slow Bedrock call.
BEDROCK_READ_TIMEOUT_SECONDS = 120
BEDROCK_MAX_ATTEMPTS = 3
bedrock_config = Config(
    region_name=settings.AWS_REGION,
    retries={"total_max_attempts": BEDROCK_MAX_ATTEMPTS, "mode": "standard"},
    connect_timeout=5,
    read_timeout=BEDROCK_READ_TIMEOUT_SECONDS,
)

try:
    session = boto3.Session()
    sqs = session.client("sqs", config=aws_config)
    s3 = session.client("s3", config=aws_config)
    bedrock = session.client("bedrock-runtime", config=bedrock_config)
    dynamodb = session.resource("dynamodb", config=aws_config)
    jobs_table = dynamodb.Table(settings.JOBS_TABLE_NAME)
except Exception:
    logger.exception("Failed to initialize AWS session.")
    sys.exit(1)
