"""Cloudflare R2 object storage for PDF files.

Replaces PostgreSQL BYTEA storage with S3-compatible R2.
PDFs are stored as objects with the pdf_key as the object key.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_BUCKET = "oneboard"


def _get_client():
    """Return a boto3 S3 client configured for Cloudflare R2."""
    import boto3
    return boto3.client(
        "s3",
        endpoint_url=os.environ.get("R2_ENDPOINT_URL", ""),
        aws_access_key_id=os.environ.get("R2_ACCESS_KEY_ID", ""),
        aws_secret_access_key=os.environ.get("R2_SECRET_ACCESS_KEY", ""),
        region_name="auto",
    )


def store_pdf(prefix: str, pdf_key: str, pdf_data: bytes, filename: str) -> None:
    """Upload a PDF to R2. prefix is 'salary' or 'cba'."""
    key = f"{prefix}/{pdf_key}"
    try:
        client = _get_client()
        client.put_object(
            Bucket=_BUCKET,
            Key=key,
            Body=pdf_data,
            ContentType="application/pdf",
            Metadata={"filename": filename},
        )
        logger.info("Stored PDF to R2: %s (%d bytes)", key, len(pdf_data))
    except Exception as exc:
        logger.error("R2 upload failed for %s: %s", key, exc)
        raise


def get_pdf(prefix: str, pdf_key: str) -> tuple[bytes, str] | None:
    """Download a PDF from R2. Returns (pdf_data, filename) or None on any failure.

    Catches all errors — including boto3 client construction failures when R2
    env vars are missing — so callers can fall back to legacy storage cleanly.
    """
    key = f"{prefix}/{pdf_key}"
    try:
        client = _get_client()
    except Exception as exc:
        logger.warning("R2 client unavailable for %s: %s", key, exc)
        return None
    try:
        resp = client.get_object(Bucket=_BUCKET, Key=key)
        pdf_data = resp["Body"].read()
        filename = resp.get("Metadata", {}).get("filename", pdf_key)
        return pdf_data, filename
    except client.exceptions.NoSuchKey:
        return None
    except Exception as exc:
        logger.error("R2 download failed for %s: %s", key, exc)
        return None


def delete_pdf(prefix: str, pdf_key: str) -> None:
    """Delete a PDF from R2."""
    key = f"{prefix}/{pdf_key}"
    try:
        client = _get_client()
        client.delete_object(Bucket=_BUCKET, Key=key)
        logger.info("Deleted PDF from R2: %s", key)
    except Exception as exc:
        logger.warning("R2 delete failed for %s: %s", key, exc)


def list_pdfs(prefix: str) -> list[dict]:
    """List all PDFs under a prefix. Returns [{'key': ..., 'size': ..., 'filename': ...}]."""
    try:
        client = _get_client()
        result = []
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=_BUCKET, Prefix=f"{prefix}/"):
            for obj in page.get("Contents", []):
                result.append({
                    "key": obj["Key"].removeprefix(f"{prefix}/"),
                    "size": obj["Size"],
                    "modified": obj["LastModified"].isoformat(),
                })
        return result
    except Exception as exc:
        logger.error("R2 list failed for %s: %s", prefix, exc)
        return []
