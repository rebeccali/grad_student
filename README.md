# grad_student

Tools for organizing a personal research library built on Zotero:

- **Sync:** pull PDFs out of a read-only Zotero WebDAV folder into one plain folder per paper.
- **Extract:** full text and figures from each paper *(planned)*.
- **Search:** query the papers by full text or with questions answered from the matching passages *(planned)*.
- **Export:** structured findings from the papers for tools built on top *(planned)*.

## Requirements

- Python 3.9+ (standard library only for core `sync`; optional `pikepdf` enables embedded XMP/Info PDF metadata for Kavita).

### Optional embedded PDF metadata (`pikepdf`)

To embed clean XMP (`dc:title`, `calibre:series`, `dc:creator`, `dc:date`) and PDF Info (`/Title`, `/Author`) metadata into each synced copy so Kavita displays every paper with its real title instead of author-only truncated series names, install `pikepdf` in a venv under `~/reading/.venv`:

```sh
python3 -m venv ~/reading/.venv
~/reading/.venv/bin/pip install pikepdf
~/reading/.venv/bin/python -m grad_student sync --source /path/to/zotero-webdav --dest ~/reading/papers
```

If `pikepdf` is not installed, `sync` still copies PDFs normally and skips metadata embedding with a warning.

## Usage: `grad_student sync`

Preview what would be copied, updated, or removed without writing anything:

```sh
python3 -m grad_student sync --source /path/to/zotero-webdav --dry-run
```

Run an incremental sync:

```sh
python3 -m grad_student sync --source /path/to/zotero-webdav --dest ~/reading/papers
```

### Defaults and layout

- **Destination (`--dest`):** defaults to `~/reading/papers`, writing one folder per paper (`~/reading/papers/<Title>/<Title>.pdf`) so readers like Kavita group files cleanly. We use `~/reading/` instead of `~/library/` so nothing ever lands inside macOS's case-insensitive `~/Library/`.
- **State file (`--state`):** defaults to `<dest>/../.grad_student/sync-state.json` (`~/reading/.grad_student/sync-state.json` for the default destination). Tracks each attachment key's `.prop` hash, output path, title, raw zip filename bytes, and optional Zotero metadata.
- **Read-only safety:** `sync` refuses to run with a non-zero exit if `--source` or any file inside it is writable by the current user, opens zips read-only, verifies output size/SHA-256 before removing any file, and never deletes anything outside `--dest`.
- **Mass-deletion guard:** `sync` refuses to remove more than 10 copies or 20% of tracked copies (whichever is smaller) in a single run unless `--allow-mass-delete` is passed, and never deletes anything when `--source` lists zero `.zip` files.
- **Incremental behavior:** unchanged `.prop` hashes are skipped; changed hashes re-extract; removed zips delete only the synced copy under `--dest`; non-PDF zips (such as web snapshots) are skipped and counted in the summary.
- **Title parsing, embedded metadata, and collisions:** titles, authors, and years come from the Zotero API when configured, or by parsing Zotero attachment filenames (`Authors - Year - Title`, `Authors - Title`, `Year - Title`, `Authors_Year_Title`, falling back to the filename). Series names are kept unique by appending ` (Authors Year)` (and the Zotero key if still equal), and sanitized for cross-platform filenames (no `/`, `:`, or leading `.`; at most 150 UTF-8 bytes).
- **Duplicate collapsing:** byte-identical PDFs (same raw SHA-256 across different Zotero keys) are stored once, with additional keys tracked as aliases in `sync-state.json`. Removing one key never deletes a copy another key still points to.

### Optional Zotero API metadata

Without a key, folder titles fall back to each PDF's filename minus `.pdf`.

To use parent paper titles and store creators, year, DOI, and Better BibTeX citekeys (`Citation Key:` in `extra`), set `ZOTERO_API_KEY` (and optionally `ZOTERO_USER_ID`) in the environment or in `~/.config/grad_student/zotero.env`:

```sh
ZOTERO_API_KEY=your_read_only_key
ZOTERO_USER_ID=your_numeric_user_id
```

Pass `--zotero-env /path/to/zotero.env` to override the env file location.

## Running tests

```sh
pytest
```

This repo never contains papers, extracted text, secrets, or personal library paths; those stay on the machine that runs it.
