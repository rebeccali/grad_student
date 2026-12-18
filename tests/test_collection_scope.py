"""Test collection path refresh and filters using invented data."""

import io
import json
from urllib.parse import parse_qs, urlsplit

from grad_student.db import open_db
from grad_student.search import scoped_count, search
from grad_student.scope import Scope, load_scope
from grad_student.zotero_api import ZoteroAPIError, ZoteroClient, ZoteroConfig
from grad_student.papers import refresh_collections, write_papers

from test_search_pipeline import run_command


def test_sync_resolves_parent_collection_paths(tmp_path, monkeypatch):
    attachment_key = "ABCD1234"
    parent_key = "WXYZ6789"
    child_key, root_key = "QRST2345", "LMNO4567"
    items = {
        attachment_key: {"key": attachment_key, "data": {"parentItem": parent_key}},
        parent_key: {"key": parent_key, "data": {
            "collections": [child_key],
            "creators": [{"firstName": "Ari", "lastName": "Gravelwing"}],
        }},
    }
    collections = [
        {"key": root_key, "data": {"name": "Weather", "parentCollection": False}},
        {"key": child_key, "data": {"name": "Clouds", "parentCollection": root_key}},
    ]

    def request(path):
        parsed = urlsplit(path)
        if parsed.path.endswith("/items"):
            keys = parse_qs(parsed.query)["itemKey"][0].split(",")
            return [items[key] for key in keys if key != attachment_key]
        if parsed.path.endswith(f"/items/{attachment_key}"):
            return items[attachment_key]
        if parsed.path.endswith(f"/items/{parent_key}"):
            return items[parent_key]
        assert parsed.path.endswith("/collections")
        return collections

    entries = {attachment_key: {
        "kind": "pdf", "output_path": "Example.pdf", "output_sha256": "a" * 64,
        "zotero": {"creators": ["Ari Gravelwing"]},
    }}
    dest = tmp_path / "papers"
    db_path = tmp_path / "grad_student.db"
    client = ZoteroClient(ZoteroConfig("example", "1"))
    monkeypatch.setattr(client, "_request_json", request)
    refresh_collections(client, entries, err=None)
    write_papers(db_path, dest, entries)
    with open_db(db_path) as db:
        assert db.execute("SELECT collection_key, collection_path FROM paper_collections").fetchone()[:] == (
            child_key, "Weather/Clouds",
        )
        assert json.loads(db.execute("SELECT authors FROM papers").fetchone()[0]) == ["Gravelwing, Ari"]
    items[parent_key]["data"]["collections"] = []
    refresh_collections(client, entries, err=None)
    write_papers(db_path, dest, entries)
    with open_db(db_path) as db:
        assert db.execute("SELECT count(*) FROM paper_collections").fetchone()[0] == 0


def test_search_scope_and_cli_overrides(tmp_path, monkeypatch):
    config = tmp_path / "scope.toml"
    config.write_text(
        'exclude_collections = [\n "Weather", # Include other research\n]\ninclude_unfiled = false\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("grad_student.scope.DEFAULT_SCOPE_CONFIG", config)
    db_path = tmp_path / "grad_student.db"
    with open_db(db_path, create=True) as db, db:
        db.executemany("""
            INSERT INTO papers (paper_id, title, authors, pdf_path, pdf_sha256, updated_at)
            VALUES (?, 'Example', '[]', 'papers/Example.pdf', '', '')
        """, [(key,) for key in ("excluded", "other", "both", "unfiled")])
        db.executemany("""
            INSERT INTO paper_collections VALUES (?, ?, ?)
        """, [
            ("excluded", "A", "Weather/Clouds"),
            ("other", "B", "Weathering"),
            ("both", "A", "Weather/Clouds"),
            ("both", "C", "Robots"),
        ])
        db.executemany("""
            INSERT INTO passages (paper_id, page, ordinal, kind, text)
            VALUES (?, 1, 0, 'text', 'blue transect')
        """, [(key,) for key in ("excluded", "other", "both", "unfiled")])

    def hits(*options):
        code, out, err = run_command(db_path, "search", "transect", "--json", *options)
        assert code == 0, err
        data = json.loads(out)
        return data["papers_in_scope"], {item["paper_id"] for item in data["results"]}

    assert hits() == (2, {"other", "both"})
    assert hits("--collection", "Weather") == (0, set())
    assert hits("--collection", "Robots", "--collection", "Weathering") == (2, {"both", "other"})
    assert hits("--all", "--collection", "Weather") == (2, {"both", "excluded"})
    assert hits("--all") == (4, {"excluded", "other", "both", "unfiled"})

    config.write_text("include_unfiled = false\ninclude_unfiled = true\n", encoding="utf-8")
    code, out, err = run_command(db_path, "search", "transect", "--json")
    assert code == 2 and not out and "Duplicate setting" in err

    assert load_scope(tmp_path / "missing.toml") == Scope()
    predicate, params = Scope(exclude_collections=("Weather",)).predicate()
    with open_db(db_path) as db:
        assert scoped_count(db, predicate, params) == 3
        results = search(db, "transect", predicate=predicate, params=params)
        assert {item["paper_id"] for item in results} == {"other", "both", "unfiled"}


def test_alias_refresh_keeps_cached_membership_on_lookup_failure(monkeypatch):
    client = ZoteroClient(ZoteroConfig("example", "1"))
    primary, alias, collection = "ABCD1234", "WXYZ6789", "QRST2345"
    entry = {"kind": "pdf", "aliases": [alias]}
    items = {primary: {"collections": []}, alias: {"collections": [collection]}}
    monkeypatch.setattr(client, "prefetch_attachments", lambda _: None)
    monkeypatch.setattr(client, "attachment_item_data", items.get)
    monkeypatch.setattr(client, "_request_json", lambda _: [
        {"key": collection, "data": {"name": "Glace\u0301"}},
    ])
    err = io.StringIO()
    refresh_collections(client, {primary: entry}, err)
    assert entry["collections"] == {collection: "Glacé"}
    assert Scope(exclude_collections=("Glace\u0301",)).predicate()[1] == ["Glacé", "Glacé/"]

    del items[alias]
    refresh_collections(client, {primary: entry}, err)
    assert entry["collections"] == {collection: "Glacé"}
    assert "unavailable for 1 papers" in err.getvalue()

    def unavailable(_):
        raise ZoteroAPIError("Example transient failure")

    monkeypatch.setattr(client, "prefetch_attachments", unavailable)
    refresh_collections(client, {primary: entry}, err)
    assert entry["collections"] == {collection: "Glacé"}
    assert "Keeping cached memberships" in err.getvalue()
