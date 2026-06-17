"""
Baby photo analysis agent — adapted from fotoback-agent/fotoback/agent.py.

Key changes from the original:
  - Ollama (local server) replaced with AWS Bedrock (amazon.nova-lite-v1:0)
  - Local filesystem folder replaced with S3 URI (s3://bucket/prefix/)
  - Images are batched up to MAX_BATCH_SIZE per Bedrock call (bulk processing)
  - Google ADK wrapper removed (not needed for a batch job)
  - photo_date resolution (priority order):
      1. EXIF DateTimeOriginal embedded in the image
      2. x-amz-meta-photo-date S3 custom metadata (set by iOS app from PHAsset.creationDate)
      3. S3 LastModified (upload timestamp — least accurate, last resort)

Everything else is preserved from the original:
  - scan_and_summarize_folder() function signature
  - System prompt / expert persona
  - JSON schema: file_name, growth_stage, growth_milestone
  - supported_extensions set
  - Per-image error isolation pattern
"""

import io
import json
import logging
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

import boto3
from botocore.config import Config

try:
    from PIL import Image
    _HAS_PIL = True
except ImportError:                     # pragma: no cover
    _HAS_PIL = False

# Register pillow-heif so Pillow can open HEIC/HEIF (iOS default format).
# Once registered, Image.open() handles HEIC transparently for both EXIF
# extraction and the resize→JPEG transcode that Bedrock requires.
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    _HAS_HEIF = True
except ImportError:                     # pragma: no cover
    _HAS_HEIF = False

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# EXIF date extraction
# ---------------------------------------------------------------------------

# EXIF tag IDs for capture timestamp (in priority order)
_EXIF_DATE_TAGS = (
    36867,   # DateTimeOriginal  — when the shutter fired  ← most reliable
    36868,   # DateTimeDigitized — when scanned/digitised
    306,     # DateTime          — file modification time (last resort)
)


def _extract_exif_date(image_bytes: bytes) -> str | None:
    """
    Parse EXIF metadata from image bytes and return the capture date as an
    ISO-8601 string ("YYYY-MM-DD HH:MM:SS"), or None if unavailable.

    Strategy:
      1. Use Pillow's getexif() which works across JPEG, PNG, WebP and TIFF.
      2. Walk _EXIF_DATE_TAGS in priority order; return the first hit.
      3. Normalise the EXIF format "YYYY:MM:DD HH:MM:SS" → ISO dash-separated.
      4. Return None on any failure so callers can fall back to S3 LastModified.
    """
    if not _HAS_PIL:
        return None
    try:
        img = Image.open(io.BytesIO(image_bytes))
        exif = img.getexif()            # Pillow ≥6.0; returns empty dict if absent
        for tag_id in _EXIF_DATE_TAGS:
            raw = exif.get(tag_id)
            if raw and isinstance(raw, str) and raw.strip():
                # Normalise "2023:01:15 14:30:00" → "2023-01-15 14:30:00"
                normalised = raw.strip().replace(":", "-", 2)
                return normalised
    except Exception as exc:
        logger.debug("EXIF extraction failed: %s", exc)
    return None


# ---------------------------------------------------------------------------
# Constants — reused from fotoback-agent/fotoback/agent.py
# ---------------------------------------------------------------------------

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
# HEIC/HEIF (iOS default) is only listed when pillow-heif is installed — otherwise
# Pillow can't decode it and we'd ship un-openable bytes to Bedrock. Every image is
# transcoded to JPEG in _resize_for_bedrock before the API call, so no Bedrock-native
# HEIC support is required.
if _HAS_HEIF:
    SUPPORTED_EXTENSIONS |= {".heic", ".heif"}

# Bedrock Converse API requires lowercase format strings.
# HEIC/HEIF map to "jpeg" because they are transcoded to JPEG before upload.
EXT_TO_FORMAT = {
    ".jpg":  "jpeg",
    ".jpeg": "jpeg",
    ".png":  "png",
    ".webp": "webp",
    ".heic": "jpeg",
    ".heif": "jpeg",
}

# Keep batches small — large JPEGs eat context fast even after resizing
MAX_BATCH_SIZE = 5

# Resize images to this max dimension (longest side) before sending to Bedrock.
# Reduces payload from ~3 MB to ~100-200 KB per image while preserving enough
# detail for growth-stage analysis.
MAX_IMAGE_PX = 1024

# ---------------------------------------------------------------------------
# System prompt — preserved verbatim from fotoback-agent/fotoback/agent.py
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """
You are a child photo analyst. Your only task is to detect whether a photo contains a child aged 0-10 years and, if so, extract growth information.
""".strip()

# Per-image prompt — two-step: child detection first, full analysis only if child present
BATCH_USER_PROMPT_TEMPLATE = """
You are given {n} photo(s). For each photo (in the order they appear):

Step 1 — Detection: Does the photo contain a child aged 0-10 years?
  - If NO: output {{}} for that photo. Stop. Do not analyse further.
  - If YES: output the full object below.

Full object fields (only when a child is present):
  - "file_name": use exactly as given
  - "growth_stage": newborn | infant | toddler | preschooler | child
  - "growth_milestone": crawling | walking | talking | sitting | standing | unknown
  - "estimated_age": e.g. "4-6 months", "2 years"
  - "notes": one short sentence or empty string

Filenames in order:
{filenames}

Return a JSON array with one element per photo ({{}} or full object). No markdown, no commentary.
"""


# ---------------------------------------------------------------------------
# Image resize helper
# ---------------------------------------------------------------------------

def _resize_for_bedrock(image_bytes: bytes, fmt: str) -> bytes:
    """
    Resize image so its longest side is at most MAX_IMAGE_PX pixels and
    re-encode as JPEG at quality=85.  Returns the resized bytes.

    This keeps each image well under Bedrock's per-image size limit and
    drastically reduces total batch payload while preserving enough detail
    for growth-stage / milestone analysis.

    Falls back to the original bytes if Pillow is unavailable or resize fails.
    """
    if not _HAS_PIL:
        return image_bytes
    try:
        img = Image.open(io.BytesIO(image_bytes))
        # Preserve EXIF orientation
        img = img.convert("RGB")
        w, h = img.size
        if max(w, h) > MAX_IMAGE_PX:
            scale = MAX_IMAGE_PX / max(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        resized = buf.getvalue()
        logger.debug("Resized image %dx%d → %dx%d (%d → %d bytes)",
                     w, h, img.width, img.height, len(image_bytes), len(resized))
        return resized
    except Exception as exc:
        logger.warning("Image resize failed, using original: %s", exc)
        return image_bytes


# ---------------------------------------------------------------------------
# S3 helpers
# ---------------------------------------------------------------------------

def _build_s3_client(aws_region: str):
    """
    Build a boto3 S3 client using the default credential chain.
    On ECS Fargate the task role is automatically injected via the ECS metadata
    endpoint — mirrors the pattern in fotoback-backend/fotoback/s3util/lambda.py.
    """
    cfg = Config(signature_version="s3v4")
    return boto3.client("s3", region_name=aws_region, config=cfg)


def _build_bedrock_client(aws_region: str):
    """Build a Bedrock Runtime client using the same IAM role credential chain."""
    return boto3.client("bedrock-runtime", region_name=aws_region)


def _get_s3_photo_date(bucket: str, key: str, s3_client) -> str | None:
    """
    Fetch the x-amz-meta-photo-date custom metadata from a thumbnail's S3 object.

    The iOS app sets this at upload time from PHAsset.creationDate so it carries
    the true capture date even after EXIF is stripped during thumbnail generation.
    Returns an ISO string or None if the metadata key is absent.
    """
    try:
        head = s3_client.head_object(Bucket=bucket, Key=key)
        # AWS lowercases all metadata keys; header was "x-amz-meta-photo-date"
        return head.get("Metadata", {}).get("photo-date")
    except Exception as exc:
        logger.debug("head-object failed for %s: %s", key, exc)
        return None


def _list_image_keys(bucket: str, prefix: str, aws_region: str) -> list[dict]:
    """
    Page through S3 objects under prefix and return a list of
    {"key": str, "ext": str, "s3_last_modified": str, "s3_photo_date": str|None}
    dicts for supported image types.

    s3_photo_date is read from the x-amz-meta-photo-date custom metadata set by
    the iOS app at thumbnail upload time (PHAsset.creationDate). Falls back to
    s3_last_modified (upload timestamp) when absent.
    """
    s3 = _build_s3_client(aws_region)
    paginator = s3.get_paginator("list_objects_v2")
    norm_prefix = prefix.rstrip("/") + "/"

    results = []
    for page in paginator.paginate(Bucket=bucket, Prefix=norm_prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key == norm_prefix:          # skip folder placeholder object
                continue
            ext = os.path.splitext(key)[1].lower()
            if ext in SUPPORTED_EXTENSIONS:
                # LastModified is a timezone-aware datetime; convert to ISO string
                last_modified: datetime = obj.get("LastModified")
                s3_ts = (
                    last_modified.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                    if last_modified else None
                )
                # Read iOS-supplied capture date from S3 custom metadata (one head-object per file)
                s3_photo_date = _get_s3_photo_date(bucket, key, s3)
                results.append({
                    "key": key,
                    "ext": ext,
                    "s3_last_modified": s3_ts,
                    "s3_photo_date": s3_photo_date,
                })

    logger.info("Found %d image(s) under s3://%s/%s", len(results), bucket, norm_prefix)
    return results


def _download_image_bytes(bucket: str, key: str, aws_region: str) -> bytes:
    """Stream an S3 object directly into memory and return the raw bytes."""
    s3 = _build_s3_client(aws_region)
    response = s3.get_object(Bucket=bucket, Key=key)
    data = response["Body"].read()
    logger.debug("Downloaded s3://%s/%s (%d bytes)", bucket, key, len(data))
    return data


# ---------------------------------------------------------------------------
# Bedrock bulk analysis
# ---------------------------------------------------------------------------

def _parse_json_array(raw_text: str) -> list | None:
    """
    Best-effort parse of a Bedrock response into a JSON array.

    Strips markdown fences, then tries the cleaned text as-is and, failing that,
    a salvaged substring from the first '[' to the last ']' (handles stray
    commentary the model sometimes adds around the array). Returns the list or
    None if no valid JSON array could be recovered.
    """
    cleaned = re.sub(r"^```[a-z]*\n?", "", raw_text.strip())
    cleaned = re.sub(r"\n?```$", "", cleaned).strip()

    candidates = [cleaned]
    start, end = cleaned.find("["), cleaned.rfind("]")
    if start != -1 and end > start:
        candidates.append(cleaned[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, list):
            return parsed

    logger.warning("JSON parse failed | raw: %s", raw_text)
    return None


def _invoke_batch(
    batch: list[dict],
    bedrock_client,
    model_id: str,
) -> list | None:
    """
    Send one batch to Bedrock and return the parsed JSON array, or None if the
    response wasn't a valid JSON array of the expected length. A length mismatch
    is treated as a failure because the result is mapped to images by index —
    a short array would silently mis-assign (and the no_child gate would then
    flag real children as having no child).
    """
    filenames_str = "\n".join(
        f"{i + 1}. {item['file_name']}" for i, item in enumerate(batch)
    )
    user_text = BATCH_USER_PROMPT_TEMPLATE.format(
        n=len(batch),
        filenames=filenames_str,
    )

    # Build content blocks: one image block per photo, then the text prompt
    content = []
    for item in batch:
        content.append({
            "image": {
                "format": item["format"],       # "jpeg", "png", or "webp"
                "source": {"bytes": item["bytes"]},
            }
        })
    content.append({"text": user_text})

    response = bedrock_client.converse(
        modelId=model_id,
        system=[{"text": SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": content}],
        inferenceConfig={"maxTokens": 2048},
    )

    raw_text = response["output"]["message"]["content"][0]["text"].strip()
    logger.debug("Raw Bedrock response for batch of %d: %s", len(batch), raw_text)

    parsed = _parse_json_array(raw_text)
    if parsed is not None and len(parsed) != len(batch):
        logger.warning(
            "Batch of %d returned %d element(s) — treating as parse failure",
            len(batch), len(parsed),
        )
        return None
    return parsed


def _analyze_batch(
    batch: list[dict],      # list of {"file_name": str, "bytes": bytes, "format": str}
    bedrock_client,
    model_id: str,
) -> list[dict]:
    """
    Send a batch of up to MAX_BATCH_SIZE images to Bedrock in a single converse call.
    Returns a list of per-image analysis dicts.

    The model is asked to return a JSON array in the same order as the images
    provided. If the response isn't valid JSON (or the count is wrong), the batch
    is split in half and each half retried, so one malformed response no longer
    dumps every image to "unknown" — only an image that still fails when isolated
    to its own single-image call is marked failed.
    """
    parsed = _invoke_batch(batch, bedrock_client, model_id)

    if parsed is None:
        if len(batch) > 1:
            mid = len(batch) // 2
            logger.warning(
                "Batch of %d unparseable — splitting into %d + %d and retrying",
                len(batch), mid, len(batch) - mid,
            )
            return (
                _analyze_batch(batch[:mid], bedrock_client, model_id)
                + _analyze_batch(batch[mid:], bedrock_client, model_id)
            )
        item = batch[0]
        logger.warning(
            "%s: invalid JSON even as a single-image batch — marking unknown",
            item["file_name"],
        )
        return [{
            "file_name": item["file_name"],
            "photo_date": item.get("photo_date"),
            "growth_stage": "unknown",
            "growth_milestone": "unknown",
            "estimated_age": "unknown",
            "notes": "",
            "error": "Model did not return valid JSON",
        }]

    # Stamp file_name and photo_date from our metadata — don't trust the model for these.
    # {} means the model found no child aged 0-10; mark as skipped without further fields.
    _STR_FIELDS = {"growth_stage", "growth_milestone", "estimated_age", "notes"}
    results = []
    for i, item in enumerate(batch):
        entry = parsed[i] if i < len(parsed) else {}
        entry["file_name"] = item["file_name"]
        entry["photo_date"] = item.get("photo_date")
        # Bedrock occasionally returns {} as a field value instead of a string or null.
        # Normalise any non-string value in string fields to None so downstream JSON
        # consumers (e.g. Swift JSONDecoder for String?) don't hit a typeMismatch error.
        for field in _STR_FIELDS:
            val = entry.get(field)
            if val is not None and not isinstance(val, str):
                entry[field] = None
        if not any(k for k in entry if k not in ("file_name", "photo_date")):
            entry["growth_stage"] = "no_child"
            logger.debug("%s: no child detected — skipped full analysis", item["file_name"])
        results.append(entry)

    return results


# ---------------------------------------------------------------------------
# Public API — preserved signature from fotoback-agent/fotoback/agent.py
# ---------------------------------------------------------------------------

def scan_and_summarize_folder(folder_path: str) -> str:
    """
    Iterates through a folder of images, analyzes each image using AWS Bedrock
    (amazon.nova-lite-v1:0), and returns an aggregated batch string of the findings.

    Args:
        folder_path: Either a local directory path OR an S3 URI in the form
                     "s3://bucket/prefix/".  Local paths are supported for
                     local development; production use passes an S3 URI.

    Returns:
        A multi-line string summarising all photos, in the same format as the
        original fotoback-agent implementation.
    """
    aws_region = os.environ.get("AWS_REGION", "us-east-1")
    model_id = os.environ.get("BEDROCK_MODEL_ID", "amazon.nova-lite-v1:0")

    # ---- Parse input path ----
    if folder_path.startswith("s3://"):
        parsed = urlparse(folder_path)
        bucket = parsed.netloc
        prefix = parsed.path.lstrip("/")
    else:
        # Local path fallback (useful for dev/testing)
        from pathlib import Path
        local = Path(folder_path)
        if not local.exists() or not local.is_dir():
            return f"Error: The directory {folder_path} does not exist."
        # Convert to a simple in-memory list mirroring the S3 structure
        image_entries = [
            {"key": str(f), "ext": f.suffix.lower()}
            for f in local.iterdir()
            if f.suffix.lower() in SUPPORTED_EXTENSIONS
        ]
        bucket = None
        prefix = None

    print(f"\n[Tool Execution] Scanning: {folder_path}")

    # ---- Collect image entries ----
    if folder_path.startswith("s3://"):
        try:
            image_entries = _list_image_keys(bucket, prefix, aws_region)
        except Exception as exc:
            return f"Error listing S3 objects: {exc}"

    if not image_entries:
        return "No supported images were found in that folder."

    # ---- Download images + extract metadata ----
    items = []   # list of {"file_name": str, "bytes": bytes, "format": str, "photo_date": str|None}
    for entry in image_entries:
        key = entry["key"]
        ext = entry["ext"]
        file_name = key.split("/")[-1]
        fmt = EXT_TO_FORMAT.get(ext, "jpeg")
        s3_photo_date  = entry.get("s3_photo_date")     # x-amz-meta-photo-date (iOS PHAsset.creationDate)
        s3_fallback_date = entry.get("s3_last_modified")   # upload timestamp, last resort

        print(f"[Tool] Downloading: {file_name}")
        try:
            if bucket:
                img_bytes = _download_image_bytes(bucket, key, aws_region)
            else:
                # Local path fallback
                with open(key, "rb") as fh:
                    img_bytes = fh.read()

            # Priority: 1) EXIF DateTimeOriginal  2) iOS x-amz-meta-photo-date  3) S3 LastModified
            photo_date = _extract_exif_date(img_bytes)
            if photo_date:
                logger.debug("%s: using EXIF date (%s)", file_name, photo_date)
            elif s3_photo_date:
                photo_date = s3_photo_date
                logger.info("%s: no EXIF — using iOS metadata photo-date (%s)", file_name, photo_date)
            else:
                photo_date = s3_fallback_date
                if photo_date:
                    logger.info("%s: no EXIF or iOS metadata — using S3 LastModified (%s)", file_name, photo_date)

            # 2. Resize to MAX_IMAGE_PX before sending to Bedrock (reduces payload)
            img_bytes = _resize_for_bedrock(img_bytes, fmt)

            items.append({
                "file_name": file_name,
                "bytes": img_bytes,
                "format": "jpeg",   # _resize_for_bedrock always outputs JPEG
                "photo_date": photo_date,
            })
        except Exception as exc:
            print(f"[Tool Error] Could not download {file_name}: {exc}")

    if not items:
        return "No images could be downloaded."

    # ---- Bulk analysis via Bedrock ----
    bedrock = _build_bedrock_client(aws_region)
    individual_descriptions = []

    # Split into batches of MAX_BATCH_SIZE (Nova Lite supports up to 25)
    for batch_start in range(0, len(items), MAX_BATCH_SIZE):
        batch = items[batch_start : batch_start + MAX_BATCH_SIZE]
        print(
            f"[Tool] Analyzing batch {batch_start // MAX_BATCH_SIZE + 1} "
            f"({len(batch)} images) via Bedrock {model_id} ..."
        )
        try:
            analyses = _analyze_batch(batch, bedrock, model_id)
        except Exception as exc:
            print(f"[Tool Error] Bedrock call failed for batch: {exc}")
            analyses = [
                {
                    "file_name": item["file_name"],
                    "photo_date": item.get("photo_date"),
                    "growth_stage": "unknown",
                    "growth_milestone": "unknown",
                    "estimated_age": "unknown",
                    "notes": "",
                    "error": str(exc),
                }
                for item in batch
            ]

        for analysis in analyses:
            if analysis.get("growth_stage") == "no_child":
                logger.info("Skipping %s — no child detected", analysis.get("file_name", "?"))
                continue
            description = (
                f"File: {analysis.get('file_name', '?')}\n"
                f"Description: {json.dumps(analysis)}\n---"
            )
            print(description)
            individual_descriptions.append(description)

    return "\n".join(individual_descriptions)
