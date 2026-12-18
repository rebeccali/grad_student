"""Minimal stdlib BibTeX reader for extracting Better BibTeX citekeys and attachment keys."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

_STORAGE_KEY_RE = re.compile(r"(?:^|[/:\\])storage[/\\]([A-Z0-9]{8})(?:[/\\]|$)")
_YEAR_RE = re.compile(r"\b(1\d{3}|2\d{3})\b")
_WHITESPACE_RE = re.compile(r"\s+")

@dataclass(frozen=True)
class BibEntry:
    """Minimal bibliographic entry parsed from a Better BibTeX ``.bib`` file."""

    citekey: str
    entry_type: str
    title: Optional[str] = None
    year: Optional[str] = None
    author: Optional[str] = None
    attachment_keys: Tuple[str, ...] = ()


def _clean_bib_text(raw: Optional[str]) -> Optional[str]:
    """Strip protective BibTeX braces while preserving escaped braces and normalizing whitespace."""
    if raw is None:
        return None
    out: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] in ("{", "}"):
            out.append(raw[i + 1])
            i += 2
            continue
        if ch in ("{", "}"):
            i += 1
            continue
        out.append(ch)
        i += 1
    cleaned = _WHITESPACE_RE.sub(" ", "".join(out)).strip()
    return cleaned or None


def _extract_year(year_field: Optional[str], date_field: Optional[str]) -> Optional[str]:
    for candidate in (year_field, date_field):
        cleaned = _clean_bib_text(candidate)
        if not cleaned:
            continue
        match = _YEAR_RE.search(cleaned)
        if match:
            return match.group(1)
    return None


def _split_file_field(file_field: str) -> List[str]:
    """Split a BibTeX ``file`` field on unescaped semicolons and unescape path escapes."""
    parts: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(file_field)
    while i < n:
        ch = file_field[i]
        if ch == "\\" and i + 1 < n:
            nxt = file_field[i + 1]
            if nxt in (";", ":", "\\", "{", "}"):
                buf.append(nxt)
                i += 2
                continue
        if ch == ";":
            parts.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf).strip())
    return [part for part in parts if part]


def extract_attachment_keys(file_field: str) -> Tuple[str, ...]:
    """Extract unique 8-character Zotero attachment keys from a BibTeX ``file`` field."""
    if not file_field:
        return ()
    keys: List[str] = []
    seen: set[str] = set()
    for part in _split_file_field(file_field):
        match = _STORAGE_KEY_RE.search(part)
        if match:
            key = match.group(1)
            if key not in seen:
                seen.add(key)
                keys.append(key)
    return tuple(keys)


class _BibScanner:
    """Character-level scanner for BibTeX files (stdlib only)."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._n = len(text)
        self._pos = 0
        self._strings: Dict[str, str] = {}

    def _skip_ws_and_comments(self) -> None:
        text = self._text
        n = self._n
        while self._pos < n:
            ch = text[self._pos]
            if ch.isspace():
                self._pos += 1
            elif ch == "%":
                nl = text.find("\n", self._pos)
                self._pos = n if nl == -1 else nl + 1
            else:
                break

    def _read_identifier(self) -> str:
        start = self._pos
        text = self._text
        n = self._n
        while self._pos < n and (text[self._pos].isalnum() or text[self._pos] in "_:-"):
            self._pos += 1
        return text[start : self._pos]

    def _skip_balanced(self, open_delim: str, close_delim: str) -> None:
        """Skip from just after *open_delim* past its matching *close_delim*."""
        text = self._text
        n = self._n
        depth = 1
        in_quotes = False
        brace_depth_in_quotes = 0

        while self._pos < n and depth > 0:
            ch = text[self._pos]
            if ch == "\\" and self._pos + 1 < n:
                self._pos += 2
                continue
            if in_quotes:
                if ch == "{":
                    brace_depth_in_quotes += 1
                elif ch == "}" and brace_depth_in_quotes > 0:
                    brace_depth_in_quotes -= 1
                elif ch == '"' and brace_depth_in_quotes == 0:
                    in_quotes = False
                self._pos += 1
                continue

            if ch == '"' and open_delim == "{":
                # Only treat quotes as delimiters at outer levels if not inside nested braces
                if depth == 1:
                    in_quotes = True
                    brace_depth_in_quotes = 0
                    self._pos += 1
                    continue
            if ch == open_delim:
                depth += 1
            elif ch == close_delim:
                depth -= 1
            self._pos += 1
        if depth:
            raise IncompleteBibTeXError("unterminated directive")

    def _read_braced_value(self) -> str:
        """Read ``{...}`` with arbitrary nesting, returning inner content."""
        assert self._text[self._pos] == "{"
        self._pos += 1
        start = self._pos
        text = self._text
        n = self._n
        depth = 1
        while self._pos < n and depth > 0:
            ch = text[self._pos]
            if ch == "\\" and self._pos + 1 < n:
                # Escaped character (\{, \}, \\, etc.) does not alter brace nesting.
                self._pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = self._pos
                    self._pos += 1
                    return text[start:end]
            self._pos += 1
        raise IncompleteBibTeXError("unterminated braced value")

    def _read_quoted_value(self) -> str:
        """Read ``"..."`` respecting nested ``{...}`` and ``\"`` escapes."""
        assert self._text[self._pos] == '"'
        self._pos += 1
        out: List[str] = []
        text = self._text
        n = self._n
        brace_depth = 0
        while self._pos < n:
            ch = text[self._pos]
            if ch == "\\" and self._pos + 1 < n:
                nxt = text[self._pos + 1]
                if nxt == '"':
                    out.append('"')
                else:
                    out.append(ch)
                    out.append(nxt)
                self._pos += 2
                continue
            if ch == "{":
                brace_depth += 1
                out.append(ch)
                self._pos += 1
                continue
            if ch == "}":
                if brace_depth == 0:
                    raise IncompleteBibTeXError("unbalanced braces in quoted value")
                brace_depth -= 1
                out.append(ch)
                self._pos += 1
                continue
            if ch == '"' and brace_depth == 0:
                self._pos += 1
                return "".join(out)
            out.append(ch)
            self._pos += 1
        raise IncompleteBibTeXError("unterminated quoted value")

    def _read_value_atom(self) -> Optional[str]:
        self._skip_ws_and_comments()
        if self._pos >= self._n:
            return None
        ch = self._text[self._pos]
        if ch == "{":
            return self._read_braced_value()
        if ch == '"':
            return self._read_quoted_value()
        start = self._pos
        text = self._text
        n = self._n
        while self._pos < n and text[self._pos] not in ",{}#)\r\n\t ":
            self._pos += 1
        token = text[start : self._pos].strip()
        if not token:
            return None
        return self._strings.get(token.lower(), token)

    def _read_value_expr(self) -> str:
        parts: List[str] = []
        first = self._read_value_atom()
        if first is not None:
            parts.append(first)
        while True:
            self._skip_ws_and_comments()
            if self._pos < self._n and self._text[self._pos] == "#":
                self._pos += 1
                nxt = self._read_value_atom()
                if nxt is not None:
                    parts.append(nxt)
            else:
                break
        return "".join(parts)

    def _parse_fields(self, close_delim: str) -> Dict[str, str]:
        fields: Dict[str, str] = {}
        text = self._text
        n = self._n
        while self._pos < n:
            self._skip_ws_and_comments()
            if self._pos >= n:
                break
            ch = text[self._pos]
            if ch == close_delim:
                self._pos += 1
                return fields
            if ch == ",":
                self._pos += 1
                continue

            name = self._read_identifier().lower()
            self._skip_ws_and_comments()
            if not name or self._pos >= n or text[self._pos] != "=":
                # Skip unexpected token up to next comma or closing delimiter.
                while self._pos < n and text[self._pos] not in (",", close_delim):
                    if text[self._pos] == "{":
                        self._read_braced_value()
                    elif text[self._pos] == '"':
                        self._read_quoted_value()
                    else:
                        self._pos += 1
                continue

            self._pos += 1  # consume '='
            value = self._read_value_expr()
            fields[name] = value

            self._skip_ws_and_comments()
            if self._pos < n and text[self._pos] == ",":
                self._pos += 1
        raise IncompleteBibTeXError("unterminated entry")

    def parse(self) -> List[BibEntry]:
        entries: List[BibEntry] = []
        text = self._text
        n = self._n

        while self._pos < n:
            ch = text[self._pos]
            if ch == "%":
                nl = text.find("\n", self._pos)
                self._pos = n if nl == -1 else nl + 1
                continue
            if ch != "@":
                self._pos += 1
                continue

            self._pos += 1  # consume '@'
            self._skip_ws_and_comments()
            entry_type = self._read_identifier().lower()
            if self._pos >= n:
                raise IncompleteBibTeXError("unterminated entry header")
            if not entry_type:
                continue

            self._skip_ws_and_comments()
            if self._pos >= n:
                raise IncompleteBibTeXError("unterminated entry header")
            if text[self._pos] not in ("{", "("):
                continue

            open_delim = text[self._pos]
            close_delim = "}" if open_delim == "{" else ")"
            self._pos += 1  # consume opening delimiter

            if entry_type == "comment":
                self._skip_balanced(open_delim, close_delim)
                continue

            if entry_type == "preamble":
                self._read_value_expr()
                if self._pos >= n or text[self._pos] != close_delim:
                    raise IncompleteBibTeXError("unterminated preamble")
                self._pos += 1
                continue

            if entry_type == "string":
                string_fields = self._parse_fields(close_delim)
                for macro_name, macro_val in string_fields.items():
                    self._strings[macro_name.lower()] = macro_val
                continue

            # Read citekey up to first comma or closing delimiter.
            self._skip_ws_and_comments()
            key_start = self._pos
            while self._pos < n and text[self._pos] not in (",", close_delim):
                self._pos += 1
            citekey = text[key_start : self._pos].strip()

            if self._pos < n and text[self._pos] == close_delim:
                self._pos += 1
                if citekey:
                    entries.append(BibEntry(citekey=citekey, entry_type=entry_type))
                continue

            if self._pos < n and text[self._pos] == ",":
                self._pos += 1

            fields = self._parse_fields(close_delim)
            if not citekey:
                continue

            entries.append(
                BibEntry(
                    citekey=citekey,
                    entry_type=entry_type,
                    title=_clean_bib_text(fields.get("title")),
                    year=_extract_year(fields.get("year"), fields.get("date")),
                    author=_clean_bib_text(fields.get("author")),
                    attachment_keys=extract_attachment_keys(fields.get("file", "")),
                )
            )

        return entries


class IncompleteBibTeXError(ValueError):
    """The export has an unfinished entry or unbalanced value."""


def parse_bibtex(text: str) -> List[BibEntry]:
    """Parse bibliographic entries from BibTeX *text*."""
    return _BibScanner(text).parse()


def load_bib_file(path: Path) -> List[BibEntry]:
    """Read and parse a UTF-8 BibTeX ``.bib`` file."""
    return parse_bibtex(path.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class AttachmentCitekeys:
    mapping: Dict[str, str]
    conflicts: Set[str]
    mapped_entries: int


def _collect_attachment_citekeys(entries: Sequence[BibEntry]) -> AttachmentCitekeys:
    mapping: Dict[str, str] = {}
    conflicts: Set[str] = set()
    for entry in entries:
        for att_key in entry.attachment_keys:
            if mapping.setdefault(att_key, entry.citekey) != entry.citekey:
                conflicts.add(att_key)
    for att_key in conflicts:
        del mapping[att_key]
    return AttachmentCitekeys(mapping, conflicts, sum(bool(entry.attachment_keys) for entry in entries))


def build_attachment_citekey_map(entries: Sequence[BibEntry]) -> Dict[str, str]:
    """Map attachment keys with an unambiguous Better BibTeX citekey."""
    return _collect_attachment_citekeys(entries).mapping


def read_attachment_citekeys(path: Path) -> AttachmentCitekeys:
    """Read attachment mappings and report any conflicting keys."""
    return _collect_attachment_citekeys(load_bib_file(path))


def load_attachment_citekeys(path: Path) -> Dict[str, str]:
    """Load a ``.bib`` file and return an ``attachment_key -> citekey`` mapping."""
    return read_attachment_citekeys(path).mapping
