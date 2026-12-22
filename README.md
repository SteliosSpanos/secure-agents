# SecureAgents: Zero-Trust AI Document Pipeline

![API Deploy](https://github.com/SteliosSpanos/secure-agents/actions/workflows/deploy-api.yml/badge.svg)
![Worker Deploy](https://github.com/SteliosSpanos/secure-agents/actions/workflows/deploy-worker.yml/badge.svg)
![Security Scans](https://github.com/SteliosSpanos/secure-agents/actions/workflows/security.yml/badge.svg)

**Upload a sensitive PDF and get back an AI-generated summary, with the document processed inside a private AWS network.**

SecureAgents is an AWS pipeline for documents where privacy matters, such as legal, medical or financial files. Clients upload over an encrypted, signed request. The API and the AI worker run in private subnets and cannot open internet connections, and the result is delivered by signed webhook.

It is a portfolio project built to production standards, not a certified service. Known weaknesses are listed openly in the [risk register](docs/threat-model.md#risk-register).

<!-- TODO: Paste Loom video link/embed here -->

---

## How it works

```mermaid
flowchart LR
    C([Client]) -->|1. Request upload slot| E[CloudFront + WAF<br/>API Gateway + Authorizer]
    E --> A[FastAPI on Fargate]
    C -->|2. Upload PDF| S[(S3)]
    S --> Q[SQS] --> W[AI Worker on Fargate]
    W -->|3. Summarize| B[Bedrock]
    W --> D[(DynamoDB)]
    D --> H[Webhook Lambdas]
    H -->|4. Signed result| R([Client endpoint])
```

1. **Request:** The client asks for an upload slot with its API key and receives a presigned S3 form.
2. **Upload:** The PDF goes directly to S3. Size, encryption and ownership are fixed by the signature.
3. **Process:** A worker extracts the text and has Claude Haiku 4.5 summarize it through a private Bedrock endpoint.
4. **Notify:** The summary is sent to the client's webhook with an HMAC signature. It can also be fetched from the API.

[Architecture](docs/architecture.md) shows each phase with component and sequence diagrams.

---

## Security at a glance

| Area | Approach |
| ---- | -------- |
| **Authentication** | API keys stored only as SHA-256 hashes, checked on every request |
| **Tenant isolation** | The gateway sets the client identity, and every lookup and object key includes it |
| **Network** | Private subnets; the API and worker can only reach VPC endpoints |
| **Encryption** | Customer-managed KMS keys for documents, job data, queues and application logs |
| **AI safety** | The model has no tools or secrets, and input and output size are limited |
| **Webhooks** | HMAC-SHA256 with timestamp; SSRF protection with pinned addresses |
| **Delivery pipeline** | GitHub OIDC with no stored AWS keys, immutable images, actions pinned by SHA, automated scanning |

The design is analysed with STRIDE and mapped to the OWASP API, LLM and CI/CD Top 10 lists:

- [Threat model](docs/threat-model.md): trust boundaries, threats and open risks
- [Security controls](docs/security-controls.md): OWASP mappings, code locations and data retention
- [Security policy](SECURITY.md): how to report a vulnerability

---

## Documentation

| Document | Read it for |
| -------- | ----------- |
| [Architecture](docs/architecture.md) | Request lifecycle, isolation layers, monitoring |
| [API reference](docs/api-reference.md) | Endpoints, uploads, receiving and verifying webhooks |
| [Deployment & CI/CD](docs/deployment.md) | Setup, pipelines, security scanning, rollback, monthly costs |
| [Runbooks](docs/runbooks.md) | API keys, rotating the CloudFront origin secret, NAT replacement and access, failures, incidents |
| [Design decisions](docs/decisions.md) | Why these services were chosen |

---

## Tech stack

**Backend:** Python 3.11 (FastAPI, boto3, pypdf), Python 3.13 (AWS Lambda)
**Infrastructure:** Terraform, Docker, ECS Fargate, API Gateway, CloudFront, WAF, VPC endpoints
**Data & messaging:** S3, DynamoDB, SQS
**AI:** Amazon Bedrock (Claude Haiku 4.5)
**CI/CD:** GitHub Actions with OIDC, uv, pip-audit, Checkov, zizmor, CodeQL, Dependabot

```text
.
├── .github/                # Dependabot and workflows: checks, deploy, rollback, security scans
├── agent-api/              # FastAPI application (ingress and status)
├── agent-worker/           # PDF processing and Bedrock calls
├── bootstrap/              # Terraform for remote state
├── docs/                   # Architecture, security, API, operations
├── lambda-authorizer/      # API key and origin validation
├── lambda-webhook-trigger/ # DynamoDB stream to webhook queue
├── lambda-webhook-consumer/# Signed webhook delivery
├── scripts/                # API key and webhook management
├── terraform/              # Main infrastructure
├── pyproject.toml          # Test and script dependencies (Python 3.13)
└── uv.lock                 # Each service has its own pyproject.toml and uv.lock
```

---

## Getting started

Deploying needs an AWS account, Terraform 1.11 or later, Docker and the AWS CLI, and costs roughly $160 to $210 per month. Follow the [deployment guide](docs/deployment.md).

To run the tests locally, install [uv](https://docs.astral.sh/uv/). It picks the Python version and installs the locked dependencies for each project:

```bash
for d in agent-api agent-worker lambda-authorizer lambda-webhook-trigger lambda-webhook-consumer scripts; do
  (cd "$d" && uv run --locked pytest -q)
done
```

The upload form works with low-code tools such as Make.com, Zapier and n8n: map `required_fields` into an HTTP module, and use the webhook as the trigger.

---

## License

MIT License. See [LICENSE](LICENSE) for details.
