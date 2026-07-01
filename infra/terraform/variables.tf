variable "aws_region" {
  description = "AWS region for ECS, ECR, S3, and CloudWatch"
  type        = string
  default     = "ap-south-1"
}

variable "gemini_model_id" {
  description = "Gemini model ID for image analysis."
  type        = string
  default     = "gemini-2.5-flash"
}

variable "sa_key_ssm_path" {
  description = "SSM Parameter Store path for the GCP service account JSON key (SecureString)."
  type        = string
  default     = "/fotoback/baby-analysis-sa-key"
}

variable "google_cloud_project" {
  description = "GCP project ID where Vertex AI (Gemini) is enabled."
  type        = string
  default     = "fotoback"
}

variable "google_cloud_location" {
  description = "GCP region for Vertex AI inference."
  type        = string
  default     = "us-central1"
}

variable "cluster_name" {
  description = "ECS cluster name for the fotoback-ai batch job"
  type        = string
  default     = "fotoback-ai-cluster"
}

variable "s3_bucket_name" {
  description = "S3 bucket containing user photo folders (baked in as the task definition's default S3_BUCKET env var)"
  type        = string
  default     = "fotoback-backups3"
}

variable "s3_bucket_names" {
  description = "All S3 buckets the task role may read/write — one per environment (dev, stage, ...). Every run-task invocation overrides S3_BUCKET at call time, so the IAM policy must allow all of them up front."
  type        = list(string)
  default     = []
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
