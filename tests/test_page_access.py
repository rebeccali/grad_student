import base64
import io
import json
import subprocess
import sys

import pytest

from grad_student.cli import main
from grad_student.db import open_db


@pytest.fixture
def library(tmp_path):
    fitz = pytest.importorskip("fitz")
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), "One two three four five six seven eight nine ten.")
        pdf.new_page()
        pdf.set_page_labels([{"startpage": 0, "style": "r"}])
        pdf.save(tmp_path / "invented.pdf")

    path = tmp_path / "library.db"
    with open_db(path, create=True) as db, db:
        db.execute(
            "INSERT INTO papers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("ID000001", "Åuthor2026", "Invented", "[]", None, None, "invented.pdf", "abc", ""),
        )
        db.execute("""
            INSERT INTO extraction_runs VALUES ('ID000001', 'abc', 'test', '0', 'ok', NULL, 2, '', '')
        """)
        db.executemany("INSERT INTO pages VALUES ('ID000001', ?, ?, ?, 0)", [
            (1, "i", "Page one."), (2, "ii", ""),
        ])
    return path


def invoke(library, *args):
    output, errors = io.StringIO(), io.StringIO()
    code = main([*args, "--db", str(library), "--json"], out=output, err=errors)
    return code, json.loads(output.getvalue()) if code == 0 else errors.getvalue()


def test_pages_returns_labels_and_empty_text(library):
    code, result = invoke(library, "pages", "åUTHOR2026", "1-2")
    assert code == 0
    assert result["citekey"] == "Åuthor2026"
    assert result["pages"] == [
        {"page": 1, "label": "i", "text": "Page one."},
        {"page": 2, "label": "ii", "text": ""},
    ]


@pytest.mark.parametrize(("args", "message"), [
    (["pages", "missing", "1"], "Unknown paper"),
    (["pages", "ID000001", "1-11"], "at most 10"),
    (["pages", "ID000001", "2-1"], "ascending"),
    (["pages", "ID000001", "3"], "out of bounds"),
    (["page-image", "ID000001", "3"], "out of bounds"),
])
def test_page_errors(library, args, message):
    code, error = invoke(library, *args)
    assert code == 2
    assert message in error


def test_image_quote_and_prefix(library):
    images = []
    for quote, expected in [
        ("one two three", True),
        ("one two three four five six seven eight missing", True),
        ("no match", False),
    ]:
        code, result = invoke(library, "page-image", "åuthor2026", "1", "--quote", quote)
        assert code == 0
        assert result["label"] == "i"
        assert result["quote_found"] is expected
        png = base64.b64decode(result["png_base64"])
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(png) <= 1_000_000
        images.append(png)
    assert images[0] != images[2]
    assert images[1] != images[2]


def test_binary_stdout_keeps_status_on_stderr(library):
    result = subprocess.run([
        sys.executable, "-m", "grad_student", "page-image", "ID000001", "1",
        "--db", str(library), "--quote", "one two three",
    ], capture_output=True, check=True)
    assert result.stdout.startswith(b"\x89PNG\r\n\x1a\n")
    assert result.stderr.splitlines()[-1] == b"Quote found."
