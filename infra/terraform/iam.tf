# ---------------------------------------------------------------------------
# IAM — follows the same pattern as fotoback-backend/infra/terraform/iam.tf
# ---------------------------------------------------------------------------

# ── Task Execution Role ────────────────────────────────────────────────────
# Used by ECS itself to pull the image from ECR and write logs to CloudWatch.

resource "aws_iam_role" "execution_role" {
  name               = "fotoback-ai-execution-role-${var.cluster_name}"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume_role.json

  tags = { Project = "fotoback-ai" }
}

# Standard ECS execution permissions (ECR pull + CloudWatch logs)
resource "aws_iam_role_policy_attachment" "execution_managed" {
  role       = aws_iam_role.execution_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# ── Task Role ──────────────────────────────────────────────────────────────
# Used by the application code running inside the container.
# Needs: S3 (read photos, write results) + Secrets Manager (GEMINI_API_KEY).

resource "aws_iam_role" "task_role" {
  name               = "fotoback-ai-task-role-${var.cluster_name}"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume_role.json

  tags = { Project = "fotoback-ai" }
}

# S3 — list folder, read photos, write analysis_results.json
resource "aws_iam_policy" "s3_access" {
  name        = "fotoback-ai-s3-${var.cluster_name}"
  description = "Allow fotoback-ai task to read photos and write results to S3"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:ListBucket",
          "s3:GetObject",
          "s3:PutObject"
        ]
        Resource = [
          "arn:aws:s3:::${var.s3_bucket_name}",
          "arn:aws:s3:::${var.s3_bucket_name}/*"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "task_s3" {
  role       = aws_iam_role.task_role.name
  policy_arn = aws_iam_policy.s3_access.arn
}

# SSM — execution role reads GEMINI_API_KEY at task start and injects it into the container.
# AmazonECSTaskExecutionRolePolicy doesn't include SSM by default, so we attach a scoped policy.
resource "aws_iam_policy" "ssm_access" {
  name        = "fotoback-ai-ssm-${var.cluster_name}"
  description = "Allow fotoback-ai execution role to read Gemini API key from SSM"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameters"]
        Resource = ["arn:aws:ssm:${var.aws_region}:*:parameter${var.gemini_api_key_ssm_path}"]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "execution_ssm" {
  role       = aws_iam_role.execution_role.name
  policy_arn = aws_iam_policy.ssm_access.arn
}
