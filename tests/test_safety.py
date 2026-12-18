"""Tests for read-only source verification and safe output deletion."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from grad_student.safety import (
    SafetyError,
    SourceReadOnlyError,
    assert_source_read_only,
    file_size_and_sha256,
    resolve_output_path,
    safe_remove_output,
)


def _chmod_tree_writable(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o700)
        for name in filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                os.chmod(p, 0o600)


def test_refuses_writable_source_directory(tmp_path: Path) -> None:
    src = tmp_path / "webdav"
    src.mkdir()
    with pytest.raises(SourceReadOnlyError, match="writable"):
        assert_source_read_only(src)


def test_refuses_writable_file_inside_readonly_source(tmp_path: Path) -> None:
    src = tmp_path / "webdav"
    src.mkdir()
    sample = src / "AAAA1111.zip"
    sample.write_bytes(b"placeholder")
    try:
        os.chmod(sample, 0o644)
        os.chmod(src, 0o555)
        with pytest.raises(SourceReadOnlyError, match="AAAA1111.zip"):
            assert_source_read_only(src)
    finally:
        _chmod_tree_writable(src)


def test_refuses_writable_nested_file(tmp_path: Path) -> None:
    src = tmp_path / "webdav"
    nested = src / "sub"
    nested.mkdir(parents=True)
    nested_file = nested / "notes.txt"
    nested_file.write_text("hi", encoding="utf-8")
    try:
        os.chmod(nested_file, 0o644)
        os.chmod(nested, 0o555)
        os.chmod(src, 0o555)
        with pytest.raises(SourceReadOnlyError, match="notes.txt"):
            assert_source_read_only(src)
    finally:
        _chmod_tree_writable(src)


def test_accepts_fully_readonly_source(tmp_path: Path) -> None:
    src = tmp_path / "webdav"
    src.mkdir()
    sample = src / "AAAA1111.zip"
    sample.write_bytes(b"placeholder")
    try:
        os.chmod(sample, 0o444)
        os.chmod(src, 0o555)
        assert_source_read_only(src, dest=tmp_path / "reading" / "papers")
    finally:
        _chmod_tree_writable(src)


def test_refuses_overlapping_source_and_dest(tmp_path: Path) -> None:
    src = tmp_path / "webdav"
    src.mkdir()
    try:
        os.chmod(src, 0o555)
        with pytest.raises(SafetyError, match="overlap"):
            assert_source_read_only(src, dest=src)
        with pytest.raises(SafetyError, match="overlap"):
            assert_source_read_only(src, dest=src / "sub")
    finally:
        _chmod_tree_writable(src)


def test_safe_remove_refuses_path_escape(tmp_path: Path) -> None:
    dest = tmp_path / "reading" / "papers"
    dest.mkdir(parents=True)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4")

    with pytest.raises(SafetyError):
        safe_remove_output(dest, "../../outside.pdf")
    with pytest.raises(SafetyError):
        safe_remove_output(dest, str(outside))
    assert outside.exists()


def test_safe_remove_deletes_file_and_empty_folder_only(tmp_path: Path) -> None:
    dest = tmp_path / "reading" / "papers"
    paper_dir = dest / "Sample Paper"
    paper_dir.mkdir(parents=True)
    pdf = paper_dir / "Sample Paper.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    size, digest = file_size_and_sha256(pdf)

    assert (
        safe_remove_output(
            dest,
            "Sample Paper/Sample Paper.pdf",
            expected_size=size,
            expected_sha256=digest,
            dry_run=True,
        )
        is True
    )
    assert pdf.exists()

    assert (
        safe_remove_output(
            dest,
            "Sample Paper/Sample Paper.pdf",
            expected_size=size,
            expected_sha256=digest,
            dry_run=False,
        )
        is True
    )
    assert not pdf.exists()
    assert not paper_dir.exists()
    assert dest.exists()


def test_safe_remove_keeps_nonempty_folder(tmp_path: Path) -> None:
    dest = tmp_path / "reading" / "papers"
    paper_dir = dest / "Sample Paper"
    paper_dir.mkdir(parents=True)
    pdf = paper_dir / "Sample Paper.pdf"
    extra = paper_dir / "notes.md"
    pdf.write_bytes(b"%PDF-1.4")
    extra.write_text("keep me", encoding="utf-8")
    size, digest = file_size_and_sha256(pdf)

    assert (
        safe_remove_output(
            dest,
            "Sample Paper/Sample Paper.pdf",
            expected_size=size,
            expected_sha256=digest,
        )
        is True
    )
    assert not pdf.exists()
    assert extra.exists()
    assert paper_dir.is_dir()


def test_safe_remove_refuses_tampered_file_or_missing_metadata(tmp_path: Path) -> None:
    dest = tmp_path / "reading" / "papers"
    paper_dir = dest / "Original Paper"
    paper_dir.mkdir(parents=True)
    pdf = paper_dir / "Original Paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 original")
    size, digest = file_size_and_sha256(pdf)

    # Missing size/sha256 refuses deletion.
    with pytest.raises(SafetyError, match="missing recorded"):
        safe_remove_output(dest, "Original Paper/Original Paper.pdf")
    assert pdf.exists()

    # Wrong size refuses deletion.
    with pytest.raises(SafetyError, match="size mismatch"):
        safe_remove_output(
            dest,
            "Original Paper/Original Paper.pdf",
            expected_size=size + 1,
            expected_sha256=digest,
        )
    assert pdf.exists()

    # Same size, different contents (sha256 mismatch) refuses deletion.
    pdf.write_bytes(b"%PDF-1.4 TAMPERED")
    with pytest.raises(SafetyError, match="sha256 mismatch"):
        safe_remove_output(
            dest,
            "Original Paper/Original Paper.pdf",
            expected_size=size,
            expected_sha256=digest,
        )
    assert pdf.read_bytes() == b"%PDF-1.4 TAMPERED"


def test_resolve_rejects_symlink_escape_and_symlink_dir(tmp_path: Path) -> None:
    dest = tmp_path / "reading" / "papers"
    dest.mkdir(parents=True)
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF-1.4")

    link_dir = dest / "Evil"
    link_dir.mkdir()
    link = link_dir / "Evil.pdf"
    link.symlink_to(outside)

    with pytest.raises(SafetyError):
        resolve_output_path(dest, "Evil/Evil.pdf")
    assert outside.exists()
    assert stat.S_ISLNK(os.lstat(link).st_mode)

    # Intermediate symlink directory inside dest pointing to another folder inside dest.
    real_dir = dest / "Real Paper"
    real_dir.mkdir()
    (real_dir / "Real Paper.pdf").write_bytes(b"%PDF-1.4")
    dir_link = dest / "Alias Paper"
    dir_link.symlink_to(real_dir)

    with pytest.raises(SafetyError, match="symlink"):
        resolve_output_path(dest, "Alias Paper/Real Paper.pdf")
