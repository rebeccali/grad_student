"""Tests for incremental Zotero WebDAV PDF sync."""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import zipfile
from pathlib import Path
from typing import Dict, Optional, Tuple
from unittest.mock import patch

import pytest

from grad_student.safety import SourceReadOnlyError
from grad_student.sync import (
    MAX_TITLE_BYTES,
    default_state_path,
    make_collision_title,
    sanitize_title,
    sync_library,
)
from grad_student.zotero_api import ZoteroClient, ZoteroConfig


def _chmod_tree(root: Path, dir_mode: int, file_mode: int) -> None:
    if not root.exists():
        return
    # Make directories writable first if relaxing permissions, or last if locking down.
    if dir_mode & 0o200:
        for dirpath, _, filenames in os.walk(root):
            os.chmod(dirpath, dir_mode)
            for name in filenames:
                os.chmod(Path(dirpath) / name, file_mode)
    else:
        for dirpath, _, filenames in os.walk(root, topdown=False):
            for name in filenames:
                os.chmod(Path(dirpath) / name, file_mode)
            os.chmod(dirpath, dir_mode)


def _write_prop(source: Path, key: str, prop_hash: str, mtime: str = "1700000000000") -> None:
    xml = f'<properties version="1"><mtime>{mtime}</mtime><hash>{prop_hash}</hash></properties>'
    (source / f"{key}.prop").write_text(xml, encoding="utf-8")


def _write_zip(
    source: Path,
    key: str,
    members: Dict[str, bytes],
    prop_hash: Optional[str] = None,
) -> None:
    zip_path = source / f"{key}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    computed_hash = prop_hash or hashlib.md5(zip_path.read_bytes()).hexdigest()
    _write_prop(source, key, computed_hash)


def _write_raw_filename_zip(
    source: Path,
    key: str,
    raw_filename: bytes,
    data: bytes,
    utf8_flag: bool = False,
    prop_hash: str = "raw-hash-001",
) -> None:
    """Create a valid ZIP whose local and central headers store exact *raw_filename* bytes."""
    zip_path = source / f"{key}.zip"
    # Build via zipfile with placeholder ASCII name of identical byte length, then patch raw bytes.
    placeholder = ("A" * len(raw_filename)).encode("ascii")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        info = zipfile.ZipInfo(placeholder.decode("ascii"))
        if utf8_flag:
            info.flag_bits |= 0x800
        zf.writestr(info, data)
    blob = bytearray(zip_path.read_bytes())
    # Replace both local file header and central directory occurrences of placeholder.
    idx = 0
    replaced = 0
    while True:
        pos = blob.find(placeholder, idx)
        if pos == -1:
            break
        blob[pos : pos + len(raw_filename)] = raw_filename
        idx = pos + len(raw_filename)
        replaced += 1
    assert replaced == 2
    if not utf8_flag:
        # Ensure bit 11 (0x800) is cleared in local header (offset 6) and central dir.
        flags = struct.unpack_from("<H", blob, 6)[0] & ~0x800
        struct.pack_into("<H", blob, 6, flags)
    zip_path.write_bytes(bytes(blob))
    _write_prop(source, key, prop_hash)


def _make_readonly_fixture(tmp_path: Path) -> Tuple[Path, Path, Path]:
    source = tmp_path / "webdav"
    source.mkdir()
    dest = tmp_path / "reading" / "papers"
    state_path = default_state_path(dest)
    return source, dest, state_path


def test_first_run_second_run_changed_hash_and_removal(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(
        source,
        "KEY00001",
        {"Turing - Computing Machinery.pdf": b"%PDF-1.4 v1"},
        prop_hash="hash-v1",
    )
    _write_zip(
        source,
        "KEY00002",
        {"index.html": b"<html>snapshot</html>", "style.css": b"body{}"},
        prop_hash="snap-v1",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)

        # Dry run touches nothing on disk.
        dry_out = io.StringIO()
        dry_report = sync_library(source, dest, state_path=state_path, dry_run=True, out=dry_out)
        assert dry_report.copied == 1
        assert dry_report.non_pdf_zips == 1
        assert dry_report.errors == 0
        assert not dest.exists()
        assert not state_path.exists()
        assert "COPY KEY00001" in dry_out.getvalue()

        # First real run copies 1 PDF and skips 1 web snapshot.
        report1 = sync_library(source, dest, state_path=state_path)
        assert report1.copied == 1
        assert report1.skipped == 0
        assert report1.updated == 0
        assert report1.removed == 0
        assert report1.non_pdf_zips == 1
        assert report1.errors == 0

        pdf_out = dest / "Computing Machinery" / "Computing Machinery.pdf"
        assert pdf_out.read_bytes() == b"%PDF-1.4 v1"
        assert (pdf_out.stat().st_mode & 0o777) == 0o644
        assert state_path.is_file()

        # Second run with no changes copies 0 and skips 1.
        report2 = sync_library(source, dest, state_path=state_path)
        assert report2.copied == 0
        assert report2.skipped == 1
        assert report2.updated == 0
        assert report2.removed == 0
        assert report2.non_pdf_zips == 1
        assert report2.errors == 0

        # Mutate source (simulate Zotero updating KEY00001 with new hash).
        _chmod_tree(source, 0o700, 0o600)
        _write_zip(
            source,
            "KEY00001",
            {"Turing - Computing Machinery.pdf": b"%PDF-1.4 v2"},
            prop_hash="hash-v2",
        )
        _chmod_tree(source, 0o555, 0o444)

        report3 = sync_library(source, dest, state_path=state_path)
        assert report3.copied == 0
        assert report3.skipped == 0
        assert report3.updated == 1
        assert report3.removed == 0
        assert report3.non_pdf_zips == 1
        assert pdf_out.read_bytes() == b"%PDF-1.4 v2"

        # Add an unrelated file outside reading/papers to verify it is never touched.
        untouched = tmp_path / "reading" / "keep.txt"
        untouched.write_text("safe", encoding="utf-8")

        # Remove KEY00001 from source (1 of 1 tracked PDF exceeds 20%, so allow_mass_delete is required).
        _chmod_tree(source, 0o700, 0o600)
        (source / "KEY00001.zip").unlink()
        (source / "KEY00001.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        report4 = sync_library(source, dest, state_path=state_path, allow_mass_delete=True)
        assert report4.copied == 0
        assert report4.removed == 1
        assert report4.non_pdf_zips == 1
        assert not pdf_out.exists()
        assert not pdf_out.parent.exists()
        assert untouched.read_text(encoding="utf-8") == "safe"

        state_data = json.loads(state_path.read_text(encoding="utf-8"))
        assert "KEY00001" not in state_data["entries"]
        assert "KEY00002" in state_data["entries"]
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_mass_deletion_guard_zero_zips_ratio_and_cap(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    # Create 5 PDFs so removing 1 is 20% (allowed) and removing 2 is 40% (refused).
    for idx in range(1, 6):
        _write_zip(
            source,
            f"PDF0000{idx}",
            {f"Paper {idx}.pdf": f"%PDF-1.4 #{idx}".encode("ascii")},
            prop_hash=f"h-{idx}",
        )

    try:
        _chmod_tree(source, 0o555, 0o444)
        r_init = sync_library(source, dest, state_path=state_path)
        assert r_init.copied == 5

        # Remove 2 of 5 (40% > 20%): must be refused and print held-back paths.
        _chmod_tree(source, 0o700, 0o600)
        for idx in (4, 5):
            (source / f"PDF0000{idx}.zip").unlink()
            (source / f"PDF0000{idx}.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        err = io.StringIO()
        r_refused = sync_library(source, dest, state_path=state_path, err=err)
        assert r_refused.removed == 0
        assert r_refused.errors == 1
        assert len(r_refused.held_back) == 2
        assert "HOLD BACK PDF00004" in err.getvalue()
        assert "HOLD BACK PDF00005" in err.getvalue()
        assert (dest / "Paper 4" / "Paper 4.pdf").is_file()
        assert (dest / "Paper 5" / "Paper 5.pdf").is_file()

        # Re-running with allow_mass_delete=True performs the 2 removals.
        r_allowed = sync_library(source, dest, state_path=state_path, allow_mass_delete=True)
        assert r_allowed.removed == 2
        assert r_allowed.errors == 0
        assert not (dest / "Paper 4" / "Paper 4.pdf").exists()
        assert not (dest / "Paper 5" / "Paper 5.pdf").exists()

        # Empty source (0 zips): NEVER delete anything even with allow_mass_delete=True.
        _chmod_tree(source, 0o700, 0o600)
        for idx in (1, 2, 3):
            (source / f"PDF0000{idx}.zip").unlink()
            (source / f"PDF0000{idx}.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        err_empty = io.StringIO()
        r_empty = sync_library(
            source,
            dest,
            state_path=state_path,
            allow_mass_delete=True,
            err=err_empty,
        )
        assert r_empty.removed == 0
        assert r_empty.errors == 1
        assert len(r_empty.held_back) == 3
        assert "zero .zip files" in err_empty.getvalue()
        for idx in (1, 2, 3):
            assert (dest / f"Paper {idx}" / f"Paper {idx}.pdf").is_file()
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_mass_deletion_guard_absolute_cap_of_10(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    # 60 tracked PDFs: 20% is 12, so absolute cap of 10 is smaller.
    for idx in range(1, 61):
        _write_zip(
            source,
            f"CAP{idx:05d}",
            {f"Volume {idx:02d}.pdf": f"%PDF-{idx}".encode("ascii")},
            prop_hash=f"cap-{idx}",
        )

    try:
        _chmod_tree(source, 0o555, 0o444)
        assert sync_library(source, dest, state_path=state_path).copied == 60

        # Remove 11 of 60 (18.3% <= 20%, but 11 > 10): must refuse without allow_mass_delete.
        _chmod_tree(source, 0o700, 0o600)
        for idx in range(50, 61):
            (source / f"CAP{idx:05d}.zip").unlink()
            (source / f"CAP{idx:05d}.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        err = io.StringIO()
        r_refused = sync_library(source, dest, state_path=state_path, err=err)
        assert r_refused.removed == 0
        assert r_refused.errors == 1
        assert len(r_refused.held_back) == 11
        assert (dest / "Volume 60" / "Volume 60.pdf").is_file()

        # Restoring 1 (so only 10 are removed, <= min(10, 12)) succeeds without flag.
        _chmod_tree(source, 0o700, 0o600)
        _write_zip(source, "CAP00050", {"Volume 50.pdf": b"%PDF-50"}, prop_hash="cap-50")
        _chmod_tree(source, 0o555, 0o444)

        r_ok = sync_library(source, dest, state_path=state_path)
        assert r_ok.removed == 10
        assert r_ok.errors == 0
        assert (dest / "Volume 50" / "Volume 50.pdf").is_file()
        assert not (dest / "Volume 60" / "Volume 60.pdf").exists()
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_title_collision_and_sanitization(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "AAAA1111", {"Shared Paper Title.pdf": b"%PDF-1"}, prop_hash="h1")
    _write_zip(source, "BBBB2222", {"shared paper title.pdf": b"%PDF-2"}, prop_hash="h2")
    _write_zip(source, "CCCC3333", {"..leading/slash:colon.pdf": b"%PDF-3"}, prop_hash="h3")

    try:
        _chmod_tree(source, 0o555, 0o444)
        report = sync_library(source, dest, state_path=state_path)
        assert report.copied == 3
        assert report.errors == 0

        first = dest / "Shared Paper Title (AAAA1111)" / "Shared Paper Title (AAAA1111).pdf"
        second = dest / "shared paper title (BBBB2222)" / "shared paper title (BBBB2222).pdf"
        assert first.read_bytes() == b"%PDF-1"
        assert second.read_bytes() == b"%PDF-2"

        # Sanitized title has no leading dot, no slash, and no colon.
        state = json.loads(state_path.read_text(encoding="utf-8"))
        c_folder = state["entries"]["CCCC3333"]["folder_name"]
        assert not c_folder.startswith(".")
        assert "/" not in c_folder
        assert ":" not in c_folder
        assert (dest / c_folder / f"{c_folder}.pdf").read_bytes() == b"%PDF-3"

        # Re-run keeps both colliding folders stable with 0 copies.
        report2 = sync_library(source, dest, state_path=state_path)
        assert report2.copied == 0
        assert report2.skipped == 3
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_long_multibyte_title_truncation_within_150_bytes() -> None:
    long_title = "É" * 100  # 200 UTF-8 bytes
    sanitized = sanitize_title(long_title)
    assert len(sanitized.encode("utf-8")) <= MAX_TITLE_BYTES

    collided = make_collision_title(sanitized, "KEY99999")
    assert collided.endswith(" [KEY99999]")
    assert len(collided.encode("utf-8")) <= MAX_TITLE_BYTES


def test_odd_filename_encodings_utf8_and_cp437_preserved_in_state(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)

    # 1. Valid UTF-8 bytes stored WITHOUT the zip UTF-8 flag bit (causes mojibake if naive cp437).
    utf8_name = "Noether – Invariante Variationsprobleme.pdf"
    utf8_raw = utf8_name.encode("utf-8")
    _write_raw_filename_zip(
        source,
        "UTF80001",
        raw_filename=utf8_raw,
        data=b"%PDF-utf8",
        utf8_flag=False,
        prop_hash="h-utf8",
    )

    # 2. Invalid UTF-8 bytes that are valid cp437 (0x82 = é, 0x94 = ö in cp437).
    cp437_raw = b"Poincar\x82 - M\x82canique C\x82leste.pdf"
    _write_raw_filename_zip(
        source,
        "CP437001",
        raw_filename=cp437_raw,
        data=b"%PDF-cp437",
        utf8_flag=False,
        prop_hash="h-cp437",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)
        report = sync_library(source, dest, state_path=state_path)
        assert report.copied == 2
        assert report.errors == 0

        state = json.loads(state_path.read_text(encoding="utf-8"))
        e_utf8 = state["entries"]["UTF80001"]
        assert e_utf8["pdf_filename"] == utf8_name
        assert e_utf8["pdf_filename_encoding"] == "utf-8"
        assert bytes.fromhex(e_utf8["pdf_filename_raw_hex"]) == utf8_raw
        assert (dest / e_utf8["output_path"]).read_bytes() == b"%PDF-utf8"

        e_cp = state["entries"]["CP437001"]
        assert e_cp["pdf_filename"] == cp437_raw.decode("cp437")
        assert e_cp["pdf_filename_encoding"] == "cp437"
        assert bytes.fromhex(e_cp["pdf_filename_raw_hex"]) == cp437_raw
        assert (dest / e_cp["output_path"]).read_bytes() == b"%PDF-cp437"
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_refuses_writable_source_in_sync_library(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "WRIT0001", {"Paper.pdf": b"%PDF-1"}, prop_hash="h1")

    with pytest.raises(SourceReadOnlyError):
        sync_library(source, dest, state_path=state_path)
    assert not dest.exists()
    assert not state_path.exists()


def test_mocked_zotero_api_enriches_title_and_metadata(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "ATT12345", {"messy_scan_001.pdf": b"%PDF-zotero"}, prop_hash="hz1")

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    api_payloads = {
        "https://api.zotero.org/users/777/items/ATT12345": {
            "key": "ATT12345",
            "data": {"key": "ATT12345", "itemType": "attachment", "parentItem": "PAR98765"},
        },
        "https://api.zotero.org/users/777/items/PAR98765": {
            "key": "PAR98765",
            "data": {
                "key": "PAR98765",
                "title": "On the Geometry of Synthetic Flows",
                "creators": [
                    {"firstName": "Ari", "lastName": "Gravelwing"},
                    {"firstName": "Sola", "lastName": "Driftstep"},
                ],
                "date": "2020-03-15",
                "DOI": "10.1000/synthetic.2020",
                "extra": "Citation Key: gravelwing2020geometry",
            },
        },
    }

    def fake_urlopen(req, timeout=15.0):
        return _FakeResp(json.dumps(api_payloads[req.full_url]).encode("utf-8"))

    client = ZoteroClient(ZoteroConfig(api_key="fake-key", user_id="777"))

    try:
        _chmod_tree(source, 0o555, 0o444)
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            report = sync_library(source, dest, state_path=state_path, zotero_client=client)

        assert report.copied == 1
        assert report.errors == 0

        expected = (
            dest
            / "On the Geometry of Synthetic Flows"
            / "On the Geometry of Synthetic Flows.pdf"
        )
        assert expected.read_bytes() == b"%PDF-zotero"

        state = json.loads(state_path.read_text(encoding="utf-8"))
        entry = state["entries"]["ATT12345"]
        assert entry["title"] == "On the Geometry of Synthetic Flows"
        assert entry["zotero"] == {
            "title": "On the Geometry of Synthetic Flows",
            "creators": ["Ari Gravelwing", "Sola Driftstep"],
            "year": "2020",
            "doi": "10.1000/synthetic.2020",
            "citekey": "gravelwing2020geometry",
            "parent_key": "PAR98765",
            "sort_creators": ["Gravelwing, Ari", "Driftstep, Sola"],
        }
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_adding_zotero_key_later_updates_existing_fallback_paper(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "ATT55555", {"fallback_name.pdf": b"%PDF-body"}, prop_hash="h-same")

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    api_payloads = {
        "https://api.zotero.org/users/777/items/ATT55555": {
            "key": "ATT55555",
            "data": {"key": "ATT55555", "itemType": "attachment", "parentItem": "PAR55555"},
        },
        "https://api.zotero.org/users/777/items/PAR55555": {
            "key": "PAR55555",
            "data": {
                "key": "PAR55555",
                "title": "Clean Canonical Title",
                "creators": [],
                "date": "2022",
                "DOI": "",
                "extra": "Citation Key: clean2022",
            },
        },
    }

    def fake_urlopen(req, timeout=15.0):
        return _FakeResp(json.dumps(api_payloads[req.full_url]).encode("utf-8"))

    try:
        _chmod_tree(source, 0o555, 0o444)

        # First sync without API key uses fallback title.
        r1 = sync_library(source, dest, state_path=state_path, zotero_client=None)
        assert r1.copied == 1
        old_pdf = dest / "fallback_name" / "fallback_name.pdf"
        assert old_pdf.exists()
        original_inode = old_pdf.stat().st_ino

        # Later sync WITH API key moves the existing copy (no re-extraction, no duplicate)
        # and removes the old empty folder.
        client = ZoteroClient(ZoteroConfig(api_key="fake-key", user_id="777"))
        with (
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            patch(
                "grad_student.sync._extract_pdf_atomically",
                side_effect=AssertionError("should move existing PDF instead of re-extracting"),
            ),
        ):
            r2 = sync_library(source, dest, state_path=state_path, zotero_client=client)
        assert r2.updated == 1
        assert r2.copied == 0
        assert r2.errors == 0
        assert not old_pdf.exists()
        assert not old_pdf.parent.exists()
        new_pdf = dest / "Clean Canonical Title" / "Clean Canonical Title.pdf"
        assert new_pdf.read_bytes() == b"%PDF-body"
        assert new_pdf.stat().st_ino == original_inode
        assert list(dest.rglob("*.pdf")) == [new_pdf]

        # Subsequent sync with same API key skips without calling API again.
        with patch("urllib.request.urlopen", side_effect=AssertionError("should not call API")):
            r3 = sync_library(source, dest, state_path=state_path, zotero_client=client)
        assert r3.skipped == 1
        assert r3.copied == 0
        assert r3.updated == 0
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_title_change_keeps_nonempty_old_folder_and_refuses_tampered_move(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "MOV00001", {"old_name_1.pdf": b"%PDF-move-1"}, prop_hash="hm1")
    _write_zip(source, "MOV00002", {"old_name_2.pdf": b"%PDF-move-2"}, prop_hash="hm2")

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    api_payloads = {
        "https://api.zotero.org/users/777/items/MOV00001": {
            "key": "MOV00001",
            "data": {"key": "MOV00001", "itemType": "attachment", "parentItem": "PM1"},
        },
        "https://api.zotero.org/users/777/items/PM1": {
            "key": "PM1",
            "data": {"key": "PM1", "title": "Renamed Paper One"},
        },
        "https://api.zotero.org/users/777/items/MOV00002": {
            "key": "MOV00002",
            "data": {"key": "MOV00002", "itemType": "attachment", "parentItem": "PM2"},
        },
        "https://api.zotero.org/users/777/items/PM2": {
            "key": "PM2",
            "data": {"key": "PM2", "title": "Renamed Paper Two"},
        },
    }

    def fake_urlopen(req, timeout=15.0):
        return _FakeResp(json.dumps(api_payloads[req.full_url]).encode("utf-8"))

    try:
        _chmod_tree(source, 0o555, 0o444)
        assert sync_library(source, dest, state_path=state_path).copied == 2

        # Leave an extra note in old_name_1's folder -> folder must NOT be deleted on move.
        extra_note = dest / "old_name_1" / "reader-notes.md"
        extra_note.write_text("my highlights", encoding="utf-8")

        # Tamper with old_name_2's PDF -> move must refuse and create no duplicate.
        tampered = dest / "old_name_2" / "old_name_2.pdf"
        tampered.write_bytes(b"%PDF-USER-EDITED")

        client = ZoteroClient(ZoteroConfig(api_key="fake-key", user_id="777"))
        err = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r2 = sync_library(source, dest, state_path=state_path, zotero_client=client, err=err)

        assert r2.updated == 1
        assert r2.errors == 1
        # MOV00001 moved cleanly while preserving extra_note in old_name_1.
        assert (dest / "Renamed Paper One" / "Renamed Paper One.pdf").read_bytes() == b"%PDF-move-1"
        assert not (dest / "old_name_1" / "old_name_1.pdf").exists()
        assert extra_note.read_text(encoding="utf-8") == "my highlights"
        # MOV00002 was left untouched with no duplicate created.
        assert tampered.read_bytes() == b"%PDF-USER-EDITED"
        assert not (dest / "Renamed Paper Two").exists()
        assert "MOV00002" in err.getvalue()
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_corrupt_zip_and_bad_prop_count_as_errors_without_aborting(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "GOOD0001", {"Valid Paper.pdf": b"%PDF-good"}, prop_hash="h-good")
    (source / "BADZIP01.zip").write_bytes(b"not a valid zip archive")
    _write_prop(source, "BADZIP01", "h-badzip")
    _write_zip(source, "BADPRP01", {"Ignored.pdf": b"%PDF-x"}, prop_hash="unused")
    (source / "BADPRP01.prop").write_text("<properties><broken", encoding="utf-8")

    try:
        _chmod_tree(source, 0o555, 0o444)
        err = io.StringIO()
        report = sync_library(source, dest, state_path=state_path, err=err)
        assert report.copied == 1
        assert report.errors == 2
        assert (dest / "Valid Paper" / "Valid Paper.pdf").read_bytes() == b"%PDF-good"
        assert "BADZIP01" in err.getvalue()
        assert "BADPRP01" in err.getvalue()
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_zotero_api_failure_falls_back_to_pdf_filename(tmp_path: Path) -> None:
    import urllib.error

    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "FALL0001", {"Fallback Study.pdf": b"%PDF-fb"}, prop_hash="h-fb")

    def boom(req, timeout=15.0):
        raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, None)

    client = ZoteroClient(ZoteroConfig(api_key="fake-key", user_id="777"), sleep_fn=lambda _: None)

    try:
        _chmod_tree(source, 0o555, 0o444)
        err = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=boom):
            report = sync_library(source, dest, state_path=state_path, zotero_client=client, err=err)
        assert report.copied == 1
        assert report.errors == 0
        assert (dest / "Fallback Study" / "Fallback Study.pdf").read_bytes() == b"%PDF-fb"
        assert "WARNING [FALL0001]" in err.getvalue()
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_case_only_title_update_preserves_pdf(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "CASE0001", {"sample title.pdf": b"%PDF-case"}, prop_hash="h-case")

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    api_payloads = {
        "https://api.zotero.org/users/777/items/CASE0001": {
            "key": "CASE0001",
            "data": {"key": "CASE0001", "itemType": "attachment", "parentItem": "PARCASE1"},
        },
        "https://api.zotero.org/users/777/items/PARCASE1": {
            "key": "PARCASE1",
            "data": {
                "key": "PARCASE1",
                "title": "Sample Title",
                "creators": [],
                "date": "2024",
                "DOI": "",
                "extra": "",
            },
        },
    }

    def fake_urlopen(req, timeout=15.0):
        return _FakeResp(json.dumps(api_payloads[req.full_url]).encode("utf-8"))

    try:
        _chmod_tree(source, 0o555, 0o444)
        r1 = sync_library(source, dest, state_path=state_path)
        assert r1.copied == 1

        client = ZoteroClient(ZoteroConfig(api_key="fake-key", user_id="777"))
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r2 = sync_library(source, dest, state_path=state_path, zotero_client=client)
        assert r2.updated == 1
        assert (dest / "Sample Title" / "Sample Title.pdf").read_bytes() == b"%PDF-case"
        assert os.listdir(dest) == ["Sample Title"]
        assert os.listdir(dest / "Sample Title") == ["Sample Title.pdf"]
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_tampered_state_or_modified_output_is_not_deleted(tmp_path: Path) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    _write_zip(source, "SAFE0001", {"Paper One.pdf": b"%PDF-1.4 paper one"}, prop_hash="h1")
    _write_zip(source, "KEEP0002", {"Paper Two.pdf": b"%PDF-1.4 paper two"}, prop_hash="h2")

    try:
        _chmod_tree(source, 0o555, 0o444)
        r1 = sync_library(source, dest, state_path=state_path)
        assert r1.copied == 2

        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["entries"]["SAFE0001"]["output_size"] == len(b"%PDF-1.4 paper one")
        assert len(state["entries"]["SAFE0001"]["output_sha256"]) == 64

        # Place an unrelated file in dest and tamper state to point SAFE0001 at it.
        unrelated_dir = dest / "User Notes"
        unrelated_dir.mkdir()
        unrelated_file = unrelated_dir / "important.txt"
        unrelated_file.write_text("do not delete me", encoding="utf-8")

        state["entries"]["SAFE0001"]["output_path"] = "User Notes/important.txt"
        state_path.write_text(json.dumps(state), encoding="utf-8")

        # Remove SAFE0001 from source; sync must refuse to delete important.txt and report an error.
        _chmod_tree(source, 0o700, 0o600)
        (source / "SAFE0001.zip").unlink()
        (source / "SAFE0001.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        err = io.StringIO()
        r2 = sync_library(
            source,
            dest,
            state_path=state_path,
            allow_mass_delete=True,
            err=err,
        )
        assert r2.removed == 0
        assert r2.errors == 1
        assert "SAFE0001" in err.getvalue()
        assert unrelated_file.read_text(encoding="utf-8") == "do not delete me"
        assert (dest / "Paper One" / "Paper One.pdf").read_bytes() == b"%PDF-1.4 paper one"
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_zip_without_prop_hashes_readonly_and_keeps_old_output_on_hash_error(
    tmp_path: Path,
) -> None:
    source, dest, state_path = _make_readonly_fixture(tmp_path)
    # Create a zip with NO .prop, plus an orphan .prop with no zip.
    zip_path = source / "NOPROP01.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Solo Attachment.pdf", b"%PDF-1.4 solo v1")
    _write_prop(source, "ORPHAN99", "orphan-hash")

    try:
        _chmod_tree(source, 0o555, 0o444)

        r1 = sync_library(source, dest, state_path=state_path)
        assert r1.copied == 1
        assert r1.errors == 0
        pdf_out = dest / "Solo Attachment" / "Solo Attachment.pdf"
        assert pdf_out.read_bytes() == b"%PDF-1.4 solo v1"

        state1 = json.loads(state_path.read_text(encoding="utf-8"))
        assert "NOPROP01" in state1["entries"]
        assert "ORPHAN99" not in state1["entries"]
        assert state1["entries"]["NOPROP01"]["prop_hash"].startswith("zip-md5:")

        # Second run skips unchanged zip-without-prop.
        r2 = sync_library(source, dest, state_path=state_path)
        assert r2.copied == 0
        assert r2.skipped == 1
        assert r2.errors == 0

        # If hashing the zip fails on a later run, record an error and preserve the old output.
        err = io.StringIO()
        with patch("grad_student.sync._md5_file", side_effect=OSError("I/O read error")):
            r3 = sync_library(source, dest, state_path=state_path, err=err)
        assert r3.errors == 1
        assert r3.removed == 0
        assert "NOPROP01" in err.getvalue()
        assert pdf_out.read_bytes() == b"%PDF-1.4 solo v1"
        state3 = json.loads(state_path.read_text(encoding="utf-8"))
        assert "NOPROP01" in state3["entries"]

        # Updating the zip contents without a .prop updates the PDF cleanly.
        _chmod_tree(source, 0o700, 0o600)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Solo Attachment.pdf", b"%PDF-1.4 solo v2")
        _chmod_tree(source, 0o555, 0o444)

        r4 = sync_library(source, dest, state_path=state_path)
        assert r4.updated == 1
        assert r4.errors == 0
        assert pdf_out.read_bytes() == b"%PDF-1.4 solo v2"
    finally:
        _chmod_tree(source, 0o700, 0o600)
