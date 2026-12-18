"""SQLite schema and connections shared by the library tools."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_NAME = "grad_student.db"
DEFAULT_DB = Path.home() / "reading" / DB_NAME
SCHEMA_VERSION = 1

COLLECTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_collections (
    paper_id TEXT NOT NULL REFERENCES papers ON DELETE CASCADE,
    collection_key TEXT NOT NULL,
    collection_path TEXT NOT NULL,
    PRIMARY KEY (paper_id, collection_key)
);
"""

EXTRACTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    paper_id TEXT PRIMARY KEY NOT NULL,
    citekey TEXT,
    title TEXT NOT NULL,
    authors TEXT NOT NULL,
    year INTEGER,
    doi TEXT,
    pdf_path TEXT NOT NULL,
    pdf_sha256 TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS extraction_runs (
    paper_id TEXT PRIMARY KEY NOT NULL REFERENCES papers ON DELETE CASCADE,
    pdf_sha256 TEXT NOT NULL,
    extractor TEXT NOT NULL,
    extractor_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'partial', 'failed')),
    error TEXT,
    page_count INTEGER NOT NULL CHECK (page_count >= 0),
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
    paper_id TEXT NOT NULL REFERENCES papers ON DELETE CASCADE,
    page INTEGER NOT NULL CHECK (page > 0),
    label TEXT,
    text TEXT NOT NULL,
    ocr INTEGER NOT NULL CHECK (ocr IN (0, 1)),
    PRIMARY KEY (paper_id, page)
);
CREATE TABLE IF NOT EXISTS figures (
    figure_id TEXT PRIMARY KEY NOT NULL,
    paper_id TEXT NOT NULL REFERENCES papers ON DELETE CASCADE,
    page INTEGER NOT NULL CHECK (page > 0),
    kind TEXT NOT NULL CHECK (kind IN ('figure', 'table')),
    label TEXT,
    caption TEXT,
    image_path TEXT,
    bbox TEXT,
    table_text TEXT
);
CREATE INDEX IF NOT EXISTS figures_paper_page ON figures (paper_id, page);
""" + COLLECTIONS_SCHEMA

SEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS passages (
    passage_id INTEGER PRIMARY KEY,
    paper_id TEXT NOT NULL REFERENCES papers ON DELETE CASCADE,
    page INTEGER NOT NULL CHECK (page > 0),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('text', 'caption')),
    text TEXT NOT NULL,
    UNIQUE (paper_id, page, ordinal)
);
CREATE TABLE IF NOT EXISTS index_runs (
    paper_id TEXT PRIMARY KEY NOT NULL REFERENCES papers ON DELETE CASCADE,
    source_digest TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
    text, content='passages', content_rowid='passage_id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS passages_insert AFTER INSERT ON passages BEGIN
    INSERT INTO passages_fts(rowid, text) VALUES (new.passage_id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS passages_delete AFTER DELETE ON passages BEGIN
    INSERT INTO passages_fts(passages_fts, rowid, text)
    VALUES ('delete', old.passage_id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS passages_update AFTER UPDATE ON passages BEGIN
    INSERT INTO passages_fts(passages_fts, rowid, text)
    VALUES ('delete', old.passage_id, old.text);
    INSERT INTO passages_fts(rowid, text) VALUES (new.passage_id, new.text);
END;
"""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@contextmanager
def open_db(path, *, create=False):
    """Open an existing database, or initialize a new one for sync."""
    path = path.expanduser().resolve()
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = "rwc" if create else "rw"
    db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if create and version == 0:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(
                "BEGIN IMMEDIATE;\n"
                + EXTRACTION_SCHEMA + SEARCH_SCHEMA
                + f"PRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;"
            )
        elif version != SCHEMA_VERSION:
            raise sqlite3.DatabaseError(f"Unsupported database schema version {version}")
        elif create and db.execute("""
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paper_collections'
        """).fetchone() is None:
            db.execute(COLLECTIONS_SCHEMA)
        yield db
    finally:
        db.close()
