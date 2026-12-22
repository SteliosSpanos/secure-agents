# Operational Runbooks

Alarm names start with the project name (default `agents`).

## 1. Managing Client API Keys & Webhooks

```bash
# New client (webhook is optional)
python scripts/client_script.py --generate --client-id "ClientName" --webhook-url "https://api.client.com/webhook"

# New API key; keeps the webhook. Add --webhook-url to replace the URL and secret too
python scripts/client_script.py --rotate --client-id "ClientName"

# Deactivate a key
python scripts/client_script.py --deactivate --key "ak_live_..."
```

- Keys and secrets are shown only once.
- After `--rotate`, the old key stops working within seconds.
- All rules and limitations are in [scripts/README.md](../scripts/README.md).

**Access:** the API keys table only accepts the account root and the ARNs in `admin_principal_arns` from outside the VPC. Someone who already has access must add the first new ARN.

<details>
<summary>Finding the right ARN for SSO users</summary>

Use the IAM role ARN, not the assumed-role ARN that `aws sts get-caller-identity` prints. Find it with `aws iam list-roles`. It looks like this:

`arn:aws:iam::<acct>:role/aws-reserved/sso.amazonaws.com/<region>/AWSReservedSSO_<PermSet>_<hash>`

</details>

## 2. Monitoring Webhook Failures

| Alarm | Meaning | Do this |
| ----- | ------- | ------- |
| `webhook-dlq-alarm` | Delivery failed 3 times | Read the queue and check the client's endpoint |
| `webhook-delivery-dropped-alarm` | The URL is invalid or the client rejected the delivery. It is not retried | Search the log for the reason |
| `jobs-stream-dlq-alarm` | Notifications never reached the webhook queue | Check the `webhook-trigger` log. Replay the records from the stream within 24 hours |

```bash
aws sqs receive-message --queue-url <WEBHOOK_DLQ_URL>
aws logs tail /aws/lambda/agents-webhook-consumer --follow

# Dropped deliveries, with client ID and reason
aws logs tail /aws/lambda/agents-webhook-consumer --since 1d --filter-pattern '{ $.message = "WEBHOOK_DELIVERY_DROPPED*" }'
```

## 3. Rotating the CloudFront origin secret

This secret proves that a request came through CloudFront. Rotate it if it may have leaked:

```bash
cd terraform && terraform apply -replace=random_password.origin_secret
```

Expect `403` errors for 1 to 3 minutes while CloudFront updates. You are done when `SECURITY ALERT` lines stop appearing here:

```bash
aws logs tail /aws/lambda/agents-authorizer --follow
```

## 4. Replacing NAT / jump-box instances

Terraform never replaces these on its own, because replacing a NAT instance cuts webhook delivery in its zone for a few minutes. Do one zone at a time, from `terraform/`:

```bash
terraform apply -replace='aws_instance.nat_instance["az1"]'
```

1. Wait for the `nat-down-az1` alarm to return to `OK`.
2. Check in the `/aws/ec2/agents-nat-instance` log group that `nat-setup` completed.
3. Confirm that outbound traffic works, then repeat with `az2`.

For jump boxes, use `aws_instance.jump_box["az1"]` and `["az2"]`. To log in, run `ssh -F .ssh/config jump-box-az1` (or `nat-instance-az1`, which connects through the jump box).

## 5. Known gap: jobs stuck in `PROCESSING`

If a worker crashes on its last attempt, the job stays `PROCESSING` and the client never sees a result.

- **Detect:** `dlq-alarm` fires, and the job's `lock_expires_at` is in the past.
- **Fix:** send the message back with `aws sqs start-message-move-task --source-arn <agent-dlq-arn>`. A worker then finishes or fails the job.

Otherwise the record expires after 30 days.

## 6. Responding to a security incident

First export the logs you need, because they expire. These steps have not been rehearsed.

| Problem | Do this |
| ------- | ------- |
| **API key leaked** | Run `--rotate`. Then check that client's rows in the jobs table and its entries in the API Gateway log |
| **Webhook secret leaked** | Run `--rotate` with `--webhook-url`. This also replaces the API key, so send the client both |
| **`authorizer-bypass-alarm`** | The request was denied. Rotate the origin secret ([runbook 3](#3-rotating-the-cloudfront-origin-secret)) if it may have leaked |
| **Bad deployment** | Run the [Rollback workflow](deployment.md#image-tagging--rollback) |
| **Pipeline compromised** | Attach `AWSDenyAll` to `GithubActionsRole`. This also disables the Rollback workflow, so roll back with your own credentials (below) |
| **Worker compromised** | Stop the worker (below), then review its log and the S3 access logs |

**Roll back by hand**

```bash
aws ecs update-service --cluster agents-cluster --service <service> --task-definition <good-revision-arn>
```

**Stop the worker.** Pause auto-scaling first, or it starts again:

```bash
aws application-autoscaling register-scalable-target \
  --service-namespace ecs \
  --resource-id service/agents-cluster/agents-worker-service \
  --scalable-dimension ecs:service:DesiredCount \
  --suspended-state DynamicScalingInSuspended=true,DynamicScalingOutSuspended=true,ScheduledScalingSuspended=true

aws ecs update-service --cluster agents-cluster --service agents-worker-service --desired-count 0
```

To resume, run the first command again with `false`. Uploads wait in the queue for up to 4 days.
