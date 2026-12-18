"""Basic PyMuPDF extractor implementing the shared extraction contract."""

import hashlib
import json
import re
import unicodedata
from collections import Counter

from .db import utc_now
from .safety import resolve_output_path

EXTRACTOR = "pymupdf-basic"
VERSION = "3"
CAPTION = re.compile(
    r"^((?:Figure|Fig\.?|Table)[ \t]+[A-Z]?\d+(?:\.\d+)?[a-z]?)"
    r"[ \t]*(?:[:\-\u2013\u2014]|\.(?!\d)|\n|$)",
    re.IGNORECASE,
)
LINE_HYPHEN = re.compile(r"(?<=[^\W\d_])(?:-|\u00ad)[ \t]*\n[ \t]*(?=[a-z])")


def reading_order(blocks, midpoint):
    """Read side-by-side blocks column by column between spanning blocks."""
    left, right = [], []
    for block in sorted(blocks, key=lambda b: (b[1], b[0])):
        if block[2] <= midpoint + 2:
            left.append(block)
        elif block[0] >= midpoint - 2:
            right.append(block)
        else:
            yield from left
            yield from right
            left, right = [], []
            yield block
    yield from left
    yield from right


def read_page(page, paper_id, page_number):
    blocks = [block for block in page.get_text("blocks") if block[6] == 0]
    paragraphs, figures = [], []
    midpoint = (page.rect.x0 + page.rect.x1) / 2
    for block in reading_order(blocks, midpoint):
        text = unicodedata.normalize("NFC", LINE_HYPHEN.sub("", block[4]).strip())
        if not text:
            continue
        text.encode("utf-8")  # Fail the page before opening a SQLite transaction.
        caption = CAPTION.match(text)
        if caption:
            label = caption.group(1)
            figures.append((
                f"{paper_id}-p{page_number}-{len(figures) + 1}",
                paper_id, page_number,
                "table" if label.lower().startswith("table") else "figure",
                label, text, json.dumps(block[:4]),
            ))
        else:
            paragraphs.append(text)
    try:
        label = unicodedata.normalize("NFC", page.get_label() or "").strip() or None
        if label is not None:
            label.encode("utf-8")
    except (IndexError, RuntimeError, ValueError):
        # Damaged page-label metadata does not prevent extracting the page text.
        label = None
    return (
        (paper_id, page_number, label, "\n\n".join(paragraphs)),
        figures,
    )


def read_pdf(fitz, root, paper_id, pdf_path, expected_hash):
    pages, figures = [], []
    page_count = 0
    try:
        data = resolve_output_path(root, pdf_path).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_hash:
            return pages, figures, page_count, "failed", "PDF checksum differs from sync state"
        with fitz.open(stream=data, filetype="pdf") as pdf:
            if pdf.needs_pass:
                return pages, figures, page_count, "failed", "PDF requires a password"
            page_count = len(pdf)
            for page_number in range(1, page_count + 1):
                try:
                    row, captions = read_page(pdf[page_number - 1], paper_id, page_number)
                except Exception:
                    # A malformed page can fail independently in MuPDF.
                    continue
                pages.append(row)
                figures.extend(captions)
    except Exception as exc:
        # Include the failure type without leaking file paths or document text.
        return [], [], page_count, "failed", f"Could not read PDF ({type(exc).__name__})"
    if not pages:
        return pages, figures, page_count, "failed", "No pages could be read"
    if len(pages) != page_count:
        return pages, figures, page_count, "partial", f"Pages failed: {page_count - len(pages)}"
    return pages, figures, page_count, "ok", None


def extract(db, root, force=False):
    import fitz  # Optional dependency, loaded only for extraction.

    work = db.execute("""
        SELECT p.paper_id, p.pdf_path, p.pdf_sha256, r.finished_at, r.extractor
        FROM papers p LEFT JOIN extraction_runs r ON r.paper_id = p.paper_id
        WHERE (? OR r.paper_id IS NULL OR r.pdf_sha256 != p.pdf_sha256
                 OR r.extractor != ? OR r.extractor_version != ?)
          AND (? OR r.extractor IS NULL OR r.extractor = ?)
        ORDER BY p.paper_id
    """, (force, EXTRACTOR, VERSION, force, EXTRACTOR)).fetchall()
    counts = Counter()
    for paper_id, pdf_path, digest, previous_run, previous_extractor in work:
        started_at = utc_now()
        pages, figures, page_count, status, error = read_pdf(
            fitz, root, paper_id, pdf_path, digest
        )
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""
                SELECT p.pdf_path, p.pdf_sha256, r.finished_at, r.extractor
                FROM papers p LEFT JOIN extraction_runs r ON r.paper_id = p.paper_id
                WHERE p.paper_id = ?
            """, (paper_id,)).fetchone()
            if current is None or tuple(current) != (pdf_path, digest, previous_run, previous_extractor):
                counts["superseded"] += 1
                continue
            if status != "failed":
                db.execute("DELETE FROM figures WHERE paper_id = ?", (paper_id,))
                db.execute("DELETE FROM pages WHERE paper_id = ?", (paper_id,))
                db.executemany("""
                    INSERT INTO pages (paper_id, page, label, text, ocr)
                    VALUES (?, ?, ?, ?, 0)
                """, pages)
                db.executemany("""
                    INSERT INTO figures (figure_id, paper_id, page, kind, label, caption, bbox)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, figures)
            db.execute("""
                INSERT INTO extraction_runs (
                    paper_id, pdf_sha256, extractor, extractor_version, status, error,
                    page_count, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    pdf_sha256 = excluded.pdf_sha256, extractor = excluded.extractor,
                    extractor_version = excluded.extractor_version, status = excluded.status,
                    error = excluded.error, page_count = excluded.page_count,
                    started_at = excluded.started_at, finished_at = excluded.finished_at
            """, (paper_id, digest, EXTRACTOR, VERSION, status, error,
                  page_count, started_at, utc_now()))
        counts[status] += 1
    return counts
