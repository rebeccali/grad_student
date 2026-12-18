"""Tests for the laptop LaunchAgent installer and push script validation."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "laptop" / "install-laptop.sh"
PUSH_SCRIPT = REPO_ROOT / "laptop" / "push-bib.sh"


def test_install_laptop_renders_valid_plist_and_is_idempotent(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bib_file = tmp_path / "sample_lib.bib"
    bib_file.write_text("@article{key2024, title={Example}}\n", encoding="utf-8")

    env = dict(os.environ)
    env["HOME"] = str(fake_home)

    cmd = [
        str(INSTALL_SCRIPT),
        "--bib",
        str(bib_file),
        "--remote",
        "syncuser@host.local:/Users/syncuser/reading/zotero_lib.bib",
        "--no-load",
    ]
    r1 = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert r1.returncode == 0, r1.stderr

    # Second run is idempotent.
    r2 = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert r2.returncode == 0, r2.stderr

    script_path = fake_home / "Library" / "Application Support" / "grad_student" / "push-bib.sh"
    plist_path = fake_home / "Library" / "LaunchAgents" / "local.grad-student.bib-push.plist"
    expected_log = fake_home / "Library" / "Logs" / "grad_student-bib-push.log"

    assert script_path.is_file()
    assert os.access(script_path, os.X_OK)
    assert plist_path.is_file()

    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["Label"] == "local.grad-student.bib-push"
    assert plist["WatchPaths"] == [str(bib_file)]
    assert plist["StartInterval"] == 3600
    assert plist["StandardErrorPath"] == str(expected_log)
    assert plist["ProgramArguments"] == [
        str(script_path),
        "--source",
        str(bib_file),
        "--remote",
        "syncuser@host.local:/Users/syncuser/reading/zotero_lib.bib",
        "--log",
        str(expected_log),
    ]


@pytest.mark.parametrize(
    "remote",
    [
        "host.local:/Users/agent/reading/zotero_lib.bib",
        "-agent@host.local:/Users/agent/reading/zotero_lib.bib",
        "agent@host.local:reading/zotero_lib.bib",
        "agent@host.local:/Users/agent/reading/other.bib",
        "agent@host.local:/Users/agent/zotero_lib.bib",
        "agent@host.local:/Users/../reading/zotero_lib.bib",
        "agent@host.local:/Users/has space/reading/zotero_lib.bib",
        "agent@host.local:/Users/has\"quote/reading/zotero_lib.bib",
        "agent@host.local:/Users/has;semicolon/reading/zotero_lib.bib",
        "agent@host.local:/Users/has*glob/reading/zotero_lib.bib",
        "agent@host.local:/Users/agent/reading/zotero_lib.bib\n",
    ],
)
def test_install_and_push_reject_invalid_remote(tmp_path: Path, remote: str) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bib_file = tmp_path / "sample_lib.bib"
    bib_file.write_text("@article{key2024, title={Example}}\n", encoding="utf-8")

    env = dict(os.environ)
    env["HOME"] = str(fake_home)

    bad_install = subprocess.run(
        [
            str(INSTALL_SCRIPT),
            "--bib",
            str(bib_file),
            "--remote",
            remote,
            "--no-load",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_install.returncode == 2
    assert "user@host:/absolute/path" in bad_install.stderr

    bad_push = subprocess.run(
        [
            str(PUSH_SCRIPT),
            "--source",
            str(bib_file),
            "--remote",
            remote,
            "--log",
            str(tmp_path / "push.log"),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_push.returncode == 2
    assert "ending in /reading/zotero_lib.bib" in (tmp_path / "push.log").read_text()
