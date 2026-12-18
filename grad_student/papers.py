"""Project sync's primary attachment records into the papers table."""

import json
from pathlib import Path

from .db import open_db, utc_now
from .safety import file_size_and_sha256, resolve_output_path


def write_papers(db_path, dest, entries):
    now = utc_now()
    rows = []
    for paper_id, entry in entries.items():
        if entry.get("kind") != "pdf" or not entry.get("output_path"):
            continue
        output = Path(entry["output_path"])
        if output.is_absolute():
            if not output.is_relative_to(dest):
                continue
            output = output.relative_to(dest)
        if ".." in output.parts or output.suffix.lower() != ".pdf":
            continue
        digest = entry.get("output_sha256")
        if not digest:
            # Older sync state can lack the checksum of the final PDF.
            _, digest = file_size_and_sha256(resolve_output_path(dest, str(output)))
        year = str(entry.get("year") or "")
        zotero = entry.get("zotero") or {}
        authors = zotero.get("sort_creators") or entry.get("authors") or []
        rows.append((
            paper_id,
            entry.get("citekey"),
            entry.get("title") or output.stem,
            json.dumps(authors, ensure_ascii=False),
            int(year) if year.isascii() and year.isdecimal() else None,
            zotero.get("doi"),
            (Path(dest.name) / output).as_posix(),
            digest,
            now,
        ))

    with open_db(db_path, create=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("""
            INSERT INTO papers (
                paper_id, citekey, title, authors, year, doi, pdf_path, pdf_sha256, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(paper_id) DO UPDATE SET
                citekey = excluded.citekey, title = excluded.title,
                authors = excluded.authors, year = excluded.year, doi = excluded.doi,
                pdf_path = excluded.pdf_path, pdf_sha256 = excluded.pdf_sha256,
                updated_at = excluded.updated_at
            WHERE (papers.citekey, papers.title, papers.authors, papers.year, papers.doi,
                   papers.pdf_path, papers.pdf_sha256)
               IS NOT (excluded.citekey, excluded.title, excluded.authors, excluded.year,
                       excluded.doi, excluded.pdf_path, excluded.pdf_sha256)
        """, rows)
        active = {row[0] for row in rows}
        stale = [
            (paper_id,) for (paper_id,) in db.execute("SELECT paper_id FROM papers")
            if paper_id not in active
        ]
        db.executemany("DELETE FROM papers WHERE paper_id = ?", stale)
