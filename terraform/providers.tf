/*
  Terraform Settings & Providers
  
  Contents:
  - Version Constraints: Terraform >= 1.11 (S3 native state locking) and pinned provider major/minor ranges.
  - Remote State: Encrypted S3 backend with a lock file, using the bucket and KMS key created by bootstrap/.
  - AWS Providers: The default regional provider (with a 'Project' default tag) and a 'global' alias in us-east-1 for CloudFront-scoped WAF resources.
*/

terraform {
  required_version = ">= 1.11, < 2.0"

  // bucket and kms_key_id come from the outputs of bootstrap/. Without kms_key_id,
  // encrypt = true requests SSE-S3 (AES256) and bypasses the bucket's default KMS key.
  backend "s3" {
    bucket       = "secure-agents-terraform-state-502055890709"
    profile      = "terraform-admin"
    key          = "prod/terraform.tfstate"
    region       = "eu-central-1"
    use_lockfile = true
    encrypt      = true
    kms_key_id   = "arn:aws:kms:eu-central-1:502055890709:key/fab4e09c-50ff-48f0-8331-877290c319b6"
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }

    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }
    external = {
      source  = "hashicorp/external"
      version = "~> 2.4"
    }
    local = {
      source  = "hashicorp/local"
      version = "~> 2.9"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.3"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.3"
    }
  }
}

provider "aws" {
  profile = var.profile
  region  = var.region

  default_tags {
    tags = {
      Project = var.project_name
    }
  }
}

provider "aws" {
  alias   = "global"
  profile = var.profile
  region  = "us-east-1"
}
