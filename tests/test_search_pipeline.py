"""Synthetic end-to-end tests for Phase A search."""

import io
import json

import pytest

from grad_student.cli import main
from grad_student.db import DB_NAME, open_db
from grad_student.safety import file_size_and_sha256
from grad_student.sync import sync_library

from test_sync import _chmod_tree, _make_readonly_fixture, _write_zip


def run_command(db_path, command, *args):
    out, err = io.StringIO(), io.StringIO()
    result = main([command, *args, "--db", str(db_path)], out=out, err=err)
    return result, out.getvalue(), err.getvalue()


def synthetic_pdf():
    fitz = pytest.importorskip("fitz", reason="requires PyMuPDF")
    with fitz.open() as pdf:
        first = pdf.new_page(width=800, height=800)
        for i in range(34):
            first.insert_text((30, 40 + i * 16), " ".join(["volcanic"] * 10))
        second = pdf.new_page(width=800, height=800)
        second.insert_text((30, 40), "The sea ice fractures each spring.")
        second.insert_text((30, 90), "Figure 1. A synthetic blue transect.")
        pdf.set_page_labels([{"startpage": 1, "prefix": "S", "style": "D", "firstpagenum": 4}])
        return pdf.tobytes()


@pytest.fixture
def library(tmp_path):
    source, dest, state = _make_readonly_fixture(tmp_path)
    try:
        yield source, dest, state, dest.resolve().parent / DB_NAME
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_extract_index_search_and_check(library):
    source, dest, state, db_path = library
    _write_zip(source, "ABCD1234", {"Synthetic Tides.pdf": synthetic_pdf()}, prop_hash="x1")
    _chmod_tree(source, 0o555, 0o444)
    assert sync_library(source, dest, state_path=state).errors == 0

    code, out, err = run_command(db_path, "extract")
    assert code == 0, err
    assert "ok=1" in out
    with open_db(db_path) as db:
        pages = db.execute("SELECT page, label, text FROM pages ORDER BY page").fetchall()
        assert len(pages) == 2
        assert pages[1]["label"] == "S4"
        assert "sea ice" in pages[1]["text"]
        assert "transect" not in pages[1]["text"]
        assert db.execute("SELECT kind, image_path FROM figures").fetchone()[:] == ("figure", None)

    assert run_command(db_path, "index")[0] == 0
    with open_db(db_path) as db:
        passages = db.execute("SELECT page, kind, text FROM passages ORDER BY page, ordinal").fetchall()
        first = [row["text"].split() for row in passages if row["page"] == 1]
        assert [len(words) for words in first] == [250, 140]
        assert first[0][-50:] == first[1][:50]
        assert all("sea" not in words for words in first)
        assert any(row["page"] == 2 and row["kind"] == "caption" for row in passages)

    code, out, err = run_command(db_path, "search", 'sea "ice"*', "--json")
    assert code == 0, err
    hits = json.loads(out)["results"]
    assert [(h["paper_id"], h["page"], h["label"]) for h in hits] == [("ABCD1234", 2, "S4")]
    assert "[sea] [ice]" in hits[0]["snippet"]
    assert "Indexed 0 papers" in run_command(db_path, "index")[1]
    assert "Extracted 0 papers" in run_command(db_path, "extract")[1]
    assert run_command(db_path, "check-db")[0] == 0

    with open_db(db_path) as db, db:
        db.execute("DELETE FROM pages WHERE page = 1")
        db.execute("UPDATE pages SET text = ?", ("e\u0301",))
    code, _, err = run_command(db_path, "check-db")
    assert code == 1
    assert "missing or out-of-range pages: 1" in err
    assert "pages.text invalid UTF-8 or non-NFC: 1" in err

    assert "ok=1" in run_command(db_path, "extract", "--force")[1]
    assert "Indexed 1 papers" in run_command(db_path, "index")[1]
    assert run_command(db_path, "check-db")[0] == 0


def test_sync_upsert_and_cascade(library):
    source, dest, state, db_path = library
    pdf = synthetic_pdf()
    _write_zip(source, "ABCD1234", {"Flotsam - 2024 - Synthetic Tides.pdf": pdf}, prop_hash="x1")
    _write_zip(source, "WXYZ6789", {"Synthetic Clouds.pdf": b"%PDF-1.4 test"}, prop_hash="y1")
    _chmod_tree(source, 0o555, 0o444)
    assert sync_library(source, dest, state_path=state).errors == 0
    assert run_command(db_path, "extract")[0] == 0
    assert run_command(db_path, "index")[0] == 0
    with open_db(db_path) as db, db:
        row = db.execute("SELECT * FROM papers WHERE paper_id = 'ABCD1234'").fetchone()
        db.execute("INSERT INTO paper_collections VALUES ('ABCD1234', 'QRST2345', 'Example')")
        assert row["title"] == "Synthetic Tides"
        assert row["year"] == 2024
        assert json.loads(row["authors"]) == ["Flotsam"]
        stored = db_path.parent / row["pdf_path"]
        assert stored == dest / "Synthetic Tides" / "Synthetic Tides.pdf"
        assert file_size_and_sha256(stored)[1] == row["pdf_sha256"]
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1

    # A changed PDF updates the primary in place. Existing extraction survives until replaced.
    _chmod_tree(source, 0o700, 0o600)
    _write_zip(source, "ABCD1234", {"Revised Tides.pdf": pdf + b"\n"}, prop_hash="x2")
    _chmod_tree(source, 0o555, 0o444)
    assert sync_library(source, dest, state_path=state).errors == 0
    with open_db(db_path) as db:
        assert db.execute("SELECT title FROM papers WHERE paper_id = 'ABCD1234'").fetchone()[0] == "Revised Tides"
        assert db.execute("SELECT count(*) FROM pages WHERE paper_id = 'ABCD1234'").fetchone()[0] == 2

    _chmod_tree(source, 0o700, 0o600)
    (source / "ABCD1234.zip").unlink()
    (source / "ABCD1234.prop").unlink()
    _chmod_tree(source, 0o555, 0o444)
    assert sync_library(source, dest, state_path=state, allow_mass_delete=True).errors == 0
    with open_db(db_path) as db:
        for table in ("papers", "paper_collections", "extraction_runs", "pages", "figures",
                      "passages", "index_runs"):
            assert db.execute(f"SELECT * FROM {table} WHERE paper_id = 'ABCD1234'").fetchall() == []
        assert db.execute("SELECT count(*) FROM passages_fts WHERE passages_fts MATCH 'sea'").fetchone()[0] == 0
