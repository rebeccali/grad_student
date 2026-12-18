"""Filesystem safety checks: enforce read-only source and bounded deletions."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Optional, Tuple


class SafetyError(RuntimeError):
    """Raised when a filesystem safety invariant would be violated."""


class SourceReadOnlyError(SafetyError):
    """Raised when the source directory or any file inside it is writable."""


def _is_within(child: Path, parent: Path) -> bool:
    """Return True if *child* is strictly inside *parent* (both resolved)."""
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return child != parent


def file_size_and_sha256(path: Path) -> Tuple[int, str]:
    """Return ``(size_bytes, sha256_hexdigest)`` for regular file *path*."""
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            size += len(chunk)
            h.update(chunk)
    return size, h.hexdigest()


def verify_tracked_output(
    target: Path,
    expected_size: Optional[int],
    expected_sha256: Optional[str],
) -> None:
    """Verify *target* still matches the recorded size and SHA-256 we wrote.

    Raises :class:`SafetyError` if metadata is missing or does not match.
    """
    if (
        expected_size is None
        or isinstance(expected_size, bool)
        or not isinstance(expected_size, int)
        or expected_size < 0
        or not isinstance(expected_sha256, str)
        or not expected_sha256.strip()
    ):
        raise SafetyError(
            f"Refusing to modify/remove {target}: missing recorded output size/sha256 in state."
        )

    if target.is_symlink() or not target.is_file():
        raise SafetyError(f"Refusing to modify/remove non-regular file: {target}")

    actual_stat_size = target.stat().st_size
    if actual_stat_size != expected_size:
        raise SafetyError(
            f"Refusing to modify/remove {target}: size mismatch "
            f"(expected {expected_size}, found {actual_stat_size})."
        )

    actual_size, actual_sha256 = file_size_and_sha256(target)
    if actual_size != expected_size or actual_sha256 != expected_sha256.strip().lower():
        raise SafetyError(
            f"Refusing to modify/remove {target}: sha256 mismatch "
            f"(expected {expected_sha256.strip().lower()}, found {actual_sha256})."
        )


def assert_source_read_only(source: Path, dest: Optional[Path] = None) -> None:
    """Verify *source* exists, is a directory, and nothing under it is writable.

    Also verifies *dest* does not overlap *source* when *dest* is provided.
    Raises :class:`SourceReadOnlyError` or :class:`SafetyError` on any violation.
    """
    if not source.exists():
        raise SafetyError(f"Source directory does not exist: {source}")
    if not source.is_dir():
        raise SafetyError(f"Source path is not a directory: {source}")

    source_resolved = source.resolve()
    if dest is not None:
        dest_resolved = dest.resolve()
        if (
            dest_resolved == source_resolved
            or _is_within(dest_resolved, source_resolved)
            or _is_within(source_resolved, dest_resolved)
        ):
            raise SafetyError(
                f"Destination ({dest}) must not overlap source ({source})."
            )

    if os.access(source, os.W_OK):
        raise SourceReadOnlyError(
            f"Refusing to sync: source directory is writable by current user: {source}"
        )

    for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
        current_dir = Path(dirpath)
        if current_dir != source and os.access(current_dir, os.W_OK):
            raise SourceReadOnlyError(
                f"Refusing to sync: source subdirectory is writable by current user: {current_dir}"
            )
        for name in dirnames:
            entry = current_dir / name
            if os.access(entry, os.W_OK):
                raise SourceReadOnlyError(
                    f"Refusing to sync: source entry is writable by current user: {entry}"
                )
        for name in filenames:
            entry = current_dir / name
            if os.access(entry, os.W_OK):
                raise SourceReadOnlyError(
                    f"Refusing to sync: source file is writable by current user: {entry}"
                )


def resolve_output_path(dest: Path, stored_output_path: str) -> Path:
    """Resolve a stored output path against *dest* and ensure it lies inside *dest*.

    Rejects any path that escapes *dest* (via ``..``, absolute paths outside
    *dest*, or any symlink inside *dest*).
    """
    dest_resolved = dest.resolve()
    raw = Path(stored_output_path)
    candidate = raw if raw.is_absolute() else (dest / raw)

    # Check lexical normalization before following symlinks.
    lexical = Path(os.path.normpath(str(candidate)))
    dest_lexical = Path(os.path.normpath(str(dest)))
    if _is_within(lexical, dest_lexical):
        rel_parts = lexical.relative_to(dest_lexical).parts
        base_for_walk = dest_resolved
    elif _is_within(lexical, dest_resolved):
        rel_parts = lexical.relative_to(dest_resolved).parts
        base_for_walk = dest_resolved
    else:
        raise SafetyError(
            f"Refusing to touch path outside destination ({dest}): {stored_output_path}"
        )

    # Reject symlinks at any path component inside dest (intermediate dirs or file).
    cursor = base_for_walk
    for part in rel_parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise SafetyError(f"Refusing to traverse or remove symlink: {cursor}")

    resolved = cursor.resolve()
    if not _is_within(resolved, dest_resolved):
        raise SafetyError(
            f"Refusing to touch resolved path outside destination ({dest_resolved}): {resolved}"
        )
    return resolved


def remove_empty_paper_folder(dest: Path, folder: Path) -> bool:
    """Remove *folder* strictly inside *dest* only if it is completely empty."""
    dest_resolved = dest.resolve()
    if not folder.exists() or folder.is_symlink() or not folder.is_dir():
        return False
    resolved_folder = folder.resolve()
    if not _is_within(resolved_folder, dest_resolved):
        return False
    try:
        if any(resolved_folder.iterdir()):
            return False
        resolved_folder.rmdir()
        return True
    except OSError:
        return False


def safe_remove_output(
    dest: Path,
    stored_output_path: str,
    expected_size: Optional[int] = None,
    expected_sha256: Optional[str] = None,
    dry_run: bool = False,
) -> bool:
    """Remove a previously synced output PDF inside *dest* and its empty folder.

    Verifies *expected_size* and *expected_sha256* before unlinking so tampered
    state paths or user-modified files are never deleted. Never deletes a folder
    that contains anything besides our one PDF, and never removes *dest* itself.

    Returns True if a matching file existed (and was deleted or would be deleted
    on dry_run).
    """
    target = resolve_output_path(dest, stored_output_path)
    if not target.exists():
        return False
    if target.is_dir():
        raise SafetyError(f"Refusing to remove directory as output file: {target}")

    verify_tracked_output(
        target,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
    )

    if dry_run:
        return True

    target.unlink()
    remove_empty_paper_folder(dest, target.parent)
    return True


def safe_move_output(
    dest: Path,
    old_output_path: str,
    new_output_path: str,
    expected_size: Optional[int] = None,
    expected_sha256: Optional[str] = None,
    dry_run: bool = False,
) -> Path:
    """Move a verified synced output PDF inside *dest* to a new folder/name.

    Verifies *old_output_path* still matches *expected_size* and *expected_sha256*
    before moving, handles case-only renames on case-insensitive filesystems
    (such as macOS APFS), and removes the old parent folder only if empty.
    """
    dest_resolved = dest.resolve()
    old_target = resolve_output_path(dest, old_output_path)
    new_target = resolve_output_path(dest, new_output_path)

    verify_tracked_output(
        old_target,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
    )

    if dry_run:
        return new_target

    same_file = (
        old_target.exists()
        and new_target.exists()
        and os.path.samefile(old_target, new_target)
    )

    if same_file:
        # Case-only rename on a case-insensitive filesystem (e.g. macOS APFS).
        old_parent = old_target.parent
        tmp_file = old_parent / f".rename-{os.getpid()}-{old_target.name}.tmp"
        os.replace(old_target, tmp_file)
        os.replace(tmp_file, old_parent / new_target.name)

        if old_parent.name != new_target.parent.name and _is_within(old_parent, dest_resolved):
            entries = list(old_parent.iterdir())
            if len(entries) == 1 and entries[0].name == new_target.name:
                tmp_dir = dest_resolved / f".rename-dir-{os.getpid()}-{old_parent.name}"
                os.replace(old_parent, tmp_dir)
                os.replace(tmp_dir, dest_resolved / new_target.parent.name)
            else:
                # Folder holds extra files; move only our PDF into a separate new folder if distinct.
                pass
        return resolve_output_path(dest, new_output_path)

    new_target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(old_target, new_target)
    remove_empty_paper_folder(dest, old_target.parent)
    return new_target
