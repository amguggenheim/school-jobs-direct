"""Tests for `storage.r2_storage` — Cloudflare R2 PDF storage.

We mock `boto3.client` so we never hit the real R2 API.
"""
from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from storage import r2_storage


class _NoSuchKey(Exception):
    pass


def _client_with_exceptions():
    client = MagicMock()
    client.exceptions = MagicMock()
    client.exceptions.NoSuchKey = _NoSuchKey
    return client


# ── store_pdf ──────────────────────────────────────────────────────────────

def test_store_pdf_uploads_with_metadata():
    client = _client_with_exceptions()
    with patch.object(r2_storage, "_get_client", return_value=client):
        r2_storage.store_pdf("salary", "abc123", b"%PDF-1.4 hello", "schedule.pdf")

    client.put_object.assert_called_once()
    kwargs = client.put_object.call_args.kwargs
    assert kwargs["Bucket"] == "oneboard"
    assert kwargs["Key"] == "salary/abc123"
    assert kwargs["Body"] == b"%PDF-1.4 hello"
    assert kwargs["ContentType"] == "application/pdf"
    assert kwargs["Metadata"] == {"filename": "schedule.pdf"}


def test_store_pdf_raises_on_upload_failure():
    client = _client_with_exceptions()
    client.put_object.side_effect = RuntimeError("boom")
    with patch.object(r2_storage, "_get_client", return_value=client):
        with pytest.raises(RuntimeError):
            r2_storage.store_pdf("cba", "key", b"data", "f.pdf")


# ── get_pdf ────────────────────────────────────────────────────────────────

def test_get_pdf_returns_bytes_and_filename():
    body = MagicMock()
    body.read.return_value = b"PDFBYTES"
    client = _client_with_exceptions()
    client.get_object.return_value = {
        "Body": body,
        "Metadata": {"filename": "real.pdf"},
    }
    with patch.object(r2_storage, "_get_client", return_value=client):
        result = r2_storage.get_pdf("salary", "k1")
    assert result == (b"PDFBYTES", "real.pdf")
    client.get_object.assert_called_once_with(Bucket="oneboard", Key="salary/k1")


def test_get_pdf_falls_back_to_pdf_key_when_metadata_missing_filename():
    body = MagicMock()
    body.read.return_value = b"X"
    client = _client_with_exceptions()
    client.get_object.return_value = {"Body": body, "Metadata": {}}
    with patch.object(r2_storage, "_get_client", return_value=client):
        data, filename = r2_storage.get_pdf("cba", "fallback-key")
    assert data == b"X"
    assert filename == "fallback-key"


def test_get_pdf_returns_none_on_no_such_key():
    client = _client_with_exceptions()
    client.get_object.side_effect = _NoSuchKey()
    with patch.object(r2_storage, "_get_client", return_value=client):
        assert r2_storage.get_pdf("salary", "missing") is None


def test_get_pdf_returns_none_on_other_errors():
    client = _client_with_exceptions()
    client.get_object.side_effect = RuntimeError("network")
    with patch.object(r2_storage, "_get_client", return_value=client):
        assert r2_storage.get_pdf("salary", "k") is None


# ── delete_pdf ─────────────────────────────────────────────────────────────

def test_delete_pdf_calls_delete_object():
    client = _client_with_exceptions()
    with patch.object(r2_storage, "_get_client", return_value=client):
        r2_storage.delete_pdf("cba", "to-delete")
    client.delete_object.assert_called_once_with(Bucket="oneboard", Key="cba/to-delete")


def test_delete_pdf_swallows_errors():
    client = _client_with_exceptions()
    client.delete_object.side_effect = RuntimeError("nope")
    with patch.object(r2_storage, "_get_client", return_value=client):
        # Should not raise
        r2_storage.delete_pdf("salary", "k")


# ── list_pdfs ──────────────────────────────────────────────────────────────

def test_list_pdfs_returns_normalized_entries():
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {
            "Contents": [
                {
                    "Key": "salary/aaa",
                    "Size": 12345,
                    "LastModified": datetime(2026, 1, 2, 3, 4, 5),
                },
                {
                    "Key": "salary/bbb",
                    "Size": 999,
                    "LastModified": datetime(2026, 2, 1),
                },
            ]
        }
    ]
    client = _client_with_exceptions()
    client.get_paginator.return_value = paginator
    with patch.object(r2_storage, "_get_client", return_value=client):
        result = r2_storage.list_pdfs("salary")

    client.get_paginator.assert_called_once_with("list_objects_v2")
    paginator.paginate.assert_called_once_with(Bucket="oneboard", Prefix="salary/")
    assert result == [
        {"key": "aaa", "size": 12345, "modified": "2026-01-02T03:04:05"},
        {"key": "bbb", "size": 999, "modified": "2026-02-01T00:00:00"},
    ]


def test_list_pdfs_handles_empty_pages():
    paginator = MagicMock()
    paginator.paginate.return_value = [{}, {"Contents": []}]
    client = _client_with_exceptions()
    client.get_paginator.return_value = paginator
    with patch.object(r2_storage, "_get_client", return_value=client):
        assert r2_storage.list_pdfs("cba") == []


def test_list_pdfs_returns_empty_on_error():
    client = _client_with_exceptions()
    client.get_paginator.side_effect = RuntimeError("boom")
    with patch.object(r2_storage, "_get_client", return_value=client):
        assert r2_storage.list_pdfs("salary") == []


# ── _get_client ────────────────────────────────────────────────────────────

def test_get_client_passes_env_vars_to_boto3(monkeypatch):
    monkeypatch.setenv("R2_ENDPOINT_URL", "https://r2.example/")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "AKID")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "SEK")

    fake_boto3 = MagicMock()
    with patch.dict("sys.modules", {"boto3": fake_boto3}):
        r2_storage._get_client()

    fake_boto3.client.assert_called_once_with(
        "s3",
        endpoint_url="https://r2.example/",
        aws_access_key_id="AKID",
        aws_secret_access_key="SEK",
        region_name="auto",
    )
