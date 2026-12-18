"""Validate the extractor's SQLite output against the interface."""

import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from pathlib import Path

from .db import EXTRACTION_SCHEMA
from .safety import SafetyError, resolve_output_path

TABLES = ("papers", "paper_collections", "extraction_runs", "pages", "figures")


def columns(db, table):
    return {row[1]: (row[2].upper(), row[5]) for row in db.execute(f"PRAGMA table_info({table})")}


def foreign_keys(db, table):
    return {
        (parent, source, target or "paper_id", on_delete)
        for _, _, parent, source, target, _, on_delete, _
        in db.execute(f"PRAGMA foreign_key_list({table})")
    }


def validate_text(db, table, column):
    invalid = 0
    for (raw,) in db.execute(f"""
        SELECT CAST({column} AS BLOB) FROM {table} WHERE {column} IS NOT NULL
    """):
        try:
            value = raw.decode("utf-8")
        except UnicodeDecodeError:
            invalid += 1
            continue
        if not unicodedata.is_normalized("NFC", value):
            invalid += 1
    return invalid


def check(db, root):
    issues = Counter()
    counts = {}
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(EXTRACTION_SCHEMA)
        for table in TABLES:
            actual = columns(db, table)
            expected = columns(reference, table)
            if not actual:
                issues[f"missing table {table}"] += 1
                continue
            for name, spec in expected.items():
                if actual.get(name) != spec:
                    issues[f"missing or incompatible column/key {table}.{name}"] += 1
            if not foreign_keys(reference, table) <= foreign_keys(db, table):
                issues[f"missing cascading foreign key on {table}"] += 1
    if issues:
        return counts, issues

    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        issues["database journal mode must be WAL"] = 1
    for (path,) in db.execute("SELECT pdf_path FROM papers"):
        pdf = Path(path)
        if not pdf.parts or pdf.is_absolute() or ".." in pdf.parts:
            issues["invalid paper PDF paths"] += 1

    for table in TABLES:
        count = sum(1 for _ in db.execute(f"PRAGMA foreign_key_check({table})"))
        if count:
            issues[f"foreign key violations in {table}"] = count

    for (path,) in db.execute("SELECT image_path FROM figures WHERE image_path IS NOT NULL"):
        try:
            image = Path(path)
            if image.is_absolute() or ".." in image.parts:
                raise ValueError("Image path must be relative to the reading root")
            if not resolve_output_path(root, path).is_file():
                raise FileNotFoundError
        except (OSError, SafetyError, ValueError):
            issues["missing or invalid figure image paths"] += 1

    for table, text_columns in (
        ("pages", ("label", "text")),
        ("figures", ("label", "caption", "table_text")),
    ):
        for column in text_columns:
            invalid = validate_text(db, table, column)
            if invalid:
                issues[f"{table}.{column} invalid UTF-8 or non-NFC"] = invalid

    bad_pages = db.execute("""
        SELECT count(*) FROM (
            SELECT r.paper_id
            FROM extraction_runs r LEFT JOIN pages p USING (paper_id)
            WHERE r.status = 'ok'
            GROUP BY r.paper_id
            HAVING count(p.page) != r.page_count
                OR min(p.page) < 1 OR max(p.page) > r.page_count
        )
    """).fetchone()[0]
    if bad_pages:
        issues["ok papers with missing or out-of-range pages"] = bad_pages

    counts = dict(db.execute("""
        SELECT 'papers', count(*) FROM papers
        UNION ALL SELECT 'papers with no run', count(*)
            FROM papers p LEFT JOIN extraction_runs r USING (paper_id)
            WHERE r.paper_id IS NULL
        UNION ALL SELECT 'failed runs', count(*) FROM extraction_runs WHERE status = 'failed'
        UNION ALL SELECT 'partial runs', count(*) FROM extraction_runs WHERE status = 'partial'
        UNION ALL SELECT 'pages', count(*) FROM pages
        UNION ALL SELECT 'empty pages', count(*) FROM pages WHERE text = ''
    """))
    return counts, issues
