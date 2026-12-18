"""Tests for PDF XMP/Info metadata embedding, unique series names, and duplicate collapsing."""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from typing import Dict, Optional, Tuple
from unittest.mock import patch

import pytest

from grad_student.pdf_metadata import (
    PaperMetadata,
    parse_pdf_filename_metadata,
    resolve_paper_metadata,
    write_pdf_metadata,
)
from grad_student.safety import file_size_and_sha256
from grad_student.sync import default_state_path, sync_library
from grad_student.zotero_api import ZoteroClient, ZoteroConfig, ZoteroMetadata

try:
    import pikepdf
    from lxml import etree
except ImportError:  # pragma: no cover - optional dependency
    pikepdf = None
    etree = None

requires_pikepdf = pytest.mark.skipif(
    pikepdf is None or etree is None,
    reason="pikepdf is not installed",
)

_XMP_NS = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "dc": "http://purl.org/dc/elements/1.1/",
    "calibre": "http://calibre-ebook.com/xmp-namespace",
}


def _chmod_tree(root: Path, dir_mode: int, file_mode: int) -> None:
    if not root.exists():
        return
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


def _make_real_pdf_bytes(
    marker: str,
    junk_title: Optional[str] = None,
    junk_author: Optional[str] = None,
) -> bytes:
    """Create a real, valid single-page PDF with unique content *marker*."""
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    # Embed marker as a distinct PDF content stream so distinct papers have distinct SHA-256.
    pdf.pages[0].Contents = pdf.make_stream(f"% marker:{marker}\n".encode("utf-8"))
    if junk_title is not None:
        pdf.docinfo["/Title"] = junk_title
    if junk_author is not None:
        pdf.docinfo["/Author"] = junk_author
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _read_embedded_metadata(pdf_path: Path) -> Dict[str, object]:
    with pikepdf.open(pdf_path) as pdf:
        info_title = str(pdf.docinfo.get("/Title", "")) if "/Title" in pdf.docinfo else None
        info_author = str(pdf.docinfo.get("/Author", "")) if "/Author" in pdf.docinfo else None
        raw_xmp = bytes(pdf.Root.Metadata.read_bytes())

    root = etree.fromstring(raw_xmp)
    series_vals = [e.text for e in root.xpath("//calibre:series/rdf:value", namespaces=_XMP_NS)]
    dc_titles = [e.text for e in root.xpath("//dc:title//rdf:li", namespaces=_XMP_NS)]
    dc_creators = [e.text for e in root.xpath("//dc:creator//rdf:li", namespaces=_XMP_NS)]
    dc_dates = [e.text for e in root.xpath("//dc:date//rdf:li", namespaces=_XMP_NS)]
    return {
        "info_title": info_title,
        "info_author": info_author,
        "calibre_series": series_vals[0] if series_vals else None,
        "dc_title": dc_titles[0] if dc_titles else None,
        "dc_creators": dc_creators,
        "dc_date": dc_dates[0] if dc_dates else None,
    }


def _write_attachment(
    source: Path,
    key: str,
    filename: str,
    pdf_bytes: bytes,
    prop_hash: str,
) -> None:
    zip_path = source / f"{key}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, pdf_bytes)
    (source / f"{key}.prop").write_text(
        f'<properties version="1"><mtime>1700000000000</mtime><hash>{prop_hash}</hash></properties>',
        encoding="utf-8",
    )


def _setup_dirs(tmp_path: Path) -> Tuple[Path, Path, Path]:
    source = tmp_path / "webdav"
    source.mkdir()
    dest = tmp_path / "reading" / "papers"
    return source, dest, default_state_path(dest)


def test_parse_pdf_filename_metadata_patterns() -> None:
    m1 = parse_pdf_filename_metadata("Lovelace et al. - 2024 - Synthetic Atmospheric Dynamics.pdf")
    assert m1 == PaperMetadata(
        title="Synthetic Atmospheric Dynamics",
        authors=["Lovelace et al."],
        year="2024",
    )

    m2 = parse_pdf_filename_metadata("Curie and Meitner - 1938 - Nuclear Fission Notes.pdf")
    assert m2 == PaperMetadata(
        title="Nuclear Fission Notes",
        authors=["Curie", "Meitner"],
        year="1938",
    )

    m3 = parse_pdf_filename_metadata("Noether - Invariant Variational Problems.pdf")
    assert m3 == PaperMetadata(
        title="Invariant Variational Problems",
        authors=["Noether"],
        year=None,
    )

    m4 = parse_pdf_filename_metadata("2025 - Global Ocean Heat Review.pdf")
    assert m4 == PaperMetadata(
        title="Global Ocean Heat Review",
        authors=[],
        year="2025",
    )

    m5 = parse_pdf_filename_metadata("Euler et al_2019_Graph_Cycles.pdf")
    assert m5 == PaperMetadata(
        title="Graph Cycles",
        authors=["Euler et al"],
        year="2019",
    )

    m6 = parse_pdf_filename_metadata("download.pdf")
    assert m6 == PaperMetadata(title="download", authors=[], year=None)

    zot = ZoteroMetadata(
        title="Canonical Zotero Title",
        creators=["Ada Lovelace", "Charles Babbage"],
        year="1843",
    )
    resolved = resolve_paper_metadata("messy_scan.pdf", zot)
    assert resolved == PaperMetadata(
        title="Canonical Zotero Title",
        authors=["Ada Lovelace", "Charles Babbage"],
        year="1843",
    )


@requires_pikepdf
def test_sync_embeds_xmp_and_info_overwriting_junk_and_records_post_metadata_sha(
    tmp_path: Path,
) -> None:
    source, dest, state_path = _setup_dirs(tmp_path)
    raw_pdf = _make_real_pdf_bytes(
        "paper-a",
        junk_title="orcid_button-web",
        junk_author="Unknown Scanner",
    )
    _write_attachment(
        source,
        "META0001",
        "Curie and Meitner - 2024 - Radiative Transfer in Ice Sheets.pdf",
        raw_pdf,
        prop_hash="h-meta-1",
    )
    # Keep a second PDF so removing META0001 later is tested cleanly with allow_mass_delete.
    _write_attachment(
        source,
        "KEEP0001",
        "Noether - 2022 - Symmetry Conservation.pdf",
        _make_real_pdf_bytes("paper-keep"),
        prop_hash="h-keep-1",
    )
    source_zip_sha_before = hashlib.sha256((source / "META0001.zip").read_bytes()).hexdigest()

    try:
        _chmod_tree(source, 0o555, 0o444)
        report = sync_library(source, dest, state_path=state_path)
        assert report.copied == 2
        assert report.errors == 0

        # Source zip was never modified.
        assert hashlib.sha256((source / "META0001.zip").read_bytes()).hexdigest() == source_zip_sha_before

        out_pdf = dest / "Radiative Transfer in Ice Sheets" / "Radiative Transfer in Ice Sheets.pdf"
        assert out_pdf.is_file()
        embedded = _read_embedded_metadata(out_pdf)
        assert embedded == {
            "info_title": "Radiative Transfer in Ice Sheets",
            "info_author": "Curie, Meitner",
            "calibre_series": "Radiative Transfer in Ice Sheets",
            "dc_title": "Radiative Transfer in Ice Sheets",
            "dc_creators": ["Curie", "Meitner"],
            "dc_date": "2024",
        }

        # State stores the post-metadata size and sha256 (distinct from raw source_pdf_sha256).
        state = json.loads(state_path.read_text(encoding="utf-8"))
        entry = state["entries"]["META0001"]
        actual_size, actual_sha = file_size_and_sha256(out_pdf)
        assert entry["metadata_embedded"] is True
        assert entry["output_size"] == actual_size
        assert entry["output_sha256"] == actual_sha
        assert entry["source_pdf_sha256"] == hashlib.sha256(raw_pdf).hexdigest()
        assert entry["output_sha256"] != entry["source_pdf_sha256"]

        # Second run skips both cleanly.
        report2 = sync_library(source, dest, state_path=state_path)
        assert report2.copied == 0
        assert report2.skipped == 2
        assert report2.updated == 0
        assert report2.errors == 0

        # Deleting META0001 passes PR #1's post-metadata sha256 verification.
        _chmod_tree(source, 0o700, 0o600)
        (source / "META0001.zip").unlink()
        (source / "META0001.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        report3 = sync_library(source, dest, state_path=state_path, allow_mass_delete=True)
        assert report3.removed == 1
        assert report3.errors == 0
        assert not out_pdf.exists()
    finally:
        _chmod_tree(source, 0o700, 0o600)


@requires_pikepdf
def test_unique_series_disambiguation_authors_year_and_key(tmp_path: Path) -> None:
    source, dest, state_path = _setup_dirs(tmp_path)

    # Pair 1: same title, different authors/years -> " (Authors Year)".
    _write_attachment(
        source,
        "DIFF0001",
        "Turing - 2021 - Adaptive Control.pdf",
        _make_real_pdf_bytes("diff-1"),
        prop_hash="hd1",
    )
    _write_attachment(
        source,
        "DIFF0002",
        "Shannon - 2024 - Adaptive Control.pdf",
        _make_real_pdf_bytes("diff-2"),
        prop_hash="hd2",
    )

    # Pair 2: same title AND same author & year, distinct PDFs -> append Zotero key too.
    _write_attachment(
        source,
        "SAME0001",
        "Hopper et al. - 2023 - Compiler Design.pdf",
        _make_real_pdf_bytes("same-ay-1"),
        prop_hash="hs1",
    )
    _write_attachment(
        source,
        "SAME0002",
        "Hopper et al. - 2023 - Compiler Design.pdf",
        _make_real_pdf_bytes("same-ay-2"),
        prop_hash="hs2",
    )

    # Pair 3: plain filename collision with no authors/year (like two distinct download.pdf).
    _write_attachment(
        source,
        "DOWN0001",
        "download.pdf",
        _make_real_pdf_bytes("download-1"),
        prop_hash="hdl1",
    )
    _write_attachment(
        source,
        "DOWN0002",
        "download.pdf",
        _make_real_pdf_bytes("download-2"),
        prop_hash="hdl2",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)
        report = sync_library(source, dest, state_path=state_path)
        assert report.copied == 6
        assert report.duplicates == 0
        assert report.errors == 0

        state = json.loads(state_path.read_text(encoding="utf-8"))
        entries = state["entries"]

        assert entries["DIFF0001"]["series"] == "Adaptive Control (Turing 2021)"
        assert entries["DIFF0002"]["series"] == "Adaptive Control (Shannon 2024)"
        assert entries["SAME0001"]["series"] == "Compiler Design (Hopper et al. 2023) (SAME0001)"
        assert entries["SAME0002"]["series"] == "Compiler Design (Hopper et al. 2023) (SAME0002)"
        assert entries["DOWN0001"]["series"] == "download (DOWN0001)"
        assert entries["DOWN0002"]["series"] == "download (DOWN0002)"

        # Verify embedded calibre:series matches every unique series name.
        for key in ("DIFF0001", "DIFF0002", "SAME0001", "SAME0002", "DOWN0001", "DOWN0002"):
            pdf_path = dest / entries[key]["output_path"]
            embedded = _read_embedded_metadata(pdf_path)
            assert embedded["calibre_series"] == entries[key]["series"]
            assert embedded["dc_title"] == entries[key]["series"]
    finally:
        _chmod_tree(source, 0o700, 0o600)


@requires_pikepdf
def test_byte_identical_duplicates_dedup_aliases_and_safe_removal(tmp_path: Path) -> None:
    source, dest, state_path = _setup_dirs(tmp_path)
    identical_pdf = _make_real_pdf_bytes("identical-paper-bytes")
    other_pdf = _make_real_pdf_bytes("other-paper-bytes")

    _write_attachment(
        source,
        "DUPA0001",
        "Gauss - 2020 - Orbital Mechanics.pdf",
        identical_pdf,
        prop_hash="h-dupa",
    )
    _write_attachment(
        source,
        "DUPB0002",
        "Gauss - 2020 - Orbital Mechanics.pdf",
        identical_pdf,
        prop_hash="h-dupb",
    )
    _write_attachment(
        source,
        "DUPC0003",
        "Gauss - 2020 - Orbital Mechanics.pdf",
        identical_pdf,
        prop_hash="h-dupc",
    )
    _write_attachment(
        source,
        "UNIQ0001",
        "Riemann - 2021 - Zeta Functions.pdf",
        other_pdf,
        prop_hash="h-uniq",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)

        # First run: 2 unique PDFs written, 2 duplicates collapsed as aliases of DUPA0001.
        r1 = sync_library(source, dest, state_path=state_path)
        assert r1.copied == 2
        assert r1.duplicates == 2
        assert r1.removed == 0
        assert r1.errors == 0
        assert len(list(dest.rglob("*.pdf"))) == 2

        state1 = json.loads(state_path.read_text(encoding="utf-8"))
        assert state1["entries"]["DUPA0001"]["kind"] == "pdf"
        assert state1["entries"]["DUPA0001"]["aliases"] == ["DUPB0002", "DUPC0003"]
        assert state1["entries"]["DUPB0002"]["kind"] == "duplicate"
        assert state1["entries"]["DUPB0002"]["alias_of"] == "DUPA0001"
        assert state1["entries"]["DUPC0003"]["kind"] == "duplicate"
        assert state1["entries"]["DUPC0003"]["alias_of"] == "DUPA0001"

        # Second run: 2 skipped, 2 duplicates, 0 copied.
        r2 = sync_library(source, dest, state_path=state_path)
        assert r2.copied == 0
        assert r2.skipped == 2
        assert r2.duplicates == 2
        assert r2.errors == 0

        shared_pdf = dest / "Orbital Mechanics" / "Orbital Mechanics.pdf"
        assert shared_pdf.is_file()

        # Remove canonical key DUPA0001 while DUPB0002 and DUPC0003 remain:
        # copy MUST NOT be deleted, and DUPB0002 is promoted to canonical owner.
        _chmod_tree(source, 0o700, 0o600)
        (source / "DUPA0001.zip").unlink()
        (source / "DUPA0001.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        r3 = sync_library(source, dest, state_path=state_path)
        assert r3.removed == 0
        assert r3.errors == 0
        assert shared_pdf.is_file()
        state3 = json.loads(state_path.read_text(encoding="utf-8"))
        assert "DUPA0001" not in state3["entries"]
        assert state3["entries"]["DUPB0002"]["kind"] == "pdf"
        assert state3["entries"]["DUPB0002"]["aliases"] == ["DUPC0003"]
        assert state3["entries"]["DUPC0003"]["kind"] == "duplicate"
        assert state3["entries"]["DUPC0003"]["alias_of"] == "DUPB0002"

        # Remove alias DUPC0003: copy STILL stays intact.
        _chmod_tree(source, 0o700, 0o600)
        (source / "DUPC0003.zip").unlink()
        (source / "DUPC0003.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        r4 = sync_library(source, dest, state_path=state_path)
        assert r4.removed == 0
        assert r4.duplicates == 0
        assert shared_pdf.is_file()
        state4 = json.loads(state_path.read_text(encoding="utf-8"))
        assert state4["entries"]["DUPB0002"]["aliases"] == []

        # Remove final remaining key DUPB0002: now the copy IS removed cleanly.
        _chmod_tree(source, 0o700, 0o600)
        (source / "DUPB0002.zip").unlink()
        (source / "DUPB0002.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        r5 = sync_library(source, dest, state_path=state_path, allow_mass_delete=True)
        assert r5.removed == 1
        assert r5.errors == 0
        assert not shared_pdf.exists()
        assert (dest / "Zeta Functions" / "Zeta Functions.pdf").is_file()
    finally:
        _chmod_tree(source, 0o700, 0o600)


@requires_pikepdf
def test_title_change_rewrites_embedded_metadata_and_updates_sha256(tmp_path: Path) -> None:
    source, dest, state_path = _setup_dirs(tmp_path)
    _write_attachment(
        source,
        "RENM0001",
        "Lovelace - 2022 - Working Draft Title.pdf",
        _make_real_pdf_bytes("rewrite-meta-paper"),
        prop_hash="h-renm",
    )

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    api_payloads = {
        "https://api.zotero.org/users/777/items/RENM0001": {
            "key": "RENM0001",
            "data": {"key": "RENM0001", "itemType": "attachment", "parentItem": "PAR99999"},
        },
        "https://api.zotero.org/users/777/items/PAR99999": {
            "key": "PAR99999",
            "data": {
                "key": "PAR99999",
                "title": "Published Canonical Paper Title",
                "creators": [
                    {"firstName": "Ada", "lastName": "Lovelace"},
                    {"firstName": "Mary", "lastName": "Somerville"},
                ],
                "date": "2023-06-01",
                "DOI": "10.1234/published",
                "extra": "Citation Key: lovelace2023published",
            },
        },
    }

    def fake_urlopen(req, timeout=15.0):
        return _FakeResp(json.dumps(api_payloads[req.full_url]).encode("utf-8"))

    try:
        _chmod_tree(source, 0o555, 0o444)

        # First sync embeds filename-derived metadata.
        r1 = sync_library(source, dest, state_path=state_path)
        assert r1.copied == 1
        old_pdf = dest / "Working Draft Title" / "Working Draft Title.pdf"
        assert _read_embedded_metadata(old_pdf)["calibre_series"] == "Working Draft Title"
        old_sha = json.loads(state_path.read_text(encoding="utf-8"))["entries"]["RENM0001"]["output_sha256"]

        # Adding Zotero API moves the file AND rewrites embedded metadata + updates sha256.
        client = ZoteroClient(ZoteroConfig(api_key="fake-key", user_id="777"))
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r2 = sync_library(source, dest, state_path=state_path, zotero_client=client)
        assert r2.updated == 1
        assert r2.errors == 0
        assert not old_pdf.exists()
        assert not old_pdf.parent.exists()

        new_pdf = dest / "Published Canonical Paper Title" / "Published Canonical Paper Title.pdf"
        assert new_pdf.is_file()
        embedded = _read_embedded_metadata(new_pdf)
        assert embedded == {
            "info_title": "Published Canonical Paper Title",
            "info_author": "Ada Lovelace, Mary Somerville",
            "calibre_series": "Published Canonical Paper Title",
            "dc_title": "Published Canonical Paper Title",
            "dc_creators": ["Ada Lovelace", "Mary Somerville"],
            "dc_date": "2023",
        }

        state2 = json.loads(state_path.read_text(encoding="utf-8"))
        new_size, new_sha = file_size_and_sha256(new_pdf)
        assert state2["entries"]["RENM0001"]["output_size"] == new_size
        assert state2["entries"]["RENM0001"]["output_sha256"] == new_sha
        assert new_sha != old_sha
    finally:
        _chmod_tree(source, 0o700, 0o600)


@requires_pikepdf
def test_sync_works_without_pikepdf_with_warning(tmp_path: Path) -> None:
    source, dest, state_path = _setup_dirs(tmp_path)
    raw_pdf = _make_real_pdf_bytes("no-pikepdf-paper")
    _write_attachment(
        source,
        "NOPK0001",
        "Euler - 2020 - Polyhedra Formulas.pdf",
        raw_pdf,
        prop_hash="h-nopk",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)
        err = io.StringIO()
        with patch("grad_student.sync.is_pikepdf_available", return_value=False):
            r1 = sync_library(source, dest, state_path=state_path, err=err)

        assert r1.copied == 1
        assert r1.errors == 0
        assert "pikepdf is not installed" in err.getvalue()

        out_pdf = dest / "Polyhedra Formulas" / "Polyhedra Formulas.pdf"
        assert out_pdf.read_bytes() == raw_pdf
        state1 = json.loads(state_path.read_text(encoding="utf-8"))
        assert state1["entries"]["NOPK0001"]["metadata_embedded"] is False
        assert state1["entries"]["NOPK0001"]["metadata_attempted"] is False

        # Re-running still without pikepdf skips cleanly without rewriting.
        with patch("grad_student.sync.is_pikepdf_available", return_value=False):
            r2 = sync_library(source, dest, state_path=state_path, err=io.StringIO())
        assert r2.skipped == 1
        assert r2.copied == 0
        assert r2.updated == 0

        # Once pikepdf becomes available, the next sync embeds metadata into the existing copy!
        r3 = sync_library(source, dest, state_path=state_path)
        assert r3.updated == 1
        assert r3.errors == 0
        assert _read_embedded_metadata(out_pdf)["calibre_series"] == "Polyhedra Formulas"
        state3 = json.loads(state_path.read_text(encoding="utf-8"))
        assert state3["entries"]["NOPK0001"]["metadata_embedded"] is True
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_write_pdf_metadata_returns_none_when_pikepdf_missing(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 stub")
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "pikepdf":
            raise ImportError("No module named 'pikepdf'")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        result = write_pdf_metadata(pdf_path, PaperMetadata(title="Sample"))
    assert result is None


@requires_pikepdf
def test_write_pdf_metadata_disables_object_and_xref_streams_for_kavita(tmp_path: Path) -> None:
    pdf_path = tmp_path / "objstm.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.save(pdf_path, object_stream_mode=pikepdf.ObjectStreamMode.generate)
    assert b"/XRef" in pdf_path.read_bytes()

    result = write_pdf_metadata(
        pdf_path,
        PaperMetadata(
            title="Global Climate Model 2024",
            authors=["Ada Lovelace"],
            year="2024",
            series="Global Climate Model 2024",
        ),
    )
    assert result is not None
    raw = pdf_path.read_bytes()
    assert b"/Type /XRef" not in raw and b"/Type/XRef" not in raw
    assert b"/Type /ObjStm" not in raw and b"/Type/ObjStm" not in raw
    assert _read_embedded_metadata(pdf_path)["calibre_series"] == "Global Climate Model 2024"
