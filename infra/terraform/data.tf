# ---------------------------------------------------------------------------
# Default VPC and its subnets — no custom networking required
# ---------------------------------------------------------------------------

data "aws_vpc" "default" {
  default = true
}

# All subnets that belong to the default VPC (these are public by default)
data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
}

# Current AWS account ID — used in IAM ARNs
data "aws_caller_identity" "current" {}

# ECS task assume-role policy document (shared by execution and task roles)
data "aws_iam_policy_document" "ecs_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}
