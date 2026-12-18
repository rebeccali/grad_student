"""Tests for the stdlib BibTeX reader and attachment-key mapping."""

from __future__ import annotations

from pathlib import Path

import pytest

from grad_student.bibtex import (
    BibEntry,
    IncompleteBibTeXError,
    build_attachment_citekey_map,
    extract_attachment_keys,
    load_attachment_citekeys,
    load_bib_file,
    parse_bibtex,
)


@pytest.mark.parametrize(
    "tail",
    [
        "@",
        "@article",
        "@article{unfinished",
        "@article{unfinished, title={Nested {value}",
        '@article{unfinished, title="Unclosed quote',
        "@article(unfinished, title={Closed value}",
        "@comment{Unclosed comment",
    ],
)
def test_parse_rejects_incomplete_tail(tail: str) -> None:
    with pytest.raises(IncompleteBibTeXError):
        parse_bibtex("@article{complete, title={Complete}}\n" + tail)


def test_parse_basic_entries_and_multi_file_mapping() -> None:
    bib = """
    @article{lovelaceAnalyticalEngine1843,
      title = {{Notes} on the {Analytical Engine}},
      author = {Lovelace, Ada and Babbage, Charles},
      year = {1843},
      file = {/Users/researcher/Zotero/storage/AB12CD34/Lovelace - 1843 - Notes.pdf;/Users/researcher/Zotero/storage/EF56GH78/Supplement.pdf}
    }

    @inproceedings{noetherInvariantVariations1918,
      title = "Invariant {Variational} Problems",
      author = "Noether, Emmy",
      year = 1918,
      file = "/Users/researcher/Zotero/storage/JK90LM12/Noether1918.pdf"
    }
    """
    entries = parse_bibtex(bib)
    assert entries == [
        BibEntry(
            citekey="lovelaceAnalyticalEngine1843",
            entry_type="article",
            title="Notes on the Analytical Engine",
            year="1843",
            author="Lovelace, Ada and Babbage, Charles",
            attachment_keys=("AB12CD34", "EF56GH78"),
        ),
        BibEntry(
            citekey="noetherInvariantVariations1918",
            entry_type="inproceedings",
            title="Invariant Variational Problems",
            year="1918",
            author="Noether, Emmy",
            attachment_keys=("JK90LM12",),
        ),
    ]
    assert build_attachment_citekey_map(entries) == {
        "AB12CD34": "lovelaceAnalyticalEngine1843",
        "EF56GH78": "lovelaceAnalyticalEngine1843",
        "JK90LM12": "noetherInvariantVariations1918",
    }


def test_parse_nested_braces_quoted_values_and_escaped_quotes() -> None:
    bib = r'''
    @misc{turingMachinery1950,
      title = {{Computing {Machinery} and \{Intelligence\}}},
      author = "Turing, {Alan {Mathison}} \"Prof\"",
      date = {1950-10-01},
      abstract = {Contains nested {braces {and more {braces}}} and @article{fakeKey, title={Fake}}},
      file = {/home/alice/Zotero/storage/TU1950AA/Turing.pdf}
    }
    '''
    entries = parse_bibtex(bib)
    assert len(entries) == 1
    entry = entries[0]
    assert entry.citekey == "turingMachinery1950"
    assert entry.entry_type == "misc"
    assert entry.title == "Computing Machinery and {Intelligence}"
    assert entry.author == 'Turing, Alan Mathison "Prof"'
    assert entry.year == "1950"
    assert entry.attachment_keys == ("TU1950AA",)


def test_parse_comments_strings_preambles_and_concatenation() -> None:
    bib = """
    % Commented-out entry should be ignored:
    % @article{commentedOut2020, title = {Ignored}}

    @comment{
      @article{insideCommentBlock2021,
        title = {Also Ignored},
        file = {/tmp/storage/IGN00001/fake.pdf}
      }
    }

    @preamble{"Some LaTeX preamble"}

    @string{base_dir = "/Users/scholar/Zotero/storage/"}
    @string{pub_year = "2024"}
    @string{prefix = "Quantum "}

    @article(curieRadiative2024,
      TITLE = prefix # {Radiative Transfer},
      Author = {Curie, Marie},
      Year = pub_year,
      File = base_dir # "QR2024AA/paper.pdf"
    )
    """
    entries = parse_bibtex(bib)
    assert entries == [
        BibEntry(
            citekey="curieRadiative2024",
            entry_type="article",
            title="Quantum Radiative Transfer",
            year="2024",
            author="Curie, Marie",
            attachment_keys=("QR2024AA",),
        )
    ]


def test_extract_attachment_keys_escapes_jabref_windows_and_non_storage() -> None:
    # Escaped semicolon inside filename does not split the path; unescaped semicolon does.
    file_val = (
        r"/Users/alice/Zotero/storage/AA11BB22/Part 1\; Part 2.pdf;"
        r"Full Text PDF:/Users/alice/Zotero/storage/CC33DD44/Report\: Final.pdf:application/pdf;"
        r"C:\\Users\\alice\\Zotero\\storage\\EE55FF66\\WindowsPath.pdf;"
        r"/home/alice/documents/storage/articles/not_a_key.pdf;"
        r"/home/alice/papers/legacy_export.pdf;"
        r"/Users/alice/Zotero/storage/AA11BB22/DuplicateKey.pdf"
    )
    assert extract_attachment_keys(file_val) == ("AA11BB22", "CC33DD44", "EE55FF66")


def test_load_bib_file_and_attachment_citekeys(tmp_path: Path) -> None:
    bib_path = tmp_path / "library.bib"
    bib_path.write_text(
        """
        @techreport{shannonTheory1948,
          title = {A Mathematical Theory of Communication},
          author = {Shannon, Claude},
          year = {1948},
          file = {/Users/test/Zotero/storage/SH1948AA/paper.pdf;/Users/test/Zotero/storage/SH1948BB/notes.pdf}
        }
        """,
        encoding="utf-8",
    )
    entries = load_bib_file(bib_path)
    assert len(entries) == 1
    assert load_attachment_citekeys(bib_path) == {
        "SH1948AA": "shannonTheory1948",
        "SH1948BB": "shannonTheory1948",
    }
