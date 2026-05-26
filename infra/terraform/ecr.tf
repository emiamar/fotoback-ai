# ---------------------------------------------------------------------------
# ECR repository for the fotoback-ai container image
# ---------------------------------------------------------------------------

resource "aws_ecr_repository" "fotoback_ai" {
  name                 = var.ecr_repo_name
  image_tag_mutability = "MUTABLE" # allows re-pushing :latest during development

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = {
    Project = "fotoback-ai"
  }
}

# Keep only the 5 most recent images to avoid runaway storage costs
resource "aws_ecr_lifecycle_policy" "fotoback_ai" {
  repository = aws_ecr_repository.fotoback_ai.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep last 5 images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 5
        }
        action = { type = "expire" }
      }
    ]
  })
}
