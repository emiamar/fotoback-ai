output "ecr_repository_url" {
  description = "ECR repository URL — use this when tagging and pushing the Docker image"
  value       = aws_ecr_repository.fotoback_ai.repository_url
}

output "ecr_login_command" {
  description = "Command to authenticate Docker with ECR"
  value       = "aws ecr get-login-password --region ${var.aws_region} | docker login --username AWS --password-stdin ${aws_ecr_repository.fotoback_ai.repository_url}"
}

output "docker_build_push_commands" {
  description = "Commands to build and push the container image (ARM64 for Fargate)"
  value       = <<-EOT
    docker buildx build --platform linux/arm64 \
      -t ${aws_ecr_repository.fotoback_ai.repository_url}:latest \
      --push \
      ../../
  EOT
}

output "cluster_name" {
  description = "ECS cluster name"
  value       = aws_ecs_cluster.this.name
}

output "task_definition_arn" {
  description = "Latest task definition ARN"
  value       = aws_ecs_task_definition.fotoback_ai.arn
}

output "cloudwatch_log_group" {
  description = "CloudWatch log group for task output"
  value       = aws_cloudwatch_log_group.fotoback_ai.name
}

output "default_vpc_id" {
  description = "Default VPC being used"
  value       = data.aws_vpc.default.id
}

output "default_subnet_ids" {
  description = "Default subnets available for run-task"
  value       = data.aws_subnets.default.ids
}

output "run_task_command" {
  description = "Example aws ecs run-task command — replace S3_FOLDER_PATH with the actual user folder"
  value       = <<-EOT
    aws ecs run-task \
      --cluster ${aws_ecs_cluster.this.name} \
      --task-definition ${aws_ecs_task_definition.fotoback_ai.family} \
      --launch-type FARGATE \
      --region ${var.aws_region} \
      --network-configuration "awsvpcConfiguration={subnets=[${join(",", data.aws_subnets.default.ids)}],securityGroups=[${aws_security_group.task_sg.id}],assignPublicIp=ENABLED}" \
      --overrides '{
        "containerOverrides": [{
          "name": "fotoback-ai",
          "environment": [
            {"name": "S3_BUCKET",      "value": "${var.s3_bucket_name}"},
            {"name": "S3_FOLDER_PATH", "value": "<user-uuid>/photos/"}
          ]
        }]
      }'
  EOT
}
