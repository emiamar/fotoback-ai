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
│   ├── agent.py      # scan_and_summarize_folder()/scan_and_summarize_manifest() — core analysis logic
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

## E2E encryption compatibility

Photos in the main bucket may be client-side E2E encrypted (see
`docs/timeline-sequence-e2e-proposal.md` in `fotoback-backend`). This
container **can never decrypt anything itself** — the decryption key never
leaves the iOS Keychain — so its contract is always: *feed it plaintext
bytes*. Decryption (or a fresh on-device export) happens upstream, client-side,
before anything reaches this container.

Two ways to feed it plaintext, selected by which env vars are set:

1. **Folder-listing mode** (default, backward compatible) — `S3_BUCKET` +
   `S3_FOLDER_PATH`, exactly as above. Fine for a non-E2E bucket or local dev.
2. **Manifest mode** (E2E flow) — `S3_BUCKET` + `S3_MANIFEST_KEY` instead of
   `S3_FOLDER_PATH`. The client decrypts (or freshly exports) each photo and
   relays it to a short-lived tmp bucket; the backend's TRIGGER endpoint
   writes a manifest (`{"items": [{"tmp_key", "file_name", "photo_date"}, ...]}`)
   listing exactly which tmp objects to read — mirroring the wardrobe
   pipeline's `S3_MANIFEST_KEY` convention.

Additional env vars for manifest mode (and general E2E support):

| Var | Required | Meaning |
|-----|----------|---------|
| `S3_MANIFEST_KEY` | manifest mode | Manifest object key inside `S3_BUCKET` |
| `OUTPUT_S3_KEY` | **yes, in manifest mode** | No `S3_FOLDER_PATH` to derive a default from |
| `RESULTS_BUCKET` | no (default: `S3_BUCKET`) | Where `analysis_results.json` is read/written — set to the **persistent main bucket** when `S3_BUCKET` is an ephemeral tmp bucket |
| `SKIP_RESIZE` | no | `1`/`true` to skip server-side resizing when the caller already sized the image appropriately |
| `TMP_CLEANUP` | no | `1`/`true` to delete the manifest's `tmp_key` objects + the manifest itself from `S3_BUCKET` after a successful upload (manifest mode only; the tmp bucket's own lifecycle-expiry rule is the safety net either way) |

Because a manifest-mode run may cover only a subset of a user's photos (an
incremental/skip-list run), this container merges its new results into any
previously-written `analysis_results.json` (read from `RESULTS_BUCKET`)
**before** recomputing `milestone_highlight`/`stage_highlight` — those flags
depend on true first-occurrence across the *whole* timeline, not just the
current run's batch.

Example manifest-mode invocation:

```bash
--overrides '{
    "containerOverrides": [{
      "name": "fotoback-ai",
      "environment": [
        {"name": "S3_BUCKET",        "value": "fotoback-timeline-tmp-dev"},
        {"name": "S3_MANIFEST_KEY",  "value": "tmp/<user-uuid>/<run-id>/manifest.json"},
        {"name": "RESULTS_BUCKET",   "value": "fotoback-backups3"},
        {"name": "OUTPUT_S3_KEY",    "value": "thumbnail/<user-uuid>/analysis_results.json"},
        {"name": "TMP_CLEANUP",      "value": "1"},
        {"name": "AWS_REGION",       "value": "us-east-1"}
      ]
    }]
  }'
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

For manifest mode, the ECS task role also needs `s3:GetObject`/`s3:ListBucket`
(and, if `TMP_CLEANUP=1`, `s3:DeleteObject`) on the tmp bucket. That grant is
managed from `fotoback-backend`'s own terraform (`infra/terraform-timeline-tmp/`,
mirroring `infra/terraform-wardrobe-tmp/`), which looks up this role by name
and attaches a scoped policy — no terraform changes are needed in this repo.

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
