"""Parse paper metadata from filenames and embed XMP/Info metadata into synced PDFs."""

from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape

from .safety import file_size_and_sha256
from .zotero_api import ZoteroMetadata

_AUTHORS_YEAR_TITLE_RE = re.compile(
    r"^(.+?)\s+-\s+(1[89]\d{2}|20\d{2})\s+-\s+(.+)$"
)
_YEAR_TITLE_RE = re.compile(r"^(1[89]\d{2}|20\d{2})\s+-\s+(.+)$")
_AUTHORS_TITLE_RE = re.compile(r"^(.+?)\s+-\s+(.+)$")
_AUTHORS_YEAR_TITLE_UNDERSCORE_RE = re.compile(
    r"^(.+?)_(1[89]\d{2}|20\d{2})_(.+)$"
)
_WHITESPACE_RE = re.compile(r"\s+")
_NORMALIZE_SERIES_RE = re.compile(r"[^a-z0-9]+")
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class MetadataWriteError(RuntimeError):
    """Raised when embedding metadata into a PDF copy fails."""


@dataclass(frozen=True)
class PaperMetadata:
    """Resolved metadata to embed into a synced PDF copy."""

    title: str
    authors: List[str] = field(default_factory=list)
    year: Optional[str] = None
    series: Optional[str] = None
    citekey: Optional[str] = None

    @property
    def effective_series(self) -> str:
        return (self.series or self.title).strip()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "authors": list(self.authors),
            "year": self.year,
            "series": self.effective_series,
            "citekey": self.citekey,
        }


def is_pikepdf_available() -> bool:
    """Return True if the optional ``pikepdf`` dependency can be imported."""
    try:
        import pikepdf  # noqa: F401
    except ImportError:
        return False
    return True


def _clean_text(text: str) -> str:
    normalized = unicodedata.normalize("NFC", text or "")
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def _strip_xml_illegal(text: str) -> str:
    return _XML_ILLEGAL_RE.sub("", text)


def _split_authors(raw: str) -> List[str]:
    cleaned = _clean_text(raw.replace("_", " "))
    if not cleaned:
        return []
    parts: List[str] = []
    for semi_part in cleaned.split(";"):
        for and_part in re.split(r"\s+and\s+", semi_part.strip(), flags=re.IGNORECASE):
            author = _clean_text(and_part).strip(",")
            if author:
                parts.append(author)
    return parts


def parse_pdf_filename_metadata(pdf_filename: str) -> PaperMetadata:
    """Extract title, authors, and year from a Zotero attachment filename.

    Supports:
    - ``Authors - Year - Title.pdf``
    - ``Year - Title.pdf``
    - ``Authors - Title.pdf``
    - ``Authors_Year_Title.pdf``
    - fallback to filename minus ``.pdf``
    """
    basename = pdf_filename.replace("\\", "/").rsplit("/", 1)[-1]
    if basename.lower().endswith(".pdf"):
        stem = basename[:-4]
    else:
        stem = basename
    stem = _clean_text(stem)

    match = _AUTHORS_YEAR_TITLE_RE.match(stem)
    if match:
        authors = _split_authors(match.group(1))
        year = match.group(2)
        title = _clean_text(match.group(3)) or stem
        return PaperMetadata(title=title, authors=authors, year=year)

    match = _YEAR_TITLE_RE.match(stem)
    if match:
        year = match.group(1)
        title = _clean_text(match.group(2)) or stem
        return PaperMetadata(title=title, authors=[], year=year)

    match = _AUTHORS_TITLE_RE.match(stem)
    if match:
        authors = _split_authors(match.group(1))
        title = _clean_text(match.group(2)) or stem
        return PaperMetadata(title=title, authors=authors, year=None)

    match = _AUTHORS_YEAR_TITLE_UNDERSCORE_RE.match(stem)
    if match:
        authors = _split_authors(match.group(1))
        year = match.group(2)
        title = _clean_text(match.group(3).replace("_", " ")) or stem
        return PaperMetadata(title=title, authors=authors, year=year)

    return PaperMetadata(title=stem or "Untitled", authors=[], year=None)


def resolve_paper_metadata(
    pdf_filename: str,
    zotero_meta: Optional[ZoteroMetadata] = None,
    citekey: Optional[str] = None,
) -> PaperMetadata:
    """Resolve paper title, authors, year, and citekey from Zotero/BibTeX metadata or filename."""
    parsed = parse_pdf_filename_metadata(pdf_filename)
    explicit_citekey = _clean_text(citekey) if citekey else ""
    if zotero_meta is None:
        return PaperMetadata(
            title=parsed.title,
            authors=list(parsed.authors),
            year=parsed.year,
            citekey=explicit_citekey or None,
        )

    title = _clean_text(zotero_meta.title) if zotero_meta.title else parsed.title
    authors = (
        [_clean_text(a) for a in zotero_meta.creators if _clean_text(a)]
        if zotero_meta.creators
        else list(parsed.authors)
    )
    year = _clean_text(zotero_meta.year) if zotero_meta.year else parsed.year
    resolved_citekey = explicit_citekey or (_clean_text(zotero_meta.citekey) if zotero_meta.citekey else "")
    return PaperMetadata(
        title=title or parsed.title or "Untitled",
        authors=authors,
        year=year or None,
        citekey=resolved_citekey or None,
    )


def normalize_series_key(series_name: str) -> str:
    """Normalize a series name for collision detection (matching Kavita normalization)."""
    folded = unicodedata.normalize("NFC", series_name or "").casefold()
    stripped = _NORMALIZE_SERIES_RE.sub("", folded)
    return stripped or folded.strip()


def format_authors_year(authors: Sequence[str], year: Optional[str]) -> str:
    """Format an ``Authors Year`` disambiguator string."""
    clean_authors = [_clean_text(a) for a in authors if _clean_text(a)]
    if len(clean_authors) == 0:
        author_label = ""
    elif len(clean_authors) == 1:
        author_label = clean_authors[0]
    elif len(clean_authors) == 2:
        author_label = f"{clean_authors[0]} and {clean_authors[1]}"
    else:
        author_label = f"{clean_authors[0]} et al."

    clean_year = _clean_text(year or "")
    parts = [p for p in (author_label, clean_year) if p]
    return " ".join(parts)


def make_disambiguated_series(
    title: str,
    authors: Sequence[str],
    year: Optional[str],
    key: str,
    *,
    include_key: bool = False,
) -> str:
    """Build a disambiguated series name using ``(Authors Year)`` and/or the Zotero key."""
    base = _clean_text(title) or key
    ay = format_authors_year(authors, year)
    if ay and not include_key:
        return f"{base} ({ay})"
    if ay and include_key:
        return f"{base} ({ay}) ({key})"
    return f"{base} ({key})"


def build_xmp_packet(metadata: PaperMetadata) -> bytes:
    """Build a standards-compliant XMP XML packet for Kavita PDF parsing.

    Sets:
    - ``dc:title`` and ``calibre:series/rdf:value`` to ``metadata.effective_series``
    - ``dc:creator`` to ``metadata.authors`` (when present)
    - ``dc:date`` to ``metadata.year`` (when present)
    - ``dc:identifier`` to ``citekey:<citekey>`` (when present)
    """
    series_title = xml_escape(_strip_xml_illegal(metadata.effective_series))
    lines = [
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>',
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">',
        '  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">',
        '    <rdf:Description rdf:about=""',
        '        xmlns:dc="http://purl.org/dc/elements/1.1/"',
        '        xmlns:calibre="http://calibre-ebook.com/xmp-namespace">',
        "      <dc:title>",
        "        <rdf:Alt>",
        f'          <rdf:li xml:lang="x-default">{series_title}</rdf:li>',
        "        </rdf:Alt>",
        "      </dc:title>",
    ]

    clean_authors = [
        xml_escape(_strip_xml_illegal(a))
        for a in metadata.authors
        if _strip_xml_illegal(a).strip()
    ]
    if clean_authors:
        lines.append("      <dc:creator>")
        lines.append("        <rdf:Seq>")
        for author in clean_authors:
            lines.append(f"          <rdf:li>{author}</rdf:li>")
        lines.append("        </rdf:Seq>")
        lines.append("      </dc:creator>")

    clean_year = _strip_xml_illegal(metadata.year or "").strip()
    if clean_year:
        lines.append("      <dc:date>")
        lines.append("        <rdf:Seq>")
        lines.append(f"          <rdf:li>{xml_escape(clean_year)}</rdf:li>")
        lines.append("        </rdf:Seq>")
        lines.append("      </dc:date>")

    clean_citekey = _strip_xml_illegal(metadata.citekey or "").strip()
    if clean_citekey:
        lines.append(f"      <dc:identifier>citekey:{xml_escape(clean_citekey)}</dc:identifier>")

    lines.extend(
        [
            '      <calibre:series rdf:parseType="Resource">',
            f"        <rdf:value>{series_title}</rdf:value>",
            "      </calibre:series>",
            "    </rdf:Description>",
            "  </rdf:RDF>",
            "</x:xmpmeta>",
            '<?xpacket end="w"?>',
        ]
    )
    return ("\n".join(lines) + "\n").encode("utf-8")


def write_pdf_metadata(
    pdf_path: Path,
    metadata: PaperMetadata,
) -> Optional[Tuple[int, str]]:
    """Embed XMP and PDF Info metadata into our synced PDF copy at *pdf_path*.

    Writes atomically via a temporary file in ``pdf_path.parent`` with mode
    ``0644``. Returns ``(size_bytes, sha256_hexdigest)`` of the written copy,
    or ``None`` if ``pikepdf`` is not installed.
    """
    try:
        import pikepdf
    except ImportError:
        return None

    series_title = _strip_xml_illegal(metadata.effective_series)
    clean_authors = [
        _strip_xml_illegal(a).strip()
        for a in metadata.authors
        if _strip_xml_illegal(a).strip()
    ]
    xmp_bytes = build_xmp_packet(metadata)

    fd, tmp_name = tempfile.mkstemp(
        prefix=".meta-",
        suffix=".tmp",
        dir=str(pdf_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with pikepdf.open(pdf_path) as pdf:
            pdf.docinfo["/Title"] = series_title
            if clean_authors:
                pdf.docinfo["/Author"] = ", ".join(clean_authors)
            elif "/Author" in pdf.docinfo:
                del pdf.docinfo["/Author"]

            xmp_stream = pdf.make_stream(xmp_bytes)
            xmp_stream.Type = pikepdf.Name("/Metadata")
            xmp_stream.Subtype = pikepdf.Name("/XML")
            pdf.Root.Metadata = xmp_stream
            # Disable PDF 1.5+ object/xref streams so Kavita's PdfMetadataExtractor
            # can always read /Root -> /Metadata and /Info without falling back to filename parsing.
            pdf.save(
                tmp_path,
                object_stream_mode=pikepdf.ObjectStreamMode.disable,
            )

        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, pdf_path)
    except Exception as exc:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise MetadataWriteError(f"Failed to embed PDF metadata into {pdf_path.name}: {exc}") from exc

    return file_size_and_sha256(pdf_path)
