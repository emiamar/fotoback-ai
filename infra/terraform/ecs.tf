# ---------------------------------------------------------------------------
# ECS — dedicated cluster + task definition for the fotoback-ai batch job
# No ECS Service is created: this is a one-shot task invoked via run-task.
# ---------------------------------------------------------------------------

# ── ECS Cluster ────────────────────────────────────────────────────────────

resource "aws_ecs_cluster" "this" {
  name = var.cluster_name

  tags = { Project = "fotoback-ai" }
}

# ── CloudWatch Log Group ───────────────────────────────────────────────────

resource "aws_cloudwatch_log_group" "fotoback_ai" {
  name              = "/ecs/${var.cluster_name}"
  retention_in_days = var.log_retention_days

  tags = { Project = "fotoback-ai" }
}

# ── Security Group ─────────────────────────────────────────────────────────
# Batch job — no inbound ports needed.
# Outbound-only: HTTPS (443) to reach S3, Bedrock, and ECR APIs.

resource "aws_security_group" "task_sg" {
  name        = "fotoback-ai-task-sg"
  description = "Outbound-only SG for fotoback-ai Fargate batch task"
  vpc_id      = data.aws_vpc.default.id

  egress {
    description = "Allow all outbound (S3, Gemini API, ECR, CloudWatch)"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Project = "fotoback-ai" }
}

# ── Task Definition ────────────────────────────────────────────────────────

resource "aws_ecs_task_definition" "fotoback_ai" {
  family                   = "fotoback-ai-task"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = tostring(var.container_cpu)
  memory                   = tostring(var.container_memory)
  execution_role_arn       = aws_iam_role.execution_role.arn
  task_role_arn            = aws_iam_role.task_role.arn

  # Match Dockerfile build target (linux/arm64) — same as fotoback-backend
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([
    {
      name      = "fotoback-ai"
      image     = "${aws_ecr_repository.fotoback_ai.repository_url}:latest"
      essential = true

      # Default env vars baked into the task definition.
      # S3_BUCKET and S3_FOLDER_PATH are intentionally left empty here —
      # they are supplied per-invocation via --overrides at run-task time.
      environment = [
        { name = "AWS_REGION",            value = var.aws_region },
        { name = "GEMINI_MODEL_ID",       value = var.gemini_model_id },
        { name = "GOOGLE_CLOUD_PROJECT",  value = var.google_cloud_project },
        { name = "GOOGLE_CLOUD_LOCATION", value = var.google_cloud_location },
        { name = "S3_BUCKET",             value = var.s3_bucket_name },
        { name = "S3_FOLDER_PATH",        value = "" }
      ]

      # GCP service account JSON injected from SSM at task start
      secrets = [
        { name = "GOOGLE_APPLICATION_CREDENTIALS_JSON", valueFrom = "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${var.sa_key_ssm_path}" }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.fotoback_ai.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "fotoback-ai"
        }
      }
    }
  ])

  tags = { Project = "fotoback-ai" }
}
