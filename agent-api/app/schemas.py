from pydantic import BaseModel, Field

MAX_FILENAME_LENGTH = 255


class UploadRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=MAX_FILENAME_LENGTH)


class UploadResponse(BaseModel):
    job_id: str = Field(
        ..., description="The unique identifier for this processing job"
    )
    upload_url: str = Field(..., description="The secure S3 URL for file upload")
    required_fields: dict[str, str] = Field(
        ..., description="AWS-specific form data for the upload"
    )
    instructions: str = Field(
        ..., description="Steps for the client to complete upload"
    )


class JobStatusResponse(BaseModel):
    job_id: str
    status: str = Field(
        ...,
        description="Current state of the job (PENDING_UPLOAD, PROCESSING, COMPLETED, FAILED)",
    )
    created_at: str
    result: str | None = Field(
        None, description="Summary of the AI analysis, if finished"
    )
