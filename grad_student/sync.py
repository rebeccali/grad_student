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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO, Tuple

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
class SyncReport:
    copied: int = 0
    skipped: int = 0
    updated: int = 0
    removed: int = 0
    non_pdf_zips: int = 0
    errors: int = 0
    actions: List[str] = field(default_factory=list)
    error_messages: List[str] = field(default_factory=list)
    held_back: List[str] = field(default_factory=list)

    def format_summary(self, dry_run: bool = False) -> str:
        header = "Sync summary (dry run):" if dry_run else "Sync summary:"
        lines = [
            header,
            f"  copied: {self.copied}",
            f"  skipped: {self.skipped}",
            f"  updated: {self.updated}",
            f"  removed: {self.removed}",
            f"  non-PDF zips: {self.non_pdf_zips}",
            f"  errors: {self.errors}",
        ]
        if self.held_back:
            lines.append(f"  held back: {len(self.held_back)}")
        return "\n".join(lines)


def default_state_path(dest: Path) -> Path:
    """Return the default state path for *dest* (e.g. ~/reading/.grad_student/sync-state.json)."""
    return dest.parent / ".grad_student" / "sync-state.json"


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


def _strip_pdf_suffix(filename: str) -> str:
    if filename.lower().endswith(".pdf"):
        return filename[:-4]
    return filename


def _exceeds_mass_delete_limit(remove_count: int, tracked_count: int) -> bool:
    """Return True if *remove_count* exceeds min(10, 20% of tracked_count)."""
    if remove_count <= 0:
        return False
    return (
        remove_count > MAX_REMOVALS_ABS
        or remove_count * MAX_REMOVALS_RATIO_DENOM > tracked_count
    )


def sync_library(
    source: Path,
    dest: Path,
    state_path: Optional[Path] = None,
    dry_run: bool = False,
    allow_mass_delete: bool = False,
    zotero_client: Optional[ZoteroClient] = None,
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

    state = load_state(resolved_state_path)
    old_entries: Dict[str, Dict[str, Any]] = dict(state.get("entries", {}))
    new_entries: Dict[str, Dict[str, Any]] = {}
    used_folders: Dict[str, str] = {}
    report = SyncReport()

    # Discover current <KEY>.zip attachments in source (top-level only).
    current_keys: List[str] = sorted(
        entry.name[:-4]
        for entry in os.scandir(source)
        if entry.name.endswith(".zip") and entry.is_file(follow_symlinks=False)
    )
    current_key_set = set(current_keys)

    # 1. Remove outputs for keys whose zip has disappeared, with mass-deletion protection.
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

    if hold_back_reason is not None:
        report.errors += 1
        report.error_messages.append(hold_back_reason)
        print(f"ERROR: {hold_back_reason}", file=stderr)
        for old_key in disappeared_keys:
            old_entry = old_entries[old_key]
            new_entries[old_key] = old_entry
            if old_entry.get("kind") == "pdf" and old_entry.get("output_path"):
                stored_output = str(old_entry["output_path"])
                held_msg = f"HOLD BACK {old_key}: {dest / stored_output}"
                report.held_back.append(held_msg)
                print(f"  {held_msg}", file=stderr)
                old_folder = old_entry.get("folder_name") or Path(stored_output).parent.name
                if old_folder:
                    used_folders[str(old_folder).casefold()] = old_key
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
                # Preserve entry so unsafe state isn't silently dropped.
                new_entries[old_key] = old_entry
                old_folder = old_entry.get("folder_name") or Path(stored_output).parent.name
                if old_folder:
                    used_folders[str(old_folder).casefold()] = old_key
                continue
            if existed:
                report.removed += 1
                action = f"REMOVE {old_key}: {dest / stored_output}"
                report.actions.append(action)
                if dry_run:
                    print(f"[dry-run] {action}", file=stdout)

    # 2. Read prop hashes and identify unchanged entries so their folder names stay reserved.
    prop_infos: Dict[str, PropInfo] = {}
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
                old_folder = old_entries[key].get("folder_name")
                if old_entries[key].get("kind") == "pdf" and old_folder:
                    used_folders[str(old_folder).casefold()] = key
            continue

        prop_infos[key] = prop_info
        old_entry = old_entries.get(key)

        if old_entry is not None and old_entry.get("prop_hash") == prop_info.prop_hash:
            if old_entry.get("kind") == "non_pdf":
                report.non_pdf_zips += 1
                new_entries[key] = old_entry
                continue

            if old_entry.get("kind") == "pdf" and old_entry.get("output_path"):
                needs_zotero = zotero_client is not None and not old_entry.get("zotero_looked_up")
                try:
                    existing_target = resolve_output_path(dest, str(old_entry["output_path"]))
                    output_exists = existing_target.is_file()
                except SafetyError:
                    output_exists = False

                if output_exists and not needs_zotero:
                    report.skipped += 1
                    new_entries[key] = old_entry
                    folder_name = str(old_entry.get("folder_name") or Path(str(old_entry["output_path"])).parent.name)
                    used_folders[folder_name.casefold()] = key
                    continue

        to_process.append(key)

    # 3. Process new, updated, missing-output, or newly-enrichable keys.
    for key in to_process:
        zip_path = source / f"{key}.zip"
        prop_info = prop_infos[key]
        old_entry = old_entries.get(key)

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                pdf_match = find_primary_pdf(zf)
                if pdf_match is None:
                    report.non_pdf_zips += 1
                    # If this key previously produced a PDF, clean up the stale copy.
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
                fallback_title = _strip_pdf_suffix(pdf_basename)

                zotero_meta: Optional[ZoteroMetadata] = None
                zotero_looked_up = False
                if zotero_client is not None:
                    try:
                        zotero_meta = zotero_client.lookup_attachment_metadata(key)
                        zotero_looked_up = True
                    except ZoteroAPIError as exc:
                        print(
                            f"WARNING [{key}]: Zotero API lookup failed, using PDF filename: {exc}",
                            file=stderr,
                        )
                elif old_entry and old_entry.get("zotero"):
                    # Keep cached metadata if hash changed? Re-derive without key if key is absent.
                    zotero_meta = None

                raw_title = (
                    zotero_meta.title
                    if (zotero_meta is not None and zotero_meta.title)
                    else fallback_title
                )
                base_folder = sanitize_title(raw_title, fallback=key)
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
                    and old_entry.get("prop_hash") == prop_info.prop_hash
                )

                old_target: Optional[Path] = None
                if old_rel_output:
                    old_target = resolve_output_path(dest, old_rel_output)

                output_size: Optional[int] = old_size
                output_sha256: Optional[str] = old_sha256
                moved_existing = False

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
                        # Content unchanged and target path unchanged; verify file still matches.
                        verify_tracked_output(
                            old_target,
                            expected_size=old_size,
                            expected_sha256=old_sha256,
                        )
                else:
                    # Verify old superseded output before extracting a new copy so tampered
                    # files error cleanly without leaving a duplicate behind.
                    if old_rel_output and old_rel_output != rel_output and old_target is not None and old_target.exists():
                        verify_tracked_output(
                            old_target,
                            expected_size=old_size,
                            expected_sha256=old_sha256,
                        )

                    if not dry_run:
                        output_size, output_sha256 = _extract_pdf_atomically(zf, pdf_info, target_path)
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
                    "prop_hash": prop_info.prop_hash,
                    "prop_mtime": prop_info.mtime,
                    "title": raw_title,
                    "folder_name": folder_name,
                    "output_path": rel_output,
                    "output_size": output_size,
                    "output_sha256": output_sha256,
                    "pdf_filename": decoded_filename.decoded,
                    "pdf_filename_encoding": decoded_filename.encoding,
                    "pdf_filename_raw_hex": decoded_filename.raw_bytes.hex(),
                    "zotero_looked_up": zotero_looked_up,
                    "zotero": zotero_meta.to_dict() if zotero_meta is not None else None,
                }
        except (zipfile.BadZipFile, OSError, SafetyError) as exc:
            report.errors += 1
            msg = f"ERROR [{key}]: {exc}"
            report.error_messages.append(msg)
            print(msg, file=stderr)
            if old_entry is not None:
                new_entries[key] = old_entry
                old_folder = old_entry.get("folder_name")
                if old_entry.get("kind") == "pdf" and old_folder:
                    used_folders[str(old_folder).casefold()] = key

    if not dry_run:
        save_state(
            resolved_state_path,
            {
                "version": STATE_VERSION,
                "entries": new_entries,
            },
        )

    return report
