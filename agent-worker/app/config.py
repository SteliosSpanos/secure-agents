from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    AWS_REGION: str = Field(default="eu-central-1", alias="AWS_REGION")
    SQS_QUEUE_URL: str = Field(..., alias="SQS_QUEUE_URL")
    JOBS_TABLE_NAME: str = Field(..., alias="DYNAMODB_JOBS_TABLE")

    BEDROCK_MODEL_ID: str = Field(
        default="eu.anthropic.claude-haiku-4-5-20251001-v1:0",
        alias="BEDROCK_MODEL_ID",
    )

    MAX_FILE_SIZE_MB: int = Field(default=50, alias="MAX_FILE_SIZE_MB")
    CHAR_LIMIT: int = Field(default=15000, alias="CHAR_LIMIT")

    # Must match the SQS queue's visibility_timeout_seconds
    VISIBILITY_TIMEOUT_SECONDS: int = Field(
        default=600, alias="VISIBILITY_TIMEOUT_SECONDS"
    )

    # Must match maxReceiveCount on the SQS redrive policy
    MAX_RECEIVE_COUNT: int = Field(default=3, alias="MAX_RECEIVE_COUNT")

    PDF_EXTRACTION_TIMEOUT_SECONDS: int = Field(
        default=60, alias="PDF_EXTRACTION_TIMEOUT_SECONDS"
    )

    HEARTBEAT_FILE_PATH: str = Field(
        default="/tmp/worker.heartbeat", alias="HEARTBEAT_FILE_PATH"
    )
    HEARTBEAT_MAX_AGE_SECONDS: int = Field(
        default=1200, alias="HEARTBEAT_MAX_AGE_SECONDS"
    )

    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
