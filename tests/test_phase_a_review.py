"""Focused regressions for the Phase A review."""

import io
import os
from types import SimpleNamespace

import pytest

from grad_student import extract as extractor
from grad_student.db import open_db
from grad_student.safety import SafetyError
from grad_student.search import index, search
from grad_student.sync import sync_library

from test_search_pipeline import library, run_command, synthetic_pdf
from test_sync import _chmod_tree, _write_zip


@pytest.fixture
def extracted(library):
    source, dest, state, db_path = library
    _write_zip(source, "ABCD1234", {"Synthetic Tides.pdf": synthetic_pdf()}, prop_hash="x1")
    _chmod_tree(source, 0o555, 0o444)
    assert sync_library(source, dest, state_path=state).errors == 0
    assert "ok=1" in run_command(db_path, "extract")[1]
    return db_path


def test_failed_extract_keeps_good_rows_and_partial_run_is_recorded(extracted, monkeypatch):
    with open_db(extracted) as db, db:
        digest = db.execute("SELECT pdf_sha256 FROM papers").fetchone()[0]
        db.execute("UPDATE papers SET pdf_sha256 = 'changed'")
    assert "failed=1" in run_command(extracted, "extract")[1]
    with open_db(extracted) as db, db:
        run = db.execute("SELECT status, error FROM extraction_runs").fetchone()
        assert tuple(run) == ("failed", "PDF checksum differs from sync state")
        assert db.execute("SELECT count(*) FROM pages").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM figures").fetchone()[0] == 1
        db.execute("UPDATE papers SET pdf_sha256 = ?", (digest,))
        db.execute("UPDATE extraction_runs SET extractor = 'replacement'")
    assert "Extracted 0 papers" in run_command(extracted, "extract")[1]

    original_read_page = extractor.read_page

    def unreadable_page(page, paper_id, number):
        if number == 1:
            raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "invalid character")
        return original_read_page(page, paper_id, number)

    monkeypatch.setattr(extractor, "read_page", unreadable_page)
    assert "partial=1" in run_command(extracted, "extract", "--force")[1]
    with open_db(extracted) as db:
        assert db.execute("SELECT page FROM pages").fetchone()[0] == 2
        assert db.execute("SELECT error FROM extraction_runs").fetchone()[0] == "Pages failed: 1"


def test_read_page_preserves_prose_and_reads_columns():
    blocks = [
        (55, 10, 90, 20, "Right first", 0, 0),
        (5, 15, 45, 25, "Figure 3 shows thick-\nness.", 1, 0),
        (5, 30, 45, 40, "Table 2: Measurements.", 2, 0),
    ]
    page = SimpleNamespace(
        rect=SimpleNamespace(x0=0, x1=100),
        get_text=lambda _: blocks,
        get_label=lambda: " ",
    )
    row, figures = extractor.read_page(page, "ABCD1234", 1)
    assert row[2:] == (None, "Figure 3 shows thickness.\n\nRight first")
    assert figures[0][3:6] == ("table", "Table 2", "Table 2: Measurements.")


def test_index_detects_direct_changes_and_prunes_unowned_rows(extracted):
    with open_db(extracted) as db:
        assert index(db)[0] == 1
        assert search(db, "sea ice")
        assert search(db, "transect")
        for query in ("((sea OR bogus))", "text:sea", '---"*', ""):
            assert search(db, query) == []
        with db:
            db.execute("UPDATE pages SET text = 'New glacier text', ocr = 1 WHERE page = 2")
            db.execute("UPDATE figures SET caption = 'Updated ridge'")
        assert index(db)[0] == 1
        assert search(db, "glacier") and search(db, "ridge")
        assert not search(db, "sea ice") and not search(db, "transect")
        assert index(db)[0] == 0
        with db:
            db.execute("DELETE FROM extraction_runs")
        assert index(db) == (0, 0)
        assert not search(db, "glacier")
        assert db.execute("SELECT count(*) FROM index_runs").fetchone()[0] == 0


def test_check_db_flags_invalid_paths_encoding_and_journal_mode(extracted):
    with open_db(extracted) as db:
        db.execute("PRAGMA journal_mode = DELETE")
        with db:
            db.execute("UPDATE figures SET image_path = 'figures/missing.png'")
            db.execute("UPDATE papers SET pdf_path = '../outside.pdf'")
            db.execute("UPDATE pages SET text = CAST(x'FF' AS TEXT) WHERE page = 1")
    code, _, err = run_command(extracted, "check-db")
    assert code == 1
    for issue in ("invalid figure image paths", "invalid paper PDF paths", "invalid UTF-8", "WAL"):
        assert issue in err


def test_check_db_rejects_missing_interface_table(extracted):
    with open_db(extracted) as db, db:
        db.execute("DROP TABLE figures")
    code, _, err = run_command(extracted, "check-db")
    assert code == 1
    assert "missing table figures" in err


def test_sync_dry_run_creates_no_database_and_skips_metadata_refresh(library, monkeypatch):
    source, dest, state, db_path = library
    _chmod_tree(source, 0o555, 0o444)

    def unexpected_refresh(*args):
        pytest.fail("dry run attempted collection refresh")

    monkeypatch.setattr("grad_student.sync.refresh_collections", unexpected_refresh)
    assert sync_library(source, dest, state_path=state, dry_run=True, zotero_client=object()).errors == 0
    assert not db_path.exists()
    assert not state.exists()

    external_state = db_path.parent.parent / "external" / "sync.json"
    assert not db_path.parent.exists()
    assert sync_library(source, dest, state_path=external_state).errors == 0
    assert db_path.is_file()


def test_sync_refuses_linked_database_and_sidecar(library):
    source, dest, state, db_path = library
    target = source / "immutable.txt"
    target.write_text("unchanged", encoding="utf-8")
    _chmod_tree(source, 0o555, 0o444)
    db_path.parent.mkdir()
    for path, link in (
        (db_path, lambda path: path.symlink_to(target)),
        (db_path.with_name(db_path.name + "-wal"), lambda path: os.link(target, path)),
    ):
        link(path)
        with pytest.raises(SafetyError):
            sync_library(source, dest, state_path=state, out=io.StringIO())
        path.unlink()
    assert target.read_text(encoding="utf-8") == "unchanged"
