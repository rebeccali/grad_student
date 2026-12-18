"""Incremental, read-only PDF sync from a Zotero WebDAV folder."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO, Tuple

from .bibtex import AttachmentCitekeys, IncompleteBibTeXError, read_attachment_citekeys
from .db import DB_NAME
from .papers import refresh_collections, write_papers
from .pdf_metadata import (
    MetadataWriteError,
    PaperMetadata,
    format_authors_year,
    is_pikepdf_available,
    make_disambiguated_series,
    normalize_series_key,
    resolve_paper_metadata,
    write_pdf_metadata,
)
from .safety import (
    SafetyError,
    assert_source_read_only,
    resolve_output_path,
    safe_move_output,
    safe_remove_output,
    verify_tracked_output,
)
from .zotero_api import ZoteroAPIError, ZoteroClient, ZoteroMetadata

STATE_VERSION = 1
MAX_TITLE_BYTES = 150
MAX_REMOVALS_ABS = 10
MAX_REMOVALS_RATIO_DENOM = 5  # 1/5 == 20%
_CONTROL_AND_SEP_RE = re.compile(r"[\x00-\x1f\x7f/\\]+")
_WHITESPACE_RE = re.compile(r"\s+")


class PropParseError(RuntimeError):
    """Raised when a Zotero .prop XML file cannot be parsed."""


@dataclass(frozen=True)
class PropInfo:
    prop_hash: str
    mtime: Optional[str] = None


@dataclass(frozen=True)
class DecodedZipFilename:
    decoded: str
    encoding: str
    raw_bytes: bytes


@dataclass
class _CandidatePdf:
    key: str
    prop_info: PropInfo
    old_entry: Optional[Dict[str, Any]]
    pdf_info: zipfile.ZipInfo
    decoded_filename: DecodedZipFilename
    pdf_basename: str
    source_pdf_sha256: str
    zotero_meta: Optional[ZoteroMetadata]
    zotero_looked_up: bool
    base_meta: PaperMetadata


@dataclass
class SyncReport:
    copied: int = 0
    skipped: int = 0
    updated: int = 0
    removed: int = 0
    duplicates: int = 0
    non_pdf_zips: int = 0
    errors: int = 0
    papers_total: int = 0
    papers_with_citekey: int = 0
    papers_without_citekey: int = 0
    citekey_conflicts: int = 0
    actions: List[str] = field(default_factory=list)
    error_messages: List[str] = field(default_factory=list)
    held_back: List[str] = field(default_factory=list)
    duplicate_aliases: List[Tuple[str, str]] = field(default_factory=list)

    def format_summary(self, dry_run: bool = False) -> str:
        header = "Sync summary (dry run):" if dry_run else "Sync summary:"
        lines = [
            header,
            f"  copied: {self.copied}",
            f"  skipped: {self.skipped}",
            f"  updated: {self.updated}",
            f"  removed: {self.removed}",
            f"  duplicates: {self.duplicates}",
            f"  non-PDF zips: {self.non_pdf_zips}",
            f"  citekeys: {self.papers_with_citekey} of {self.papers_total} papers ({self.papers_without_citekey} without)",
            f"  citekey conflicts: {self.citekey_conflicts}",
            f"  errors: {self.errors}",
        ]
        if self.held_back:
            lines.append(f"  held back: {len(self.held_back)}")
        return "\n".join(lines)


def default_state_path(dest: Path) -> Path:
    """Return the default state path for *dest* (e.g. ~/reading/.grad_student/sync-state.json)."""
    return dest.parent / ".grad_student" / "sync-state.json"


def default_bib_path(dest: Path) -> Path:
    """Return the default Better BibTeX .bib path for *dest* (e.g. ~/reading/zotero_lib.bib)."""
    return dest.parent / "zotero_lib.bib"


def decode_zip_filename(info: zipfile.ZipInfo) -> DecodedZipFilename:
    """Recover raw filename bytes from a ZipInfo and decode UTF-8 then cp437."""
    if info.flag_bits & 0x800:
        raw_bytes = info.filename.encode("utf-8")
        return DecodedZipFilename(
            decoded=info.filename,
            encoding="utf-8",
            raw_bytes=raw_bytes,
        )

    # Python's zipfile decodes non-UTF-8-flagged entries as cp437 (bijective over 0x00..0xFF).
    raw_bytes = info.filename.encode("cp437")
    try:
        decoded = raw_bytes.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        decoded = raw_bytes.decode("cp437")
        encoding = "cp437"
    return DecodedZipFilename(decoded=decoded, encoding=encoding, raw_bytes=raw_bytes)


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate *text* so its UTF-8 encoding is at most *max_bytes* bytes."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    # Decode with ignore cleanly drops any trailing incomplete multi-byte sequence.
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def sanitize_title(raw_title: str, fallback: str = "untitled", max_bytes: int = MAX_TITLE_BYTES) -> str:
    """Sanitize a paper title for safe cross-platform folder and PDF filenames.

    Guarantees:
    - No path separators (``/``, ``\\``), colons, or control characters
    - No leading dot
    - At most *max_bytes* UTF-8 bytes
    """
    normalized = unicodedata.normalize("NFC", raw_title or "")
    cleaned = normalized.replace(":", " - ")
    cleaned = _CONTROL_AND_SEP_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()

    # Strip leading dots and surrounding whitespace/dots repeatedly.
    while cleaned and (cleaned[0] in ". " or cleaned[-1] in ". "):
        cleaned = cleaned.lstrip(". ").rstrip(". ")

    if cleaned:
        cleaned = truncate_utf8_bytes(cleaned, max_bytes).rstrip(". ").lstrip(". ")

    if not cleaned:
        safe_fallback = unicodedata.normalize("NFC", fallback or "untitled")
        safe_fallback = _CONTROL_AND_SEP_RE.sub(" ", safe_fallback.replace(":", "-"))
        safe_fallback = _WHITESPACE_RE.sub(" ", safe_fallback).strip(". ")
        cleaned = truncate_utf8_bytes(safe_fallback or "untitled", max_bytes).strip(". ")
        if not cleaned:
            cleaned = "untitled"

    return cleaned


def make_collision_title(base_title: str, key: str, max_bytes: int = MAX_TITLE_BYTES) -> str:
    """Append `` [<KEY>]`` to *base_title* while staying within *max_bytes* UTF-8 bytes."""
    safe_key = sanitize_title(key, fallback="key", max_bytes=32)
    suffix = f" [{safe_key}]"
    suffix_bytes = len(suffix.encode("utf-8"))
    allowed_base = max_bytes - suffix_bytes
    if allowed_base <= 0:
        return truncate_utf8_bytes(f"[{safe_key}]", max_bytes)
    truncated_base = truncate_utf8_bytes(base_title, allowed_base).rstrip(". ")
    if not truncated_base:
        return truncate_utf8_bytes(f"[{safe_key}]", max_bytes)
    return f"{truncated_base}{suffix}"


def read_prop_info(prop_path: Path, zip_path: Path) -> PropInfo:
    """Read hash and mtime from a Zotero ``<KEY>.prop`` XML file.

    If ``<KEY>.prop`` is absent, falls back to hashing the zip file read-only.
    Raises :class:`PropParseError` if ``<KEY>.prop`` exists but is malformed, or
    if hashing the zip fails.
    """
    if not prop_path.exists():
        try:
            digest = _md5_file(zip_path)
        except OSError as exc:
            raise PropParseError(f"Failed to hash {zip_path.name}: {exc}") from exc
        return PropInfo(prop_hash=f"zip-md5:{digest}", mtime=None)

    try:
        raw = prop_path.read_bytes()
        root = ET.fromstring(raw)
    except (OSError, ET.ParseError) as exc:
        raise PropParseError(f"Failed to parse {prop_path.name}: {exc}") from exc

    hash_elem = root.find("hash")
    prop_hash = (hash_elem.text or "").strip() if hash_elem is not None else ""
    if not prop_hash:
        raise PropParseError(f"Missing <hash> in {prop_path.name}")

    mtime_elem = root.find("mtime")
    mtime = (mtime_elem.text or "").strip() if mtime_elem is not None else None
    return PropInfo(prop_hash=prop_hash, mtime=mtime or None)


def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sha256_zip_member(zf: zipfile.ZipFile, member: zipfile.ZipInfo) -> str:
    h = hashlib.sha256()
    with zf.open(member, "r") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def find_primary_pdf(zf: zipfile.ZipFile) -> Optional[Tuple[zipfile.ZipInfo, DecodedZipFilename, str]]:
    """Find the primary PDF member inside an open read-only ZipFile.

    Returns ``(zip_info, decoded_filename, pdf_basename)`` or None if no PDF exists.
    """
    candidates: List[Tuple[int, str, zipfile.ZipInfo, DecodedZipFilename, str]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        decoded = decode_zip_filename(info)
        parts = [p for p in decoded.decoded.replace("\\", "/").split("/") if p]
        if not parts:
            continue
        if any(part == "__MACOSX" for part in parts):
            continue
        basename = parts[-1]
        if basename.startswith("._"):
            continue
        if basename.lower().endswith(".pdf"):
            candidates.append((len(parts), basename.casefold(), info, decoded, basename))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, info, decoded, basename = candidates[0]
    return info, decoded, basename


def load_state(state_path: Path) -> Dict[str, Any]:
    """Load the sync state JSON file, returning an empty state if absent."""
    if not state_path.exists():
        return {"version": STATE_VERSION, "entries": {}}
    raw = state_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ValueError(f"Invalid sync state format in {state_path}")
    return data


def save_state(state_path: Path, state: Dict[str, Any]) -> None:
    """Atomically persist the sync state JSON file."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".sync-state-",
        suffix=".tmp",
        dir=str(state_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, state_path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _extract_pdf_atomically(
    zf: zipfile.ZipFile,
    member: zipfile.ZipInfo,
    target_path: Path,
) -> Tuple[int, str]:
    """Extract *member* from read-only *zf* to *target_path* via an atomic replace.

    Returns ``(size_bytes, sha256_hexdigest)`` of the written PDF.
    """
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".pdf-",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    hasher = hashlib.sha256()
    total_bytes = 0
    try:
        with zf.open(member, "r") as src_fh, os.fdopen(fd, "wb") as dst_fh:
            while True:
                chunk = src_fh.read(1024 * 1024)
                if not chunk:
                    break
                dst_fh.write(chunk)
                hasher.update(chunk)
                total_bytes += len(chunk)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return total_bytes, hasher.hexdigest()


def _pick_unique_folder(
    base_title: str,
    key: str,
    used_folders: Dict[str, str],
) -> str:
    """Choose a case-insensitively unique folder name, appending `` [<KEY>]`` on collision."""
    if base_title.casefold() not in used_folders:
        return base_title
    candidate = make_collision_title(base_title, key)
    if candidate.casefold() not in used_folders:
        return candidate
    counter = 2
    while True:
        suffix = f" [{key}-{counter}]"
        allowed = MAX_TITLE_BYTES - len(suffix.encode("utf-8"))
        truncated = truncate_utf8_bytes(base_title, allowed).rstrip(". ")
        numbered = f"{truncated}{suffix}" if truncated else f"[{key}-{counter}]"
        if numbered.casefold() not in used_folders:
            return numbered
        counter += 1


def _exceeds_mass_delete_limit(remove_count: int, tracked_count: int) -> bool:
    """Return True if *remove_count* exceeds min(10, 20% of tracked_count)."""
    if remove_count <= 0:
        return False
    return (
        remove_count > MAX_REMOVALS_ABS
        or remove_count * MAX_REMOVALS_RATIO_DENOM > tracked_count
    )


def _promote_surviving_aliases(
    old_entries: Dict[str, Dict[str, Any]],
    current_key_set: set[str],
) -> None:
    """Promote a surviving alias when its canonical key disappears from source.

    Mutates *old_entries* in place so the surviving alias inherits ownership of
    the existing output copy on disk and no file is deleted while another key
    still points to it.
    """
    for old_key in sorted(old_entries.keys()):
        if old_key in current_key_set:
            continue
        old_entry = old_entries[old_key]
        if old_entry.get("kind") != "pdf" or not old_entry.get("output_path"):
            continue

        surviving_aliases = sorted(
            k
            for k, entry in old_entries.items()
            if k in current_key_set
            and entry.get("kind") == "duplicate"
            and entry.get("alias_of") == old_key
        )
        if not surviving_aliases:
            continue

        promoted_key = surviving_aliases[0]
        promoted_old = dict(old_entries[promoted_key])
        remaining_aliases = surviving_aliases[1:]

        # Transfer ownership of the on-disk copy to promoted_key.
        old_entries[promoted_key] = {
            **old_entry,
            "key": promoted_key,
            "kind": "pdf",
            "prop_hash": promoted_old.get("prop_hash"),
            "prop_mtime": promoted_old.get("prop_mtime"),
            "pdf_filename": promoted_old.get("pdf_filename") or old_entry.get("pdf_filename"),
            "pdf_filename_encoding": promoted_old.get("pdf_filename_encoding")
            or old_entry.get("pdf_filename_encoding"),
            "pdf_filename_raw_hex": promoted_old.get("pdf_filename_raw_hex")
            or old_entry.get("pdf_filename_raw_hex"),
            "zotero_looked_up": bool(promoted_old.get("zotero_looked_up")),
            "zotero": promoted_old.get("zotero"),
            "aliases": remaining_aliases,
        }
        old_entries[promoted_key].pop("alias_of", None)

        for alias_key in remaining_aliases:
            updated_alias = dict(old_entries[alias_key])
            updated_alias["alias_of"] = promoted_key
            old_entries[alias_key] = updated_alias

        # Mark the disappeared canonical key as relinquished so it won't delete the shared copy.
        old_entries[old_key] = {
            **old_entry,
            "kind": "relinquished",
        }


def _assign_unique_series(
    candidates: List[_CandidatePdf],
    used_series: Dict[str, str],
) -> Dict[str, PaperMetadata]:
    """Resolve unique series names across *candidates* and already-reserved *used_series*.

    When two distinct papers share a title, appends `` (Authors Year)``; if
    still equal (or lacking authors/year), appends `` (<KEY>)``.
    """
    base_counts = Counter(
        normalize_series_key(c.base_meta.title) for c in candidates
    )

    # For colliding titles, count how often each (Authors Year) candidate occurs.
    ay_counts: Counter[str] = Counter()
    for c in candidates:
        base_norm = normalize_series_key(c.base_meta.title)
        if base_norm in used_series or base_counts[base_norm] > 1:
            ay = format_authors_year(c.base_meta.authors, c.base_meta.year)
            if ay:
                ay_series = make_disambiguated_series(
                    c.base_meta.title,
                    c.base_meta.authors,
                    c.base_meta.year,
                    c.key,
                    include_key=False,
                )
                ay_counts[normalize_series_key(ay_series)] += 1

    resolved: Dict[str, PaperMetadata] = {}
    for c in candidates:
        base_title = c.base_meta.title
        base_norm = normalize_series_key(base_title)

        if base_norm not in used_series and base_counts[base_norm] == 1:
            chosen = base_title
        else:
            ay = format_authors_year(c.base_meta.authors, c.base_meta.year)
            ay_series = (
                make_disambiguated_series(
                    base_title,
                    c.base_meta.authors,
                    c.base_meta.year,
                    c.key,
                    include_key=False,
                )
                if ay
                else ""
            )
            ay_norm = normalize_series_key(ay_series) if ay_series else ""

            if ay_series and ay_norm not in used_series and ay_counts[ay_norm] == 1:
                chosen = ay_series
            else:
                chosen = make_disambiguated_series(
                    base_title,
                    c.base_meta.authors,
                    c.base_meta.year,
                    c.key,
                    include_key=True,
                )

            # Final belt-and-suspenders uniqueness guard.
            chosen_norm = normalize_series_key(chosen)
            if chosen_norm in used_series:
                counter = 2
                while True:
                    fallback_series = f"{chosen} ({counter})"
                    if normalize_series_key(fallback_series) not in used_series:
                        chosen = fallback_series
                        break
                    counter += 1

        used_series[normalize_series_key(chosen)] = c.key
        resolved[c.key] = PaperMetadata(
            title=c.base_meta.title,
            authors=list(c.base_meta.authors),
            year=c.base_meta.year,
            series=chosen,
            citekey=c.base_meta.citekey,
        )
    return resolved


def _metadata_matches_entry(entry: Dict[str, Any], meta: PaperMetadata) -> bool:
    return (
        entry.get("title") == meta.title
        and entry.get("series") == meta.effective_series
        and list(entry.get("authors") or []) == list(meta.authors)
        and (entry.get("year") or None) == (meta.year or None)
        and (entry.get("citekey") or None) == (meta.citekey or None)
    )


def _direct_key_citekey(
    key: str,
    bib_citekeys: Optional[AttachmentCitekeys],
    zotero_meta: Optional[ZoteroMetadata] = None,
    entry_dict: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    if bib_citekeys is not None:
        bib_val = bib_citekeys.mapping.get(key.upper())
        if bib_val:
            return bib_val
    if zotero_meta is not None and zotero_meta.citekey:
        return zotero_meta.citekey
    if entry_dict is not None:
        zot = entry_dict.get("zotero")
        if isinstance(zot, dict) and zot.get("citekey"):
            return str(zot["citekey"])
        if bib_citekeys is None and entry_dict.get("citekey"):
            return str(entry_dict["citekey"])
    return None


def _resolve_group_citekey(
    canonical_key: str,
    alias_keys: List[str],
    bib_citekeys: Optional[AttachmentCitekeys],
    old_entries: Dict[str, Dict[str, Any]],
    canonical_zotero_meta: Optional[ZoteroMetadata] = None,
    canonical_entry: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    conflicts = bib_citekeys.conflicts if bib_citekeys is not None else set()
    previous = old_entries.get(canonical_key, {}).get("citekey")
    if canonical_key.upper() in conflicts:
        return previous
    if bib_citekeys is None and previous:
        return previous
    direct = _direct_key_citekey(
        canonical_key,
        bib_citekeys,
        zotero_meta=canonical_zotero_meta,
        entry_dict=canonical_entry,
    )
    if direct:
        return direct
    for alias_key in sorted(alias_keys):
        alias_entry = old_entries.get(alias_key, {})
        if alias_key.upper() in conflicts:
            if alias_entry.get("citekey"):
                return alias_entry["citekey"]
            continue
        alias_direct = _direct_key_citekey(
            alias_key,
            bib_citekeys,
            entry_dict=alias_entry,
        )
        if alias_direct:
            return alias_direct
    return None


def sync_library(
    source: Path,
    dest: Path,
    state_path: Optional[Path] = None,
    dry_run: bool = False,
    allow_mass_delete: bool = False,
    zotero_client: Optional[ZoteroClient] = None,
    bib_path: Optional[Path] = None,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> SyncReport:
    """Synchronize PDFs from read-only Zotero WebDAV *source* into *dest*."""
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if err is None else err
    resolved_state_path = default_state_path(dest) if state_path is None else state_path

    # Always enforce source read-only safety first (even on dry-run).
    assert_source_read_only(source, dest=dest)
    assert_source_read_only(source, dest=resolved_state_path.parent)
    db_path = dest.resolve().parent / DB_NAME
    if not dry_run:
        assert_source_read_only(source, dest=db_path)
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = db_path.with_name(db_path.name + suffix)
            if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
                raise SafetyError(f"Refusing to write a linked database file: {path}")

    pikepdf_available = is_pikepdf_available()
    warned_no_pikepdf = False

    state = load_state(resolved_state_path)
    old_entries: Dict[str, Dict[str, Any]] = {
        k: dict(v) for k, v in state.get("entries", {}).items()
    }
    # Older state only recorded citekeys for synced attachments.
    previous_count = state.get("bib_mapped_entries")
    if previous_count is None:
        previous_count = len({entry["citekey"] for entry in old_entries.values() if entry.get("citekey")})
    bib_mapped_entries = state.get("bib_mapped_entries")
    bib_citekeys: Optional[AttachmentCitekeys] = None
    bib_warning = None
    try:
        bib_citekeys = read_attachment_citekeys(bib_path or default_bib_path(dest))
    except FileNotFoundError:
        bib_warning = "BibTeX file not found"
    except IncompleteBibTeXError as exc:
        bib_warning = f"incomplete BibTeX export ({exc})"
    except (OSError, UnicodeError):
        bib_warning = "could not read BibTeX export"

    if bib_citekeys is not None:
        current_count = bib_citekeys.mapped_entries
        if current_count * 5 < previous_count * 4:
            bib_warning = f"BibTeX mapped entries dropped from {previous_count} to {current_count} (below 80%)"
        else:
            bib_mapped_entries = current_count

    new_entries: Dict[str, Dict[str, Any]] = {}
    used_folders: Dict[str, str] = {}
    used_series: Dict[str, str] = {}
    canonical_by_source_sha: Dict[str, str] = {}
    report = SyncReport()
    if bib_citekeys is not None:
        report.citekey_conflicts = len(bib_citekeys.conflicts)
        for key in sorted(bib_citekeys.conflicts):
            print(f"WARNING [{key}]: conflicting BibTeX citekeys", file=stderr)
    if bib_warning:
        print(f"WARNING: {bib_warning}. Keeping previous citekeys.", file=stderr)
        bib_citekeys = None

    # Discover current <KEY>.zip attachments in source (top-level only).
    current_keys: List[str] = sorted(
        entry.name[:-4]
        for entry in os.scandir(source)
        if entry.name.endswith(".zip") and entry.is_file(follow_symlinks=False)
    )
    current_key_set = set(current_keys)

    # 1. Promote surviving aliases before computing removals so shared copies are never deleted.
    if current_keys:
        _promote_surviving_aliases(old_entries, current_key_set)

    tracked_pdf_count = sum(
        1
        for entry in old_entries.values()
        if entry.get("kind") == "pdf" and entry.get("output_path")
    )
    disappeared_keys = [k for k in sorted(old_entries.keys()) if k not in current_key_set]
    pending_pdf_removals: List[Tuple[str, Dict[str, Any]]] = [
        (k, old_entries[k])
        for k in disappeared_keys
        if old_entries[k].get("kind") == "pdf" and old_entries[k].get("output_path")
    ]

    hold_back_reason: Optional[str] = None
    if not current_keys and disappeared_keys:
        if pending_pdf_removals:
            hold_back_reason = (
                f"Refusing to remove {len(pending_pdf_removals)} tracked PDF(s): "
                f"source lists zero .zip files ({source})."
            )
        else:
            # Preserve non-PDF state entries too when source lists zero zips.
            for old_key in disappeared_keys:
                new_entries[old_key] = old_entries[old_key]
    elif pending_pdf_removals and not allow_mass_delete and _exceeds_mass_delete_limit(
        len(pending_pdf_removals), tracked_pdf_count
    ):
        hold_back_reason = (
            f"Refusing to remove {len(pending_pdf_removals)} of {tracked_pdf_count} tracked PDF(s) "
            f"(exceeds limit of {MAX_REMOVALS_ABS} copies or 20% of tracked copies; "
            f"pass --allow-mass-delete to override)."
        )

    def _reserve_existing_pdf(key: str, entry: Dict[str, Any]) -> None:
        stored = str(entry.get("output_path") or "")
        folder = str(entry.get("folder_name") or (Path(stored).parent.name if stored else ""))
        if folder:
            used_folders[folder.casefold()] = key
        series_val = str(entry.get("series") or entry.get("title") or folder)
        if series_val:
            used_series[normalize_series_key(series_val)] = key
        src_sha = entry.get("source_pdf_sha256")
        if isinstance(src_sha, str) and src_sha:
            canonical_by_source_sha.setdefault(src_sha, key)

    if hold_back_reason is not None:
        report.errors += 1
        report.error_messages.append(hold_back_reason)
        print(f"ERROR: {hold_back_reason}", file=stderr)
        for old_key in disappeared_keys:
            old_entry = old_entries[old_key]
            if old_entry.get("kind") == "relinquished":
                continue
            new_entries[old_key] = old_entry
            if old_entry.get("kind") == "pdf" and old_entry.get("output_path"):
                stored_output = str(old_entry["output_path"])
                held_msg = f"HOLD BACK {old_key}: {dest / stored_output}"
                report.held_back.append(held_msg)
                print(f"  {held_msg}", file=stderr)
                _reserve_existing_pdf(old_key, old_entry)
    else:
        for old_key, old_entry in pending_pdf_removals:
            stored_output = str(old_entry["output_path"])
            try:
                existed = safe_remove_output(
                    dest,
                    stored_output,
                    expected_size=old_entry.get("output_size"),
                    expected_sha256=old_entry.get("output_sha256"),
                    dry_run=dry_run,
                )
            except SafetyError as exc:
                report.errors += 1
                msg = f"ERROR [{old_key}]: {exc}"
                report.error_messages.append(msg)
                print(msg, file=stderr)
                new_entries[old_key] = old_entry
                _reserve_existing_pdf(old_key, old_entry)
                continue
            if existed:
                report.removed += 1
                action = f"REMOVE {old_key}: {dest / stored_output}"
                report.actions.append(action)
                if dry_run:
                    print(f"[dry-run] {action}", file=stdout)

    # 2a. Read prop hashes and fast-skip unchanged non-PDF and canonical PDF entries.
    prop_infos: Dict[str, PropInfo] = {}
    deferred_duplicates: List[str] = []
    fast_skipped_keys: List[str] = []
    to_process: List[str] = []

    for key in current_keys:
        zip_path = source / f"{key}.zip"
        prop_path = source / f"{key}.prop"
        try:
            prop_info = read_prop_info(prop_path, zip_path)
        except PropParseError as exc:
            report.errors += 1
            msg = f"ERROR [{key}]: {exc}"
            report.error_messages.append(msg)
            print(msg, file=stderr)
            if key in old_entries:
                new_entries[key] = old_entries[key]
                if old_entries[key].get("kind") == "pdf":
                    _reserve_existing_pdf(key, old_entries[key])
            continue

        prop_infos[key] = prop_info
        old_entry = old_entries.get(key)

        if old_entry is not None and old_entry.get("prop_hash") == prop_info.prop_hash:
            if old_entry.get("kind") == "non_pdf":
                report.non_pdf_zips += 1
                new_entries[key] = old_entry
                continue

            if old_entry.get("kind") == "duplicate":
                deferred_duplicates.append(key)
                continue

            if old_entry.get("kind") == "pdf" and old_entry.get("output_path"):
                needs_zotero = zotero_client is not None and not old_entry.get("zotero_looked_up")
                needs_metadata = pikepdf_available and not old_entry.get("metadata_attempted")
                has_source_sha = bool(old_entry.get("source_pdf_sha256"))
                has_series = bool(old_entry.get("series"))
                try:
                    existing_target = resolve_output_path(dest, str(old_entry["output_path"]))
                    output_exists = existing_target.is_file()
                except SafetyError:
                    output_exists = False

                if (
                    output_exists
                    and not needs_zotero
                    and not needs_metadata
                    and has_source_sha
                    and has_series
                ):
                    report.skipped += 1
                    new_entries[key] = dict(old_entry)
                    fast_skipped_keys.append(key)
                    _reserve_existing_pdf(key, old_entry)
                    continue

        to_process.append(key)

    # 2b. Fast-skip unchanged duplicate aliases whose canonical owner is still unchanged.
    for key in deferred_duplicates:
        old_entry = old_entries[key]
        alias_of = str(old_entry.get("alias_of") or "")
        canon = new_entries.get(alias_of)
        if (
            canon is not None
            and canon.get("kind") == "pdf"
            and canon.get("source_pdf_sha256")
            and canon.get("source_pdf_sha256") == old_entry.get("source_pdf_sha256")
        ):
            report.duplicates += 1
            report.duplicate_aliases.append((key, alias_of))
            updated_dup = dict(old_entry)
            updated_dup["output_path"] = canon.get("output_path")
            new_entries[key] = updated_dup
        else:
            to_process.append(key)

    to_process.sort()

    # 3. Inspect zips in to_process, collapse byte-identical duplicates, and gather distinct PDFs.
    candidates: List[_CandidatePdf] = []

    for key in to_process:
        zip_path = source / f"{key}.zip"
        prop_info = prop_infos[key]
        old_entry = old_entries.get(key)

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                pdf_match = find_primary_pdf(zf)
                if pdf_match is None:
                    report.non_pdf_zips += 1
                    if old_entry and old_entry.get("kind") == "pdf" and old_entry.get("output_path"):
                        existed = safe_remove_output(
                            dest,
                            str(old_entry["output_path"]),
                            expected_size=old_entry.get("output_size"),
                            expected_sha256=old_entry.get("output_sha256"),
                            dry_run=dry_run,
                        )
                        if existed:
                            report.removed += 1
                            action = f"REMOVE {key}: {dest / old_entry['output_path']}"
                            report.actions.append(action)
                            if dry_run:
                                print(f"[dry-run] {action}", file=stdout)
                    new_entries[key] = {
                        "key": key,
                        "kind": "non_pdf",
                        "prop_hash": prop_info.prop_hash,
                        "prop_mtime": prop_info.mtime,
                    }
                    continue

                pdf_info, decoded_filename, pdf_basename = pdf_match
                source_pdf_sha256 = _sha256_zip_member(zf, pdf_info)

                # Collapse byte-identical PDFs from different Zotero keys into aliases.
                existing_canon_key = canonical_by_source_sha.get(source_pdf_sha256)
                if existing_canon_key is not None and existing_canon_key != key:
                    if old_entry and old_entry.get("kind") == "pdf" and old_entry.get("output_path"):
                        canon_entry = new_entries.get(existing_canon_key)
                        canon_output = canon_entry.get("output_path") if canon_entry else None
                        if old_entry["output_path"] != canon_output:
                            existed = safe_remove_output(
                                dest,
                                str(old_entry["output_path"]),
                                expected_size=old_entry.get("output_size"),
                                expected_sha256=old_entry.get("output_sha256"),
                                dry_run=dry_run,
                            )
                            if existed:
                                report.removed += 1
                                rm_action = (
                                    f"REMOVE (duplicate of {existing_canon_key}) "
                                    f"{key}: {dest / old_entry['output_path']}"
                                )
                                report.actions.append(rm_action)
                                if dry_run:
                                    print(f"[dry-run] {rm_action}", file=stdout)

                    report.duplicates += 1
                    report.duplicate_aliases.append((key, existing_canon_key))
                    dup_action = f"DUPLICATE {key}: alias of {existing_canon_key}"
                    report.actions.append(dup_action)
                    if dry_run:
                        print(f"[dry-run] {dup_action}", file=stdout)

                    new_entries[key] = {
                        "key": key,
                        "kind": "duplicate",
                        "alias_of": existing_canon_key,
                        "prop_hash": prop_info.prop_hash,
                        "prop_mtime": prop_info.mtime,
                        "source_pdf_sha256": source_pdf_sha256,
                        "output_path": (
                            new_entries[existing_canon_key].get("output_path")
                            if existing_canon_key in new_entries
                            else None
                        ),
                        "pdf_filename": decoded_filename.decoded,
                        "pdf_filename_encoding": decoded_filename.encoding,
                        "pdf_filename_raw_hex": decoded_filename.raw_bytes.hex(),
                        "zotero_looked_up": bool(old_entry.get("zotero_looked_up")) if old_entry else False,
                        "zotero": old_entry.get("zotero") if old_entry else None,
                    }
                    continue

                canonical_by_source_sha[source_pdf_sha256] = key

                candidates.append(
                    _CandidatePdf(
                        key=key,
                        prop_info=prop_info,
                        old_entry=old_entry,
                        pdf_info=pdf_info,
                        decoded_filename=decoded_filename,
                        pdf_basename=pdf_basename,
                        source_pdf_sha256=source_pdf_sha256,
                        zotero_meta=None,
                        zotero_looked_up=False,
                        base_meta=resolve_paper_metadata(decoded_filename.decoded, None),
                    )
                )
        except (zipfile.BadZipFile, OSError, SafetyError) as exc:
            report.errors += 1
            msg = f"ERROR [{key}]: {exc}"
            report.error_messages.append(msg)
            print(msg, file=stderr)
            if old_entry is not None:
                new_entries[key] = old_entry
                if old_entry.get("kind") == "pdf":
                    _reserve_existing_pdf(key, old_entry)

    # 3b. Resolve optional Zotero metadata (batch-prefetched when >= 5 distinct PDFs).
    if zotero_client is not None and len(candidates) >= 5:
        try:
            zotero_client.prefetch_attachments([c.key for c in candidates])
        except ZoteroAPIError as exc:
            print(
                f"WARNING: Zotero batch prefetch failed, falling back to per-item lookups: {exc}",
                file=stderr,
            )

    for candidate in candidates:
        old_entry = candidate.old_entry
        zotero_meta: Optional[ZoteroMetadata] = None
        zotero_looked_up = False
        if zotero_client is not None:
            try:
                zotero_meta = zotero_client.lookup_attachment_metadata(candidate.key)
                zotero_looked_up = True
            except ZoteroAPIError as exc:
                print(
                    f"WARNING [{candidate.key}]: Zotero API lookup failed, using PDF filename: {exc}",
                    file=stderr,
                )
        elif (
            old_entry
            and old_entry.get("zotero")
            and old_entry.get("prop_hash") == candidate.prop_info.prop_hash
        ):
            cached = old_entry["zotero"]
            if isinstance(cached, dict):
                zotero_meta = ZoteroMetadata(
                    title=cached.get("title"),
                    creators=list(cached.get("creators") or []),
                    year=cached.get("year"),
                    doi=cached.get("doi"),
                    citekey=cached.get("citekey"),
                    parent_key=cached.get("parent_key"),
                    sort_creators=list(cached.get("sort_creators") or []),
                )
                zotero_looked_up = bool(old_entry.get("zotero_looked_up"))

        candidate.zotero_meta = zotero_meta
        candidate.zotero_looked_up = zotero_looked_up
        candidate.base_meta = resolve_paper_metadata(
            candidate.decoded_filename.decoded, zotero_meta
        )

    # 3c. Resolve citekeys across canonical papers and their duplicate aliases.
    pre_aliases_by_canonical: Dict[str, List[str]] = defaultdict(list)
    for dup_key, entry in new_entries.items():
        if entry.get("kind") == "duplicate":
            canon_key = str(entry.get("alias_of") or "")
            if canon_key:
                pre_aliases_by_canonical[canon_key].append(dup_key)

    for candidate in candidates:
        old_entry = candidate.old_entry
        cached_entry = (
            old_entry
            if (old_entry and old_entry.get("prop_hash") == candidate.prop_info.prop_hash)
            else None
        )
        resolved_citekey = _resolve_group_citekey(
            candidate.key,
            pre_aliases_by_canonical.get(candidate.key, []),
            bib_citekeys,
            old_entries,
            canonical_zotero_meta=candidate.zotero_meta,
            canonical_entry=cached_entry,
        )
        candidate.base_meta = replace(candidate.base_meta, citekey=resolved_citekey)

    for key in fast_skipped_keys:
        entry = new_entries[key]
        resolved_citekey = _resolve_group_citekey(
            key,
            pre_aliases_by_canonical.get(key, []),
            bib_citekeys,
            old_entries,
            canonical_entry=entry,
        )
        old_citekey = entry.get("citekey") or None
        if (resolved_citekey or None) == old_citekey:
            entry["citekey"] = resolved_citekey
            continue

        try:
            target_path = resolve_output_path(dest, str(entry["output_path"]))
            verify_tracked_output(
                target_path,
                expected_size=entry.get("output_size"),
                expected_sha256=entry.get("output_sha256"),
            )
            updated_meta = PaperMetadata(
                title=str(entry.get("title") or entry.get("series") or key),
                authors=list(entry.get("authors") or []),
                year=entry.get("year") or None,
                series=str(entry.get("series") or entry.get("title") or key),
                citekey=resolved_citekey,
            )
            if not pikepdf_available:
                if not warned_no_pikepdf:
                    print(
                        "WARNING: pikepdf is not installed; skipping embedded PDF metadata.",
                        file=stderr,
                    )
                    warned_no_pikepdf = True
                entry["metadata_embedded"] = False
                entry["metadata_attempted"] = False
            elif not dry_run:
                entry["metadata_attempted"] = True
                try:
                    meta_result = write_pdf_metadata(target_path, updated_meta)
                    if meta_result is not None:
                        entry["output_size"], entry["output_sha256"] = meta_result
                        entry["metadata_embedded"] = True
                except MetadataWriteError as exc:
                    print(f"WARNING [{key}]: {exc}", file=stderr)
                    entry["metadata_embedded"] = False

            entry["citekey"] = resolved_citekey
            report.skipped -= 1
            report.updated += 1
            action = f"UPDATE {key}: {target_path}"
            report.actions.append(action)
            if dry_run:
                print(f"[dry-run] {action}", file=stdout)
        except (OSError, SafetyError) as exc:
            report.errors += 1
            msg = f"ERROR [{key}]: {exc}"
            report.error_messages.append(msg)
            print(msg, file=stderr)
            if key in old_entries:
                new_entries[key] = dict(old_entries[key])

    # 4. Assign unique series names, write/move PDFs, and embed XMP + Info metadata.
    resolved_metadata = _assign_unique_series(candidates, used_series)

    for candidate in candidates:
        key = candidate.key
        zip_path = source / f"{key}.zip"
        old_entry = candidate.old_entry
        final_meta = resolved_metadata[key]
        series_name = final_meta.effective_series

        try:
            base_folder = sanitize_title(series_name, fallback=key)
            folder_name = _pick_unique_folder(base_folder, key, used_folders)
            used_folders[folder_name.casefold()] = key

            rel_output = f"{folder_name}/{folder_name}.pdf"
            target_path = dest / folder_name / f"{folder_name}.pdf"

            was_pdf = bool(old_entry and old_entry.get("kind") == "pdf")
            old_rel_output = (
                str(old_entry["output_path"])
                if (was_pdf and old_entry and old_entry.get("output_path"))
                else None
            )
            old_size = old_entry.get("output_size") if old_entry else None
            old_sha256 = old_entry.get("output_sha256") if old_entry else None
            prop_unchanged = bool(
                was_pdf
                and old_entry is not None
                and old_entry.get("prop_hash") == candidate.prop_info.prop_hash
            )

            old_target: Optional[Path] = None
            if old_rel_output:
                old_target = resolve_output_path(dest, old_rel_output)

            output_size: Optional[int] = old_size
            output_sha256: Optional[str] = old_sha256
            metadata_embedded = bool(old_entry.get("metadata_embedded")) if old_entry else False
            metadata_attempted = bool(old_entry.get("metadata_attempted")) if old_entry else False
            moved_existing = False
            metadata_changed = not (
                old_entry is not None and _metadata_matches_entry(old_entry, final_meta)
            )

            if prop_unchanged and old_rel_output and old_target is not None and old_target.is_file():
                if old_rel_output != rel_output:
                    safe_move_output(
                        dest,
                        old_rel_output,
                        rel_output,
                        expected_size=old_size,
                        expected_sha256=old_sha256,
                        dry_run=dry_run,
                    )
                    moved_existing = True
                else:
                    verify_tracked_output(
                        old_target,
                        expected_size=old_size,
                        expected_sha256=old_sha256,
                    )

                needs_embed = (not metadata_attempted) or metadata_changed
                if needs_embed:
                    if not pikepdf_available:
                        if not warned_no_pikepdf:
                            print(
                                "WARNING: pikepdf is not installed; skipping embedded PDF metadata.",
                                file=stderr,
                            )
                            warned_no_pikepdf = True
                        if metadata_changed:
                            metadata_embedded = False
                            metadata_attempted = False
                    elif not dry_run:
                        metadata_attempted = True
                        try:
                            meta_result = write_pdf_metadata(target_path, final_meta)
                            if meta_result is not None:
                                output_size, output_sha256 = meta_result
                                metadata_embedded = True
                        except MetadataWriteError as exc:
                            print(f"WARNING [{key}]: {exc}", file=stderr)
                            metadata_embedded = False
            else:
                if (
                    old_rel_output
                    and old_rel_output != rel_output
                    and old_target is not None
                    and old_target.exists()
                ):
                    verify_tracked_output(
                        old_target,
                        expected_size=old_size,
                        expected_sha256=old_sha256,
                    )

                if not dry_run:
                    with zipfile.ZipFile(zip_path, "r") as zf:
                        output_size, output_sha256 = _extract_pdf_atomically(
                            zf, candidate.pdf_info, target_path
                        )
                    if not pikepdf_available:
                        if not warned_no_pikepdf:
                            print(
                                "WARNING: pikepdf is not installed; skipping embedded PDF metadata.",
                                file=stderr,
                            )
                            warned_no_pikepdf = True
                        metadata_embedded = False
                        metadata_attempted = False
                    else:
                        metadata_attempted = True
                        try:
                            meta_result = write_pdf_metadata(target_path, final_meta)
                            if meta_result is not None:
                                output_size, output_sha256 = meta_result
                                metadata_embedded = True
                            else:
                                metadata_embedded = False
                        except MetadataWriteError as exc:
                            print(f"WARNING [{key}]: {exc}", file=stderr)
                            metadata_embedded = False

                    if old_rel_output and old_rel_output != rel_output and old_target is not None:
                        same_file = (
                            old_target.exists()
                            and target_path.exists()
                            and os.path.samefile(old_target, target_path)
                        )
                        if same_file:
                            safe_move_output(
                                dest,
                                old_rel_output,
                                rel_output,
                                expected_size=output_size,
                                expected_sha256=output_sha256,
                                dry_run=False,
                            )
                        else:
                            safe_remove_output(
                                dest,
                                old_rel_output,
                                expected_size=old_size,
                                expected_sha256=old_sha256,
                                dry_run=False,
                            )
                else:
                    if not pikepdf_available and not warned_no_pikepdf:
                        print(
                            "WARNING: pikepdf is not installed; skipping embedded PDF metadata.",
                            file=stderr,
                        )
                        warned_no_pikepdf = True

            if was_pdf:
                report.updated += 1
                verb = "MOVE" if moved_existing else "UPDATE"
            else:
                report.copied += 1
                verb = "COPY"

            if moved_existing and old_rel_output:
                action = f"MOVE {key}: {dest / old_rel_output} -> {target_path}"
            else:
                action = f"{verb} {key}: {target_path}"
            report.actions.append(action)
            if dry_run:
                print(f"[dry-run] {action}", file=stdout)
                if not moved_existing and old_rel_output and old_rel_output != rel_output:
                    rm_action = f"REMOVE (superseded) {key}: {dest / old_rel_output}"
                    report.actions.append(rm_action)
                    print(f"[dry-run] {rm_action}", file=stdout)

            new_entries[key] = {
                "key": key,
                "kind": "pdf",
                "prop_hash": candidate.prop_info.prop_hash,
                "prop_mtime": candidate.prop_info.mtime,
                "source_pdf_sha256": candidate.source_pdf_sha256,
                "title": final_meta.title,
                "series": series_name,
                "authors": list(final_meta.authors),
                "year": final_meta.year,
                "citekey": final_meta.citekey,
                "folder_name": folder_name,
                "output_path": rel_output,
                "output_size": output_size,
                "output_sha256": output_sha256,
                "metadata_embedded": metadata_embedded,
                "metadata_attempted": metadata_attempted,
                "aliases": [],
                "pdf_filename": candidate.decoded_filename.decoded,
                "pdf_filename_encoding": candidate.decoded_filename.encoding,
                "pdf_filename_raw_hex": candidate.decoded_filename.raw_bytes.hex(),
                "zotero_looked_up": candidate.zotero_looked_up,
                "zotero": (
                    candidate.zotero_meta.to_dict()
                    if candidate.zotero_meta is not None
                    else None
                ),
            }
        except (zipfile.BadZipFile, OSError, SafetyError) as exc:
            report.errors += 1
            msg = f"ERROR [{key}]: {exc}"
            report.error_messages.append(msg)
            print(msg, file=stderr)
            if old_entry is not None:
                new_entries[key] = old_entry
                if old_entry.get("kind") == "pdf":
                    _reserve_existing_pdf(key, old_entry)

    # 5. Reconcile alias lists, duplicate output paths, citekeys, and paper counts.
    aliases_by_canonical: Dict[str, List[str]] = defaultdict(list)
    for dup_key, entry in new_entries.items():
        if entry.get("kind") == "duplicate":
            canon_key = str(entry.get("alias_of") or "")
            if canon_key in new_entries and new_entries[canon_key].get("kind") == "pdf":
                aliases_by_canonical[canon_key].append(dup_key)
                entry["output_path"] = new_entries[canon_key].get("output_path")
                if bib_citekeys is None and "citekey" in old_entries.get(dup_key, {}):
                    entry["citekey"] = old_entries[dup_key]["citekey"]
                elif bib_citekeys is not None and dup_key.upper() in bib_citekeys.conflicts:
                    entry["citekey"] = old_entries.get(dup_key, {}).get("citekey")
                else:
                    entry["citekey"] = new_entries[canon_key].get("citekey")

    for canon_key, entry in new_entries.items():
        if entry.get("kind") == "pdf":
            entry["aliases"] = sorted(aliases_by_canonical.get(canon_key, []))
            entry.setdefault("citekey", None)
            cached_collections = old_entries.get(canon_key, {}).get("collections")
            if cached_collections is not None:
                entry.setdefault("collections", cached_collections)
            report.papers_total += 1
            if entry.get("citekey"):
                report.papers_with_citekey += 1
            else:
                report.papers_without_citekey += 1

    if not dry_run:
        if zotero_client is not None:
            refresh_collections(zotero_client, new_entries, stderr)
        save_state(
            resolved_state_path,
            {
                "version": STATE_VERSION,
                "entries": new_entries,
                "bib_mapped_entries": bib_mapped_entries,
            },
        )
        write_papers(db_path, dest.resolve(), new_entries)

    return report
