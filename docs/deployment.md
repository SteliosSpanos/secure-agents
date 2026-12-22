# Deployment & CI/CD

## Deployment

**You need:** Terraform 1.11+, AWS CLI v2, Docker, [uv](https://docs.astral.sh/uv/), and Python 3.11 (services) or 3.13 (Lambdas), which uv can install. Anthropic models on Bedrock also need a one-time form per AWS account, submitted from the Bedrock model catalog. Until then, jobs end up `FAILED`.

**Step 1: Create the state backend**

1. In `bootstrap/`, set `profile = "<aws-profile>"` in `terraform.tfvars`.
2. Run `terraform init` and `terraform apply`.
3. Copy the outputs into the `backend "s3"` block of `terraform/providers.tf`: `state_bucket_name` to `bucket`, `backend_kms_key_arn` to `kms_key_id`. Set `profile` and `region` too.
4. Back up `bootstrap/terraform.tfstate` ([why](../bootstrap/README.md#this-stacks-own-state)).

**Step 2: Deploy the application**

1. In `terraform/terraform.tfvars`, set `profile`, `email` (for alerts) and `admin_principal_arns` (the IAM ARN you deploy with, or you lock yourself out of the tables).
2. In `terraform/`, run `terraform init` and `terraform apply`. Confirm the subscription email from AWS, or no alarm reaches you.
3. In GitHub, set the `AWS_ROLE_ARN` secret to the ARN of `GithubActionsRole`, then run the two deploy workflows to replace the placeholder images. In a fork, first change the repository name in `terraform/iam_github.tf`.

**Good to know**

- The first API deployment is marked `FAILED` until step 3, because the placeholder image exits at once. This is expected.
- After that, CI owns the ECS task definitions. A later `apply` does not change the running image.
- For SSO users, see [how to find the right ARN](runbooks.md#1-managing-client-api-keys--webhooks).
- Deletion protection is off. Before storing real data, uncomment the `prevent_destroy` blocks in `terraform/s3.tf` and `bootstrap/main.tf`, and see [Destroying](../bootstrap/README.md#destroying).
- To remove everything, destroy `terraform/` before `bootstrap/`.
- Leave the bootstrap `project_name` alone after the first apply. Changing it replaces the state bucket.

## GitHub Actions & CI/CD Pipeline

| Workflow | Runs on | Does |
| -------- | ------- | ---- |
| `deploy-api.yml`, `deploy-worker.yml` | Push to `main` or manual; checks only on PRs | Lint, test, build and deploy one service |
| `reusable-checks.yml` | Called by the deploy workflows | Ruff and pytest, with at least 55% coverage |
| `checks-lambdas-scripts.yml` | Changes to Lambdas or scripts | Ruff and pytest. Lambdas are deployed by Terraform |
| `security.yml` | Push, PR, weekly or manual | Security scans |
| `rollback.yml` | Manual | Redeploys an earlier image |

GitHub gets short-lived AWS credentials through OIDC, so no AWS keys are stored. Only this repository's `main` branch can use the role.

```mermaid
sequenceDiagram
    autonumber
    actor Dev as Developer
    participant GH as GitHub Actions
    participant STS as AWS STS
    participant ECR
    participant ECS
    participant SSM as SSM Parameter Store

    Dev->>GH: Push to main
    GH->>GH: Checks job: lint and tests (no OIDC token)
    GH->>STS: Deploy job: AssumeRoleWithWebIdentity
    STS->>STS: Check audience, repository and branch
    STS-->>GH: Short-lived credentials
    GH->>ECR: Push image tagged with commit SHA (immutable)
    ECR->>ECR: Scan on push (does not block the deploy)
    GH->>ECS: Register revision and update service
    ECS-->>GH: Service stable
    GH->>ECS: Is PRIMARY the new revision?
    alt Yes
        GH->>SSM: Record SHA as last stable
    else Rolled back by the circuit breaker
        GH-->>Dev: Job fails
    end
```

The worker scales to zero when idle, so a successful deploy does not prove that a worker starts.

### Image Tagging & Rollback

Images are tagged with the commit SHA and tags cannot be changed. Each successful deploy saves its SHA in SSM as the last stable version.

To roll back, run the **Rollback** workflow, choose `api` or `worker`, and optionally enter a full SHA. If you leave it blank, the last stable version is used.

The rollback restores the matching task definition, including its settings. If that no longer exists, it changes only the image and shows a warning.

### Security scanning

| Tool | Checks | Fails on |
| ---- | ------ | -------- |
| [pip-audit](https://github.com/pypa/pip-audit) | Locked runtime dependencies of both services | Known vulnerabilities |
| [Checkov](https://www.checkov.io/) | Terraform | Findings that are not in `.checkov.baseline` |
| [zizmor](https://docs.zizmor.sh/) | Workflows | Medium severity or higher |
| [CodeQL](https://codeql.github.com/) | Python and workflows | Analysis errors; findings appear in the Security tab |

Scans do not block a deploy ([R-03](threat-model.md#risk-register)). The Checkov baseline lists findings from when the scan was added; it does not mean they are all acceptable. After fixing some, refresh it with `checkov -d terraform --framework terraform --create-baseline`.

### Python dependencies

Each service, and the repository root (scripts and Lambda tests), has its own `pyproject.toml` and `uv.lock`. Direct dependencies are pinned with `==`. In the matching directory, add or update one with `uv add <name>==<version>` (add `--dev` for test tools, so they stay out of the images). Update an indirect dependency with `uv lock --upgrade-package <name>`. Then commit `pyproject.toml` and `uv.lock` together. CI and the image builds fail if the lock is out of date.

## Estimated Monthly Costs

| Service | Cost |
| ------- | ---- |
| VPC endpoints (7, in 2 zones) | ~$90 - $110 |
| Fargate | ~$25 - $40 |
| Load balancer | ~$20 |
| NAT instances | ~$14 |
| WAF | ~$7 - $15 |
| Storage and queues | ~$5 - $10 |
| Bedrock | By usage |
| **Total before AI usage** | **~$160 - $210** |
