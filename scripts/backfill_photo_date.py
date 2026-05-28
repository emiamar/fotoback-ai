#!/usr/bin/env python3
"""
backfill_photo_date.py

Backfills x-amz-meta-photo-date on S3 thumbnail objects by reading
DateTimeOriginal EXIF from the corresponding full-size originals.

Strategy per thumbnail:
  1. Find the matching original: thumbnail/{uid}/{name} → {uid}/{name}
  2. Download only the first 64 KB of the original via S3 Range request
     (EXIF lives in the APP1 segment near the start of the JPEG).
  3. Extract DateTimeOriginal (tag 36867) with Pillow.
  4. If found, in-place copy the thumbnail with MetadataDirective=REPLACE
     to stamp x-amz-meta-photo-date without re-uploading the bytes.
  5. If no EXIF, fall back to the original's S3 LastModified timestamp.

Usage:
    python3 backfill_photo_date.py [--dry-run] [--user-id <uuid>]

Dry-run prints what would be set without modifying anything.
"""

import argparse
import io
import logging
import sys
from datetime import datetime, timezone

import boto3
from botocore.config import Config

try:
    from PIL import Image
    _HAS_PIL = True
except ImportError:
    _HAS_PIL = False
    print("WARNING: Pillow not installed — EXIF extraction disabled, will use S3 LastModified only")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BUCKET       = "fotoback-backups3"
REGION       = "ap-south-1"
EXIF_RANGE   = "bytes=0-65535"   # First 64 KB — enough to cover APP1/EXIF segment

EXIF_DATE_TAGS = (
    36867,   # DateTimeOriginal  ← most reliable
    36868,   # DateTimeDigitized
    306,     # DateTime
)


def build_s3():
    return boto3.client("s3", region_name=REGION, config=Config(signature_version="s3v4"))


def list_thumbnails(s3, user_id: str) -> list[dict]:
    prefix = f"thumbnail/{user_id}/"
    paginator = s3.get_paginator("list_objects_v2")
    results = []
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key == prefix:
                continue
            results.append({"key": key, "last_modified": obj["LastModified"]})
    return results


def get_original_key(thumb_key: str) -> str:
    # thumbnail/{uid}/{filename} → {uid}/{filename}
    parts = thumb_key.split("/", 1)   # ["thumbnail", "{uid}/{filename}"]
    return parts[1]                   # drop "thumbnail/" prefix


def extract_exif_date(image_bytes: bytes) -> str | None:
    if not _HAS_PIL:
        return None
    try:
        img = Image.open(io.BytesIO(image_bytes))
        exif = img.getexif()
        for tag_id in EXIF_DATE_TAGS:
            raw = exif.get(tag_id)
            if raw and isinstance(raw, str) and raw.strip():
                # "2022:09:05 19:13:16" → "2022-09-05T19:13:16"
                date_part, time_part = raw.strip().split(" ", 1)
                iso = date_part.replace(":", "-") + "T" + time_part
                return iso
    except Exception as exc:
        logger.debug("EXIF parse failed: %s", exc)
    return None


def backfill_thumbnail(s3, thumb: dict, dry_run: bool) -> str:
    """
    Returns the photo-date string that was (or would be) stamped.
    """
    thumb_key = thumb["key"]
    orig_key  = get_original_key(thumb_key)
    filename  = thumb_key.split("/")[-1]

    # ── Check if already stamped ──────────────────────────────────────────
    head = s3.head_object(Bucket=BUCKET, Key=thumb_key)
    existing = head.get("Metadata", {}).get("photo-date")
    if existing:
        logger.info("%-30s already has photo-date=%s — skipping", filename, existing)
        return existing

    # ── Download first 64 KB of original to get EXIF ─────────────────────
    photo_date: str | None = None
    orig_last_modified: str | None = None
    try:
        resp = s3.get_object(Bucket=BUCKET, Key=orig_key, Range=EXIF_RANGE)
        partial_bytes = resp["Body"].read()
        photo_date = extract_exif_date(partial_bytes)

        if photo_date:
            logger.info("%-30s EXIF DateTimeOriginal → %s", filename, photo_date)
        else:
            # Fall back to original's S3 LastModified
            orig_lm: datetime = resp["ResponseMetadata"].get("HTTPHeaders", {})
            # Fetch LastModified from a head-object (more reliable)
            orig_head = s3.head_object(Bucket=BUCKET, Key=orig_key)
            orig_lm = orig_head["LastModified"]
            orig_last_modified = orig_lm.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            photo_date = orig_last_modified
            logger.info("%-30s no EXIF — using original S3 LastModified → %s", filename, photo_date)

    except s3.exceptions.NoSuchKey:
        logger.warning("%-30s original not found at %s — skipping", filename, orig_key)
        return ""
    except Exception as exc:
        logger.warning("%-30s failed to read original: %s", filename, exc)
        return ""

    if not photo_date:
        logger.warning("%-30s could not determine photo_date — skipping", filename)
        return ""

    # ── In-place copy thumbnail with new metadata ─────────────────────────
    # S3 requires a copy to update object metadata; MetadataDirective=REPLACE
    # replaces ALL metadata, so we must forward existing metadata too.
    existing_metadata = head.get("Metadata", {})
    new_metadata = {**existing_metadata, "photo-date": photo_date}

    copy_source = {"Bucket": BUCKET, "Key": thumb_key}

    if dry_run:
        logger.info("%-30s [DRY-RUN] would set photo-date=%s", filename, photo_date)
    else:
        s3.copy_object(
            Bucket=BUCKET,
            Key=thumb_key,
            CopySource=copy_source,
            Metadata=new_metadata,
            MetadataDirective="REPLACE",
            ContentType=head.get("ContentType", "image/jpeg"),
            ServerSideEncryption=head.get("ServerSideEncryption", "AES256"),
        )
        logger.info("%-30s ✅ stamped photo-date=%s", filename, photo_date)

    return photo_date


def main():
    parser = argparse.ArgumentParser(description="Backfill x-amz-meta-photo-date on S3 thumbnails")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be set without modifying S3")
    parser.add_argument("--user-id", default="e6143829-725e-4913-9b49-1d960573122c",
                        help="User UUID prefix to backfill (default: the test user)")
    args = parser.parse_args()

    s3 = build_s3()

    logger.info("Listing thumbnails for user %s …", args.user_id)
    thumbnails = list_thumbnails(s3, args.user_id)
    logger.info("Found %d thumbnails", len(thumbnails))

    stamped, skipped, failed = 0, 0, 0
    for thumb in thumbnails:
        result = backfill_thumbnail(s3, thumb, dry_run=args.dry_run)
        if result:
            stamped += 1
        elif result == "":
            failed += 1
        else:
            skipped += 1

    print(f"\n{'[DRY-RUN] ' if args.dry_run else ''}Done — "
          f"stamped: {stamped}  skipped: {skipped}  failed: {failed}  "
          f"total: {len(thumbnails)}")


if __name__ == "__main__":
    main()
