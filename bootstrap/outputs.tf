output "state_bucket_name" {
  value       = aws_s3_bucket.terraform_state.bucket
  description = "Use as `bucket` in the backend \"s3\" block of terraform/providers.tf"
}

output "backend_kms_key_arn" {
  value       = aws_kms_key.terraform_backend.arn
  description = "Use as `kms_key_id` in the backend \"s3\" block of terraform/providers.tf"
}

