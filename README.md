# SecureAgents: Zero-Trust AI Document Pipeline

![API Deploy](https://github.com/SteliosSpanos/secure-agents/actions/workflows/deploy-api.yml/badge.svg)
![Worker Deploy](https://github.com/SteliosSpanos/secure-agents/actions/workflows/deploy-worker.yml/badge.svg)

**Upload a sensitive PDF and get back an AI-generated summary, without the document ever leaving a private AWS network.**

SecureAgents is a high-security, B2B SaaS infrastructure designed for industries where data privacy is non-negotiable (Legal, Medical, Finance). It provides a fully automated pipeline that ingests sensitive PDF documents, processes them using private AI models, and returns structured insights, all while ensuring the data never touches the public internet.

---

## Table of Contents

- [Demo & Architecture Overview](#demo--architecture-overview)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Zero-Trust Security & Isolation Architecture](#zero-trust-security--isolation-architecture)
- [Detailed Request Lifecycle](#detailed-request-lifecycle)
- [Low-Code & No-Code Integration](#low-code--no-code-integration)
- [Key Architectural Decisions (ADRs)](#key-architectural-decisions-adrs)
- [CloudWatch & Observability](#cloudwatch--observability)
- [Estimated Monthly Costs](#estimated-monthly-costs)
- [Prerequisites & Environment Setup](#prerequisites--environment-setup)
- [Deployment](#deployment)
- [GitHub Actions & CI/CD Pipeline](#github-actions--cicd-pipeline)
- [Operational Runbooks](#operational-runbooks)
- [API Reference](#api-reference)
- [Data Handling Policy](#data-handling-policy)
- [License](#license)

---

## Demo & Architecture Overview

<!-- TODO: Paste Loom video link/embed here -->

A short walkthrough of the full request lifecycle, from requesting an upload slot through webhook delivery, plus a visual overview of the zero-trust architecture.

---

## Tech Stack

**Backend:** Python 3.11 (FastAPI, boto3, pypdf) · Python 3.13 (AWS Lambda)
**Infrastructure:** Terraform · AWS (ECS, ECR, CloudFront, EC2, KMS, S3, DynamoDB, Lambda, WAF, APIGW, CloudWatch, SQS, IAM, Bedrock) · Docker
**Data & Messaging:** DynamoDB · SQS · S3
**AI:** Amazon Bedrock (Claude Haiku 4.5)
**Security:** IAM (OIDC) · KMS · Lambda Authorizer (SHA-256-hashed API keys)
**CI/CD:** GitHub Actions (OIDC auth, per-service pipelines, deployment verification)

---

## Project Structure

```text
.
├── .github/workflows/      # CI/CD: per-service lint/test/deploy + manual rollback
├── agent-api/              # FastAPI application v1.0.1 (Ingress & Status)
├── agent-worker/           # Python 3.11 worker (PDF Processing & Bedrock AI)
├── bootstrap/              # Terraform for remote state (S3 + KMS, S3 native locking)
├── lambda-authorizer/      # SHA-256-hashed API key & origin validation logic
├── lambda-webhook-trigger/ # DynamoDB Stream consumer (Triggers notifications)
├── lambda-webhook-consumer/# Secure Webhook delivery (HMAC Signatures)
├── scripts/                # Management scripts (API Key & Webhook setup)
└── terraform/              # Main infrastructure (VPC, ECS, WAF, etc.)
```

---

## Zero-Trust Security & Isolation Architecture

SecureAgents is built on a "Deny-by-Default" principle. Below are the key pillars of our isolation strategy:

### 1. Zero-Egress VPC Design

- **Private Subnets & NAT Instances:** All compute resources (ECS Fargate) live in strictly private subnets. Egress for maintenance and updates is routed through cost-optimized **NAT Instances** rather than expensive NAT Gateways.
- **VPC Endpoints (PrivateLink):** Critical communication with AWS services (S3, DynamoDB, SQS, KMS, Bedrock) occurs entirely over the AWS private network backbone via Interface and Gateway Endpoints.
- **Security Group Hardening:** Egress is restricted to only the necessary VPC Endpoints and NAT routes, preventing data exfiltration even if a container is compromised.
- **Resource-Based Policies:** S3 and DynamoDB tables have policies that explicitly `Deny` any traffic that does not originate from the specific VPC Endpoints.

### 2. The "Double-Shield" Ingress & Audit Trail

- **Edge Protection:** Traffic first hits AWS WAF (Rate Limiting + Managed Rule Sets) and CloudFront.
- **Native Header Validation:** API Gateway performs native `identity_source` checks for both the API Key and the `X-Origin-Verify` secret, rejecting unauthorized direct traffic before it even invokes the Lambda Authorizer.
- **Secure Authorizer:** The Lambda Authorizer validates SHA-256-hashed API keys against hashed records in DynamoDB, so raw keys are never stored.
- **VPC Link:** API Gateway connects to an **Internal-Only Application Load Balancer** via a VPC Link, ensuring the ALB has no public DNS or IP address.

### 3. Application Resilience & S3 Hardening

- **S3 Bucket Hardening:** All buckets use **BucketOwnerEnforced** ownership controls, disabling ACLs and ensuring all objects are owned by the account.
- **Streaming PDF Processing:** The AI worker utilizes a memory-efficient streaming strategy for PDF extraction, downloading documents to temporary local storage rather than RAM.
- **Size & Content Limits:** The system enforces a strict maximum file size (**50MB**) and truncates extracted text (15,000 characters) to prevent LLM context window overflows and "token-bomb" cost attacks.
- **Graceful Shutdown (SIGTERM):** Workers are programmed to rescue active jobs during Fargate scale-in events. If a worker receives a SIGTERM, it attempts to revert the job state to `PENDING_UPLOAD` and releases the SQS message before exiting.

### 4. Asynchronous Webhook Delivery

- **Event-Driven:** Once a job is `COMPLETED`, a DynamoDB Stream triggers a Lambda to queue a notification. Failed records are retried from the stream (up to 10 times) before their batch is reported to the jobs-stream DLQ. Records behind a persistently failing one are not attempted, and can land in the DLQ with it once retries are exhausted.
- **Guaranteed Delivery:** SQS handles retries for transient webhook delivery failures, moving the notification to a Dead Letter Queue (DLQ) after 3 attempts. Permanent failures are not retried: they are logged, dropped and alarmed.
- **Cryptographic Security:** Every webhook delivery is signed with **HMAC-SHA256** (`X-SecureAgents-Signature-V2`, bound to a timestamp), allowing clients to verify that the notification originated from SecureAgents and to reject replays. See [Receiving Webhooks](#3-receiving-webhooks).

---

## Detailed Request Lifecycle

SecureAgents utilizes a four-phase asynchronous pipeline designed for zero-trust isolation and high-volume processing.

### Phase 1: The Negotiation (Handshake)

The client does not send documents to the API. Instead, they request a "secure ticket" to upload directly to S3.

1. **Request:** Client sends `POST /api/v1/request-upload` with their `x-api-key`.
2. **Double-Shield Validation:** API Gateway's `identity_source` checks reject requests that are missing `x-api-key` or `x-origin-verify` before the Lambda Authorizer is invoked. The WAF contributes rate limiting and managed rule sets only; it does not inspect these headers.
3. **Authorization:** A Lambda Authorizer verifies the key hash in DynamoDB and returns a secure `client_id` context.
4. **Presigned Ticket:** The FastAPI backend initializes a job record and returns an **S3 Presigned POST URL** containing a set of `required_fields` (security tokens and metadata).

![Architecture Diagram 1](./assets/secure-agents-1.svg)

### Phase 2: Ingestion (Direct Secure Upload)

The client uploads the PDF directly to S3, bypassing the API to ensure performance and security.

#### Mechanism

The client performs a multipart `POST` request directly to the provided S3 URL.

#### Mandatory Metadata

To successfully complete the upload, the client must include all the `required_fields` generated during Phase 1. These critical security fields include:

- **`x-amz-server-side-encryption`**: Forces AES-256 encryption via AWS KMS before the file is saved.
- **`x-amz-server-side-encryption-aws-kms-key-id`**: Specifies the exact KMS Key ARN that S3 must use for the encryption.
- **`x-amz-meta-client-id`**: Cryptographically ties the uploaded object to the specific client/owner.
- **`x-amz-meta-job-id`**: Links the file directly to the initialized processing job in the database.
- **`Content-Type`**: Must be explicitly set to `application/pdf` to prevent malicious or unsupported file types from being ingested.

#### Native Validation

Amazon S3 natively verifies the backend-generated cryptographic signature upon receiving the request. If the client attempts to tamper with any metadata, alters the expected content type, or if the file size exceeds the **50MB limit**, S3 will instantly reject the upload and return a **403 Forbidden** error.

![Architecture Diagram 2](./assets/secure-agents-2.svg)

### Phase 3: Transformation (AI Pipeline)

The system processes the document in a fully isolated, zero-egress environment.

1. **Trigger:** S3 triggers an event notification to an SQS Work Queue.
2. **Orchestration:** An AI Worker (Fargate) pulls the task and marks the job as `PROCESSING`.
3. **Privacy-First Inference:** The worker extracts text and invokes **Claude Haiku 4.5** via a VPC Endpoint. Data travels over the AWS private backbone, never the public internet.
4. **Finalization:** The summary is saved to DynamoDB, and the status moves to `COMPLETED`.

![Architecture Diagram 3](./assets/secure-agents-3.svg)

### Phase 4: Notification (Asynchronous Webhook)

The client is notified instantly when their document is ready, completely eliminating the need for inefficient, constant API polling. This architecture utilizes a decoupled queue system to guarantee delivery even if the client's endpoint experiences temporary downtime.

#### Mechanism & Orchestration

- **Event Trigger:** As soon as the AI Worker updates the job status, a **DynamoDB Stream** detects the `COMPLETED` state and fires an event.
- **Event Routing:** A **Lambda Webhook Trigger** catches the stream event and pushes a notification message into an **SQS Webhook Queue**.
- **Stream Retries:** The trigger uses partial batch responses and stops at the first failed record (or when it is running out of time), so the stream resumes from that record. After 10 retries, the batch metadata goes to the **jobs-stream DLQ**. Records behind a persistently failing one are not attempted, and can land in the DLQ with it. The DLQ message holds no record data, so replay is only possible within the 24-hour stream retention.
- **Decoupled Processing:** A separate **Lambda Webhook Consumer** polls the SQS queue, pulling messages for final delivery. This decoupling allows for robust retry mechanisms and Dead Letter Queues (DLQs) if a client endpoint is unreachable. The consumer (60 second timeout) takes batches of up to 5 messages and processes them in parallel; with at most 5 concurrent invocations, that is up to 25 simultaneous deliveries.

#### Secure Delivery (Signed Webhooks)

To guarantee that the webhook is authentic and hasn't been intercepted or tampered with:

1. **Secret Retrieval:** The Lambda Webhook Consumer queries DynamoDB to fetch the client's designated webhook URL and their unique `webhook_secret`.
2. **Cryptographic Signing:** The Lambda signs the JSON payload using the **HMAC-SHA256** algorithm.
3. **Dispatch:** A `POST` request containing the job summary is sent directly to the client's endpoint.

#### Client Validation

The client verifies the `X-SecureAgents-Signature-V2` header against `X-SecureAgents-Timestamp` and the raw request body using their local copy of the `webhook_secret`, and rejects stale timestamps. The full header contract and a verification snippet are in [Receiving Webhooks](#3-receiving-webhooks).

![Architecture Diagram 4](./assets/secure-agents-4.svg)

---

## Low-Code & No-Code Integration

SecureAgents is designed to be "Integration-Ready" for tools like **Make.com**, **Zapier**, and **n8n**.

- **Simplified Ingestion:** Low-code users can map the `required_fields` from the API response directly into an HTTP module to handle direct S3 uploads without writing code.
- **Automation Ready:** Webhooks allow for instant triggers in CRM platforms (Salesforce, HubSpot) or collaboration tools (Slack, Microsoft Teams) as soon as document processing is finished.

---

## Key Architectural Decisions (ADRs)

1.  **Claude Haiku 4.5 (Amazon Bedrock):**
    - **Decision:** Use `eu.anthropic.claude-haiku-4-5-20251001-v1:0` via Bedrock.
    - **Why?** Haiku provides the optimal balance of speed, cost, and intelligence for high-density document summarization. It is significantly faster and more cost-effective than larger models while maintaining excellent instruction following.
2.  **NAT Instances vs NAT Gateways:**
    - **Decision:** Use managed NAT Instances (t3.micro) for outbound traffic.
    - **Why?** For a low-egress B2B SaaS, NAT Gateways (~$32/month/AZ) are unnecessarily expensive. NAT instances provide the same functionality at a fraction of the cost (~$7/month).
3.  **Asynchronous HMAC Webhooks:**
    - **Decision:** Implement a SQS-backed webhook system with SHA256 signatures.
    - **Why?** Eliminates the need for clients to poll for status. SQS ensures we don't lose notifications if the client's endpoint is briefly down. HMAC signatures allow clients to securely trust the data without public IP whitelisting.
4.  **Native Identity Source Validation:**
    - **Decision:** Perform header checks at the API Gateway level.
    - **Why?** Prevents unauthorized requests from even invoking our Lambda Authorizer, saving on compute costs and reducing the attack surface.

---

## CloudWatch & Observability

SecureAgents includes a comprehensive monitoring suite to ensure security and operational stability:

### 1. Centralized Logging

CloudWatch log groups are encrypted with Customer Managed Keys (CMKs) and retained for 30 days. The S3, ALB and CloudFront access logs are stored in S3 buckets with AES256 (SSE-S3) encryption and expire after 90 days.

- **API & Worker Logs:** Full application traces from ECS Fargate.
- **VPC Flow Logs:** Captures rejected (`REJECT`) traffic only, for security auditing at lower cost.
- **Audit Trails:** Specialized CloudWatch logs for **WAF (Edge)** and **API Gateway (Entry)**, plus S3 access logs for **S3 (Storage Access)**, the **ALB** and **CloudFront**. In the API Gateway log, the viewer address comes from the authorizer, so it is empty on rejected (`401`/`403`) requests.
- **Infrastructure Logs:** NAT setup and system logs from the **NAT Instances**; authentication and system logs from the **Jump Boxes**.

### 2. Proactive Alerting (SNS)

High-priority alerts are sent via SNS to the developer team:

- **Security Alerts:** Triggered by an **Authorizer CloudFront/WAF bypass** (a request carrying both identity-source headers but a wrong `X-Origin-Verify` value; requests missing either header get a `401` from API Gateway without invoking the authorizer and are not counted).
- **Processing Failures:** Fires if the **Agent DLQ**, **Webhook DLQ**, or **Jobs Stream DLQ** receives a failed message.
- **Infrastructure Health:** Alerts for **NAT Instance status check failures**, **no healthy API targets** behind the ALB, or **High ALB 5XX error rates** (from the containers or the ALB itself).
- **Performance Bottlenecks:** Alerts for **High ALB Latency (>1s)** or **SQS Stalling** (messages older than 20 mins).
- **Webhook Trigger:** Alerts on **Lambda invocation errors** or a stream **IteratorAge above 5 minutes**.
- **Dropped Webhooks:** Fires when the webhook consumer permanently drops a delivery (the URL failed validation or the receiver rejected it). These never reach the Webhook DLQ.

### 3. Operational Dashboard

A centralized CloudWatch Dashboard provides real-time visibility into:

- **Traffic Health:** Request counts vs. 5XX error rates.
- **Queue Performance:** Tasks waiting, tasks in progress, and webhook backlog status.

---

## Estimated Monthly Costs

| Service                | Estimated Cost   | Logic                                                                                                     |
| :--------------------- | :--------------- | :-------------------------------------------------------------------------------------------------------- |
| **Edge Defense (WAF)** | ~$7 - $15        | Base cost for Web ACL + Rate Limit rules.                                                                 |
| **VPC Endpoints**      | ~$90 - $110      | 7x Endpoints (SQS, KMS, Bedrock, ECR, STS, Logs, etc.) in 2 AZs, plus free S3/DynamoDB Gateway Endpoints. |
| **Compute (Fargate)**  | ~$25 - $40       | 2x small API tasks + fluctuating workers (scales to 0).                                                   |
| **NAT Instances**      | ~$14             | 2x t3.micro instances (one per AZ) vs ~$64 for NAT GW.                                                    |
| **Load Balancing**     | ~$20             | Internal ALB base cost for high availability.                                                             |
| **Database & Storage** | ~$5 - $10        | S3, DynamoDB, SQS (pay-per-request/GB) + Audit Logs.                                                      |
| **AI (Bedrock)**       | Variable         | Billed per 1,000 tokens (Claude Haiku 4.5 is very cheap).                                                   |
| **Total Base**         | **~$160 - $210** | Production-grade security for less than $7.00/day.                                                        |

---

## Required Tools

- **Terraform:** `>= 1.11`
- **Python:** `3.11` (Workers) / `3.13` (Lambdas)
- **AWS CLI:** `v2`
- **Docker:** (For building images)

**Bedrock model access:** Anthropic models require a one-time first-use form per account (organization management account for AWS Organizations), submitted from the Bedrock console model catalog or with the `PutUseCaseForModelAccess` API. Until it is submitted, Bedrock returns `AccessDenied` and jobs end up `FAILED`.

## Deployment

**Phase 1: Bootstrap the Control Plane**

1. Navigate to `bootstrap/` and set your AWS CLI profile in `terraform.tfvars` (`profile = "<name>"`). The file is git-ignored and the variable has no default.
2. Run `terraform init` and `terraform apply`.
3. In the `backend "s3"` block of `terraform/providers.tf`, set `bucket` to the `state_bucket_name` output, `kms_key_id` to the `backend_kms_key_arn` output, and `profile` / `region` to match your own.
4. Back up `bootstrap/terraform.tfstate`. See [bootstrap/README.md](bootstrap/README.md).

**Phase 2: Deploy the Application**

5. Navigate to `terraform/`.
6. Set `email` (the alert recipient, required) in `terraform/terraform.tfvars`, then run `terraform init` and `terraform apply`.

**Notes**

- After the first `apply`, the ECS services' task definitions are owned by CI (`ignore_changes`), not Terraform. A later manual `apply` will not revert `agents-api-service` / `agents-worker-service` to the bootstrap placeholder image.
- The first `apply` starts the API service on a placeholder image that exits immediately, so the ECS deployment circuit breaker marks that first deployment `FAILED`. This is expected until the first `deploy-api.yml` run replaces it with a real image. Until then the `<project_name>-alb-no-healthy-hosts` alarm may fire. The worker service starts with a desired count of 0, so it runs no placeholder task.
- The bootstrap stack's `project_name` (default `secure-agents`) is intentionally independent of the main stack's (default `agents`); changing it would replace the state bucket.
- Nothing sets `prevent_destroy` while the project is being built, and the state bucket sets `force_destroy = true`. Destroy `terraform/` before `bootstrap/`. Before storing data you cannot afford to lose, re-enable protection: uncomment the blocks in `terraform/s3.tf` and `bootstrap/main.tf`, and see [bootstrap/README.md](bootstrap/README.md#destroying).
- Both `.terraform.lock.hcl` files are committed so every checkout resolves the same provider versions. Upgrade deliberately with `terraform init -upgrade`.

---

## GitHub Actions & CI/CD Pipeline

CI/CD is handled by five workflow files in `.github/workflows/`. Deployments are split per-service so a change to one component doesn't rebuild or redeploy the other:

| Workflow              | Trigger                                                     | Purpose                                                                                                                                              |
| --------------------- | ----------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `reusable-checks.yml` | Called by the two deploy workflows (not triggered directly) | Runs Ruff lint + format checks, and the pytest suite (with a 55% coverage floor, being raised as test coverage grows) for whichever service calls it |
| `deploy-api.yml`      | Push to `main` touching `agent-api/**`; PRs run checks only | Builds, tests, and deploys the FastAPI service                                                                                                       |
| `deploy-worker.yml`   | Push to `main` touching `agent-worker/**`; PRs run checks only | Builds, tests, and deploys the AI worker                                                           |
| `checks-lambdas-scripts.yml` | Push or PR touching `lambda-*/**` or `scripts/**`    | Ruff lint + format and the pytest suites for the three Lambdas and `scripts/` (checks only, nothing is deployed)                                      |
| `rollback.yml`        | Manual (`workflow_dispatch`) only                           | Redeploys a previous image for either service on demand                                                                                              |

### Build & Deploy Flow

Pull requests that touch a service, its own workflow file or `reusable-checks.yml` run only the lint + test checks; build, push and deploy happen only on `main`. Each deploy workflow runs lint + tests, builds the Docker image, pushes it to ECR (skipping both if the commit's tag already exists), registers a new ECS task definition revision and deploys it to the service.

The workflow then waits for service stability and checks that the service's `PRIMARY` deployment is the revision it just registered, so a circuit-breaker rollback fails the job. The worker service scales to 0 when idle, so a successful worker deploy does not by itself prove that a worker task starts.

### Image Tagging & Rollback

ECR repositories use `IMMUTABLE` tags. Once an image is pushed under a tag (the git commit SHA), that tag can never be repointed to different content, closing off a class of supply-chain attack where a tag is silently swapped after deployment. Because tags can't move, "what's currently live and known-good" is tracked separately: each successful deploy writes its SHA to an SSM Parameter (`/agents/api/last-stable-sha`, `/agents/worker/last-stable-sha`).

To roll back, run the **Rollback** workflow manually from the Actions tab, choose `api` or `worker`, and optionally provide a specific SHA. Leaving it blank rolls back to whatever SHA is currently recorded in SSM.

The rollback first looks for an existing ACTIVE task definition revision that already runs the target image and redeploys a copy of it, so environment, secrets and resource settings roll back together with the image (the re-registered copy also becomes the family's latest revision, which the next deploy templates from). If no such revision exists any more, it falls back to swapping the image into the latest revision and prints a workflow warning: in that case only the image is rolled back, not the other task settings.

### Authentication

All workflows authenticate to AWS via OIDC federation (`GithubActionsRole`) — no long-lived AWS credentials are stored in GitHub at any point.

---

## Operational Runbooks

### 1. Managing Client API Keys & Webhooks

Use the management script to generate, rotate or revoke access. It honours `AWS_REGION` (default `eu-central-1`) and `API_KEYS_TABLE` (default `agents_APIKeys`).

```bash
# Generate a new key with an optional webhook
python scripts/client_script.py --generate --client-id "ClientName" --webhook-url "https://api.client.com/webhook"

# Issue a new key for an existing client (re-activates it, clears any pending expiry)
python scripts/client_script.py --rotate --client-id "ClientName"

# Same, and also replace the webhook URL and generate a new webhook secret
python scripts/client_script.py --rotate --client-id "ClientName" --webhook-url "https://api.client.com/webhook"

# Deactivate a key (schedules deletion in 90 days)
python scripts/client_script.py --deactivate --key "ak_live_..."
```

- `--generate` refuses to overwrite an existing client and fails with `client already exists; use --rotate or deactivate`. `--rotate` fails if the client does not exist.
- `--rotate` keeps the existing webhook URL and secret unless `--webhook-url` is given. The new API key (and secret, if generated) is printed once; it cannot be recovered afterwards.
- Webhook URLs must be `https`, at most 2048 characters, contain only printable ASCII without spaces or backslashes, have no embedded credentials and must not be a private, loopback, link-local or otherwise non-public IP literal. Hostnames are not resolved by the script; the delivery Lambda re-validates (and pins) the resolved addresses on every call. Deliveries to URLs that fail are dropped without retry, logged and alarmed.
- The API keys table denies every principal that does not come through the VPC endpoint, except the account root and the ARNs in `admin_principal_arns`. Run the script as one of those.
- Any operator principal that runs Terraform must be listed in `admin_principal_arns` by its exact IAM role ARN, otherwise refreshing the table resources fails. For IAM Identity Center (SSO) the ARN has the form `arn:aws:iam::<acct>:role/aws-reserved/sso.amazonaws.com/<region>/AWSReservedSSO_<PermSet>_<hash>`; `aws sts get-caller-identity` shows the assumed-role form without that path, so take the real ARN from `aws iam list-roles`. The first addition has to be applied by a principal that is already exempt (root or an ARN already in `admin_principal_arns`).

### 2. Monitoring Webhook Failures

Transient delivery failures are retried and, after 3 receives, move to the `agents-webhook-dlq` (`<project_name>-webhook-dlq-alarm`). Permanent failures never reach it: the consumer drops them, logs a message starting with `WEBHOOK_DELIVERY_DROPPED` (with the client ID and reason) and `<project_name>-webhook-delivery-dropped-alarm` fires.

- **Check DLQ:** `aws sqs receive-message --queue-url <WEBHOOK_DLQ_URL>`
- **Check Logs:** `aws logs tail /aws/lambda/agents-webhook-consumer --follow` (structured JSON; the log text is in `message`, exception details in `errorType`, `errorMessage` and `stackTrace`)
- **Find Dropped Deliveries:** `aws logs tail /aws/lambda/agents-webhook-consumer --since 1d --filter-pattern '{ $.message = "WEBHOOK_DELIVERY_DROPPED*" }'`

If notifications never reach the webhook queue, check the `<project_name>-webhook-trigger-errors`, `<project_name>-webhook-trigger-iterator-age` and `<project_name>-jobs-stream-dlq-alarm` alarms and tail `/aws/lambda/agents-webhook-trigger`. Messages in the jobs-stream DLQ only identify the failed batch (shard and sequence numbers); read those records from the stream and replay them within its 24-hour retention.

### 3. Rotating the CloudFront origin secret

The `x-origin-verify` header value (`random_password.origin_secret`) is the token that proves a request reached the origin via CloudFront rather than bypassing it directly. Rotate it if it's ever suspected to have leaked:

```bash
terraform apply -replace=random_password.origin_secret
```

This regenerates the secret, updates the CloudFront distribution's custom origin header, and updates the Lambda authorizer's `ORIGIN_SECRET` env var in one apply. Expect a brief window (typically 1-3 minutes) of `403`s while the CloudFront distribution config propagates to all edge locations.

**Confirm recovery:** tail the authorizer's logs and confirm the `SECURITY ALERT: Request bypassed CloudFront/WAF. Missing or invalid X-Origin-Verify header.` line stops appearing:

```bash
aws logs tail /aws/lambda/<authorizer-function-name> --follow
```

### 4. Replacing NAT / jump-box instances

The NAT and jump-box instances ignore changes to `ami` and `user_data` (and `user_data_replace_on_change = false`), so a Terraform apply never replaces them as a side effect: replacing a NAT instance cuts egress for its whole AZ. Pending AMI or user-data changes only take effect when you replace the instances explicitly, one AZ at a time:

```bash
# NAT instance for AZ 1 first
terraform apply -replace='aws_instance.nat_instance["az1"]'
```

1. Wait for the apply to finish, then confirm the `<project_name>-nat-down-az1` CloudWatch alarm returns to `OK` and that the `/aws/ec2/<project_name>-nat-instance` log group shows the new instance's `nat-setup` output completing.
2. Confirm egress works again (for example a Fargate task or the jump box reaching a public endpoint) before touching the other AZ.
3. Repeat with `aws_instance.nat_instance["az2"]`, then, if needed, `aws_instance.jump_box["az1"]` and `aws_instance.jump_box["az2"]`.

Expect a few minutes without egress in the AZ being replaced; webhook deliveries that fail in that window are retried by SQS. The Elastic IPs are re-attached to the new instances. NAT instances accept SSH only from the jump boxes, so the generated `terraform/.ssh/config` reaches `nat-instance-<az>` at its private IP through `ProxyJump jump-box-<az>` (for example `ssh -F .ssh/config nat-instance-az1` from `terraform/`). It uses a `HostKeyAlias` that includes the instance id, so a new host key does not clash with `known_hosts`; if you connected some other way, clear the stale entry with `ssh-keygen -R <address> -f terraform/.ssh/known_hosts`.

### 5. Known gap: jobs stuck in `PROCESSING`

There is no reaper for jobs left in `PROCESSING`. If a worker dies without releasing its lock and the SQS message then exhausts its receives (3), the message lands in the Agent DLQ while the job row stays `PROCESSING` and clients polling it never see a terminal state.

- **Detect:** the `<project_name>-dlq-alarm` (Agent DLQ) fires; look for `PROCESSING` rows whose `lock_expires_at` is in the past.
- **Remediate:** redrive the DLQ with `aws sqs start-message-move-task --source-arn <agent-dlq-arn>`. A redelivered message reclaims the expired lease (`acquire_job_lock`) and finishes or fails the job. If you do nothing, the row is removed by its 30-day TTL.

---

## API Reference

### 1. Request Upload Slot

`POST /api/v1/request-upload`

**Headers:**

- `x-api-key: <your-api-key>`

Do not send `x-origin-verify`: CloudFront injects it on the way to the origin, and requests that reach the origin without it are rejected.

**Body:**

```json
{
  "filename": "document.pdf"
}
```

`filename` must end in `.pdf` and be 1 to 255 characters; anything else is rejected (`400`/`422`).

Check the progress of a job with `GET /api/v1/jobs/{job_id}` (same `x-api-key` header). The `status` is one of `PENDING_UPLOAD`, `PROCESSING`, `COMPLETED` or `FAILED`; `result` holds the summary once `COMPLETED`.

### 2. Uploading the File (Direct to S3)

You must perform a `multipart/form-data` POST request to the S3 URL.

> **CRITICAL:** The metadata returned in `required_fields` from Step 1 must be appended as **Form Data fields**, not HTTP headers! Ensure these fields are appended **before** the actual file.

- `x-amz-server-side-encryption`: `aws:kms`
- `x-amz-server-side-encryption-aws-kms-key-id`: `<kms-key-arn>`
- `x-amz-meta-client-id`: `<client-id>`
- `x-amz-meta-job-id`: `<job-id>`
- `Content-Type`: `application/pdf`
- `file`: `<The actual PDF file buffer/blob>` (Must be the last field)

### 3. Receiving Webhooks

Your endpoint receives a `POST` once a job reaches `COMPLETED`. Only `JOB_COMPLETED` is ever sent; there is no webhook for failed jobs, so a `FAILED` job is only visible by polling `GET /api/v1/jobs/{job_id}`.

**Headers:**

| Header                        | Value                                                                                          |
| ----------------------------- | ---------------------------------------------------------------------------------------------- |
| `X-SecureAgents-Signature-V2` | Hex HMAC-SHA256 of `"<timestamp>." + raw_body`, keyed with your `webhook_secret`. Use this one. |
| `X-SecureAgents-Timestamp`    | Unix time in seconds, set freshly on every delivery attempt.                                   |
| `X-SecureAgents-Signature`    | Legacy: hex HMAC-SHA256 of the raw body only. Kept for existing receivers; it is replayable.   |
| `X-Webhook-Delivery-ID`       | `evt_<job_id>`. Identical across retries and duplicate deliveries of the same job.             |

**Body:**

```json
{
  "event": "JOB_COMPLETED",
  "client_id": "your-client-id",
  "job_id": "uuid",
  "status": "COMPLETED",
  "summary": "..."
}
```

**Verifying a delivery (Python):**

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

Verify against the raw bytes you received, not a re-serialized JSON object.

**Delivery contract:**

- Respond with a `2xx` quickly: each attempt has a total deadline of 10 seconds, covering DNS lookup, connection, TLS handshake, sending the request and receiving the response headers.
- Deliveries run in parallel, up to 25 at once, so your endpoint must accept concurrent requests. Do not rely on ordering.
- Deliveries are at-least-once: SQS redelivery and DynamoDB stream retries can both produce duplicates. Deduplicate on `X-Webhook-Delivery-ID`.
- `3xx` and `4xx` responses (except `408` and `429`) are treated as permanent: the delivery is logged, dropped and alarmed, not retried. Redirects are never followed. The same applies to a URL that fails validation, including a hostname that does not exist or resolves to a non-public address.
- `5xx`, `408`, `429`, invalid HTTP responses, temporary DNS failures, connection or TLS errors and timeouts are retried, up to 3 receives in total, after which the message moves to the webhook DLQ.
- A notification that cannot be queued within the 10 stream retries is not sent automatically: the jobs-stream DLQ keeps only batch metadata, and an operator has to replay it within the 24-hour stream retention. This includes notifications queued behind a persistently failing record: they are not attempted, and can land in the DLQ with it once retries are exhausted.

---

## Data Handling Policy

- **Jobs Table:** A job record is written with a **7-day TTL** at upload time (long enough to outlive the 4-day SQS retention window, so a delayed pickup can never find its own record already gone), then extended to **30 days** once the worker picks it up.
- **S3 Storage:** Documents are automatically purged after **30 days**.
- **Logs:** S3, ALB and CloudFront access logs are retained for **90 days**; CloudWatch logs for **30 days**.
- **Point-In-Time Recovery:** Enabled for all DynamoDB tables.

---

## License

MIT License. See [LICENSE](LICENSE) for details.
