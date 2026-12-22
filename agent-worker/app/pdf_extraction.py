import logging
import os
import signal
import tempfile
from urllib.parse import unquote_plus

from botocore.exceptions import BotoCoreError, ClientError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from . import aws_clients
from .config import settings

logger = logging.getLogger(__name__)


class PDFExtractionTimeoutError(BaseException):
    # BaseException on purpose: pypdf has ~47 `except Exception` sites that would
    # swallow this one-shot SIGALRM exception and let a hostile PDF hang the worker.
    pass


def _raise_extraction_timeout(signum, frame):
    raise PDFExtractionTimeoutError("PDF parsing exceeded the time limit")


def extract_text_from_s3_pdf(bucket: str, key: str, job_id: str) -> str:
    """Downloads PDF from S3 into a temporary file and extracts text to prevent OOM errors"""
    decoded_key = unquote_plus(key)

    try:
        head = aws_clients.s3.head_object(Bucket=bucket, Key=decoded_key)
        content_length = head.get("ContentLength", 0)

        max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
        if content_length > max_bytes:
            raise ValueError("PDF exceeds maximum allowed size")
    except (ClientError, BotoCoreError):
        logger.exception(f"Couldn't HEAD the document for job {job_id}.")
        raise

    logger.info(f"Downloading the document for job {job_id}.")

    tmp_file_path = None
    previous_alarm_handler = None
    try:
        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            tmp_file_path = tmp_file.name
            aws_clients.s3.download_fileobj(bucket, decoded_key, tmp_file)

        previous_alarm_handler = signal.signal(
            signal.SIGALRM, _raise_extraction_timeout
        )

        try:
            signal.alarm(settings.PDF_EXTRACTION_TIMEOUT_SECONDS)

            reader = PdfReader(tmp_file_path)

            if reader.is_encrypted:
                logger.warning(f"Document for job {job_id} is encrypted.")
                raise ValueError("PDF is password protected or encrypted.")

            num_pages = len(reader.pages)
            if num_pages == 0:
                raise ValueError("PDF is empty or contains no readable pages.")

            text = ""
            for page in reader.pages:
                extracted = page.extract_text()
                if extracted:
                    text += extracted + "\n"

                if len(text) > (settings.CHAR_LIMIT * 1.2):
                    logger.warning(
                        f"Extracted text limit reached for job {job_id}. Truncating."
                    )
                    break

            return text.strip()
        finally:
            signal.alarm(0)
    except ValueError:
        raise
    except PdfReadError:
        logger.exception(f"PdfReadError for job {job_id}.")
        raise ValueError("PDF structure is corrupted")
    except PDFExtractionTimeoutError:
        logger.exception(f"PDF parsing timed out for job {job_id}.")
        raise ValueError("PDF parsing exceeded the time limit")
    except (ClientError, BotoCoreError):
        logger.exception(
            f"Failed to download or process the document for job {job_id}."
        )
        raise
    except Exception:
        logger.exception(f"Unexpected parsing error for job {job_id}.")
        raise ValueError("Could not parse PDF")
    finally:
        if previous_alarm_handler is not None:
            signal.signal(signal.SIGALRM, previous_alarm_handler)
        if tmp_file_path and os.path.exists(tmp_file_path):
            os.remove(tmp_file_path)
