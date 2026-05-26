variable "aws_region" {
  description = "AWS region for ECS, ECR, S3, and CloudWatch"
  type        = string
  default     = "ap-south-1"
}

variable "bedrock_region" {
  description = <<-EOT
    AWS region used by the container to call Bedrock (amazon.nova-lite-v1:0).
    Nova Lite is available in us-east-1, us-west-2, eu-west-1.
    If aws_region is one of those, set this to the same value.
    For ap-south-1 deployments keep this as us-east-1 and the container will
    make cross-region Bedrock calls automatically.
  EOT
  type        = string
  default     = "us-east-1"
}

variable "bedrock_model_id" {
  description = "Bedrock model ID for image analysis. Use 'us.amazon.nova-lite-v1:0' for cross-region inference."
  type        = string
  default     = "us.amazon.nova-lite-v1:0"
}

variable "cluster_name" {
  description = "ECS cluster name for the fotoback-ai batch job"
  type        = string
  default     = "fotoback-ai-cluster"
}

variable "s3_bucket_name" {
  description = "S3 bucket containing user photo folders"
  type        = string
  default     = "fotoback-backups3"
}

variable "ecr_repo_name" {
  description = "ECR repository name for the fotoback-ai container image"
  type        = string
  default     = "fotoback/ai"
}

variable "container_cpu" {
  description = "Fargate task CPU units (256 = 0.25 vCPU). 512 recommended for image processing."
  type        = number
  default     = 512
}

variable "container_memory" {
  description = "Fargate task memory in MB. 1024 recommended for in-memory image batches."
  type        = number
  default     = 1024
}

variable "log_retention_days" {
  description = "CloudWatch log group retention in days"
  type        = number
  default     = 14
}
