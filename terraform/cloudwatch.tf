/*
  Operational Monitoring, Logging & Alarms Dashboard
  
  Contents:
  - Centralized Logging: Provisions distinct, KMS-encrypted CloudWatch log groups for VPC Flow Logs, ECS Tasks (API & Worker), Lambdas (Authorizer, Trigger, Consumer), WAF, API Gateway, and EC2 Instances (Jump Box & NAT), plus the VPC flow log itself (REJECT traffic only).
  - Alerting System: Deploys an SNS topic (with email subscription) for security and operational alerts, encrypted with the shared KMS key.
  - Scaling Alarms: 60-second SQS alarms drive worker scale-up (visible messages) and scale-down (visible + in-flight messages).
  - Queue Alarms: Agent, webhook and jobs-stream DLQs, and the age of the oldest work-queue message (> 20 mins).
  - Compute & API Alarms: Monitors worker max capacity, ALB healthy target count, target and ALB-generated 5XX errors, high API response latency (> 1s), NAT instance status check failures, webhook consumer Lambda errors, and webhook trigger Lambda errors and stream iterator age.
  - Dropped Webhooks: A log metric filter/alarm on the Webhook Consumer's logs fires when a delivery is permanently refused and dropped without reaching the DLQ.
  - Threat Detection: A log metric filter/alarm on the Lambda Authorizer's logs fires when a request carrying both identity-source headers has a wrong X-Origin-Verify value (CloudFront/WAF bypass).
  - Central Dashboard: Creates a unified CloudWatch dashboard to visualize API traffic, 5XX errors, and queue backlogs.
*/

// VPC Flow Logs

resource "aws_cloudwatch_log_group" "vpc_flow_logs" {
  name              = "/aws/vpc-flow-logs/${var.project_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-vpc-flow-logs"
  }
}

resource "aws_flow_log" "agents_vpc_flow_log" {
  vpc_id               = aws_vpc.agents_vpc.id
  traffic_type         = "REJECT" // Only the packets that have been blocked (for cost-optimization)
  iam_role_arn         = aws_iam_role.vpc_flow_log.arn
  log_destination      = aws_cloudwatch_log_group.vpc_flow_logs.arn
  log_destination_type = "cloud-watch-logs"

  tags = {
    Name = "${var.project_name}-vpc-flow-log"
  }
}

// API Logs

resource "aws_cloudwatch_log_group" "api_logs" {
  name              = "/aws/ecs/${var.project_name}-api"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-api-logs"
  }
}

// Worker Logs

resource "aws_cloudwatch_log_group" "worker_logs" {
  name              = "/aws/ecs/${var.project_name}-worker"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-worker-logs"
  }
}

// Lambda Authorizer Logs

resource "aws_cloudwatch_log_group" "authorizer_logs" {
  name              = "/aws/lambda/${var.project_name}-authorizer"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-authorizer-logs"
  }
}

// Detects requests carrying both identity-source headers but a wrong X-Origin-Verify
// value. Requests missing either header get a 401 from API Gateway without invoking
// the Lambda, so they are not counted.
resource "aws_cloudwatch_log_metric_filter" "authorizer_bypass" {
  name           = "${var.project_name}-authorizer-bypass"
  log_group_name = aws_cloudwatch_log_group.authorizer_logs.name
  pattern        = "\"SECURITY ALERT: Request bypassed CloudFront/WAF\""

  metric_transformation {
    name      = "AuthorizerCloudFrontBypass"
    namespace = "${var.project_name}/Security"
    value     = "1"
    unit      = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "authorizer_bypass" {
  alarm_name          = "${var.project_name}-authorizer-bypass-alarm"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "AuthorizerCloudFrontBypass"
  namespace           = "${var.project_name}/Security"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_description   = "Fires when a request with both identity-source headers carries a wrong X-Origin-Verify value, indicating a CloudFront/WAF bypass attempt. Requests missing either header get a 401 from API Gateway without invoking the authorizer and are not counted."

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// Lambda Webhook Trigger Logs

resource "aws_cloudwatch_log_group" "webhook_trigger_logs" {
  name              = "/aws/lambda/${var.project_name}-webhook-trigger"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-webhook-trigger-logs"
  }
}

// Lambda Webhook Consumer Logs

resource "aws_cloudwatch_log_group" "webhook_consumer_logs" {
  name              = "/aws/lambda/${var.project_name}-webhook-consumer"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-webhook-consumer-logs"
  }
}

// Permanently failed deliveries (invalid URL or rejected by the receiver) are not retried, so they never reach the DLQ
resource "aws_cloudwatch_log_metric_filter" "webhook_delivery_dropped" {
  name           = "${var.project_name}-webhook-delivery-dropped"
  log_group_name = aws_cloudwatch_log_group.webhook_consumer_logs.name
  pattern        = "{ $.message = \"WEBHOOK_DELIVERY_DROPPED*\" }"

  metric_transformation {
    name      = "WebhookDeliveriesDropped"
    namespace = "${var.project_name}/Webhooks"
    value     = "1"
    unit      = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "webhook_delivery_dropped" {
  alarm_name          = "${var.project_name}-webhook-delivery-dropped-alarm"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "WebhookDeliveriesDropped"
  namespace           = "${var.project_name}/Webhooks"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_description   = "Fires when a webhook delivery is dropped without retry because the URL failed validation or the receiver permanently rejected it"

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// WAF Logs (must be in us-east-1 for Cloudfront and name must start with aws-waf-logs-)

resource "aws_cloudwatch_log_group" "waf_logs" {
  provider          = aws.global
  name              = "aws-waf-logs-${var.project_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.waf_log.arn

  tags = {
    Name = "${var.project_name}-waf-logs"
  }
}

// API Gateway Logs

resource "aws_cloudwatch_log_group" "api_gateway_logs" {
  name              = "/aws/apigateway/${var.project_name}-apigw"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-apigw-logs"
  }
}

// Jump Box Logs

resource "aws_cloudwatch_log_group" "jump_box_logs" {
  name              = "/aws/ec2/${var.project_name}-jump-box"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-jump-box-logs"
  }
}

// NAT Instance Logs

resource "aws_cloudwatch_log_group" "nat_instance_logs" {
  name              = "/aws/ec2/${var.project_name}-nat-instance"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-nat-instance-logs"
  }
}






// SNS Alerts

resource "aws_sns_topic" "alerts" {
  name              = "${var.project_name}-alerts"
  kms_master_key_id = aws_kms_key.shared.arn

  tags = {
    Name = "${var.project_name}-security-alerts"
  }
}

resource "aws_sns_topic_subscription" "dev_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.email
}



// Scale-Up Trigger 

resource "aws_cloudwatch_metric_alarm" "queue_not_empty" {
  alarm_name          = "${var.project_name}-queue-not-empty"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 60
  statistic           = "Maximum"
  threshold           = 1
  alarm_description   = "Instantly trigger multi-step scale up when a taks enters the queue"

  // If SQS is silent, assume there are no messages, so don't scale up
  treat_missing_data = "notBreaching"

  dimensions = {
    QueueName = aws_sqs_queue.agent_queue.name
  }

  alarm_actions = [aws_appautoscaling_policy.worker_scale_up.arn]
}

// Scale-Down Trigger 
// Uses a composite metric (visible + in-flight messages) rather than just ApproximateNumberOfMessagesVisible.
// A worker processing a message holds it as 'in-flight', not visible, so checking visible count alone would treat that worker as
// idle and start terminating it.

resource "aws_cloudwatch_metric_alarm" "queue_empty" {
  alarm_name          = "${var.project_name}-queue-empty"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 3
  threshold           = 1
  alarm_description   = "Drives scaling down to zero tasks when queue is empty"

  // If SQS is silent, it implies the queue is empty, so trigger the alarm
  treat_missing_data = "breaching"

  metric_query {
    id          = "visible"
    return_data = false
    metric {
      metric_name = "ApproximateNumberOfMessagesVisible"
      namespace   = "AWS/SQS"
      period      = 60
      stat        = "Maximum"
      dimensions = {
        QueueName = aws_sqs_queue.agent_queue.name
      }
    }
  }

  metric_query {
    id          = "inflight"
    return_data = false
    metric {
      metric_name = "ApproximateNumberOfMessagesNotVisible"
      namespace   = "AWS/SQS"
      period      = 60
      stat        = "Maximum"
      dimensions = {
        QueueName = aws_sqs_queue.agent_queue.name
      }
    }
  }

  metric_query {
    id          = "total"
    expression  = "visible + inflight"
    label       = "Total Messages (Visible + In-Flight)"
    return_data = true
  }

  alarm_actions = [aws_appautoscaling_policy.worker_scale_down.arn]
}

// Agent DLQ Alarm

resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "${var.project_name}-dlq-alarm"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 1
  alarm_description   = "Fires when a job message hit an unexpected/unhandled worker failure 3x and was redriven to the DLQ. Not a document-rejection (those are marked FAILED and deleted)"

  dimensions = {
    QueueName = aws_sqs_queue.agent_dlq.name
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// Webhook DLQ Alarm

resource "aws_cloudwatch_metric_alarm" "webhook_dlq_not_empty" {
  alarm_name          = "${var.project_name}-webhook-dlq-alarm"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 1
  alarm_description   = "Fires when a webhook message exhausted its 3 receives on transient failures and was redriven to the DLQ"

  dimensions = {
    QueueName = aws_sqs_queue.webhook_dlq.name
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// Jobs Stream DLQ Alarm

resource "aws_cloudwatch_metric_alarm" "jobs_stream_dlq_not_empty" {
  alarm_name          = "${var.project_name}-jobs-stream-dlq-alarm"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 1
  alarm_description   = "Fires when the webhook-trigger stream ESM exhausts its retries on a batch and drops its metadata into the jobs-stream DLQ. Job COMPLETED events may not have reached the webhook queue"

  dimensions = {
    QueueName = aws_sqs_queue.jobs_stream_dlq.name
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// Worker Max Capacity Alarm

resource "aws_cloudwatch_metric_alarm" "worker_at_max_capacity" {
  alarm_name          = "${var.project_name}-worker-at-max-capacity"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  metric_name         = "RunningTaskCount"
  namespace           = "ECS/ContainerInsights"
  period              = 60
  statistic           = "Average"
  threshold           = local.worker_max_capacity
  treat_missing_data  = "notBreaching"
  alarm_description   = "Queue may be backing up faster than workers can drain it"

  dimensions = {
    ClusterName = aws_ecs_cluster.agents_cluster.name
    ServiceName = aws_ecs_service.worker_service.name
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// SQS Stalling (Oldest Message)

resource "aws_cloudwatch_metric_alarm" "sqs_stalling" {
  alarm_name          = "${var.project_name}-sqs-stalling"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 1200
  alarm_description   = "A message has been waiting for > 20 mins. Check worker health"

  dimensions = {
    QueueName = aws_sqs_queue.agent_queue.name
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// ALB High 5XX Error Rate

resource "aws_cloudwatch_metric_alarm" "alb_high_5xx" {
  alarm_name          = "${var.project_name}-alb-high-5xx"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "HTTPCode_Target_5XX_Count"
  namespace           = "AWS/ApplicationELB"
  period              = 60
  statistic           = "Sum"
  threshold           = 5
  alarm_description   = "High 5XX error rate from FastAPI containers"

  dimensions = {
    LoadBalancer = aws_lb.api_lb.arn_suffix
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// ALB Unhealthy Targets

resource "aws_cloudwatch_metric_alarm" "alb_no_healthy_hosts" {
  alarm_name          = "${var.project_name}-alb-no-healthy-hosts"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 1
  metric_name         = "HealthyHostCount"
  namespace           = "AWS/ApplicationELB"
  period              = 60
  statistic           = "Minimum"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_description   = "No healthy API targets behind the internal ALB"

  dimensions = {
    LoadBalancer = aws_lb.api_lb.arn_suffix
    TargetGroup  = aws_lb_target_group.api_tg.arn_suffix
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// ALB-Generated 5XX Errors

resource "aws_cloudwatch_metric_alarm" "alb_elb_5xx" {
  alarm_name          = "${var.project_name}-alb-elb-5xx"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "HTTPCode_ELB_5XX_Count"
  namespace           = "AWS/ApplicationELB"
  period              = 60
  statistic           = "Sum"
  threshold           = 5
  treat_missing_data  = "notBreaching"
  alarm_description   = "High rate of 5XX errors generated by the ALB itself rather than the FastAPI containers"

  dimensions = {
    LoadBalancer = aws_lb.api_lb.arn_suffix
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// ALB High Latency

resource "aws_cloudwatch_metric_alarm" "alb_latency" {
  alarm_name          = "${var.project_name}-alb-latency"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "TargetResponseTime"
  namespace           = "AWS/ApplicationELB"
  period              = 60
  statistic           = "Average"
  threshold           = 1.0
  alarm_description   = "API response time is over 1 second"

  dimensions = {
    LoadBalancer = aws_lb.api_lb.arn_suffix
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// NAT Instance Health Checks

resource "aws_cloudwatch_metric_alarm" "nat_status_check" {
  for_each            = aws_instance.nat_instance
  alarm_name          = "${var.project_name}-nat-down-${each.key}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "StatusCheckFailed"
  namespace           = "AWS/EC2"
  period              = 60
  statistic           = "Maximum"
  threshold           = 0
  alarm_description   = "NAT Instance in ${each.key} failed status check"

  dimensions = {
    InstanceId = each.value.id
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// Webhook Lambda Failures

resource "aws_cloudwatch_metric_alarm" "webhook_lambda_failures" {
  alarm_name          = "${var.project_name}-webhook-failures"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 60
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Webhook Lambda failed. Possible NAT Instane or external API issue"

  dimensions = {
    FunctionName = "${var.project_name}-webhook-consumer"
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// Webhook Trigger Lambda Failures

resource "aws_cloudwatch_metric_alarm" "webhook_trigger_errors" {
  alarm_name          = "${var.project_name}-webhook-trigger-errors"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 60
  statistic           = "Sum"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_description   = "Webhook trigger Lambda invocation failed (crash, timeout or unhandled error)"

  dimensions = {
    FunctionName = "${var.project_name}-webhook-trigger"
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}

// Webhook Trigger Stream Lag

resource "aws_cloudwatch_metric_alarm" "webhook_trigger_iterator_age" {
  alarm_name          = "${var.project_name}-webhook-trigger-iterator-age"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "IteratorAge"
  namespace           = "AWS/Lambda"
  period              = 60
  statistic           = "Maximum"
  threshold           = 300000
  treat_missing_data  = "notBreaching"
  alarm_description   = "Webhook trigger is more than 5 mins behind the jobs stream. Records expire after 24h"

  dimensions = {
    FunctionName = "${var.project_name}-webhook-trigger"
  }

  alarm_actions = [aws_sns_topic.alerts.arn]
}




// Operational Dashboard

resource "aws_cloudwatch_dashboard" "main" {
  dashboard_name = "${var.project_name}-overview"

  dashboard_body = jsonencode({
    widgets = [
      {
        type   = "metric"
        width  = 12
        height = 6
        properties = {
          metrics = [
            ["AWS/ApplicationELB", "RequestCount", "LoadBalancer", aws_lb.api_lb.arn_suffix, { "id" : "m1", "label" : "API Requests" }],
            [".", "HTTPCode_Target_5XX_Count", ".", ".", { "id" : "m2", "label" : "5XX Errors", "color" : "#d62728" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.region
          title  = "API Traffic & Health"
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        properties = {
          metrics = [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.agent_queue.name, { "label" : "Tasks Waiting" }],
            [".", "ApproximateNumberOfMessagesNotVisible", ".", ".", { "label" : "Tasks in progress" }],
            [".", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.webhook_queue.name, { "label" : "Webhooks waiting" }]
          ]
          period = 60
          stat   = "Maximum"
          region = var.region
          title  = "Queue Backlogs"
        }
      }
    ]
  })
}

