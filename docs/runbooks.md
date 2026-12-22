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

## 4. Replacing and accessing NAT instances

Terraform never replaces these on its own, because replacing a NAT instance cuts webhook delivery in its zone for a few minutes. Do one zone at a time, from `terraform/`:

```bash
terraform apply -replace='aws_instance.nat_instance["az1"]'
```

1. Wait for the `nat-down-az1` alarm to return to `OK`.
2. Check in the `/aws/ec2/agents-nat-instance` log group that `nat-setup` completed.
3. Confirm that outbound traffic works, then repeat with `az2`.

There is no SSH. To open a shell, install the [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) and run:

```bash
aws ssm start-session --target <instance-id>
```

Patches are installed every Sunday at 03:00 UTC, one instance at a time. A reboot interrupts that zone's webhook delivery briefly.

## 5. Recovering jobs stuck in `PROCESSING`

If a worker crashes on its last attempt, the job stays `PROCESSING` (or `PENDING_UPLOAD`) and the client never sees a result. This is rare, so a person handles it instead of an automatic cleanup ([R-14, accepted](threat-model.md#risk-register)).

- **Detect:** `dlq-alarm` fires, and the job's `lock_expires_at` is in the past.
- **Fix:** send the messages back with `aws sqs start-message-move-task --source-arn <agent-dlq-arn>`. A worker then finishes or fails each job.

The redrive moves every message in the queue, and jobs that already failed are skipped. Empty the queue every time: the alarm only emails when its state changes, and messages expire after 14 days. You need `kms:Decrypt` and `kms:GenerateDataKey` on the shared key.

**A PDF that always kills the worker** will only return to the queue again. Mark its job `FAILED` first, then redrive. The command changes nothing unless the job is `PROCESSING` with an expired lock:

```bash
aws dynamodb update-item --table-name agents_Jobs \
  --key '{"client_id": {"S": "<client-id>"}, "job_id": {"S": "<job-id>"}}' \
  --update-expression "SET #s = :failed" \
  --condition-expression "#s = :processing AND lock_expires_at < :now" \
  --expression-attribute-names '{"#s": "status"}' \
  --expression-attribute-values '{":failed": {"S": "FAILED"}, ":processing": {"S": "PROCESSING"}, ":now": {"N": "'"$(date +%s)"'"}}'
```

The jobs table only accepts the account root and `admin_principal_arns` from outside the VPC ([see runbook 1](#1-managing-client-api-keys--webhooks)).

A job left in `PROCESSING` expires after 30 days.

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
