# Security Controls

How the system compares with three OWASP lists. **Covered** means the main risk is addressed. **Partial** means a known risk remains; the `R-xx` numbers link to the [risk register](threat-model.md#risk-register). This is a self-assessment, not a certification.

## OWASP API Security Top 10 (2023)

| [Risk](https://owasp.org/API-Security/editions/2023/en/0x11-t10/) | Status | Why |
| ---- | ------ | --- |
| 1 Broken Object Level Authorization | Partial | Every lookup includes the verified client ID. Relies on the API itself being intact (R-20) |
| 2 Broken Authentication | Partial | Strong hashed keys, but they never expire (R-06, R-10) |
| 3 Broken Object Property Level Authorization | Covered | Fixed request and response fields |
| 4 Unrestricted Resource Consumption | Partial | Rate, size and time limits, no client quota (R-04, R-21) |
| 5 Broken Function Level Authorization | Covered | No admin functions in the API |
| 6 Unrestricted Access to Sensitive Business Flows | Partial | Stricter limit on upload requests (R-04, R-21) |
| 7 Server Side Request Forgery | Covered | Webhook addresses are checked and pinned |
| 8 Security Misconfiguration | Partial | Terraform is scanned in CI (R-06, R-18) |
| 9 Improper Inventory Management | Covered | One versioned, documented API |
| 10 Unsafe Consumption of APIs | Covered | Bedrock and webhook responses are treated as untrusted |

## OWASP Top 10 for LLM Applications (2026)

| [Risk](https://genai.owasp.org/top-10-for-llm-applications-2026/) | Status | Why |
| ---- | ------ | --- |
| 1 Prompt Injection | Partial | Not prevented, but impact is limited: no tools, no secrets (R-05) |
| 2 Sensitive Information Disclosure | Covered | One document per request. Bedrock [does not share prompts](https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html) with model providers |
| 3 Excessive Agency | Covered | The model can only return text |
| 4 Supply Chain | Partial | Model version fixed by IAM; Python packages are hash-locked, but scans do not stop a deploy (R-01, R-12) |
| 5 Data and Model Poisoning | Not applicable | No training |
| 6 Unbounded Consumption | Partial | Input, output and worker limits, no client quota (R-04) |
| 7 Misinformation | Partial | Summaries are not checked for accuracy (R-05) |
| 8 Hidden Context Exposure | Covered | The system prompt is public |
| 9 Vector and Embedding Weaknesses | Not applicable | Not used |
| 10 Improper Output Handling | Partial | Never executed here. Clients must escape summaries before displaying them (R-05) |

## OWASP CI/CD Security Risks

Only the [entries](https://owasp.org/www-project-top-10-ci-cd-security-risks/) most relevant to this pipeline.

| Risk | Status | Why |
| ---- | ------ | --- |
| 1 Insufficient Flow Control | Gap | `main` deploys without approval (R-03) |
| 3 Dependency Chain Abuse | Partial | Hash-locked versions and scanning (R-01, R-12) |
| 4 Poisoned Pipeline Execution | Covered | Pull requests cannot get AWS access |
| 6 Insufficient Credential Hygiene | Covered | No stored AWS keys; GitHub secret scanning is on |
| 9 Improper Artifact Integrity Validation | Partial | Immutable image tags, but images are not signed (R-12) |

## Where the controls live

| Control | Code |
| ------- | ---- |
| API key and origin check | [authorizer.py](../lambda-authorizer/authorizer.py) |
| Upload rules | [aws_client.py](../agent-api/app/aws_client.py) |
| PDF limits | [pdf_extraction.py](../agent-worker/app/pdf_extraction.py) |
| Webhook signing and SSRF protection | [webhook_consumer.py](../lambda-webhook-consumer/webhook_consumer.py) |
| WAF, network and permissions | [waf.tf](../terraform/waf.tf), [security.tf](../terraform/security.tf), [data.tf](../terraform/data.tf) |
| Deployment identity | [iam_github.tf](../terraform/iam_github.tf) |

## Data handling

| Data | Kept for |
| ---- | -------- |
| Documents | 30 days, then about 30 more as a recoverable old version |
| Job records and summaries | 7 days, extended to 30 when processing starts. Backups can restore expired records |
| Client records | 90 days after deactivation |
| Queue messages (IDs only, no content) | 4 days, or 14 in a dead-letter queue |
| Logs | 30 days in CloudWatch, 90 days for access logs |

- **At rest:** encrypted with customer-managed KMS keys, except access logs, which use S3-managed keys.
- **In transit:** TLS, except between the gateway and the API inside the VPC (R-18).
- **Location:** stored in `eu-central-1` by default, with WAF logs in `us-east-1`. AI processing may run in another EU region.
- **Compliance:** no GDPR, HIPAA or SOC 2 certification.
