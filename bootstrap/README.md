# bootstrap

Creates the remote state backend used by the main stack in `terraform/`. Apply it once per AWS account, before the main stack.

## Resources

| Resource        | Name                                           | Notes                                                                                                                                    |
| --------------- | ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| S3 bucket       | `<project_name>-terraform-state-<account_id>`  | Versioned (noncurrent versions expire after 90 days), public access blocked, non-TLS requests denied, `force_destroy = true`                  |
| KMS key + alias | `alias/<project_name>-terraform-backend`       | Rotation enabled, 30-day deletion window. The key policy delegates access to IAM in the account                       |

State locking uses the S3 backend's native lock file (`use_lockfile = true`); there is no DynamoDB lock table.

## Variables

| Variable       | Default         | Notes                                                                            |
| -------------- | --------------- | -------------------------------------------------------------------------------- |
| `profile`      | none (required) | AWS CLI profile. Set it in `terraform.tfvars`, which is git-ignored              |
| `region`       | `eu-central-1`  | Must match the main stack's region                                               |
| `project_name` | `secure-agents` | Independent of the main stack's `project_name`. Changing it replaces the backend |

## Usage

```bash
cd bootstrap
echo 'profile = "<your-profile>"' > terraform.tfvars
terraform init
terraform apply
```

Then copy the outputs into the `backend "s3"` block of `terraform/providers.tf`:

| Output                | Backend argument |
| --------------------- | ---------------- |
| `state_bucket_name`   | `bucket`         |
| `backend_kms_key_arn` | `kms_key_id`     |

Set `profile` and `region` there as well. Backend blocks cannot read variables, so these values are literals.

## State encryption

`kms_key_id` is required for the state to be encrypted with the dedicated key. With only `encrypt = true`, the S3 backend asks for SSE-S3 (`AES256`) on every write, which overrides the bucket's default KMS encryption.

After changing backend settings, run `terraform init -reconfigure` in `terraform/`. Existing objects keep their old encryption until Terraform next writes the state, which happens on an `apply` that changes it. Check with:

```bash
aws s3api head-object --profile <profile> --region <region> --bucket <state_bucket_name> --key prod/terraform.tfstate \
  --query '[ServerSideEncryption, SSEKMSKeyId]'
```

The expected result is `aws:kms` and the key ARN. Whoever runs Terraform on the main stack needs `kms:Decrypt` and `kms:GenerateDataKey` on the key.

## This stack's own state

This stack cannot store its state in a bucket that does not exist yet, so `terraform.tfstate` stays local and is git-ignored. Keep a copy somewhere safe and private after every `apply`.

If it is lost, do not re-apply from empty state (the bucket name is already taken and a second KMS key would be created). Import the existing resources instead. First recreate `terraform.tfvars` (with the same `profile`, plus `region` and `project_name` if you changed the defaults) and run `terraform init`:

```bash
export AWS_PROFILE=<profile> AWS_REGION=<region>
BUCKET=<project_name>-terraform-state-<account_id>
KEY_ID=$(aws kms describe-key --key-id alias/<project_name>-terraform-backend \
  --query KeyMetadata.KeyId --output text)

terraform import aws_kms_key.terraform_backend "$KEY_ID"
terraform import aws_kms_alias.terraform_backend alias/<project_name>-terraform-backend
terraform import aws_s3_bucket.terraform_state "$BUCKET"
terraform import aws_s3_bucket_versioning.terraform_state "$BUCKET"
terraform import aws_s3_bucket_server_side_encryption_configuration.terraform_state "$BUCKET"
terraform import aws_s3_bucket_public_access_block.terraform_state "$BUCKET"
terraform import aws_s3_bucket_lifecycle_configuration.terraform_state "$BUCKET"
terraform import aws_s3_bucket_policy.terraform_state "$BUCKET"
```

Run `terraform plan` afterwards and review it before applying anything.

## Destroying

While the project is being built, `terraform destroy` works on this stack: the bucket sets `force_destroy = true`, so all state versions are deleted with it, and the KMS key is scheduled for deletion after 30 days. Destroy the main stack first, otherwise its resources are left running with no state.

Before storing state you cannot afford to lose, set `force_destroy = false` and uncomment the `prevent_destroy` blocks on the bucket and the key in `main.tf`.
