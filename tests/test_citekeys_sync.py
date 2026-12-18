"""Tests for Better BibTeX citekey sync, alias resolution, XMP dc:identifier, and CLI --bib."""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path
from typing import Optional

import pytest

from grad_student.cli import main
from grad_student.pdf_metadata import PaperMetadata, build_xmp_packet
from grad_student.safety import file_size_and_sha256
from grad_student.sync import default_bib_path, default_state_path, sync_library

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


def _make_pdf_bytes(marker: str) -> bytes:
    if pikepdf is None:
        return f"%PDF-1.4 {marker}".encode("utf-8")
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.pages[0].Contents = pdf.make_stream(f"% marker:{marker}\n".encode("utf-8"))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _write_attachment(
    source: Path,
    key: str,
    filename: str,
    pdf_bytes: bytes,
    prop_hash: str,
) -> None:
    with zipfile.ZipFile(source / f"{key}.zip", "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, pdf_bytes)
    (source / f"{key}.prop").write_text(
        f'<properties version="1"><mtime>1700000000000</mtime><hash>{prop_hash}</hash></properties>',
        encoding="utf-8",
    )


def _read_xmp_identifiers(pdf_path: Path) -> list[str]:
    assert pikepdf is not None and etree is not None
    with pikepdf.open(pdf_path) as pdf:
        raw_xmp = bytes(pdf.Root.Metadata.read_bytes())
    root = etree.fromstring(raw_xmp)
    return [e.text for e in root.xpath("//dc:identifier", namespaces=_XMP_NS) if e.text]


def test_build_xmp_packet_includes_citekey_identifier_only_when_present() -> None:
    with_ck = build_xmp_packet(
        PaperMetadata(
            title="Synthetic Optics",
            authors=["Ada Lovelace"],
            year="2024",
            citekey="lovelaceSyntheticOptics2024",
        )
    ).decode("utf-8")
    assert "<dc:identifier>citekey:lovelaceSyntheticOptics2024</dc:identifier>" in with_ck

    without_ck = build_xmp_packet(
        PaperMetadata(
            title="Synthetic Optics",
            authors=["Ada Lovelace"],
            year="2024",
        )
    ).decode("utf-8")
    assert "dc:identifier" not in without_ck


@requires_pikepdf
def test_sync_maps_bib_citekeys_resolves_duplicate_aliases_and_embeds_xmp(tmp_path: Path) -> None:
    source = tmp_path / "webdav"
    source.mkdir()
    dest = tmp_path / "reading" / "papers"
    state_path = default_state_path(dest)

    # Paper 1: direct citekey match.
    _write_attachment(
        source,
        "AAA00001",
        "Lovelace - 2024 - Synthetic Atmospheric Dynamics.pdf",
        _make_pdf_bytes("paper-direct"),
        prop_hash="h-direct",
    )
    # Paper 2: canonical key BBB00001 has NO citekey in .bib, but byte-identical duplicate
    # BBB00002 DOES have a citekey in .bib -> canonical paper must inherit alias's citekey.
    shared_pdf = _make_pdf_bytes("paper-duplicate-shared")
    _write_attachment(
        source,
        "BBB00001",
        "Noether - 2023 - Conservation Laws.pdf",
        shared_pdf,
        prop_hash="h-dup-1",
    )
    _write_attachment(
        source,
        "BBB00002",
        "Noether - 2023 - Conservation Laws (copy).pdf",
        shared_pdf,
        prop_hash="h-dup-2",
    )
    # Paper 3: not in .bib at all -> citekey stays None and counted without naming it.
    _write_attachment(
        source,
        "CCC00001",
        "Turing - 2022 - Unlisted Draft.pdf",
        _make_pdf_bytes("paper-unlisted"),
        prop_hash="h-unlisted",
    )

    bib_path = tmp_path / "custom.bib"
    bib_path.write_text(
        """
        @article{lovelaceSynthetic2024,
          title = {Synthetic Atmospheric Dynamics},
          author = {Lovelace, Ada},
          year = {2024},
          file = {/Users/example/Zotero/storage/AAA00001/Lovelace.pdf}
        }
        @article{noetherConservation2023,
          title = {Conservation Laws},
          author = {Noether, Emmy},
          year = {2023},
          file = {/Users/example/Zotero/storage/BBB00002/Noether.pdf}
        }
        """,
        encoding="utf-8",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)

        report1 = sync_library(source, dest, state_path=state_path, bib_path=bib_path)
        assert report1.copied == 3
        assert report1.duplicates == 1
        assert report1.errors == 0
        assert report1.papers_total == 3
        assert report1.papers_with_citekey == 2
        assert report1.papers_without_citekey == 1

        summary = report1.format_summary()
        assert "citekeys: 2 of 3 papers (1 without)" in summary
        assert "Unlisted Draft" not in summary
        assert "CCC00001" not in summary

        state = json.loads(state_path.read_text(encoding="utf-8"))
        entries = state["entries"]
        assert entries["AAA00001"]["citekey"] == "lovelaceSynthetic2024"
        assert entries["BBB00001"]["citekey"] == "noetherConservation2023"
        assert entries["BBB00002"]["citekey"] == "noetherConservation2023"
        assert entries["CCC00001"]["citekey"] is None

        pdf1 = dest / "Synthetic Atmospheric Dynamics" / "Synthetic Atmospheric Dynamics.pdf"
        pdf2 = dest / "Conservation Laws" / "Conservation Laws.pdf"
        pdf3 = dest / "Unlisted Draft" / "Unlisted Draft.pdf"
        assert _read_xmp_identifiers(pdf1) == ["citekey:lovelaceSynthetic2024"]
        assert _read_xmp_identifiers(pdf2) == ["citekey:noetherConservation2023"]
        assert _read_xmp_identifiers(pdf3) == []

        # Second run with identical .bib makes zero changes.
        report2 = sync_library(source, dest, state_path=state_path, bib_path=bib_path)
        assert report2.copied == 0
        assert report2.updated == 0
        assert report2.removed == 0
        assert report2.skipped == 3
        assert report2.duplicates == 1
        assert report2.papers_total == 3
        assert report2.papers_with_citekey == 2
        assert report2.papers_without_citekey == 1
        assert report2.errors == 0
    finally:
        _chmod_tree(source, 0o700, 0o600)


@requires_pikepdf
def test_incremental_sync_backfills_citekeys_onto_existing_synced_papers_and_aliases(
    tmp_path: Path,
) -> None:
    source = tmp_path / "webdav"
    source.mkdir()
    dest = tmp_path / "reading" / "papers"
    state_path = default_state_path(dest)

    shared_pdf = _make_pdf_bytes("shared-existing")
    _write_attachment(source, "EXA00001", "Curie - 2020 - Alpha Decay.pdf", shared_pdf, "h1")
    _write_attachment(source, "EXA00002", "Curie - 2020 - Alpha Decay dup.pdf", shared_pdf, "h2")
    _write_attachment(
        source,
        "EXB00001",
        "Euler - 2021 - Graph Theory.pdf",
        _make_pdf_bytes("distinct-existing"),
        "h3",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)

        # Initial sync without any .bib file (simulates pre-PR#3 state).
        r0 = sync_library(source, dest, state_path=state_path)
        assert r0.copied == 2
        assert r0.duplicates == 1
        assert r0.papers_with_citekey == 0
        assert r0.papers_without_citekey == 2

        # Now place default zotero_lib.bib next to dest (~/reading/zotero_lib.bib layout).
        # Only alias EXA00002 is in .bib; EXB00001 is still absent.
        default_bib = default_bib_path(dest)
        default_bib.write_text(
            """
            @article{curieAlphaDecay2020,
              title = {Alpha Decay},
              author = {Curie, Marie},
              year = {2020},
              file = {/Users/example/Zotero/storage/EXA00002/Curie.pdf}
            }
            """,
            encoding="utf-8",
        )

        # Dry run detects 1 update and leaves disk untouched.
        pdf1 = dest / "Alpha Decay" / "Alpha Decay.pdf"
        assert _read_xmp_identifiers(pdf1) == []
        r_dry = sync_library(source, dest, state_path=state_path, dry_run=True)
        assert r_dry.updated == 1
        assert r_dry.skipped == 1
        assert r_dry.papers_with_citekey == 1
        assert r_dry.papers_without_citekey == 1
        assert _read_xmp_identifiers(pdf1) == []

        # Real run automatically picks up default zotero_lib.bib, updates EXA00001 XMP & state, skips EXB00001.
        r1 = sync_library(source, dest, state_path=state_path)
        assert r1.copied == 0
        assert r1.updated == 1
        assert r1.skipped == 1
        assert r1.duplicates == 1
        assert r1.papers_with_citekey == 1
        assert r1.papers_without_citekey == 1
        assert r1.errors == 0

        assert _read_xmp_identifiers(pdf1) == ["citekey:curieAlphaDecay2020"]
        state = json.loads(state_path.read_text(encoding="utf-8"))
        actual_size, actual_sha = file_size_and_sha256(pdf1)
        assert state["entries"]["EXA00001"]["citekey"] == "curieAlphaDecay2020"
        assert state["entries"]["EXA00001"]["output_size"] == actual_size
        assert state["entries"]["EXA00001"]["output_sha256"] == actual_sha
        assert state["entries"]["EXA00002"]["citekey"] == "curieAlphaDecay2020"
        assert state["entries"]["EXB00001"]["citekey"] is None

        # Next run makes 0 changes.
        r2 = sync_library(source, dest, state_path=state_path)
        assert r2.copied == 0
        assert r2.updated == 0
        assert r2.removed == 0
        assert r2.skipped == 2
        assert r2.papers_with_citekey == 1
        assert r2.papers_without_citekey == 1
        assert r2.errors == 0

        # Updating the citekey in .bib re-embeds XMP and updates state cleanly.
        default_bib.write_text(
            """
            @article{curieAlphaDecay2020revised,
              title = {Alpha Decay},
              author = {Curie, Marie},
              year = {2020},
              file = {/Users/example/Zotero/storage/EXA00002/Curie.pdf}
            }
            """,
            encoding="utf-8",
        )
        r3 = sync_library(source, dest, state_path=state_path)
        assert r3.updated == 1
        assert r3.skipped == 1
        assert _read_xmp_identifiers(pdf1) == ["citekey:curieAlphaDecay2020revised"]
    finally:
        _chmod_tree(source, 0o700, 0o600)


@pytest.mark.parametrize("previous", [None, "originalKey"])
def test_conflicting_attachment_citekeys(tmp_path: Path, previous: Optional[str]) -> None:
    source = tmp_path / "source"
    source.mkdir()
    dest = tmp_path / "reading" / "papers"
    bib_path = tmp_path / "library.bib"
    _write_attachment(source, "DUP00001", "Example.pdf", _make_pdf_bytes("conflict"), "h1")

    try:
        _chmod_tree(source, 0o555, 0o444)
        if previous:
            bib_path.write_text(
                "@article{originalKey, file={/storage/DUP00001/paper.pdf}}\n",
                encoding="utf-8",
            )
            sync_library(source, dest, bib_path=bib_path)

        bib_path.write_text(
            "@article{firstKey, file={/storage/DUP00001/paper.pdf}}\n"
            "@article{secondKey, file={/storage/DUP00001/paper.pdf}}\n"
            "@article{firstKey, file={/storage/DUP00001/paper.pdf}}\n",
            encoding="utf-8",
        )
        err = io.StringIO()
        report = sync_library(source, dest, bib_path=bib_path, err=err)
        state = json.loads(default_state_path(dest).read_text(encoding="utf-8"))
        assert state["entries"]["DUP00001"]["citekey"] == previous
        assert report.citekey_conflicts == 1
        summary = report.format_summary()
        assert "citekey conflicts: 1" in summary
        assert "DUP00001" not in summary
        assert err.getvalue().count("WARNING [DUP00001]: conflicting BibTeX citekeys") == 1
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_suspect_bib_preserves_citekeys_until_complete_export(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    dest = tmp_path / "reading" / "papers"
    dest.parent.mkdir()
    bib_path = default_bib_path(dest)
    keys = [f"SAFE{i:04d}" for i in range(5)]
    for i, key in enumerate(keys):
        _write_attachment(source, key, f"Example {i}.pdf", _make_pdf_bytes(key), f"h{i}")

    def export(count: int, prefix: str = "original") -> str:
        return "".join(
            f"@article{{{prefix}{i}, file={{/storage/{key}/paper.pdf}}}}\n"
            for i, key in enumerate(keys[:count])
        )

    def citekeys() -> list[Optional[str]]:
        state = json.loads(default_state_path(dest).read_text(encoding="utf-8"))
        return [state["entries"][key]["citekey"] for key in keys]

    try:
        _chmod_tree(source, 0o555, 0o444)
        bib_path.write_text(export(5), encoding="utf-8")
        assert sync_library(source, dest).papers_with_citekey == 5

        for content, warning in [
            (export(5, "changed") + "@article{truncated, title={Unclosed", "incomplete BibTeX"),
            (export(3), "dropped from 5 to 3"),
            (None, "BibTeX file not found"),
            (export(3), "dropped from 5 to 3"),
        ]:
            if content is None:
                bib_path.unlink()
            else:
                bib_path.write_text(content, encoding="utf-8")
            err = io.StringIO()
            report = sync_library(source, dest, err=err)
            assert (report.updated, report.errors, report.papers_with_citekey) == (0, 0, 5)
            assert citekeys() == [f"original{i}" for i in range(5)]
            assert warning in err.getvalue()

        # A complete export at exactly 80% can remove a legitimately absent citekey.
        bib_path.write_text(export(4), encoding="utf-8")
        report = sync_library(source, dest)
        assert (report.updated, report.errors, report.papers_with_citekey) == (1, 0, 4)
        assert citekeys() == ["original0", "original1", "original2", "original3", None]
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_cli_bib_option_and_missing_explicit_bib_warning(tmp_path: Path) -> None:
    source = tmp_path / "ro_src"
    source.mkdir()
    _write_attachment(source, "CLIB0001", "Hopper - 1953 - Compilers.pdf", b"%PDF-1.4 hopper", "hc1")
    dest = tmp_path / "reading" / "papers"
    no_env = tmp_path / "no.env"
    bib_path = tmp_path / "lib.bib"
    bib_path.write_text(
        """
        @inproceedings{hopperCompilers1953,
          title = {Compilers},
          author = {Hopper, Grace},
          year = {1953},
          file = {/Users/example/Zotero/storage/CLIB0001/Hopper.pdf}
        }
        """,
        encoding="utf-8",
    )

    try:
        _chmod_tree(source, 0o555, 0o444)

        # Explicit missing --bib warns and lets the rest of sync proceed.
        err_missing = io.StringIO()
        code_missing = main(
            [
                "sync",
                "--source",
                str(source),
                "--dest",
                str(dest),
                "--zotero-env",
                str(no_env),
                "--bib",
                str(tmp_path / "does_not_exist.bib"),
            ],
            out=io.StringIO(),
            err=err_missing,
        )
        assert code_missing == 0
        assert "not found" in err_missing.getvalue().lower()

        # Valid --bib maps citekey and reports counts in summary.
        out = io.StringIO()
        code = main(
            [
                "sync",
                "--source",
                str(source),
                "--dest",
                str(dest),
                "--zotero-env",
                str(no_env),
                "--bib",
                str(bib_path),
            ],
            out=out,
            err=io.StringIO(),
        )
        assert code == 0
        assert "citekeys: 1 of 1 papers (0 without)" in out.getvalue()
        state = json.loads(default_state_path(dest).read_text(encoding="utf-8"))
        assert state["entries"]["CLIB0001"]["citekey"] == "hopperCompilers1953"
    finally:
        _chmod_tree(source, 0o700, 0o600)
