# API Reference

Send your key as `x-api-key` with every API request.

## 1. Request an upload slot

`POST /api/v1/request-upload`

```json
{ "filename": "document.pdf" }
```

The name must end in `.pdf` and have at most 255 characters. The `202` response contains `job_id`, `upload_url` and `required_fields`.

**Check a job:** `GET /api/v1/jobs/{job_id}` returns a `status` of `PENDING_UPLOAD`, `PROCESSING`, `COMPLETED` or `FAILED`. When the job is completed, `result` holds the summary.

## 2. Upload the file

Send a `multipart/form-data` POST to `upload_url` within 30 minutes. The limit is 50 MB.

> Add every entry of `required_fields` as a **form field**, not a header. Put the PDF **last**, in a field named `file`.

```python
import requests

with open("document.pdf", "rb") as pdf:
    response = requests.post(
        slot["upload_url"], data=slot["required_fields"], files={"file": pdf}
    )
response.raise_for_status()
```

`slot` is the JSON response from step 1.

## 3. Receiving Webhooks

You receive a `POST` when a job completes. Failed jobs send nothing, so poll the job if you need to know.

```json
{
  "event": "JOB_COMPLETED",
  "client_id": "your-client-id",
  "job_id": "uuid",
  "status": "COMPLETED",
  "summary": "..."
}
```

| Header | Value |
| ------ | ----- |
| `X-SecureAgents-Signature-V2` | HMAC-SHA256 of `"<timestamp>." + raw_body`, in hex. Use this one |
| `X-SecureAgents-Timestamp` | Unix time in seconds, new for each attempt |
| `X-Webhook-Delivery-ID` | `evt_<job_id>`, the same for every retry |
| `X-SecureAgents-Signature` | Old signature of the body only. It can be replayed, so do not use it |

**Verify each delivery** against the raw bytes you received, not re-serialized JSON:

```python
import hashlib
import hmac
import time


def verify(secret: str, raw_body: bytes, headers: dict) -> bool:
    timestamp = headers["X-SecureAgents-Timestamp"]
    if abs(time.time() - int(timestamp)) > 300:
        return False  # stale or replayed
    expected = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, headers["X-SecureAgents-Signature-V2"])
```

**What to expect**

- **Answer with `2xx` within 10 seconds.**
- **Ignore duplicates** by checking `X-Webhook-Delivery-ID`. The same delivery can arrive twice.
- **Expect parallel deliveries**, up to 25 at once and in any order.
- **Escape the summary** before displaying it. It is AI-generated text based on the document.

| Your response | What happens |
| ------------- | ------------ |
| `5xx`, `408`, `429`, timeout or connection error | Tried up to 3 times in total |
| Any other `3xx` or `4xx`, or a URL that is not public HTTPS | Dropped, not retried. Redirects are not followed |
