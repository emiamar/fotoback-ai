# fotoback-ai

Containerised Python batch job for **AWS ECS Fargate**.  
Reads baby photos from an S3 folder, analyses them in bulk with **Amazon Nova Lite** via AWS Bedrock, and writes structured growth-milestone JSON back to S3 (also streamed to stdout → CloudWatch Logs).

Adapted from [`fotoback-agent/fotoback/agent.py`](../fotoback-agent/fotoback/agent.py) — same prompt, same JSON schema, same function signature. Ollama replaced with Bedrock; local filesystem replaced with S3.

---

## Why Amazon Nova Lite?

| Model | Per image | Notes |
|-------|-----------|-------|
| **Nova Lite** ✅ | **$0.00003** | Cheapest vision model on Bedrock, 25 images/call, IAM auth |
| Nova Pro | $0.0008 | 27× more expensive |
| Claude 3 Haiku | ~$0.0005+ | More expensive, 20 images/call |

No API key is needed — auth is the ECS task IAM role (same credential chain as S3).

---

## Project structure

```
fotoback-ai/
├── app/
│   ├── __init__.py
│   ├── agent.py      # scan_and_summarize_folder() — core analysis logic
│   └── main.py       # entry point: reads env vars, calls agent, writes to S3
├── Dockerfile        # two-stage Python 3.12-slim build
├── requirements.txt  # boto3 only
├── .env.example
└── README.md
```

---

## Bulk processing

Instead of one Bedrock API call per image, up to **25 images are batched per call**:

```
60 photos  →  3 Bedrock calls (25 + 25 + 10)
              vs 60 calls with a per-image loop
```

---

## Local development

```bash
cp .env.example .env
# Fill in S3_BUCKET and S3_FOLDER_PATH
# Ensure ~/.aws/credentials has valid credentials for S3 + Bedrock

docker build -t fotoback-ai .
docker run --env-file .env \
  -v ~/.aws:/home/appuser/.aws:ro \
  fotoback-ai
```

---

## Build and push to ECR

```bash
AWS_ACCOUNT=<your-account-id>
AWS_REGION=us-east-1
ECR_REPO=$AWS_ACCOUNT.dkr.ecr.$AWS_REGION.amazonaws.com/fotoback/ai

# Authenticate Docker to ECR
aws ecr get-login-password --region $AWS_REGION \
  | docker login --username AWS --password-stdin $ECR_REPO

# Build for Linux/ARM64 (matches Fargate ARM64 runtime_platform)
docker buildx build --platform linux/arm64 -t $ECR_REPO:latest --push .
```

---

## Trigger as a one-shot ECS Fargate task

The S3 folder path is passed on **every invocation** via `--overrides` — no task definition update needed per user or per run.

```bash
aws ecs run-task \
  --cluster fotoback-cluster \
  --task-definition fotoback-ai-task \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={
      subnets=[subnet-xxxxxxxx],
      securityGroups=[sg-xxxxxxxx],
      assignPublicIp=ENABLED
    }" \
  --overrides '{
      "containerOverrides": [{
        "name": "fotoback-ai",
        "environment": [
          {"name": "S3_BUCKET",      "value": "fotoback-backups3"},
          {"name": "S3_FOLDER_PATH", "value": "user-uuid/photos/"},
          {"name": "AWS_REGION",     "value": "us-east-1"}
        ]
      }]
    }'
```

### Cross-region (cluster in ap-south-1)

If your ECS cluster is in `ap-south-1`, set `AWS_REGION=us-east-1` for Bedrock and use the cross-region inference profile:

```bash
{"name": "AWS_REGION",        "value": "us-east-1"},
{"name": "BEDROCK_MODEL_ID",  "value": "us.amazon.nova-lite-v1:0"}
```

---

## IAM policy for the ECS task role

```json
[
  {
    "Effect": "Allow",
    "Action": ["s3:ListBucket", "s3:GetObject", "s3:PutObject"],
    "Resource": [
      "arn:aws:s3:::fotoback-backups3",
      "arn:aws:s3:::fotoback-backups3/*"
    ]
  },
  {
    "Effect": "Allow",
    "Action": ["bedrock:InvokeModel"],
    "Resource": "arn:aws:bedrock:*::foundation-model/amazon.nova-lite-v1:0"
  }
]
```

---

## Output format

Written to `s3://<S3_BUCKET>/<S3_FOLDER_PATH>/analysis_results.json` and printed to stdout:

```json
{
  "folder": "user-uuid/photos/",
  "s3_uri": "s3://fotoback-backups3/user-uuid/photos/",
  "total_images": 3,
  "successful_analyses": 3,
  "analyses": [
    {
      "file_name": "img001.jpg",
      "growth_stage": "infant",
      "growth_milestone": "sitting",
      "estimated_age": "6-8 months",
      "notes": "Baby seated on a play mat, appears happy."
    },
    {
      "file_name": "img002.jpg",
      "growth_stage": "toddler",
      "growth_milestone": "walking",
      "estimated_age": "13-15 months",
      "notes": "Taking first steps near a couch."
    }
  ]
}
```
