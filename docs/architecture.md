# Architecture

How a document moves through the system, and how each part is isolated. For risks, see the [threat model](threat-model.md).

## Isolation layers

| Layer | What it does |
| ----- | ------------ |
| **Edge** | CloudFront and WAF limit request rates and block known attacks |
| **Gateway** | API Gateway and a Lambda authorizer check the origin secret and API key |
| **Network** | Services run in private subnets. The API and worker can only reach AWS through VPC endpoints |
| **Data** | Documents and job data are encrypted with KMS. DynamoDB rejects access from outside the VPC, except for listed administrators, AWS services and the webhook trigger |
| **Webhooks** | The only component that calls the internet. It checks every address before connecting |

## Detailed Request Lifecycle

### Phase 1: Request an upload slot

The client never sends documents to the API. It asks for a signed upload form that is valid for 30 minutes.

![Architecture Diagram 1](../assets/secure-agents-1.svg)

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant CF as CloudFront + WAF
    participant GW as API Gateway
    participant LA as Lambda Authorizer
    participant K as API Keys table
    participant API as FastAPI (Fargate)
    participant J as Jobs table

    C->>CF: POST /api/v1/request-upload (x-api-key)
    alt Rate limit or managed rule matches
        CF-->>C: 403
    end
    CF->>GW: Forward and add x-origin-verify
    alt A required header is missing
        GW-->>C: 401, authorizer not invoked
    end
    GW->>LA: Invoke (result is never cached)
    LA->>LA: Compare origin secret in constant time
    alt Wrong origin secret
        LA-->>GW: isAuthorized = false, alarm raised
        GW-->>C: 403
    end
    LA->>K: Look up SHA-256 of the API key
    K-->>LA: client_id, active
    alt Unknown or inactive key
        LA-->>GW: isAuthorized = false
        GW-->>C: 403
    end
    LA-->>GW: isAuthorized = true, client_id
    GW->>API: Via VPC Link and internal ALB, overwriting x-client-id
    API->>API: Check the .pdf filename, build object key from client_id and job_id
    API->>J: Create job as PENDING_UPLOAD
    API-->>C: 202 with presigned POST (valid 30 minutes)
```

### Phase 2: Upload to S3

The client posts the PDF directly to S3 with the fields it received. The signature fixes the object key, client, job, encryption key and 50 MB size limit, so S3 rejects any change.

![Architecture Diagram 2](../assets/secure-agents-2.svg)

### Phase 3: Process

A worker claims the job, extracts up to 15,000 characters and asks Claude Haiku 4.5 on Bedrock for a summary. The call stays off the public internet, though AWS may run it in another EU region.

![Architecture Diagram 3](../assets/secure-agents-3.svg)

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant S3
    participant Q as SQS work queue
    participant W as AI Worker (Fargate)
    participant J as Jobs table
    participant B as Bedrock

    C->>S3: Presigned POST over TLS (public S3 endpoint)
    S3->>S3: Check signature, size, metadata and KMS key
    S3->>Q: ObjectCreated event
    W->>Q: Receive message
    W->>J: Claim job with a 10-minute lease (conditional write)
    alt Already finished
        W->>Q: Delete message
    else Held by another worker
        W->>Q: Hide message until the lease ends
    else Claimed
        W->>S3: Download through the VPC endpoint
        W->>W: Extract text (60 s limit), cut to 15,000 characters
        W->>B: Summarize through the VPC endpoint
        B-->>W: At most 512 tokens, no tools available
        W->>J: Save COMPLETED if this worker still owns the lease
        W->>Q: Delete message
    end
    Note over W,Q: Invalid PDF: job becomes FAILED.<br/>Other errors: retried, then sent to the DLQ after 3 receives.
```

If a worker is shut down mid-job, it returns the job to the queue.

### Phase 4: Notify

A completed job triggers a signed webhook. Temporary failures are retried, then moved to a dead-letter queue. Permanent ones are dropped and raise an alarm. Failed jobs send no webhook. Details are in [Receiving Webhooks](api-reference.md#3-receiving-webhooks).

![Architecture Diagram 4](../assets/secure-agents-4.svg)

```mermaid
sequenceDiagram
    autonumber
    participant J as Jobs table stream
    participant T as Webhook Trigger
    participant Q as SQS webhook queue
    participant WC as Webhook Consumer
    participant D as DynamoDB
    participant E as Client endpoint

    J->>T: Job changed to COMPLETED
    T->>Q: client_id and job_id only, no summary
    Q->>WC: Deliver message
    WC->>D: Read webhook URL, secret and summary
    WC->>WC: Require https, resolve DNS once, reject non-public IPs
    WC->>WC: Sign timestamp and body with HMAC-SHA256
    WC->>E: POST to the validated IP (10 s deadline, no redirects)
    alt 2xx
        E-->>WC: Accepted
    else 5xx, 408, 429, timeout or connection error
        E-->>WC: Transient failure
        WC->>Q: Retry, then DLQ after 3 receives
    else Other 3xx or 4xx, or the URL is not allowed
        WC->>WC: Drop, log and raise an alarm
    end
```

## CloudWatch & Observability

**Logs:** API, worker, Lambdas, API Gateway, WAF, rejected VPC traffic and the EC2 instances log to CloudWatch (30 days). S3, the load balancer and CloudFront write access logs to S3 (90 days).

**Email alerts through SNS:**

| Area | Alert when |
| ---- | ---------- |
| Security | A request reaches the gateway with a wrong origin secret |
| Jobs | A dead-letter queue receives a message, or work waits longer than 20 minutes |
| API | No healthy targets, high 5XX rate, or latency above 1 second |
| Webhooks | A delivery is dropped, a Lambda fails, or the job stream falls 5 minutes behind |
| Network | A NAT instance fails its status check |

A CloudWatch dashboard shows traffic, errors and queue sizes.
