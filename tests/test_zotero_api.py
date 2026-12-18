"""Tests for optional Zotero Web API client and metadata parsing."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from typing import Dict, Optional
from unittest.mock import patch

import pytest

from grad_student.zotero_api import (
    ZoteroAPIError,
    ZoteroClient,
    ZoteroConfig,
    extract_metadata_from_item,
    load_zotero_config,
    parse_citekey,
    parse_env_file,
)


class _FakeHTTPResponse(io.BytesIO):
    def __init__(self, data: bytes, headers: Optional[Dict[str, str]] = None) -> None:
        super().__init__(data)
        self.headers = headers or {}

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def test_parse_env_file_and_precedence(tmp_path: Path) -> None:
    env_file = tmp_path / "zotero.env"
    env_file.write_text(
        "# Zotero credentials\n"
        "export ZOTERO_API_KEY='file-key'\n"
        'ZOTERO_USER_ID="12345"\n',
        encoding="utf-8",
    )

    assert parse_env_file(env_file) == {
        "ZOTERO_API_KEY": "file-key",
        "ZOTERO_USER_ID": "12345",
    }

    cfg = load_zotero_config(env={}, env_file=env_file)
    assert cfg == ZoteroConfig(api_key="file-key", user_id="12345")

    cfg_override = load_zotero_config(
        env={"ZOTERO_API_KEY": "env-key"},
        env_file=env_file,
    )
    assert cfg_override == ZoteroConfig(api_key="env-key", user_id="12345")

    assert load_zotero_config(env={}, env_file=tmp_path / "missing.env") is None


def test_parse_citekey_and_metadata_extraction() -> None:
    payload = {
        "key": "PARENT01",
        "meta": {"parsedDate": "2021-07-01"},
        "data": {
            "key": "PARENT01",
            "title": "Spectral Methods for Dynamical Systems",
            "creators": [
                {"creatorType": "author", "firstName": "Ada", "lastName": "Lovelace"},
                {"creatorType": "author", "name": "Analytical Engine Consortium"},
            ],
            "date": "July 2021",
            "DOI": "10.1234/spectral.2021",
            "extra": "arXiv: 2107.00001\nCitation Key: lovelace2021spectral\nPublisher: Example",
        },
    }
    meta = extract_metadata_from_item(payload, parent_key="PARENT01")
    assert meta.title == "Spectral Methods for Dynamical Systems"
    assert meta.creators == ["Ada Lovelace", "Analytical Engine Consortium"]
    assert meta.year == "2021"
    assert meta.doi == "10.1234/spectral.2021"
    assert meta.citekey == "lovelace2021spectral"
    assert meta.parent_key == "PARENT01"
    assert parse_citekey("No citekey here") is None


def test_client_fetches_attachment_then_parent_with_caching() -> None:
    responses: Dict[str, dict] = {
        "https://api.zotero.org/users/999/items/ATT00001": {
            "key": "ATT00001",
            "data": {"key": "ATT00001", "itemType": "attachment", "parentItem": "PAR00001"},
        },
        "https://api.zotero.org/users/999/items/ATT00002": {
            "key": "ATT00002",
            "data": {"key": "ATT00002", "itemType": "attachment", "parentItem": "PAR00001"},
        },
        "https://api.zotero.org/users/999/items/PAR00001": {
            "key": "PAR00001",
            "data": {
                "key": "PAR00001",
                "title": "Synthetic Fluids Paper",
                "creators": [{"firstName": "Grace", "lastName": "Hopper"}],
                "date": "2019",
                "DOI": "10.5555/fluids",
                "extra": "Citation Key: hopper2019fluids",
            },
        },
    }
    calls = []

    def fake_urlopen(req, timeout=15.0):
        calls.append((req.full_url, req.get_header("Zotero-api-key")))
        payload = responses[req.full_url]
        return _FakeHTTPResponse(json.dumps(payload).encode("utf-8"))

    client = ZoteroClient(ZoteroConfig(api_key="test-key", user_id="999"))
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        meta1 = client.lookup_attachment_metadata("ATT00001")
        meta2 = client.lookup_attachment_metadata("ATT00002")

    assert meta1 is not None and meta1.title == "Synthetic Fluids Paper"
    assert meta1.citekey == "hopper2019fluids"
    assert meta2 == meta1
    # Parent was fetched only once thanks to caching.
    assert len(calls) == 3
    assert all(key == "test-key" for _, key in calls)


def test_client_discovers_user_id_and_handles_404_and_500() -> None:
    def fake_urlopen(req, timeout=15.0):
        if req.full_url.endswith("/keys/current"):
            return _FakeHTTPResponse(json.dumps({"userID": 4242}).encode("utf-8"))
        if req.full_url.endswith("/items/MISSING1"):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, None)

    client = ZoteroClient(ZoteroConfig(api_key="key-only", user_id=None))
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert client.lookup_attachment_metadata("MISSING1") is None
        with pytest.raises(ZoteroAPIError, match="HTTP 500"):
            client.lookup_attachment_metadata("BOOM0001")


def test_client_respects_backoff_and_retry_after_and_redacts_key() -> None:
    secret_key = "SUPER_SECRET_ZOTERO_KEY_12345"
    cfg = ZoteroConfig(api_key=secret_key, user_id="999")
    assert secret_key not in repr(cfg)

    sleeps = []
    now = [100.0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    attempt = [0]

    def fake_urlopen(req, timeout=15.0):
        attempt[0] += 1
        if attempt[0] == 1:
            # First call hits 429 with Retry-After: 3
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {"Retry-After": "3"}, None
            )
        if attempt[0] == 2:
            # Retry succeeds, returning Backoff: 2 header for the NEXT request.
            return _FakeHTTPResponse(
                json.dumps({"key": "ITEM0001", "data": {"key": "ITEM0001", "title": "First"}}).encode("utf-8"),
                headers={"Backoff": "2"},
            )
        if attempt[0] == 3:
            # Second item lookup succeeds after waiting for Backoff: 2.
            return _FakeHTTPResponse(
                json.dumps({"key": "ITEM0002", "data": {"key": "ITEM0002", "title": "Second"}}).encode("utf-8"),
            )
        # Error echoing the secret key must redact it.
        raise urllib.error.HTTPError(
            req.full_url, 403, f"Forbidden for key {secret_key}", {}, None
        )

    client = ZoteroClient(
        cfg,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: now[0],
    )
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        item1 = client.get_item("ITEM0001")
        item2 = client.get_item("ITEM0002")
        assert item1 is not None and item1["data"]["title"] == "First"
        assert item2 is not None and item2["data"]["title"] == "Second"
        assert sleeps == [3.0, 2.0]

        with pytest.raises(ZoteroAPIError) as exc_info:
            client.get_item("ITEM0003")
        assert secret_key not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)


def test_client_prefetch_attachments_batches_requests() -> None:
    calls = []

    def fake_urlopen(req, timeout=15.0):
        calls.append(req.full_url)
        if "itemKey=ATT1%2CATT2%2CATT3" in req.full_url:
            return _FakeHTTPResponse(
                json.dumps(
                    [
                        {"key": "ATT1", "data": {"key": "ATT1", "parentItem": "PAR1"}},
                        {"key": "ATT2", "data": {"key": "ATT2", "parentItem": "PAR2"}},
                        # ATT3 omitted -> cached as None (not found)
                    ]
                ).encode("utf-8")
            )
        if "itemKey=PAR1%2CPAR2" in req.full_url:
            return _FakeHTTPResponse(
                json.dumps(
                    [
                        {
                            "key": "PAR1",
                            "data": {
                                "key": "PAR1",
                                "title": "Paper One",
                                "date": "2024",
                                "extra": "Citation Key: p1",
                            },
                        },
                        {
                            "key": "PAR2",
                            "data": {
                                "key": "PAR2",
                                "title": "Paper Two",
                                "date": "2025",
                            },
                        },
                    ]
                ).encode("utf-8")
            )
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    client = ZoteroClient(ZoteroConfig(api_key="batch-key", user_id="999"))
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        client.prefetch_attachments(["ATT1", "ATT2", "ATT3"])
        m1 = client.lookup_attachment_metadata("ATT1")
        m2 = client.lookup_attachment_metadata("ATT2")
        m3 = client.lookup_attachment_metadata("ATT3")

    assert len(calls) == 2
    assert m1 is not None and m1.title == "Paper One" and m1.citekey == "p1"
    assert m2 is not None and m2.title == "Paper Two" and m2.year == "2025"
    assert m3 is None
