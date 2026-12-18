"""Tests for optional Zotero Web API client and metadata parsing."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from typing import Dict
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
