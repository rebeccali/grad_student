"""Build and query page-bounded full-text passages."""

import hashlib
import json
import re
import unicodedata
from itertools import groupby

WINDOW_WORDS = 250
OVERLAP_WORDS = 50


def windows(text):
    words = text.split()
    for start in range(0, len(words), WINDOW_WORDS - OVERLAP_WORDS):
        end = start + WINDOW_WORDS
        yield " ".join(words[start:end])
        if end >= len(words):
            break


def paper_passages(paper_id, pages, figures):
    captions_by_page = {
        page: [caption for _, _, caption in group if caption.strip()]
        for page, group in groupby(figures, key=lambda row: row["page"])
    }
    texts_by_page = dict(pages)
    for page in sorted(texts_by_page.keys() | captions_by_page.keys()):
        ordinal = 0
        for passage in windows(texts_by_page.get(page, "")):
            yield paper_id, page, ordinal, "text", passage
            ordinal += 1
        for caption in captions_by_page.get(page, ()):
            yield paper_id, page, ordinal, "caption", caption
            ordinal += 1


def index(db):
    # Older version-1 databases used an extraction timestamp in this column.
    # Existing values cannot match the new digests, so they rebuild once.
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(index_runs)")}
        if "extraction_finished_at" in columns:
            db.execute("ALTER TABLE index_runs RENAME COLUMN extraction_finished_at TO source_digest")

    candidates = db.execute("""
        SELECT paper_id FROM extraction_runs
        UNION SELECT paper_id FROM index_runs
        UNION SELECT paper_id FROM passages
    """).fetchall()
    indexed = 0
    for (paper_id,) in candidates:
        with db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("""
                SELECT pdf_sha256, extractor, extractor_version, finished_at
                FROM extraction_runs WHERE paper_id = ?
            """, (paper_id,)).fetchone()
            if run is None:
                db.execute("DELETE FROM passages WHERE paper_id = ?", (paper_id,))
                db.execute("DELETE FROM index_runs WHERE paper_id = ?", (paper_id,))
                continue
            pages = db.execute("""
                SELECT page, text FROM pages WHERE paper_id = ? ORDER BY page
            """, (paper_id,)).fetchall()
            figures = db.execute("""
                SELECT figure_id, page, caption FROM figures
                WHERE paper_id = ? AND caption IS NOT NULL
                ORDER BY page, length(figure_id), figure_id
            """, (paper_id,)).fetchall()
            payload = (tuple(run), list(map(tuple, pages)), list(map(tuple, figures)))
            digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()
            previous = db.execute(
                "SELECT source_digest FROM index_runs WHERE paper_id = ?", (paper_id,)
            ).fetchone()
            if previous is not None and previous[0] == digest:
                continue
            db.execute("DELETE FROM passages WHERE paper_id = ?", (paper_id,))
            db.executemany("""
                INSERT INTO passages (paper_id, page, ordinal, kind, text)
                VALUES (?, ?, ?, ?, ?)
            """, paper_passages(paper_id, pages, figures))
            db.execute("""
                INSERT INTO index_runs (paper_id, source_digest) VALUES (?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET source_digest = excluded.source_digest
            """, (paper_id, digest))
            indexed += 1
    return indexed, db.execute("SELECT count(*) FROM passages").fetchone()[0]


def scoped_count(db, predicate="1", params=()):
    return db.execute(f"SELECT count(*) FROM papers p WHERE {predicate}", params).fetchone()[0]


def search(db, words, limit=10, predicate="1", params=()):
    terms = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", words))
    # Quoted words form an implicit AND query, independent of user punctuation.
    if not terms:
        return []
    query = " ".join(f'"{word}"' for word in terms)
    rows = db.execute(f"""
        SELECT p.paper_id, p.citekey, p.title, p.year, s.page, pg.label,
               snippet(passages_fts, 0, '[', ']', ' … ', 32) AS snippet,
               rank AS score
        FROM passages_fts
        JOIN passages s ON s.passage_id = passages_fts.rowid
        JOIN papers p ON p.paper_id = s.paper_id
        LEFT JOIN pages pg ON pg.paper_id = s.paper_id AND pg.page = s.page
        WHERE passages_fts MATCH ? AND {predicate}
        ORDER BY rank LIMIT ?
    """, (query, *params, limit))
    return [dict(row) for row in rows]
