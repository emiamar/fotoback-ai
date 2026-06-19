"""
Entry point for the fotoback-ai ECS Fargate batch job.

The S3 folder path is supplied on every invocation via ECS task --overrides,
so a single container image + task definition handles any user's photo folder.

Environment variables (set via --overrides at `aws ecs run-task` time):
  Required:
    S3_BUCKET        — S3 bucket name (e.g. "fotoback-backups3")
    S3_FOLDER_PATH   — Folder prefix   (e.g. "user-uuid/photos/")

  Optional:
    AWS_REGION       — AWS region for both S3 and Bedrock (default: us-east-1)
                       Must be a region where amazon.nova-lite-v1:0 is available.
                       Use "us-east-1" or "us-west-2".
                       For ap-south-1 deployments, set BEDROCK_MODEL_ID to the
                       cross-region profile "us.amazon.nova-lite-v1:0".
    BEDROCK_MODEL_ID — Override the Bedrock model ID
                       (default: amazon.nova-lite-v1:0)
    OUTPUT_S3_KEY    — Override the output object key
                       (default: <S3_FOLDER_PATH>/analysis_results.json)

Auth: No API keys needed — Bedrock and S3 auth via ECS task IAM role.
"""

import json
import logging
import os
import sys

import boto3
from botocore.config import Config

from app.agent import scan_and_summarize_folder

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


def _upload_results(bucket: str, key: str, json_str: str, aws_region: str) -> None:
    """Write the analysis JSON string back to S3."""
    cfg = Config(signature_version="s3v4")
    s3 = boto3.client("s3", region_name=aws_region, config=cfg)
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=json_str.encode("utf-8"),
        ContentType="application/json",
    )
    logger.info("Results uploaded to s3://%s/%s", bucket, key)


def run() -> int:
    """
    Main batch loop.

    Returns:
        0 on success (even if some individual images failed — those are recorded
          in the output JSON with an "error" field).
        1 on fatal configuration error (missing required env vars, S3 list
          failure, etc.).
    """
    bucket = os.environ.get("S3_BUCKET", "").strip()
    folder_path = os.environ.get("S3_FOLDER_PATH", "").strip()
    aws_region = os.environ.get("AWS_REGION", "us-east-1").strip()

    # ---- Validate required env vars ----
    missing = [name for name, val in [("S3_BUCKET", bucket), ("S3_FOLDER_PATH", folder_path)] if not val]
    if missing:
        logger.error("Missing required environment variable(s): %s", ", ".join(missing))
        return 1

    # ---- Determine output key ----
    default_output_key = folder_path.rstrip("/") + "/analysis_results.json"
    output_key = (os.environ.get("OUTPUT_S3_KEY", "").strip() or default_output_key)

    # Build the S3 URI that agent.scan_and_summarize_folder() accepts
    s3_uri = f"s3://{bucket}/{folder_path.rstrip('/')}/"

    logger.info(
        "Starting fotoback-ai | input=%s | output=s3://%s/%s | region=%s",
        s3_uri, bucket, output_key, aws_region,
    )

    # ---- Run analysis ----
    # scan_and_summarize_folder returns a multi-line string (same format as
    # the original fotoback-agent tool — preserved for compatibility).
    batch_summary = scan_and_summarize_folder(s3_uri)

    # ---- Parse individual results out of the batch summary string ----
    # Each block looks like:
    #   File: img001.jpg
    #   Description: {"file_name": ..., "growth_stage": ..., ...}
    #   ---
    analyses = []
    for block in batch_summary.split("\n---"):
        block = block.strip()
        if not block:
            continue
        lines = block.splitlines()
        # Extract JSON from the "Description: ..." line
        description_line = next((l for l in lines if l.startswith("Description:")), None)
        if description_line:
            json_str_part = description_line[len("Description:"):].strip()
            try:
                analyses.append(json.loads(json_str_part))
            except json.JSONDecodeError:
                # Store raw text if parse fails
                file_line = next((l for l in lines if l.startswith("File:")), "")
                analyses.append({
                    "file_name": file_line.replace("File:", "").strip(),
                    "raw": json_str_part,
                })

    # Sort chronologically so milestone_highlight reflects true first occurrence
    def _sort_key(a):
        d = a.get("photo_date") or ""
        return d

    analyses.sort(key=_sort_key)

    # Flag the first time each milestone appears in the timeline
    seen_milestones: set[str] = set()
    for a in analyses:
        milestone = a.get("growth_milestone", "unknown")
        if milestone and milestone != "unknown":
            if milestone not in seen_milestones:
                a["milestone_highlight"] = True
                seen_milestones.add(milestone)
            else:
                a["milestone_highlight"] = False
        else:
            a["milestone_highlight"] = False

    # Flag the first time each growth stage appears in the timeline
    seen_stages: set[str] = set()
    for a in analyses:
        stage = a.get("growth_stage", "unknown")
        if stage and stage != "unknown":
            if stage not in seen_stages:
                a["stage_highlight"] = True
                seen_stages.add(stage)
            else:
                a["stage_highlight"] = False
        else:
            a["stage_highlight"] = False

    results = {
        "folder": folder_path,
        "s3_uri": s3_uri,
        "total_images": len(analyses),
        "successful_analyses": sum(1 for a in analyses if "error" not in a),
        "analyses": analyses,
    }
    results_json = json.dumps(results, indent=2, ensure_ascii=False)

    # ---- Print to stdout → CloudWatch Logs ----
    print("\n=== ANALYSIS RESULTS ===")
    print(results_json)
    print("========================\n")

    # ---- Write back to S3 ----
    try:
        _upload_results(bucket, output_key, results_json, aws_region)
    except Exception as exc:
        # Not fatal — results are already in CloudWatch Logs
        logger.error("Failed to upload results to S3 (available in stdout above): %s", exc)

    logger.info(
        "Done. %d/%d images analysed successfully.",
        results["successful_analyses"],
        results["total_images"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(run())
