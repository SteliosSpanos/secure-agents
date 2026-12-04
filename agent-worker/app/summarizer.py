import logging

from botocore.exceptions import ClientError

from . import aws_clients
from .config import settings

logger = logging.getLogger(__name__)

PERMANENT_BEDROCK_ERROR_CODES = {"ResourceNotFoundException", "ValidationException"}

SYSTEM_PROMPT = [
    {
        "text": (
            "You are an expert legal administrative assistant. "
            "Your task is to provide objective, high-density summaries of legal documents. "
            "Rules:\n"
            "- Only provide a 3-sentence summary.\n"
            "- Do not include personal opinions or introductory phrases like 'Here is the summary'.\n"
            "- If the document is not legal or professional text, state 'Invalid document type'.\n"
            "- Maintain a professional and neutral tone."
        )
    }
]


class PermanentProcessingError(Exception):
    """A failure that retrying the same job cannot fix."""


def summarize(document_text: str) -> str:
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "text": f"Please summarize the following document content:\n\n{document_text}"
                }
            ],
        }
    ]

    try:
        response = aws_clients.bedrock.converse(
            modelId=settings.BEDROCK_MODEL_ID,
            system=SYSTEM_PROMPT,
            messages=messages,
            inferenceConfig={"maxTokens": 512, "temperature": 0.3},
        )
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in PERMANENT_BEDROCK_ERROR_CODES:
            raise PermanentProcessingError(
                f"Bedrock rejected the request: {code}"
            ) from e
        raise

    try:
        return response["output"]["message"]["content"][0]["text"].strip()
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise PermanentProcessingError(
            f"Unexpected Bedrock converse response shape: {e}"
        ) from e
