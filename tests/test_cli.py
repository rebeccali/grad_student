"""End-to-end CLI tests for `python3 -m grad_student sync`."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

from grad_student.cli import main


def _chmod_tree(root: Path, dir_mode: int, file_mode: int) -> None:
    if dir_mode & 0o200:
        for dirpath, _, filenames in os.walk(root):
            os.chmod(dirpath, dir_mode)
            for name in filenames:
                os.chmod(Path(dirpath) / name, file_mode)
    else:
        for dirpath, _, filenames in os.walk(root, topdown=False):
            for name in filenames:
                os.chmod(Path(dirpath) / name, file_mode)
            os.chmod(dirpath, dir_mode)


def _create_fixture(source: Path) -> None:
    source.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(source / "CLI00001.zip", "w") as zf:
        zf.writestr("Shannon - Information Theory.pdf", b"%PDF-1.4 cli")
    (source / "CLI00001.prop").write_text(
        '<properties version="1"><mtime>1</mtime><hash>cli-hash-1</hash></properties>',
        encoding="utf-8",
    )


def test_cli_refuses_writable_source_nonzero_exit(tmp_path: Path) -> None:
    source = tmp_path / "writable_src"
    _create_fixture(source)
    dest = tmp_path / "reading" / "papers"

    out = io.StringIO()
    err = io.StringIO()
    code = main(
        ["sync", "--source", str(source), "--dest", str(dest), "--zotero-env", str(tmp_path / "no.env")],
        out=out,
        err=err,
    )
    assert code == 2
    assert "writable" in err.getvalue().lower()
    assert not dest.exists()


def test_cli_module_invocation_dry_run_and_real_sync(tmp_path: Path) -> None:
    source = tmp_path / "ro_src"
    _create_fixture(source)
    dest = tmp_path / "reading" / "papers"
    no_env = tmp_path / "missing.env"

    try:
        _chmod_tree(source, 0o555, 0o444)

        env = dict(os.environ)
        env.pop("ZOTERO_API_KEY", None)
        env.pop("ZOTERO_USER_ID", None)

        dry = subprocess.run(
            [
                sys.executable,
                "-m",
                "grad_student",
                "sync",
                "--source",
                str(source),
                "--dest",
                str(dest),
                "--zotero-env",
                str(no_env),
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert dry.returncode == 0, dry.stderr
        assert "copied: 1" in dry.stdout
        assert not dest.exists()

        real = subprocess.run(
            [
                sys.executable,
                "-m",
                "grad_student",
                "sync",
                "--source",
                str(source),
                "--dest",
                str(dest),
                "--zotero-env",
                str(no_env),
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert real.returncode == 0, real.stderr
        assert "copied: 1" in real.stdout
        assert (dest / "Shannon - Information Theory" / "Shannon - Information Theory.pdf").is_file()
        assert (tmp_path / "reading" / ".grad_student" / "sync-state.json").is_file()
    finally:
        _chmod_tree(source, 0o700, 0o600)


def test_cli_allow_mass_delete_flag(tmp_path: Path) -> None:
    source = tmp_path / "ro_src"
    _create_fixture(source)
    # Add a second zip (non-PDF) so source isn't empty after removing CLI00001.
    with zipfile.ZipFile(source / "SNAP0001.zip", "w") as zf:
        zf.writestr("index.html", b"<html></html>")
    (source / "SNAP0001.prop").write_text(
        '<properties version="1"><mtime>1</mtime><hash>snap-h</hash></properties>',
        encoding="utf-8",
    )
    dest = tmp_path / "reading" / "papers"
    no_env = tmp_path / "missing.env"

    try:
        _chmod_tree(source, 0o555, 0o444)
        assert main(["sync", "--source", str(source), "--dest", str(dest), "--zotero-env", str(no_env)], out=io.StringIO(), err=io.StringIO()) == 0

        _chmod_tree(source, 0o700, 0o600)
        (source / "CLI00001.zip").unlink()
        (source / "CLI00001.prop").unlink()
        _chmod_tree(source, 0o555, 0o444)

        err1 = io.StringIO()
        code1 = main(
            ["sync", "--source", str(source), "--dest", str(dest), "--zotero-env", str(no_env)],
            out=io.StringIO(),
            err=err1,
        )
        assert code1 == 1
        assert "HOLD BACK CLI00001" in err1.getvalue()
        assert (dest / "Shannon - Information Theory" / "Shannon - Information Theory.pdf").is_file()

        out2 = io.StringIO()
        code2 = main(
            [
                "sync",
                "--source",
                str(source),
                "--dest",
                str(dest),
                "--zotero-env",
                str(no_env),
                "--allow-mass-delete",
            ],
            out=out2,
            err=io.StringIO(),
        )
        assert code2 == 0
        assert "removed: 1" in out2.getvalue()
        assert not (dest / "Shannon - Information Theory" / "Shannon - Information Theory.pdf").exists()
    finally:
        _chmod_tree(source, 0o700, 0o600)
