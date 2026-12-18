"""
Entry point for the fotoback-ai ECS Fargate batch job.

Two input modes, selected by which env vars are set:

  1. Folder-listing mode (legacy / local-dev / any non-E2E bucket):
     S3_BUCKET + S3_FOLDER_PATH — lists and reads the given S3 prefix
     directly.

  2. Manifest mode (E2E-encryption-compatible flow — see
     docs/timeline-sequence-e2e-proposal.md in fotoback-backend): this
     container can never decrypt anything itself, so under E2E encryption
     the client decrypts (or freshly generates) plaintext images and
     relays them to a short-lived tmp bucket; the backend's TRIGGER
     endpoint writes a manifest listing exactly which tmp objects to read.
     S3_BUCKET + S3_MANIFEST_KEY — reads that manifest instead of listing
     a folder. Mirrors the wardrobe pipeline's S3_MANIFEST_KEY convention.

Environment variables (set via --overrides at `aws ecs run-task` time):
  Required:
    S3_BUCKET        — S3 bucket name to read input images from (e.g.
                       "fotoback-backups3" in folder mode, or the tmp
                       bucket in manifest mode)
    S3_FOLDER_PATH   — Folder prefix (folder-listing mode only)
    S3_MANIFEST_KEY  — Manifest object key (manifest mode only)
    OUTPUT_S3_KEY    — Required in manifest mode (no folder_path to derive
                       a default from). Optional override in folder mode
                       (default: <S3_FOLDER_PATH>/analysis_results.json).

  Optional:
    RESULTS_BUCKET   — Bucket to read/write analysis_results.json from/to
                       (default: S3_BUCKET). Set this to the persistent
                       main bucket when S3_BUCKET points at an ephemeral
                       tmp bucket, so results never land in a bucket with
                       a lifecycle-expiry rule.
    SKIP_RESIZE      — "1"/"true" to skip the server-side _resize_image()
                       step, for inputs the caller guarantees are already
                       sized appropriately (e.g. client-prepared E2E
                       uploads).
    TMP_CLEANUP      — "1"/"true" to delete the manifest's tmp_key objects
                       and the manifest itself from S3_BUCKET after a
                       successful results upload (manifest mode only). The
                       tmp bucket's own lifecycle rule remains the safety
                       net either way.
    AWS_REGION       — AWS region of the tmp bucket (S3_BUCKET in manifest
                       mode) and for Gemini/Vertex AI calls (default: us-east-1).
    MAIN_BUCKET_REGION — Region of the user's main bucket: RESULTS_BUCKET,
                       and S3_BUCKET in folder mode. Users' main buckets are
                       regional (ap-south-1 / us-east-1 / eu-west-1), so this
                       can differ from AWS_REGION. Defaults to AWS_REGION.
    GEMINI_MODEL_ID  — Override the Gemini model ID (default: gemini-2.5-flash)
    FOTOBACK_BACKEND_URL, FOTOBACK_INTERNAL_SECRET
                     — Enable reporting per-photo child verdicts back to the
                       backend (POST /api/ai/internal/child-status/, HMAC
                       signed) so photos containing no child are never
                       offered for analysis again. Both must be set;
                       omitting them simply skips reporting, which is why
                       local runs need no extra configuration. Best-effort:
                       results are already durable in S3 before this fires,
                       so a failure logs and the task still exits 0.

Auth: No API keys needed — S3/Vertex AI auth via ECS task IAM role.
"""

import hashlib
import hmac
import json
import logging
import os
import sys

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import ClientError

from app.agent import (
    _build_s3_client,
    _download_manifest,
    main_bucket_region,
    scan_and_summarize_folder,
    scan_and_summarize_manifest,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


def _upload_results(bucket: str, key: str, json_str: str, aws_region: str) -> None:
    """Write the analysis JSON string back to S3."""
    s3 = _build_s3_client(aws_region)
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=json_str.encode("utf-8"),
        ContentType="application/json",
    )
    logger.info("Results uploaded to s3://%s/%s", bucket, key)


def _download_existing_results(bucket: str, key: str, aws_region: str) -> list[dict]:
    """
    Fetch a previously-written analysis_results.json's `analyses` list, or
    [] if none exists yet (first run) or it can't be read. Used to merge
    incremental (manifest-mode) runs into the full timeline history so
    milestone_highlight/stage_highlight still reflect true first-occurrence
    across every photo ever analysed, not just this run's batch.
    """
    s3 = _build_s3_client(aws_region)
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
        existing = json.loads(obj["Body"].read().decode("utf-8"))
        return existing.get("analyses", [])
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
            logger.info("No existing results at s3://%s/%s — first run", bucket, key)
        else:
            logger.warning("Could not fetch existing results s3://%s/%s: %s", bucket, key, exc)
        return []
    except Exception as exc:
        logger.warning("Could not parse existing results s3://%s/%s: %s", bucket, key, exc)
        return []


def _post_child_status(
    user_uuid: str,
    records: list[dict],
    backend_url: str,
    internal_secret: str,
) -> bool:
    """
    POST per-photo child verdicts to /api/ai/internal/child-status/ with an
    HMAC-SHA256 signature, so the backend can stop offering those photos for
    analysis. Signature scheme matches verify_hmac_signature in
    fotoback-backend/fotoback/hmac_utils.py — hex HMAC over the raw body.

    Serialise once and pass `data=body_bytes` (never `json=payload`): the
    signed bytes must be byte-identical to what Django reads back as
    request.body, and letting requests re-serialise would break that.

    Returns True on success. Failure is NOT fatal to the task: by the time
    this runs the results are already durable in S3, so the only cost of a
    dropped call is that those photos get re-analysed on the next run — which
    is exactly why the backend keeps its analysis_results.json skip-list as
    well.
    """
    url = backend_url.rstrip("/") + "/api/ai/internal/child-status/"
    payload = {"user_uuid": user_uuid, "records": records}
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    signature = hmac.new(
        internal_secret.encode("utf-8"),
        body_bytes,
        hashlib.sha256,
    ).hexdigest()

    try:
        resp = requests.post(
            url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Fotoback-Signature": signature,
            },
            timeout=30,
        )
        if resp.ok:
            logger.info("Child-status sync succeeded: %s", resp.text[:300])
            return True
        logger.error("Child-status sync failed %d: %s", resp.status_code, resp.text[:500])
        return False
    except Exception as exc:
        logger.error("Child-status sync request error: %s", exc)
        return False


def _build_child_status_records(
    run_analyses: list[dict],
    manifest_items: list[dict],
) -> list[dict]:
    """Map this run's results onto {backup_id, status} verdicts.

    Only photos Gemini actually reached a conclusion about are reported:

      * growth_stage == "no_child"  -> no_child
      * any other successful entry  -> has_child
      * entry carrying an `error`   -> reported as nothing, so the row stays
        "pending" server-side and is retried on the next run
      * in the manifest but with no entry at all (e.g. the tmp object failed
        to download) -> also nothing. This is why agent.py emits no_child
        rather than dropping it: without that, "no entry" would be ambiguous
        between "no child" and "never analysed", and guessing wrong would
        permanently exclude a real baby photo from the timeline.

    Entries from previous runs are not in `run_analyses`, so already-reported
    photos are never re-sent.
    """
    backup_id_by_name = {
        item["file_name"]: item["backup_id"]
        for item in manifest_items
        if item.get("file_name") and item.get("backup_id") is not None
    }
    if not backup_id_by_name:
        # Manifest predates backup_id (older backend) — nothing to map onto.
        return []

    records = []
    for analysis in run_analyses:
        name = analysis.get("file_name")
        backup_id = backup_id_by_name.get(name)
        if backup_id is None or analysis.get("error"):
            continue
        status = "no_child" if analysis.get("growth_stage") == "no_child" else "has_child"
        records.append({"backup_id": backup_id, "status": status})
    return records


def _cleanup_tmp_manifest(bucket: str, manifest_key: str, aws_region: str) -> None:
    """Delete the manifest's tmp_key objects + the manifest itself (best-effort)."""
    cfg = Config(signature_version="s3v4")
    s3 = boto3.client("s3", region_name=aws_region, config=cfg)
    try:
        items = _download_manifest(bucket, manifest_key, aws_region)
    except Exception as exc:
        logger.warning("TMP_CLEANUP: could not re-read manifest to clean up: %s", exc)
        return

    keys_to_delete = [{"Key": item["tmp_key"]} for item in items if item.get("tmp_key")]
    keys_to_delete.append({"Key": manifest_key})

    try:
        s3.delete_objects(Bucket=bucket, Delete={"Objects": keys_to_delete})
        logger.info("TMP_CLEANUP: deleted %d object(s) from s3://%s", len(keys_to_delete), bucket)
    except Exception as exc:
        logger.warning("TMP_CLEANUP: failed to delete tmp objects: %s", exc)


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
    manifest_key = os.environ.get("S3_MANIFEST_KEY", "").strip()
    aws_region = os.environ.get("AWS_REGION", "us-east-1").strip()
    results_bucket = os.environ.get("RESULTS_BUCKET", "").strip() or bucket
    # RESULTS_BUCKET is the user's main bucket, which may be in another
    # region than the tmp bucket / task (AWS_REGION).
    main_region = main_bucket_region()
    output_key_override = os.environ.get("OUTPUT_S3_KEY", "").strip()
    tmp_cleanup = os.environ.get("TMP_CLEANUP", "").strip().lower() in ("1", "true", "yes")
    # Both optional: absent means "skip child-status reporting", so local and
    # legacy runs behave exactly as before.
    backend_url = os.environ.get("FOTOBACK_BACKEND_URL", "").strip()
    internal_secret = os.environ.get("FOTOBACK_INTERNAL_SECRET", "").strip()

    # ---- Validate required env vars ----
    missing = [name for name, val in [("S3_BUCKET", bucket)] if not val]
    if not manifest_key and not folder_path:
        missing.append("S3_FOLDER_PATH (or S3_MANIFEST_KEY)")
    if manifest_key and not output_key_override:
        missing.append("OUTPUT_S3_KEY (required when S3_MANIFEST_KEY is set)")
    if missing:
        logger.error("Missing required environment variable(s): %s", ", ".join(missing))
        return 1

    # ---- Determine output key + run analysis ----
    if manifest_key:
        output_key = output_key_override
        s3_uri = f"s3://{bucket}/{manifest_key}"
        logger.info(
            "Starting fotoback-ai (manifest mode) | manifest=%s | output=s3://%s/%s | region=%s",
            s3_uri, results_bucket, output_key, aws_region,
        )
        # scan_and_summarize_manifest returns the same multi-line summary
        # format as scan_and_summarize_folder — preserved for compatibility.
        batch_summary = scan_and_summarize_manifest(bucket, manifest_key)
    else:
        default_output_key = folder_path.rstrip("/") + "/analysis_results.json"
        output_key = output_key_override or default_output_key
        s3_uri = f"s3://{bucket}/{folder_path.rstrip('/')}/"
        logger.info(
            "Starting fotoback-ai | input=%s | output=s3://%s/%s | region=%s",
            s3_uri, results_bucket, output_key, aws_region,
        )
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

    # ---- Split off this run's no_child results ----
    # agent.py emits these so the verdict can be reported back to the backend
    # (see _build_child_status_records), but they are deliberately kept out of
    # analysis_results.json: that file drives the timeline UI, and an entry
    # for a photo with no child in it has nothing to show.
    run_analyses = analyses
    analyses = [a for a in run_analyses if a.get("growth_stage") != "no_child"]
    no_child_count = len(run_analyses) - len(analyses)
    if no_child_count:
        logger.info("%d photo(s) contained no child — excluded from results", no_child_count)

    # ---- Merge with any previously-persisted results ----
    # A no-op on a full folder-listing rescan (nothing new to merge beyond
    # what's already in `analyses`); required in manifest mode, where a run
    # may cover only a subset of photos, so highlight computation below
    # still sees the full history, not just this run's batch.
    existing_analyses = _download_existing_results(results_bucket, output_key, main_region)
    merged_by_name = {a["file_name"]: a for a in existing_analyses if a.get("file_name")}
    for a in analyses:
        name = a.get("file_name")
        if name:
            merged_by_name[name] = a
    analyses = list(merged_by_name.values())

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
        "folder": folder_path or manifest_key,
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

    # ---- Write back to S3 (always the persistent RESULTS_BUCKET) ----
    upload_succeeded = False
    try:
        _upload_results(results_bucket, output_key, results_json, main_region)
        upload_succeeded = True
    except Exception as exc:
        # Not fatal — results are already in CloudWatch Logs
        logger.error("Failed to upload results to S3 (available in stdout above): %s", exc)

    # ---- Report per-photo child verdicts to the backend (manifest mode) ----
    # Deliberately after the S3 upload: results are the primary artefact, and
    # this call is best-effort. Skipped entirely when the backend URL/secret
    # are absent (local runs) — the only consequence is that childless photos
    # keep being offered for analysis.
    if manifest_key and backend_url and internal_secret:
        try:
            manifest_items = _download_manifest(bucket, manifest_key, aws_region)
        except Exception as exc:
            logger.warning("Could not re-read manifest for child-status reporting: %s", exc)
            manifest_items = []

        user_uuid = ""
        if manifest_items:
            try:
                cfg = Config(signature_version="s3v4")
                s3 = boto3.client("s3", region_name=aws_region, config=cfg)
                obj = s3.get_object(Bucket=bucket, Key=manifest_key)
                user_uuid = json.loads(obj["Body"].read().decode("utf-8")).get("user_uuid", "")
            except Exception as exc:
                logger.warning("Could not read user_uuid from manifest: %s", exc)

        records = _build_child_status_records(run_analyses, manifest_items)
        if user_uuid and records:
            _post_child_status(user_uuid, records, backend_url, internal_secret)
        elif not records:
            logger.info("No child verdicts to report for this run")
    elif manifest_key:
        logger.info(
            "FOTOBACK_BACKEND_URL/FOTOBACK_INTERNAL_SECRET not set — skipping "
            "child-status reporting; childless photos will be re-analysed"
        )

    # ---- Clean up tmp bucket (manifest mode only, best-effort) ----
    # Runs last: _build_child_status_records needs the manifest, and cleanup
    # deletes it.
    if tmp_cleanup and manifest_key and upload_succeeded:
        _cleanup_tmp_manifest(bucket, manifest_key, aws_region)

    logger.info(
        "Done. %d/%d images analysed successfully.",
        results["successful_analyses"],
        results["total_images"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(run())
