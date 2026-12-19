"""Read extracted pages and render synced PDFs on demand."""

import base64
import math
import re

from .safety import resolve_output_path

MAX_PAGES = 10
MAX_PNG_BYTES = 1_000_000
MAX_RENDER_ATTEMPTS = 8


def resolve_paper(db, key):
    paper = db.execute("SELECT * FROM papers WHERE paper_id = ?", (key,)).fetchone()
    if paper is not None:
        return paper
    db.create_function("casefold", 1, str.casefold)
    matches = db.execute("""
        SELECT * FROM papers WHERE citekey IS NOT NULL AND casefold(citekey) = ? LIMIT 2
    """, (key.casefold(),)).fetchall()
    if not matches:
        raise ValueError(f"Unknown paper ID or citekey: {key}")
    if len(matches) > 1:
        raise ValueError(f"Ambiguous citekey: {key}. Use the paper ID.")
    return matches[0]


def read_pages(db, paper, requested):
    match = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", requested)
    if not match:
        raise ValueError("Expected a PDF page number or an inclusive range such as 2-4.")
    start = int(match[1])
    end = int(match[2]) if match[2] else start
    if start < 1 or end < start:
        raise ValueError("Page numbers must be positive and ranges must be in ascending order.")
    if end - start >= MAX_PAGES:
        raise ValueError(f"Request at most {MAX_PAGES} pages at a time.")

    paper_id = paper["paper_id"]
    run = db.execute("SELECT page_count FROM extraction_runs WHERE paper_id = ?", (paper_id,)).fetchone()
    if run is None or not run["page_count"]:
        raise ValueError("No extracted pages for this paper. Run grad_student extract.")
    if end > run["page_count"]:
        raise ValueError(f"Page range is out of bounds. This paper has {run['page_count']} pages.")

    pages = [dict(row) for row in db.execute("""
        SELECT page, label, text FROM pages
        WHERE paper_id = ? AND page BETWEEN ? AND ? ORDER BY page
    """, (paper_id, start, end))]
    if len(pages) != end - start + 1:
        available = {row["page"] for row in pages}
        missing = ", ".join(str(page) for page in range(start, end + 1) if page not in available)
        raise ValueError(f"Extraction is missing PDF pages: {missing}.")
    return {"paper_id": paper_id, "citekey": paper["citekey"], "pages": pages}


def render_page(root, paper, number, quote, dpi):
    import fitz

    if number < 1:
        raise ValueError("Page number must be positive.")
    if not 1 <= dpi <= 600:
        raise ValueError("DPI must be between 1 and 600.")
    path = resolve_output_path(root, paper["pdf_path"])
    try:
        pdf = fitz.open(path)
    except (RuntimeError, OSError) as exc:
        raise ValueError("Could not open the synced PDF.") from exc
    with pdf:
        if pdf.needs_pass:
            raise ValueError("The synced PDF requires a password.")
        if number > len(pdf):
            raise ValueError(f"Page {number} is out of bounds. This paper has {len(pdf)} pages.")
        page = pdf[number - 1]
        found = None
        if quote is not None:
            quote = " ".join(quote.split())
            if not quote:
                raise ValueError("Quote must contain text.")
            hits = page.search_for(quote)
            prefix = " ".join(quote.split()[:8])
            if not hits and prefix != quote:
                hits = page.search_for(prefix)
            found = bool(hits)
            for rect in hits:
                page.draw_rect(rect, color=(0.9, 0.2, 0.0), width=1.5)

        # Bound the raster allocation even for oversized PDF pages.
        scale = min(dpi / 72, 3000 / max(page.rect.width, page.rect.height))
        for _ in range(MAX_RENDER_ATTEMPTS):
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            png = pixmap.tobytes("png")
            if len(png) <= MAX_PNG_BYTES:
                break
            scale *= min(0.85, math.sqrt(MAX_PNG_BYTES / len(png)))
        else:
            raise ValueError(f"Could not render page {number} as a PNG within {MAX_PNG_BYTES:,} bytes.")

        result = {
            "paper_id": paper["paper_id"],
            "citekey": paper["citekey"],
            "page": number,
            "label": page.get_label().strip() or None,
            "quote_found": found,
        }
        return result, png


def image_json(result, png):
    return {**result, "png_base64": base64.b64encode(png).decode("ascii")}
