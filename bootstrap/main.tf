/*
  Terraform Remote State Backend

  Contents:
  - Remote State Storage: S3 bucket configured for Terraform state tracking, featuring active versioning (90-day noncurrent expiration), strict public access blocks, and a resource policy denying all non-SSL (HTTP) requests.
  - State Encryption: Dedicated KMS Customer Managed Key (CMK) for the Terraform state at rest, utilizing S3 Bucket Keys. It is the bucket's default encryption key, and the main stack's backend block must also name it in 'kms_key_id': with 'encrypt = true' alone the S3 backend requests SSE-S3 (AES256), which overrides the bucket default.
  - Teardown: While the project is being built, the state bucket sets 'force_destroy = true' and the 'prevent_destroy' blocks on it and on the KMS key are commented out, so the stack can be destroyed.

  Provider and version constraints live in providers.tf. This stack keeps its own state locally (see README.md).
*/

data "aws_caller_identity" "current" {}

// Backend KMS Key

data "aws_iam_policy_document" "terraform_backend_kms_policy" {
  statement {
    sid    = "KeyAdministrator"
    effect = "Allow"
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
    actions   = ["kms:*"]
    resources = ["*"]
  }
}

resource "aws_kms_key" "terraform_backend" {
  description             = "KMS Key used to encrypt the Terraform Remote State bucket"
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy                  = data.aws_iam_policy_document.terraform_backend_kms_policy.json

  // Re-enable once done building: losing this key makes the encrypted state unreadable
  /*
  lifecycle {
    prevent_destroy = true
  }
  */

  tags = {
    Name = "${var.project_name}-terraform-backend-kms-key"
  }
}

resource "aws_kms_alias" "terraform_backend" {
  name          = "alias/${var.project_name}-terraform-backend"
  target_key_id = aws_kms_key.terraform_backend.key_id
}

// State S3 Bucket

data "aws_iam_policy_document" "state_force_ssl" {
  statement {
    sid    = "DenyNonSSLTransport"
    effect = "Deny"
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.terraform_state.arn,
      "${aws_s3_bucket.terraform_state.arn}/*"
    ]
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket" "terraform_state" {
  bucket        = "${var.project_name}-terraform-state-${data.aws_caller_identity.current.account_id}"
  force_destroy = true // Allows teardown while building; deletes every state version

  // Re-enable once done building, together with force_destroy = false
  /*
  lifecycle {
    prevent_destroy = true
  }
  */

  tags = {
    Name = "${var.project_name}-terraform-state"
  }
}

resource "aws_s3_bucket_versioning" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    apply_server_side_encryption_by_default {
      kms_master_key_id = aws_kms_key.terraform_backend.arn
      sse_algorithm     = "aws:kms"
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    id     = "state-version-cleanup"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }
}

resource "aws_s3_bucket_policy" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id
  policy = data.aws_iam_policy_document.state_force_ssl.json
}

