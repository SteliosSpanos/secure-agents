/*
  ECS Fargate (FastAPI & AI Agent) & NAT Instances
  
  Contents:
  - ECS Cluster: Deploys a unified cluster with Container Insights telemetry enabled.
  - Fargate Task Definitions: 
    * FastAPI API: Lightweight configuration (256 CPU / 512 MB) mapping port 8000, with a read-only root filesystem.
    * Agent Worker: Larger configuration (512 CPU / 1024 MB) with a read-only root filesystem (writable tmpfs at /tmp), a container health check and a 120-second stop timeout to maximize graceful worker shutdown during AI processing tasks.
  - ECS Services:
    * API Service: Configured with a static desired count of 2, behind the internal ALB target group. Lifecycle ignores 'task_definition' so the CI/CD deploy pipeline (which registers new task definition revisions out-of-band) owns the running revision and Terraform does not revert it on the next apply.
    * Worker Service: Lifecycle configured to ignore changes to 'desired_count' (managed by auto-scaling) and 'task_definition' (owned by the CI/CD deploy pipeline, same rationale as the API service).
    * Deployment Safety: Both services enable the ECS deployment circuit breaker with automatic rollback.
  - Public Compute Infrastructure (Multi-AZ):
    * EC2 NAT Instances: Act as custom NAT gateways in the public subnets, with 'source_dest_check' disabled to masquerade private subnet traffic out to the internet, and attached Elastic IPs.
    * Boot Ordering: The instances are created after the public internet route and subnet associations, since user-data installs packages.
    * Replacement Control: The instances ignore 'ami' and 'user_data' changes, so they are only replaced deliberately with 'terraform apply -replace' (see docs/runbooks.md).
    * Patching: A Systems Manager association installs patches every Sunday at 03:00 UTC, one instance at a time, rebooting if needed.
  - Instance Hardening: Enforces IMDSv2 tokens and applies gp3 root volumes encrypted with the EBS KMS key. No SSH key is installed; shell access is through Session Manager.
*/

// ECS Cluster & Logging

resource "aws_ecs_cluster" "agents_cluster" {
  name = "${var.project_name}-cluster"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

// API Task Definition 

resource "aws_ecs_task_definition" "api_task" {
  family                   = "${var.project_name}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512

  execution_role_arn = aws_iam_role.ecs_execution_role.arn
  task_role_arn      = aws_iam_role.api_task_role.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([
    {
      name      = "fastapi-container"
      image     = "${aws_ecr_repository.api.repository_url}:${var.image_tag}"
      essential = true

      readonlyRootFilesystem = true

      portMappings = [
        {
          containerPort = 8000
          hostPort      = 8000
          protocol      = "tcp"
        }
      ]

      environment = [
        { name = "AWS_REGION", value = var.region },
        { name = "DYNAMODB_JOBS_TABLE", value = aws_dynamodb_table.jobs.name },
        { name = "S3_BUCKET_NAME", value = aws_s3_bucket.agents.id },
        { name = "KMS_KEY_ARN", value = aws_kms_key.shared.arn }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.api_logs.name
          "awslogs-region"        = var.region
          "awslogs-stream-prefix" = "fastapi"
        }
      }
    }
  ])
}

// Worker Task Definition

resource "aws_ecs_task_definition" "worker_task" {
  family                   = "${var.project_name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024

  execution_role_arn = aws_iam_role.ecs_execution_role.arn
  task_role_arn      = aws_iam_role.agent_task_role.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([
    {
      name      = "agent-worker"
      image     = "${aws_ecr_repository.worker.repository_url}:${var.image_tag}"
      essential = true

      // Maximize graceful shutdown for Fargate worker
      stopTimeout = 120

      readonlyRootFilesystem = true

      // PDF downloads and the health check heartbeat need a writable /tmp
      linuxParameters = {
        tmpfs = [
          {
            containerPath = "/tmp"
            size          = 128
            mountOptions  = ["rw", "noexec", "nosuid", "nodev"]
          }
        ]
      }

      environment = [
        { name = "AWS_REGION", value = var.region },
        { name = "SQS_QUEUE_URL", value = aws_sqs_queue.agent_queue.id },
        { name = "DYNAMODB_JOBS_TABLE", value = aws_dynamodb_table.jobs.name },
        { name = "BEDROCK_MODEL_ID", value = var.bedrock_model_id }
      ]

      healthCheck = {
        command     = ["CMD", "python", "-m", "app.healthcheck"]
        interval    = 60
        timeout     = 10
        retries     = 3
        startPeriod = 60
      }

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.worker_logs.name
          "awslogs-region"        = var.region
          "awslogs-stream-prefix" = "worker"
        }
      }
    }
  ])
}



// API ECS Service

resource "aws_ecs_service" "api_service" {
  name            = "${var.project_name}-api-service"
  cluster         = aws_ecs_cluster.agents_cluster.id
  task_definition = aws_ecs_task_definition.api_task.arn
  launch_type     = "FARGATE"

  desired_count = 2

  network_configuration {
    subnets = [
      aws_subnet.agents_private_subnet_1.id,
      aws_subnet.agents_private_subnet_2.id
    ]
    security_groups  = [aws_security_group.fargate_api_sg.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api_tg.arn
    container_name   = "fastapi-container"
    container_port   = 8000
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  lifecycle {
    ignore_changes = [task_definition]
  }

  depends_on = [
    aws_lb_listener.api_listener,
    null_resource.api_bootstrap_image
  ]
}

// Worker ECS Service

resource "aws_ecs_service" "worker_service" {
  name            = "${var.project_name}-worker-service"
  cluster         = aws_ecs_cluster.agents_cluster.id
  task_definition = aws_ecs_task_definition.worker_task.arn
  launch_type     = "FARGATE"

  desired_count = 0 # Managed by auto-scaling

  network_configuration {
    subnets = [
      aws_subnet.agents_private_subnet_1.id,
      aws_subnet.agents_private_subnet_2.id
    ]
    security_groups  = [aws_security_group.fargate_worker_sg.id]
    assign_public_ip = false
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  lifecycle {
    ignore_changes = [desired_count, task_definition]
  }

  depends_on = [null_resource.worker_bootstrap_image]
}


// ECS NAT Instance

resource "aws_instance" "nat_instance" {
  for_each = {
    "az1" = aws_subnet.agents_public_subnet_1.id
    "az2" = aws_subnet.agents_public_subnet_2.id
  }

  ami                         = data.aws_ami.amazon_linux_2023.id
  instance_type               = var.instance_types.nat_instance
  associate_public_ip_address = true
  subnet_id                   = each.value
  vpc_security_group_ids      = [aws_security_group.nat_instance.id]
  iam_instance_profile        = aws_iam_instance_profile.nat_instance.name

  source_dest_check = false

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_size           = 8
    volume_type           = "gp3"
    encrypted             = true
    kms_key_id            = aws_kms_key.ebs.arn
    delete_on_termination = true
  }

  user_data = templatefile("${path.module}/templates/userdata.tpl", {
    private_subnet_cidr   = aws_subnet.agents_private_subnet_1.cidr_block,
    private_subnet_2_cidr = aws_subnet.agents_private_subnet_2.cidr_block,
    log_group_name        = aws_cloudwatch_log_group.nat_instance_logs.name
  })

  user_data_replace_on_change = false

  lifecycle {
    ignore_changes = [ami, user_data]
  }

  // user_data needs internet access on first boot
  depends_on = [
    aws_route.route_to_igw,
    aws_route_table_association.agents_public_assoc_1,
    aws_route_table_association.agents_public_assoc_2
  ]

  tags = {
    Name = "${var.project_name}-nat-instance-${each.key}"
  }
}


resource "aws_eip" "nat_instance" {
  for_each = aws_instance.nat_instance
  domain   = "vpc"
  instance = each.value.id

  depends_on = [aws_internet_gateway.agents_igw]

  tags = {
    Name = "${var.project_name}-nat-instance-eip-${each.key}"
  }
}

// NAT Instance Patching

resource "aws_ssm_association" "nat_patching" {
  name             = "AWS-RunPatchBaseline"
  association_name = "${var.project_name}-nat-patching"

  parameters = {
    Operation    = "Install"
    RebootOption = "RebootIfNeeded"
  }

  targets {
    key    = "InstanceIds"
    values = [for instance in aws_instance.nat_instance : instance.id]
  }

  schedule_expression         = "cron(0 3 ? * SUN *)"
  apply_only_at_cron_interval = true

  // One zone at a time, so a failed patch run never takes down both egress paths
  max_concurrency = "1"
  max_errors      = "0"
}
