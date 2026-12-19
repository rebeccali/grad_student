"""Command-line interface for grad_student."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Optional, Sequence, TextIO

from .db import DEFAULT_DB, open_db
from .safety import SafetyError
from .sync import default_state_path, sync_library
from .zotero_api import DEFAULT_ZOTERO_ENV_PATH, ZoteroClient, load_zotero_config

DEFAULT_DEST_PATH = Path.home() / "reading" / "papers"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grad_student",
        description="Tools for organizing a personal research library built on Zotero.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser(
        "sync",
        help="Copy PDFs out of a read-only Zotero WebDAV folder incrementally.",
    )
    sync_parser.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Path to the read-only Zotero WebDAV folder containing <KEY>.zip and <KEY>.prop files.",
    )
    sync_parser.add_argument(
        "--dest",
        type=Path,
        default=DEFAULT_DEST_PATH,
        help=f"Destination folder for synced papers (default: {DEFAULT_DEST_PATH}).",
    )
    sync_parser.add_argument(
        "--state",
        type=Path,
        default=None,
        help="Path to the sync state JSON file (default: <dest>/../.grad_student/sync-state.json).",
    )
    sync_parser.add_argument(
        "--zotero-env",
        type=Path,
        default=DEFAULT_ZOTERO_ENV_PATH,
        help=f"Optional env file with ZOTERO_API_KEY and ZOTERO_USER_ID (default: {DEFAULT_ZOTERO_ENV_PATH}).",
    )
    sync_parser.add_argument(
        "--bib",
        type=Path,
        default=None,
        help="Optional Better BibTeX .bib file for citekeys (default: <dest>/../zotero_lib.bib when present).",
    )
    sync_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned copies, updates, and removals without writing anything.",
    )
    sync_parser.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help="Allow removing more than 10 copies or 20%% of tracked copies in one run (still refuses if source has zero zips).",
    )

    extract_parser = subparsers.add_parser("extract", help="Extract page text and captions.")
    extract_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    extract_parser.add_argument("--force", action="store_true", help="Re-extract all papers.")

    index_parser = subparsers.add_parser("index", help="Update the keyword index.")
    index_parser.add_argument("--db", type=Path, default=DEFAULT_DB)

    search_parser = subparsers.add_parser("search", help="Find keyword matches with page citations.")
    search_parser.add_argument("words")
    search_parser.add_argument("-n", type=int, default=10, help="Maximum results (default: 10).")
    search_parser.add_argument("--json", action="store_true", help="Print scope count and results as JSON.")
    search_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    search_parser.add_argument("--collection", action="append", default=[], metavar="PREFIX",
                               help="Restrict results to this collection or its descendants.")
    search_parser.add_argument("--all", action="store_true", help="Ignore the configured scope.")

    pages_parser = subparsers.add_parser("pages", help="Read up to 10 extracted PDF pages.")
    pages_parser.add_argument("paper", metavar="PAPER_ID_OR_CITEKEY")
    pages_parser.add_argument("range", metavar="PAGE[-PAGE]")
    image_parser = subparsers.add_parser("page-image", help="Render one PDF page to PNG.")
    image_parser.add_argument("paper", metavar="PAPER_ID_OR_CITEKEY")
    image_parser.add_argument("page", type=int)
    image_parser.add_argument("--quote")
    image_parser.add_argument("--dpi", type=int, default=110)
    for page_parser in (pages_parser, image_parser):
        page_parser.add_argument("--db", type=Path, default=DEFAULT_DB)
        page_parser.add_argument("--json", action="store_true")

    check_parser = subparsers.add_parser("check-db", help="Validate the extraction database.")
    check_parser.add_argument("--db", type=Path, default=DEFAULT_DB)

    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if err is None else err
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "sync":
        source = args.source.expanduser()
        dest = args.dest.expanduser()
        state_path = (
            args.state.expanduser() if args.state is not None else default_state_path(dest)
        )
        zotero_env = args.zotero_env.expanduser()
        bib_path = args.bib.expanduser() if args.bib is not None else None

        zotero_config = load_zotero_config(env_file=zotero_env)
        zotero_client = ZoteroClient(zotero_config) if zotero_config is not None else None

        try:
            report = sync_library(
                source=source,
                dest=dest,
                state_path=state_path,
                dry_run=args.dry_run,
                allow_mass_delete=args.allow_mass_delete,
                zotero_client=zotero_client,
                bib_path=bib_path,
                out=stdout,
                err=stderr,
            )
        except (SafetyError, OSError, sqlite3.Error) as exc:
            print(f"Error: {exc}", file=stderr)
            return 2

        print(report.format_summary(dry_run=args.dry_run), file=stdout)
        return 0 if report.errors == 0 else 1

    try:
        db_path = args.db.expanduser().resolve()
        with open_db(db_path) as db:
            if args.command in ("pages", "page-image"):
                from .page_access import image_json, read_pages, render_page, resolve_paper

                db.execute("BEGIN")
                paper = resolve_paper(db, args.paper)
                if args.command == "pages":
                    result = read_pages(db, paper, args.range)
                    if not args.json:
                        for page in result["pages"]:
                            label = f" (label {page['label']})" if page["label"] else ""
                            print(f"Page {page['page']}{label}\n{page['text']}", file=stdout)
                        return 0
                else:
                    result, png = render_page(db_path.parent, paper, args.page, args.quote, args.dpi)
                    if not args.json:
                        stdout.buffer.write(png)
                        if args.quote is not None:
                            print("Quote found." if result["quote_found"] else "Quote not found.",
                                  file=stderr)
                        return 0
                    result = image_json(result, png)
                print(json.dumps(result, ensure_ascii=False), file=stdout)
                return 0
            if args.command == "extract":
                from .extract import extract

                counts = extract(db, db_path.parent, args.force)
                detail = ", ".join(f"{key}={counts[key]}" for key in (
                    "ok", "partial", "failed", "superseded"
                ))
                print(f"Extracted {sum(counts.values()) - counts['superseded']} papers ({detail})",
                      file=stdout)
            elif args.command == "index":
                from .search import index

                indexed, total = index(db)
                print(f"Indexed {indexed} papers ({total} passages total)", file=stdout)
            elif args.command == "search":
                from .scope import Scope, load_scope
                from .search import scoped_count, search

                if args.n < 1:
                    parser.error("-n must be positive")
                scope = Scope() if args.all else load_scope()
                predicate, params = scope.predicate(args.collection)
                db.execute("BEGIN")
                in_scope = scoped_count(db, predicate, params)
                results = search(db, args.words, args.n, predicate, params)
                if args.json:
                    print(json.dumps({"papers_in_scope": in_scope, "results": results},
                                     ensure_ascii=False), file=stdout)
                    return 0
                print(f"Papers in scope: {in_scope}", file=stdout)
                for hit in results:
                    citation = hit["citekey"] or hit["paper_id"]
                    page = f"p. {hit['page']}"
                    if hit["label"] and hit["label"] != str(hit["page"]):
                        page += f" (label {hit['label']})"
                    year = f" ({hit['year']})" if hit["year"] is not None else ""
                    print(f"{citation}, {page} | {hit['title']}{year}\n  {hit['snippet']}",
                          file=stdout)
            elif args.command == "check-db":
                from .check_db import check

                db.execute("BEGIN")
                counts, issues = check(db, db_path.parent)
                for name, count in counts.items():
                    print(f"{name}: {count}", file=stdout)
                for name, count in issues.items():
                    print(f"{name}: {count}", file=stderr)
                return 1 if issues else 0
    except ModuleNotFoundError as exc:
        if args.command not in ("extract", "page-image") or exc.name != "fitz":
            raise
        print(f"Error: {args.command} requires PyMuPDF (install grad-student[extract]).", file=stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError, SafetyError) as exc:
        print(f"Error: {exc}", file=stderr)
        return 2
    return 0
