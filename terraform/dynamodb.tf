/*
  DynamoDB Tables, VPC Endpoint & Stream-Triggered Webhooks
  
  Contents:
  - DynamoDB Gateway VPC Endpoint: Associated with the private and public route tables, with an endpoint policy limited to this account and the two tables.
  - API Keys Table: Uses 'client_id' as the partition key, with a GSI ('ApiKeyIndex') for key validation, a custom KMS key, PITR, TTL, and a resource policy denying access outside the VPC endpoint (admin principals and service principals excepted).
  - Jobs Table: Composite primary key ('client_id' and 'job_id') with DynamoDB Streams enabled ('NEW_AND_OLD_IMAGES'), dedicated KMS encryption, PITR, TTL, and the same style of resource policy, which also exempts the webhook trigger role.
  - Webhook Trigger Lambda: Packaged via automated zip creation and deployed within private subnets to receive stream events. Created after its log group, IAM policy and VPC access attachment.
  - Event Source Mapping: Reads the Jobs table stream in batches of up to 10, filtered to 'MODIFY' events with status 'COMPLETED', with batch bisecting, partial batch failures, 10 retries, and an SQS on-failure destination.
*/

// VPC Endpoint for DynamoDB

resource "aws_vpc_endpoint" "dynamodb" {
  vpc_id            = aws_vpc.agents_vpc.id
  service_name      = "com.amazonaws.${var.region}.dynamodb"
  vpc_endpoint_type = "Gateway"
  route_table_ids = [
    aws_route_table.agents_private_rt_1.id,
    aws_route_table.agents_private_rt_2.id,
    aws_route_table.agents_public_rt.id
  ]

  tags = {
    Name = "${var.project_name}-dynamodb-endpoint"
  }
}

resource "aws_vpc_endpoint_policy" "dynamodb_policy" {
  vpc_endpoint_id = aws_vpc_endpoint.dynamodb.id
  policy          = data.aws_iam_policy_document.dynamodb_endpoint_policy.json
}

// API Keys Table

resource "aws_dynamodb_table" "api_keys" {
  name         = "agents_APIKeys"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "client_id"

  attribute {
    name = "client_id"
    type = "S"
  }

  attribute {
    name = "api_key"
    type = "S"
  }

  global_secondary_index {
    name               = "ApiKeyIndex"
    projection_type    = "INCLUDE"
    non_key_attributes = ["active"]

    key_schema {
      attribute_name = "api_key"
      key_type       = "HASH"
    }
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.api_keys_table.arn
  }

  point_in_time_recovery {
    enabled = true
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  tags = {
    Name = "${var.project_name}-api-keys"
  }
}

resource "aws_dynamodb_resource_policy" "api_keys_policy" {
  resource_arn = aws_dynamodb_table.api_keys.arn
  policy       = data.aws_iam_policy_document.api_keys_table_policy.json
}

// Jobs Table

resource "aws_dynamodb_table" "jobs" {
  name         = "agents_Jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "client_id"
  range_key    = "job_id"

  stream_enabled   = true
  stream_view_type = "NEW_AND_OLD_IMAGES"

  attribute {
    name = "client_id"
    type = "S"
  }

  attribute {
    name = "job_id"
    type = "S"
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.jobs_table.arn
  }

  point_in_time_recovery {
    enabled = true
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  tags = {
    Name = "${var.project_name}-jobs"
  }
}

resource "aws_dynamodb_resource_policy" "jobs_policy" {
  resource_arn = aws_dynamodb_table.jobs.arn
  policy       = data.aws_iam_policy_document.jobs_table_policy.json
}



// Webhook Trigger Lambda 

data "archive_file" "webhook_trigger_zip" {
  type        = "zip"
  source_file = "${path.module}/../lambda-webhook-trigger/webhook_trigger.py"
  output_path = "${path.module}/webhook_trigger.zip"
}

resource "aws_lambda_function" "webhook_trigger" {
  description      = "Lambda Webhook Trigger to send completion message to webhook service"
  filename         = data.archive_file.webhook_trigger_zip.output_path
  source_code_hash = data.archive_file.webhook_trigger_zip.output_base64sha256
  function_name    = "${var.project_name}-webhook-trigger"
  role             = aws_iam_role.webhook_trigger_role.arn
  handler          = "webhook_trigger.lambda_handler"
  runtime          = "python3.13"
  timeout          = 30
  memory_size      = 256

  depends_on = [
    aws_cloudwatch_log_group.webhook_trigger_logs,
    aws_iam_role_policy.webhook_trigger_policy,
    aws_iam_role_policy_attachment.webhook_trigger_vpc_access
  ]

  vpc_config {
    subnet_ids = [
      aws_subnet.agents_private_subnet_1.id,
      aws_subnet.agents_private_subnet_2.id
    ]
    security_group_ids = [aws_security_group.webhook_trigger_sg.id]
  }

  environment {
    variables = {
      WEBHOOK_QUEUE_URL = aws_sqs_queue.webhook_queue.id
    }
  }
}

resource "aws_lambda_event_source_mapping" "webhook_trigger" {
  event_source_arn               = aws_dynamodb_table.jobs.stream_arn
  function_name                  = aws_lambda_function.webhook_trigger.arn
  starting_position              = "LATEST" // Only new changes from now on
  batch_size                     = 10       // The Lambda event will contain up to 10 records
  maximum_retry_attempts         = 10
  bisect_batch_on_function_error = true // Isolates poison pill records

  // The handler returns {"batchItemFailures": [...]} so only the records it could not process are retried
  function_response_types = ["ReportBatchItemFailures"]

  destination_config {
    on_failure {
      destination_arn = aws_sqs_queue.jobs_stream_dlq.arn
    }
  }

  filter_criteria {
    filter {
      pattern = jsonencode({
        eventName = ["MODIFY"]
        dynamodb = {
          NewImage = { status = { S = ["COMPLETED"] } }
        }
      })
    }
  }
}
