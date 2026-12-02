variable "profile" {
  type        = string
  description = "AWS profile"
}

variable "region" {
  type        = string
  description = "AWS region (must match the main stack region)"
  default     = "eu-central-1"
}

variable "project_name" {
  type        = string
  description = "Prefix for the state bucket and KMS key. Intentionally independent of the main stack project_name: changing it replaces the state bucket, which is protected by prevent_destroy."
  default     = "secure-agents"
}
