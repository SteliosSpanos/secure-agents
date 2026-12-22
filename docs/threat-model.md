# Threat Model

A [STRIDE](https://learn.microsoft.com/en-us/azure/security/develop/threat-modeling-tool-threats) analysis based on the [OWASP Threat Modeling Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Threat_Modeling_Cheat_Sheet.html). Last reviewed 2026-12-22.

This is a self-assessment of the code and Terraform in this repository. There has been no external audit or penetration test.

## Summary

- **Strongest areas:** authentication, tenant isolation at the API, and webhook delivery.
- **Biggest open risks:** what an attacker could reach from a compromised container ([R-02, R-20](#risk-register)), API keys crossing the VPC unencrypted ([R-18](#risk-register)), and deployments from an unprotected `main` branch ([R-03](#risk-register)).

## What are we protecting?

| Asset | Where |
| ----- | ----- |
| Client documents and summaries | S3, DynamoDB |
| API keys and webhook secrets | DynamoDB (API keys only as hashes) |
| Deployment access | GitHub Actions role in AWS |

**From whom:** anonymous attackers, malicious clients, authors of malicious PDFs, compromised dependencies, and stolen developer accounts. We trust AWS, the account administrators and the operator's machine.

## Trust boundaries

Every arrow between two boxes crosses a trust boundary.

```mermaid
flowchart TB
    subgraph EXT["Internet (untrusted)"]
        C([Client])
    end
    subgraph EDGE["AWS edge"]
        CF[CloudFront + WAF]
        GW[API Gateway]
    end
    subgraph APP["Private subnets: request handling"]
        AU[Lambda Authorizer]
        API[FastAPI]
    end
    subgraph DATA["AWS managed services"]
        DB[(DynamoDB)]
        S3[(S3 documents)]
    end
    subgraph PROC["Private subnets: processing"]
        W[AI Worker]
        WH[Webhook Lambdas]
    end
    BR[Bedrock]
    E([Client webhook endpoint])

    C -->|API key| CF
    CF -->|+ origin secret| GW
    GW --> AU
    GW -->|client ID| API
    AU -->|key hash| DB
    API -->|job record| DB
    C -->|PDF| S3
    S3 -->|PDF| W
    W -->|document text| BR
    DB -->|completed job| WH
    W -->|summary| DB
    WH -->|signed summary| E
```

## What can go wrong?

STRIDE: **S**poofing, **T**ampering, **R**epudiation, **I**nformation disclosure, **D**enial of service, **E**levation of privilege.

| Threat | Type | Main protection | Open risk |
| ------ | ---- | --------------- | --------- |
| Stolen or guessed API key | S | 256-bit random keys, stored as hashes, revocable within seconds | R-06, R-10 |
| Acting as another client | S, E | The gateway sets the client ID; every lookup includes it | R-20 |
| Bypassing the WAF | S, D | Origin secret, with an alarm on wrong values | R-21 |
| Flooding the service | D | Limits on rate, file size, time and tokens | R-04, R-21 |
| Changing an upload | T | Signed upload policy | |
| Malicious PDF | D, E | Time limit, non-root container, no internet egress | R-01, R-02 |
| Prompt injection | T | The model has no tools or secrets and sees one document at a time | R-05 |
| Forged or replayed webhook | S, T | HMAC signature with timestamp | R-11 |
| Webhook aimed at internal services (SSRF) | I, E | Public HTTPS addresses only, pinned after checking, no redirects | |
| Compromised pipeline or dependency | T, E | No stored AWS keys, pinned actions, scanning in CI | R-03, R-12 |
| Untraceable actions | R | Gateway, authorizer and storage access logs | R-07 |

## Risk register

Ratings combine likelihood and impact and are judgments, based on the [OWASP Risk Rating Methodology](https://owasp.org/www-community/OWASP_Risk_Rating_Methodology). All items are open unless marked.

### Medium

No risk is currently rated High.

| ID | Risk | Planned fix |
| -- | ---- | ----------- |
| R-01 | New vulnerabilities in dependencies, mainly the PDF parser. *Mitigated: known ones fixed 2026-12-22* | Weekly scans and updates |
| R-02 | A compromised worker could read all documents and change any job, and could send data out through VPC endpoints or DNS | Endpoint policies, DNS filtering |
| R-03 | A push to `main` deploys without review | Branch protection |
| R-04 | One client can use up shared capacity and AI budget | Per-client quotas, budget alarm |
| R-05 | A document can manipulate its own summary | Separate document text from instructions, Bedrock Guardrails |
| R-06 | The default CloudFront domain accepts TLS 1.0, and plain HTTP is redirected instead of refused | Custom domain with TLS 1.2 |
| R-07 | Terraform sets up no CloudTrail or GuardDuty, and the gateway log lacks the request path | Add them |
| R-09 | Deletion protection is off. *Accepted until real data is stored* | Turn on `prevent_destroy` |
| R-10 | API keys never expire, and rotation cuts off the old key at once | Two active keys per client |
| R-12 | Indirect Python dependencies are not locked, and image scan results do not stop a deploy | Lock file with hashes, scan gate |
| R-16 | Deleted documents stay recoverable for about 30 more days, and clients cannot request deletion | Shorter retention, delete endpoint |
| R-18 | API keys and summaries travel over HTTP between the gateway and the API, inside the VPC | Remove the key at the gateway, TLS on the load balancer |
| R-20 | A compromised API container could see incoming API keys and read or change any job, which could trigger a false signed webhook | Remove the key at the gateway, narrower permissions |
| R-21 | Direct gateway calls are denied but still use shared capacity. An encoded path may avoid the stricter upload limit (not tested) | Throttle alarm, URL decoding in the WAF rule |

### Low

<details>
<summary>Show 7 low risks</summary>

| ID | Risk | Planned fix |
| -- | ---- | ----------- |
| R-08 | Container filesystems are writable | Read-only root |
| R-11 | Webhook secrets are encrypted but readable by the service, and the old signature can be replayed | Remove the old signature |
| R-13 | Jump boxes accept SSH from the operator's IP address, and EC2 instances are not patched automatically | Session Manager |
| R-14 | A crashed worker can leave a job in `PROCESSING` | Cleanup task, see [runbook 5](runbooks.md#5-known-gap-jobs-stuck-in-processing) |
| R-15 | The origin secret is visible in Lambda settings and Terraform state. *Accepted* | |
| R-17 | Filenames can appear in logs, and API keys in WAF request samples | Log job IDs only, WAF data protection |
| R-19 | Uploads are not scanned for malware. They are never served to anyone. *Accepted* | |

</details>

## Keeping this up to date

Review it once a year, after an incident, and whenever an entry point, data store, permission or model capability changes. Never reuse a risk number.

Controls are mapped to the OWASP Top 10 lists in [security-controls.md](security-controls.md).
