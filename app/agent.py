"""
Baby photo analysis agent — adapted from fotoback-agent/fotoback/agent.py.

Key changes from the original:
  - Ollama (local server) replaced with Google Gemini 2.5 Flash via google-genai SDK
  - Local filesystem folder replaced with S3 URI (s3://bucket/prefix/)
  - Images are batched up to MAX_BATCH_SIZE per Gemini call (bulk processing)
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

E2E-encryption compatibility (see docs/timeline-sequence-e2e-proposal.md in
fotoback-backend): this container can never decrypt anything itself, so it
always expects plaintext image bytes. Two ways to feed it:
  - scan_and_summarize_folder() — lists an S3 prefix directly (legacy /
    local-dev path, or any non-E2E bucket).
  - scan_and_summarize_manifest() — reads a manifest of {tmp_key, file_name,
    photo_date} entries from a short-lived tmp bucket (mirrors the wardrobe
    pipeline's S3_MANIFEST_KEY), for the E2E flow where the client has
    already decrypted (or freshly generated) and uploaded plaintext.
  - SKIP_RESIZE env var (checked by both paths) skips _resize_image() when
    the caller guarantees pre-sized input.
"""

import io
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from google.oauth2 import service_account

try:
    from PIL import Image
    _HAS_PIL = True
except ImportError:                     # pragma: no cover
    _HAS_PIL = False

# Register pillow-heif so Pillow can open HEIC/HEIF (iOS default format).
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

_EXIF_DATE_TAGS = (
    36867,   # DateTimeOriginal  — when the shutter fired  ← most reliable
    36868,   # DateTimeDigitized — when scanned/digitised
    306,     # DateTime          — file modification time (last resort)
)


def _extract_exif_date(image_bytes: bytes) -> str | None:
    """
    Parse EXIF metadata from image bytes and return the capture date as an
    ISO-8601 string ("YYYY-MM-DD HH:MM:SS"), or None if unavailable.
    """
    if not _HAS_PIL:
        return None
    try:
        img = Image.open(io.BytesIO(image_bytes))
        exif = img.getexif()
        for tag_id in _EXIF_DATE_TAGS:
            raw = exif.get(tag_id)
            if raw and isinstance(raw, str) and raw.strip():
                normalised = raw.strip().replace(":", "-", 2)
                return normalised
    except Exception as exc:
        logger.debug("EXIF extraction failed: %s", exc)
    return None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
if _HAS_HEIF:
    SUPPORTED_EXTENSIONS |= {".heic", ".heif"}

# All images are transcoded to JPEG before sending to Gemini.
GEMINI_MIME_TYPE = "image/jpeg"

MAX_BATCH_SIZE = 5
MAX_IMAGE_PX = 1024

# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """
You are a child photo analyst. Your only task is to detect whether a photo contains a child aged 0-10 years and, if so, extract growth information.
""".strip()

BATCH_USER_PROMPT_TEMPLATE = """
You are given {n} photo(s). For each photo (in the order they appear):

Step 1 — Detection: Does the photo contain a child aged 0-10 years?
  - If NO: output {{}} for that photo. Stop. Do not analyse further.
  - If YES: output the full object below.

Full object fields (only when a child is present):
  - "file_name": use exactly as given
  - "growth_stage": newborn | infant | toddler | preschooler | child
  - "growth_milestone": ONE of the values below — or "unknown"
      IMPORTANT — milestone rules:
      · Only set a milestone if the child is ACTIVELY AND VISIBLY doing it in THIS photo.
      · Never infer a milestone from the child's age, posture, or clothing alone.
      · When in doubt, use "unknown". It is always better to say unknown than to guess.

      Allowed values and their strict visual criteria:
      · "sitting"           — child sitting unsupported on a flat surface (NOT in a car seat, stroller, or on an adult's lap).
      · "crawling"          — child on hands and knees, visibly crawling or in crawling position.
      · "standing"          — child standing upright on their own feet with NO adult holding or supporting them.
      · "walking"           — child visibly mid-step, walking upright ON THEIR OWN. Do NOT set if carried, held, or just standing.
      · "talking"           — child is clearly speaking or interacting verbally (e.g. mouth open mid-speech). Do NOT infer from age.
      · "swimming"          — child is in water and visibly swimming or learning to swim (pool/ocean, with or without floats).
      · "cycling_with_help" — child on a bicycle or balance bike WITH training wheels OR an adult visibly holding the bike/seat.
      · "cycling"           — child riding a bicycle INDEPENDENTLY with no training wheels and no adult holding.
      · "skating"           — child on ice skates or roller skates/blades, visibly skating.
      · "scootering"        — child riding a kick scooter or motorised scooter.
  - "estimated_age": e.g. "4-6 months", "2 years"
  - "notes": one short sentence or empty string

Filenames in order:
{filenames}

Return a JSON array with one element per photo ({{}} or full object). No markdown, no commentary.
"""


# ---------------------------------------------------------------------------
# Image resize helper
# ---------------------------------------------------------------------------

def _resize_image(image_bytes: bytes) -> bytes:
    """
    Resize image so its longest side is at most MAX_IMAGE_PX pixels and
    re-encode as JPEG at quality=85. Returns the resized bytes.

    Falls back to the original bytes if Pillow is unavailable or resize fails.
    """
    if not _HAS_PIL:
        return image_bytes
    try:
        img = Image.open(io.BytesIO(image_bytes))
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

@lru_cache(maxsize=None)
def _build_s3_client(aws_region: str):
    """One S3 client per region, pinned to that region's endpoint.

    Cached: the folder/manifest loops call this once per image, and a fresh
    client per call also lost boto3's per-client bucket-region cache.
    boto3 clients are thread-safe.
    """
    cfg = Config(signature_version="s3v4")
    return boto3.client(
        "s3",
        region_name=aws_region,
        endpoint_url=f"https://s3.{aws_region}.amazonaws.com",
        config=cfg,
    )


def main_bucket_region() -> str:
    """Region of the user's main (home) bucket.

    The backend sends MAIN_BUCKET_REGION because a user's main bucket can be
    in a different region from the tmp bucket / task (AWS_REGION), e.g.
    us-east-1 or eu-west-1 while the task runs in ap-south-1. Falls back to
    AWS_REGION for backends that don't send it yet.
    """
    return (
        os.environ.get("MAIN_BUCKET_REGION", "").strip()
        or os.environ.get("AWS_REGION", "us-east-1").strip()
    )


def _get_s3_photo_date(bucket: str, key: str, s3_client) -> str | None:
    try:
        head = s3_client.head_object(Bucket=bucket, Key=key)
        return head.get("Metadata", {}).get("photo-date")
    except Exception as exc:
        logger.debug("head-object failed for %s: %s", key, exc)
        return None


_DATE_PREFIX_RE = re.compile(r"^\d{4}/\d{2}/")


def _filename_from_key(key: str, norm_prefix: str) -> str:
    """Recover the backend's original BackupFile.filename from an S3 key.

    Keys are written as "<user_uuid>/<date_prefix><filename>" (see
    fotoback-backend/fotoback/s3util/multipart_views.py), where date_prefix is
    either "" or "YYYY/MM/" and filename itself may legitimately contain
    slashes (e.g. "<asset-uuid>/L0/001.jpeg" for photos with no original
    filename). Naively taking the last path segment collapses every such
    filename down to the same ambiguous basename ("001.jpeg"), which is
    exactly the disambiguation the ID-based naming scheme exists to avoid —
    so strip only the known user_uuid and optional date-prefix segments,
    keeping everything else intact.
    """
    relative = key[len(norm_prefix):]
    return _DATE_PREFIX_RE.sub("", relative, count=1)


def _list_image_keys(bucket: str, prefix: str, aws_region: str) -> list[dict]:
    s3 = _build_s3_client(aws_region)
    paginator = s3.get_paginator("list_objects_v2")
    norm_prefix = prefix.rstrip("/") + "/"

    results = []
    for page in paginator.paginate(Bucket=bucket, Prefix=norm_prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key == norm_prefix:
                continue
            ext = os.path.splitext(key)[1].lower()
            if ext in SUPPORTED_EXTENSIONS:
                last_modified: datetime = obj.get("LastModified")
                s3_ts = (
                    last_modified.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                    if last_modified else None
                )
                s3_photo_date = _get_s3_photo_date(bucket, key, s3)
                results.append({
                    "key": key,
                    "filename": _filename_from_key(key, norm_prefix),
                    "ext": ext,
                    "s3_last_modified": s3_ts,
                    "s3_photo_date": s3_photo_date,
                })

    logger.info("Found %d image(s) under s3://%s/%s", len(results), bucket, norm_prefix)
    return results


def _download_image_bytes(bucket: str, key: str, aws_region: str) -> bytes:
    s3 = _build_s3_client(aws_region)
    response = s3.get_object(Bucket=bucket, Key=key)
    data = response["Body"].read()
    logger.debug("Downloaded s3://%s/%s (%d bytes)", bucket, key, len(data))
    return data


def _download_manifest(bucket: str, manifest_key: str, aws_region: str) -> list[dict]:
    """
    Read the E2E tmp-bucket manifest written by the backend's TRIGGER endpoint
    (mirrors the wardrobe pipeline's S3_MANIFEST_KEY). Each item is
    {"tmp_key": ..., "file_name": ..., "photo_date": ...}.
    """
    s3 = _build_s3_client(aws_region)
    obj = s3.get_object(Bucket=bucket, Key=manifest_key)
    manifest = json.loads(obj["Body"].read().decode("utf-8"))
    return manifest.get("items", [])


# ---------------------------------------------------------------------------
# Gemini inference
# ---------------------------------------------------------------------------

def _build_gemini_client(model_id: str):
    """
    Build a Gemini client via Vertex AI using a service account injected from SSM.
    Falls back to ADC if GOOGLE_APPLICATION_CREDENTIALS_JSON is not set (local dev).
    """
    from google import genai

    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    location = os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1")

    if not project:
        raise EnvironmentError("GOOGLE_CLOUD_PROJECT environment variable is not set")

    sa_json_str = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS_JSON", "")
    if sa_json_str:
        sa_info = json.loads(sa_json_str)
        credentials = service_account.Credentials.from_service_account_info(
            sa_info,
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        client = genai.Client(vertexai=True, project=project, location=location, credentials=credentials)
    else:
        client = genai.Client(vertexai=True, project=project, location=location)

    return client, model_id


def _parse_json_array(raw_text: str) -> list | None:
    """
    Best-effort parse of a model response into a JSON array.

    Strips markdown fences, then tries cleaned text as-is and, failing that,
    a salvaged substring from the first '[' to the last ']'.

    A bare object is accepted and wrapped as a single-element array: for a
    one-image batch the model routinely answers with the element itself
    ({} for "no child") rather than the [{}] the prompt asks for. Treating
    that as a parse failure marked genuinely-childless photos as errored
    "unknown" instead of correctly skipping them.
    """
    cleaned = re.sub(r"^```[a-z]*\n?", "", raw_text.strip())
    cleaned = re.sub(r"\n?```$", "", cleaned).strip()

    candidates = [cleaned]
    start, end = cleaned.find("["), cleaned.rfind("]")
    if start != -1 and end > start:
        candidates.append(cleaned[start : end + 1])
    obj_start, obj_end = cleaned.find("{"), cleaned.rfind("}")
    if obj_start != -1 and obj_end > obj_start:
        candidates.append(cleaned[obj_start : obj_end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            return [parsed]

    logger.warning("JSON parse failed | raw: %s", raw_text)
    return None


# Gemini rate-limit handling. A 200-photo run hit 30 HTTP 429s with no retry
# at all — those photos came back "unknown" and were simply re-billed on the
# next run. Retrying in-place is much cheaper than re-uploading and
# re-analysing them later.
_MAX_RATE_LIMIT_RETRIES = 5
_INITIAL_BACKOFF_SECONDS = 2.0


def _is_rate_limit_error(exc: Exception) -> bool:
    """True for quota/rate-limit errors worth retrying.

    Matched on the message rather than an exception type: google-genai raises
    a generic ClientError for 429, and the status code is only reliably
    available in the string form.
    """
    text = str(exc)
    return "429" in text or "RESOURCE_EXHAUSTED" in text


def _generate_with_backoff(gemini_client, **kwargs):
    """generate_content with exponential backoff on 429 only.

    Deliberately narrow: any other failure propagates immediately, so a bad
    request or auth problem still fails fast instead of being retried five
    times. Backoff is 2s, 4s, 8s, 16s, 32s — roughly a minute total, which is
    well inside the ECS task's lifetime and short beside the cost of losing
    the batch.
    """
    delay = _INITIAL_BACKOFF_SECONDS
    for attempt in range(_MAX_RATE_LIMIT_RETRIES):
        try:
            return gemini_client.models.generate_content(**kwargs)
        except Exception as exc:
            if not _is_rate_limit_error(exc) or attempt == _MAX_RATE_LIMIT_RETRIES - 1:
                raise
            logger.warning(
                "Gemini rate-limited (attempt %d/%d) — retrying in %.0fs",
                attempt + 1, _MAX_RATE_LIMIT_RETRIES, delay,
            )
            time.sleep(delay)
            delay *= 2


def _invoke_batch(
    batch: list[dict],
    gemini_client,
    model_id: str,
) -> list | None:
    """
    Send one batch to Gemini 2.5 Flash and return the parsed JSON array, or
    None if the response wasn't a valid JSON array of the expected length.
    """
    from google import genai
    from google.genai import types

    filenames_str = "\n".join(
        f"{i + 1}. {item['file_name']}" for i, item in enumerate(batch)
    )
    user_text = BATCH_USER_PROMPT_TEMPLATE.format(
        n=len(batch),
        filenames=filenames_str,
    )

    # Build content parts: one image blob per photo, then the text prompt
    parts = []
    for item in batch:
        parts.append(types.Part.from_bytes(
            data=item["bytes"],
            mime_type=GEMINI_MIME_TYPE,
        ))
    parts.append(types.Part.from_text(text=user_text))

    response = _generate_with_backoff(
        gemini_client,
        model=model_id,
        contents=parts,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            max_output_tokens=2048,
        ),
    )

    raw_text = response.text.strip()
    logger.debug("Raw Gemini response for batch of %d: %s", len(batch), raw_text)

    parsed = _parse_json_array(raw_text)
    if parsed is not None and len(parsed) != len(batch):
        logger.warning(
            "Batch of %d returned %d element(s) — treating as parse failure",
            len(batch), len(parsed),
        )
        return None
    return parsed


def _analyze_batch(
    batch: list[dict],
    gemini_client,
    model_id: str,
) -> list[dict]:
    """
    Send a batch of up to MAX_BATCH_SIZE images to Gemini in a single call.

    If the response isn't valid JSON (or the count is wrong), the batch is split
    in half and each half retried recursively — only an image that fails in
    isolation is marked as failed.
    """
    parsed = _invoke_batch(batch, gemini_client, model_id)

    if parsed is None:
        if len(batch) > 1:
            mid = len(batch) // 2
            logger.warning(
                "Batch of %d unparseable — splitting into %d + %d and retrying",
                len(batch), mid, len(batch) - mid,
            )
            return (
                _analyze_batch(batch[:mid], gemini_client, model_id)
                + _analyze_batch(batch[mid:], gemini_client, model_id)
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


def _run_batches(items: list[dict], gemini_client, model_id: str) -> str:
    """
    Shared batch-analysis loop used by both scan_and_summarize_folder() and
    scan_and_summarize_manifest(): sends `items` to Gemini in chunks of
    MAX_BATCH_SIZE and returns the aggregated "File: ...\\nDescription: ...\\n---"
    summary string.
    """
    individual_descriptions = []

    for batch_start in range(0, len(items), MAX_BATCH_SIZE):
        batch = items[batch_start : batch_start + MAX_BATCH_SIZE]
        print(
            f"[Tool] Analyzing batch {batch_start // MAX_BATCH_SIZE + 1} "
            f"({len(batch)} images) via Gemini {model_id} ..."
        )
        try:
            analyses = _analyze_batch(batch, gemini_client, model_id)
        except Exception as exc:
            print(f"[Tool Error] Gemini call failed for batch: {exc}")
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
            # no_child entries are emitted here rather than dropped, and are
            # filtered out by main.py before analysis_results.json is written
            # (so the persisted results are unchanged). The caller needs to
            # see them: it reports "no child present" back to the backend so
            # the photo is never re-analysed. Dropping them here would make a
            # no_child indistinguishable from a photo that failed to download
            # — and marking a download failure as no_child would exclude a
            # real baby photo from the timeline permanently.
            description = (
                f"File: {analysis.get('file_name', '?')}\n"
                f"Description: {json.dumps(analysis)}\n---"
            )
            print(description)
            individual_descriptions.append(description)

    return "\n".join(individual_descriptions)


def _skip_resize_enabled() -> bool:
    return os.environ.get("SKIP_RESIZE", "").strip().lower() in ("1", "true", "yes")


# ---------------------------------------------------------------------------
# Public API — preserved signature from fotoback-agent/fotoback/agent.py
# ---------------------------------------------------------------------------

def scan_and_summarize_folder(folder_path: str) -> str:
    """
    Iterates through a folder of images, analyzes each using Gemini 2.5 Flash,
    and returns an aggregated batch string of the findings.

    Args:
        folder_path: Either a local directory path OR an S3 URI in the form
                     "s3://bucket/prefix/".

    Returns:
        A multi-line string summarising all photos.
    """
    # Folder mode reads straight from the user's main bucket.
    aws_region = main_bucket_region()
    model_id = os.environ.get("GEMINI_MODEL_ID", "gemini-2.5-flash")
    skip_resize = _skip_resize_enabled()

    # ---- Parse input path ----
    if folder_path.startswith("s3://"):
        parsed = urlparse(folder_path)
        bucket = parsed.netloc
        prefix = parsed.path.lstrip("/")
    else:
        from pathlib import Path
        local = Path(folder_path)
        if not local.exists() or not local.is_dir():
            return f"Error: The directory {folder_path} does not exist."
        image_entries = [
            {"key": str(f), "filename": f.name, "ext": f.suffix.lower()}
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
    items = []
    for entry in image_entries:
        key = entry["key"]
        ext = entry["ext"]
        file_name = entry["filename"]
        s3_photo_date = entry.get("s3_photo_date")
        s3_fallback_date = entry.get("s3_last_modified")

        print(f"[Tool] Downloading: {file_name}")
        try:
            if bucket:
                img_bytes = _download_image_bytes(bucket, key, aws_region)
            else:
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

            if not skip_resize:
                img_bytes = _resize_image(img_bytes)

            items.append({
                "file_name": file_name,
                "bytes": img_bytes,
                "photo_date": photo_date,
            })
        except Exception as exc:
            print(f"[Tool Error] Could not download {file_name}: {exc}")

    if not items:
        return "No images could be downloaded."

    # ---- Bulk analysis via Gemini ----
    try:
        gemini_client, model_id = _build_gemini_client(model_id)
    except EnvironmentError as exc:
        return f"Error: {exc}"

    return _run_batches(items, gemini_client, model_id)


def scan_and_summarize_manifest(bucket: str, manifest_key: str) -> str:
    """
    Manifest-driven variant of scan_and_summarize_folder(), for the E2E
    tmp-bucket flow (mirrors the wardrobe pipeline's S3_MANIFEST_KEY):
    reads a list of {tmp_key, file_name, photo_date} entries — already
    plaintext and (typically) pre-sized by the client — instead of listing
    an S3 prefix directly.

    Args:
        bucket: The tmp bucket (S3_BUCKET) the manifest and its referenced
            tmp_key objects live in.
        manifest_key: S3 key of the manifest JSON (S3_MANIFEST_KEY).

    Returns:
        A multi-line string summarising all photos (same format as
        scan_and_summarize_folder()).
    """
    aws_region = os.environ.get("AWS_REGION", "us-east-1")
    model_id = os.environ.get("GEMINI_MODEL_ID", "gemini-2.5-flash")
    skip_resize = _skip_resize_enabled()

    print(f"\n[Tool Execution] Reading manifest: s3://{bucket}/{manifest_key}")
    try:
        manifest_items = _download_manifest(bucket, manifest_key, aws_region)
    except Exception as exc:
        return f"Error reading manifest: {exc}"

    if not manifest_items:
        return "No items found in manifest."

    items = []
    for entry in manifest_items:
        tmp_key = entry.get("tmp_key")
        file_name = entry.get("file_name") or entry.get("sync_name")
        manifest_photo_date = entry.get("photo_date")
        if not tmp_key or not file_name:
            print(f"[Tool Error] Skipping malformed manifest entry: {entry}")
            continue

        print(f"[Tool] Downloading: {file_name}")
        try:
            img_bytes = _download_image_bytes(bucket, tmp_key, aws_region)

            # EXIF (if the client-uploaded JPEG kept it) refines the manifest's
            # own photo_date; otherwise trust what the backend supplied.
            photo_date = _extract_exif_date(img_bytes) or manifest_photo_date

            if not skip_resize:
                img_bytes = _resize_image(img_bytes)

            items.append({
                "file_name": file_name,
                "bytes": img_bytes,
                "photo_date": photo_date,
            })
        except Exception as exc:
            print(f"[Tool Error] Could not download {file_name} ({tmp_key}): {exc}")

    if not items:
        return "No images could be downloaded from the manifest."

    try:
        gemini_client, model_id = _build_gemini_client(model_id)
    except EnvironmentError as exc:
        return f"Error: {exc}"

    return _run_batches(items, gemini_client, model_id)
