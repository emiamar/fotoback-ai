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
# Needs: S3 (read photos, write results) + Bedrock (invoke Nova Lite).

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

# Bedrock — invoke Nova Lite for bulk image analysis
# Both the direct model ARN and the cross-region inference profile are included
# so the task works regardless of whether bedrock_model_id is set to the plain
# or "us." cross-region variant.
resource "aws_iam_policy" "bedrock_access" {
  name        = "fotoback-ai-bedrock-${var.cluster_name}"
  description = "Allow fotoback-ai task to invoke Amazon Nova Lite via Bedrock"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["bedrock:InvokeModel"]
        Resource = [
          "arn:aws:bedrock:*::foundation-model/amazon.nova-lite-v1:0",
          "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/us.amazon.nova-lite-v1:0"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "task_bedrock" {
  role       = aws_iam_role.task_role.name
  policy_arn = aws_iam_policy.bedrock_access.arn
}
