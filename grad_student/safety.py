"""Filesystem safety checks: enforce read-only source and bounded deletions."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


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
    *dest*, or symlinks pointing outside *dest*).
    """
    dest_resolved = dest.resolve()
    raw = Path(stored_output_path)
    candidate = raw if raw.is_absolute() else (dest / raw)

    # Check lexical normalization before following symlinks.
    lexical = Path(os.path.normpath(str(candidate)))
    dest_lexical = Path(os.path.normpath(str(dest)))
    if not _is_within(lexical, dest_lexical) and not _is_within(lexical, dest_resolved):
        raise SafetyError(
            f"Refusing to touch path outside destination ({dest}): {stored_output_path}"
        )

    # Reject symlinks as targets or parent directories inside dest.
    if candidate.is_symlink():
        raise SafetyError(f"Refusing to remove symlink: {candidate}")

    resolved = candidate.resolve()
    if not _is_within(resolved, dest_resolved):
        raise SafetyError(
            f"Refusing to touch resolved path outside destination ({dest_resolved}): {resolved}"
        )
    return resolved


def safe_remove_output(dest: Path, stored_output_path: str, dry_run: bool = False) -> bool:
    """Remove a previously synced output PDF inside *dest* and its empty folder.

    Returns True if a file existed (and was deleted or would be deleted on dry_run).
    Never removes anything outside *dest*, and never removes *dest* itself.
    """
    dest_resolved = dest.resolve()
    target = resolve_output_path(dest, stored_output_path)
    if not target.exists():
        return False
    if target.is_dir():
        raise SafetyError(f"Refusing to remove directory as output file: {target}")

    if dry_run:
        return True

    target.unlink()

    parent = target.parent
    if _is_within(parent, dest_resolved) and parent.is_dir() and not parent.is_symlink():
        try:
            parent.rmdir()
        except OSError:
            # Directory not empty (e.g. contains another file); leave it intact.
            pass
    return True
