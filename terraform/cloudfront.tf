/*
  CloudFront Distribution & Access Logging
  
  Contents:
  - Global Distribution: Acts as the global entry point routing traffic to the regional API Gateway.
  - Custom Headers & Security: Generates a 32-character 'x-origin-verify' secret that the authorizer checks to reject requests bypassing CloudFront, redirects HTTP viewers to HTTPS, connects to the origin over HTTPS only, and attaches AWS WAF.
  - Header Forwarding: Whitelists 'x-api-key', 'X-Forwarded-For', and 'CloudFront-Viewer-Address' to the origin. The authorizer validates the API key and passes the viewer address to the API Gateway access log.
  - Caching Disabled: Uses the AWS managed CachingDisabled policy to ensure clients always receive real-time dynamic data.
  - Access Logging: Writes standard access logs (without cookies) to a dedicated S3 bucket with 90-day retention, AES256 encryption, strict public access blocks, a log-delivery ACL, and a TLS-only bucket policy.
*/

// Rotate manually with `terraform apply -replace=random_password.origin_secret`
// see the "Rotating the CloudFront origin secret" runbook in README.md.
resource "random_password" "origin_secret" {
  length  = 32
  special = true
}

// Cloudfront Logs Bucket

resource "aws_s3_bucket" "cloudfront_logs" {
  bucket        = "${var.project_name}-cloudfront-logs-${data.aws_caller_identity.current.account_id}"
  force_destroy = true // false in prod

  tags = {
    Name = "${var.project_name}-cloudfront-logs"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "cloudfront_logs" {
  bucket = aws_s3_bucket.cloudfront_logs.id

  rule {
    id     = "expire-old-logs"
    status = "Enabled"

    filter {}

    expiration {
      days = 90
    }
  }
}

resource "aws_s3_bucket_public_access_block" "cloudfront_logs" {
  bucket = aws_s3_bucket.cloudfront_logs.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "cloudfront_logs" {
  bucket = aws_s3_bucket.cloudfront_logs.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "cloudfront_logs" {
  bucket = aws_s3_bucket.cloudfront_logs.id

  rule {
    object_ownership = "BucketOwnerPreferred"
  }
}

resource "aws_s3_bucket_acl" "cloudfront_logs" {
  depends_on = [aws_s3_bucket_ownership_controls.cloudfront_logs]
  bucket     = aws_s3_bucket.cloudfront_logs.id
  acl        = "log-delivery-write"
}

resource "aws_s3_bucket_policy" "cloudfront_logs" {
  bucket = aws_s3_bucket.cloudfront_logs.id
  policy = data.aws_iam_policy_document.cloudfront_logs_bucket_policy.json
}

// Cloudfront Distribution

resource "aws_cloudfront_origin_request_policy" "forward_api_key" {
  name    = "${var.project_name}-origin-policy"
  comment = "Forwards x-api-key and query strings to API Gateway"

  cookies_config {
    cookie_behavior = "none"
  }

  headers_config {
    header_behavior = "whitelist"
    headers {
      items = [
        "x-api-key",
        "X-Forwarded-For",
        "CloudFront-Viewer-Address" // The authorizer passes it to the API Gateway access log as the original client address
      ]
    }
  }

  query_strings_config {
    query_string_behavior = "all"
  }
}

resource "aws_cloudfront_distribution" "api_dist" {
  enabled         = true
  is_ipv6_enabled = true
  price_class     = "PriceClass_100"
  web_acl_id      = aws_wafv2_web_acl.api_waf.arn

  logging_config {
    include_cookies = false
    bucket          = aws_s3_bucket.cloudfront_logs.bucket_regional_domain_name
    prefix          = "cloudfront/"
  }

  origin {
    domain_name = "${aws_apigatewayv2_api.fastapi_gateway.id}.execute-api.${var.region}.amazonaws.com"
    origin_id   = "APIGateway"

    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }

    custom_header {
      name  = "x-origin-verify" // Custom header to verify requests are from Cloudfront
      value = random_password.origin_secret.result
    }
  }

  default_cache_behavior {
    allowed_methods  = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]
    cached_methods   = ["GET", "HEAD"]
    target_origin_id = "APIGateway"

    cache_policy_id          = data.aws_cloudfront_cache_policy.caching_disabled.id // We don't want Cloudfront to cache API responses
    origin_request_policy_id = aws_cloudfront_origin_request_policy.forward_api_key.id

    viewer_protocol_policy = "redirect-to-https" // If someone tries to access via HTTP it redirects to HTTPS
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}
