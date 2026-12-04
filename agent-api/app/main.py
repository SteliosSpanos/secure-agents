import logging
import re
import uuid
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import aws_client
from .schemas import JobStatusResponse, UploadRequest, UploadResponse

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


app = FastAPI(
    title="Secure AI Agents API",
    description="Zero-trust Document Processing Pipeline",
    version="1.0.1",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.exception_handler(RequestValidationError)
def validation_error_handler(request: Request, exc: RequestValidationError):
    errors = [{"type": e["type"], "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


def get_client_id(x_client_id: str = Header(None, alias="x-client-id")) -> str:
    if not x_client_id or not x_client_id.strip():
        logger.error("Request reached Fargate without Gateway context.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing secure context from API Gateway",
        )

    if len(x_client_id) > 128 or not re.fullmatch(r"[a-zA-Z0-9_\-]+", x_client_id):
        logger.warning("Rejected malformed x-client-id header: %r", x_client_id[:256])
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid client context"
        )

    return x_client_id


@app.post(
    "/api/v1/request-upload",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=UploadResponse,
)
def request_upload(body: UploadRequest, client_id: str = Depends(get_client_id)):
    """The client requests an upload slot, we return a pre-signed URL"""
    job_id = str(uuid.uuid4())
    logger.info(f"Generating secure upload slot for client {client_id}, job {job_id}")

    try:
        object_key = aws_client.build_object_key(client_id, job_id, body.filename)
    except aws_client.UserInputError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    try:
        aws_client.init_job_record(client_id, job_id, object_key)
    except aws_client.AWSDatabaseError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not initialize job record.",
        )

    try:
        upload_data = aws_client.generate_presigned_upload(
            client_id, job_id, object_key
        )
    except aws_client.AWSStorageError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not secure an encrypted upload tunnel.",
        )

    return {
        "job_id": job_id,
        "upload_url": upload_data["url"],
        "required_fields": upload_data["fields"],
        "instructions": "Use a POST request with the 'required_fields' as form-data and the PDF in the 'file' field",
    }


@app.get("/health")
def health_check():
    return {"status": "healthy"}


@app.get("/api/v1/jobs/{job_id}", response_model=JobStatusResponse)
def get_job_status(job_id: UUID, client_id: str = Depends(get_client_id)):
    """Securely check the status of a document processing job"""
    try:
        status_info = aws_client.get_job_status(client_id, str(job_id))
    except aws_client.AWSDatabaseError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unreachable.",
        )

    if not status_info:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found or access denied.",
        )

    return status_info
