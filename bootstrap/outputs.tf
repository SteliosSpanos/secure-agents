output "state_bucket_name" {
  value       = aws_s3_bucket.terraform_state.bucket
  description = "Use as `bucket` in the backend \"s3\" block of terraform/providers.tf"
}

output "backend_kms_key_arn" {
  value       = aws_kms_key.terraform_backend.arn
  description = "Informational only: the backend relies on the bucket's default encryption and sets no kms_key_id"
}

