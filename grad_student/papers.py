"""Project sync's primary attachment records into the papers table."""

import json
from pathlib import Path

from .db import open_db, utc_now
from .safety import file_size_and_sha256, resolve_output_path
from .zotero_api import ZoteroAPIError, format_creators


def refresh_collections(client, entries, err):
    """Refresh collection metadata even when the PDF itself fast-skipped."""
    primaries = {key: entry for key, entry in entries.items() if entry.get("kind") == "pdf"}
    item_keys = {key for key in primaries}
    for entry in primaries.values():
        item_keys.update(entry.get("aliases", ()))
    if not item_keys:
        return
    try:
        client.prefetch_attachments(sorted(item_keys))
        items = {key: client.attachment_item_data(key) for key in item_keys}
        memberships = {}
        for key, item in items.items():
            keys = item.get("collections") if item is not None else None
            memberships[key] = (
                set(keys) if isinstance(keys, list) and all(isinstance(k, str) for k in keys)
                else None
            )
        for key, entry in primaries.items():
            zotero = entry.get("zotero")
            item = items[key]
            if (
                isinstance(zotero, dict) and "sort_creators" not in zotero
                and item is not None and isinstance(item.get("creators"), list)
            ):
                entry["zotero"] = {
                    **zotero, "sort_creators": format_creators(item["creators"], surname_first=True)
                }
        collection_keys = set().union(*(keys for keys in memberships.values() if keys))
        paths = client.collection_paths(collection_keys)
    except ZoteroAPIError:
        print("WARNING: could not refresh Zotero collections. Keeping cached memberships.", file=err)
        return

    unresolved = 0
    for key, entry in primaries.items():
        key_sets = [memberships[item] for item in (key, *entry.get("aliases", ()))]
        if any(keys is None for keys in key_sets):
            unresolved += 1
            continue
        keys = set().union(*key_sets)
        if not keys <= paths.keys():
            unresolved += 1
            continue
        entry["collections"] = {collection: paths[collection] for collection in sorted(keys)}
    if unresolved:
        print(f"WARNING: collection memberships unavailable for {unresolved} papers.", file=err)


def write_papers(db_path, dest, entries):
    now = utc_now()
    rows = []
    for paper_id, entry in entries.items():
        if entry.get("kind") != "pdf" or not entry.get("output_path"):
            continue
        output = Path(entry["output_path"])
        if output.is_absolute():
            if not output.is_relative_to(dest):
                continue
            output = output.relative_to(dest)
        if ".." in output.parts or output.suffix.lower() != ".pdf":
            continue
        digest = entry.get("output_sha256")
        if not digest:
            # Older sync state can lack the checksum of the final PDF.
            _, digest = file_size_and_sha256(resolve_output_path(dest, str(output)))
        year = str(entry.get("year") or "")
        zotero = entry.get("zotero") or {}
        authors = zotero.get("sort_creators") or entry.get("authors") or []
        rows.append((
            paper_id,
            entry.get("citekey"),
            entry.get("title") or output.stem,
            json.dumps(authors, ensure_ascii=False),
            int(year) if year.isascii() and year.isdecimal() else None,
            zotero.get("doi"),
            (Path(dest.name) / output).as_posix(),
            digest,
            now,
        ))

    with open_db(db_path, create=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("""
            INSERT INTO papers (
                paper_id, citekey, title, authors, year, doi, pdf_path, pdf_sha256, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(paper_id) DO UPDATE SET
                citekey = excluded.citekey, title = excluded.title,
                authors = excluded.authors, year = excluded.year, doi = excluded.doi,
                pdf_path = excluded.pdf_path, pdf_sha256 = excluded.pdf_sha256,
                updated_at = excluded.updated_at
            WHERE (papers.citekey, papers.title, papers.authors, papers.year, papers.doi,
                   papers.pdf_path, papers.pdf_sha256)
               IS NOT (excluded.citekey, excluded.title, excluded.authors, excluded.year,
                       excluded.doi, excluded.pdf_path, excluded.pdf_sha256)
        """, rows)
        active = {row[0] for row in rows}
        stale = [
            (paper_id,) for (paper_id,) in db.execute("SELECT paper_id FROM papers")
            if paper_id not in active
        ]
        db.executemany("DELETE FROM papers WHERE paper_id = ?", stale)
        for paper_id in active:
            collections = entries[paper_id].get("collections")
            if collections is None:
                continue
            stored = dict(db.execute("""
                SELECT collection_key, collection_path FROM paper_collections WHERE paper_id = ?
            """, (paper_id,)))
            if stored != collections:
                db.execute("DELETE FROM paper_collections WHERE paper_id = ?", (paper_id,))
                db.executemany("""
                    INSERT INTO paper_collections (paper_id, collection_key, collection_path)
                    VALUES (?, ?, ?)
                """, ((paper_id, key, path) for key, path in collections.items()))
