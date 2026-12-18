"""Build and query page-bounded full-text passages."""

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


def pending(db, paper_id=None):
    sql = """
        SELECT r.paper_id, r.finished_at
        FROM extraction_runs r LEFT JOIN index_runs i USING (paper_id)
        WHERE i.extraction_finished_at IS NOT r.finished_at
    """
    if paper_id is None:
        return db.execute(sql + " ORDER BY r.paper_id").fetchall()
    return db.execute(sql + " AND r.paper_id = ?", (paper_id,)).fetchone()


def paper_passages(db, paper_id):
    captions = db.execute("""
        SELECT page, caption FROM figures
        WHERE paper_id = ? AND caption IS NOT NULL
        ORDER BY page, length(figure_id), figure_id
    """, (paper_id,))
    captions_by_page = {
        page: [caption for _, caption in group if caption.strip()]
        for page, group in groupby(captions, key=lambda row: row["page"])
    }
    texts_by_page = dict(db.execute(
        "SELECT page, text FROM pages WHERE paper_id = ?", (paper_id,)
    ))
    for page in sorted(texts_by_page.keys() | captions_by_page.keys()):
        ordinal = 0
        for passage in windows(texts_by_page.get(page, "")):
            yield paper_id, page, ordinal, "text", passage
            ordinal += 1
        for caption in captions_by_page.get(page, ()):
            yield paper_id, page, ordinal, "caption", caption
            ordinal += 1


def index(db):
    indexed = 0
    for paper_id, _ in pending(db):
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = pending(db, paper_id)
            if current is None:
                continue
            db.execute("DELETE FROM passages WHERE paper_id = ?", (paper_id,))
            db.executemany("""
                INSERT INTO passages (paper_id, page, ordinal, kind, text)
                VALUES (?, ?, ?, ?, ?)
            """, paper_passages(db, paper_id))
            db.execute("""
                INSERT INTO index_runs (paper_id, extraction_finished_at) VALUES (?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    extraction_finished_at = excluded.extraction_finished_at
            """, current)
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
