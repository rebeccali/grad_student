# grad_student

Tools for organizing a personal research library built on Zotero:

- **Sync:** pull PDFs out of a read-only Zotero WebDAV folder into one plain folder per paper.
- **Extract:** page text and figure or table captions from synced PDFs.
- **Search:** local keyword matches with page citations.
- **Export:** structured findings from the papers for tools built on top *(planned)*.

## Requirements

- Python 3.9+ with SQLite FTS5 (standard library only for core `sync`; optional `pikepdf` enables embedded XMP/Info PDF metadata for Kavita).

### Optional embedded PDF metadata (`pikepdf`)

To embed clean XMP (`dc:title`, `calibre:series`, `dc:creator`, `dc:date`, and `dc:identifier` as `citekey:<key>` when available) and PDF Info (`/Title`, `/Author`) metadata into each synced copy so Kavita displays every paper with its real title instead of author-only truncated series names, install `pikepdf` in a venv under `~/reading/.venv`:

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
- **State file (`--state`):** defaults to `<dest>/../.grad_student/sync-state.json` (`~/reading/.grad_student/sync-state.json` for the default destination). Tracks each attachment key's `.prop` hash, output path, title, Better BibTeX `citekey`, raw zip filename bytes, and optional Zotero metadata.
- **Search database:** sync also updates `<dest>/../grad_student.db` with one row per primary PDF. Paths in SQLite are relative to the database directory. Use a separate parent directory for each library.
- **Better BibTeX citekeys (`--bib`):** defaults to `<dest>/../zotero_lib.bib` (`~/reading/zotero_lib.bib` for the default destination) when that file exists. Parses each entry's `file` field to map 8-character Zotero attachment keys (`storage/<KEY>/...`) to their Better BibTeX citekey, resolves duplicate aliases to whichever key has a citekey, stores `citekey` in `sync-state.json`, writes `dc:identifier` (`citekey:<key>`) into XMP when metadata is embedded, and reports paper citekey counts in the summary.
- **BibTeX export checks:** sync keeps prior citekeys and warns if the export is missing, incomplete, or has fewer than 80% as many entries with attachment keys as the last accepted export. When different citekeys refer to the same attachment key, sync keeps its previous citekey if available and counts the conflict in the summary. Attachment keys involved in conflicts appear in the warning log.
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

### Automatic `.bib` push from laptop (macOS LaunchAgent)

Zotero's Web API does not expose Better BibTeX citekeys unless they are pinned in `extra`, so `laptop/` provides a macOS LaunchAgent (`local.grad-student.bib-push`) that watches an auto-exported Better BibTeX `.bib` file and copies it atomically (`scp` to a hidden temp file, then `mv`) to the sync host whenever it changes (with an hourly `StartInterval` safety net).

Install or update it on the laptop (idempotent):

```sh
./laptop/install-laptop.sh \
  --bib /path/to/zotero_lib.bib \
  --remote agent@sync-host.local:/Users/agent/reading/zotero_lib.bib
```

- Installs the push script to `~/Library/Application Support/grad_student/push-bib.sh` and the plist to `~/Library/LaunchAgents/local.grad-student.bib-push.plist`.
- Reads the local `.bib` strictly read-only, logs to `~/Library/Logs/grad_student-bib-push.log`, and quietly exits to retry later if the sync host is unreachable.
- Requires an explicit `user@host:/absolute/path` destination ending in `/reading/zotero_lib.bib`. The path accepts letters, digits, slashes, underscores, hyphens, and single dots.
- Verify status with `launchctl print gui/$(id -u)/local.grad-student.bib-push` and check `tail -n 20 ~/Library/Logs/grad_student-bib-push.log`.

## Local keyword search

After syncing the library, install PyMuPDF in the reading venv and run the pipeline from the repository:

```sh
~/reading/.venv/bin/python -m pip install '.[extract]'
~/reading/.venv/bin/grad_student extract
~/reading/.venv/bin/grad_student index
~/reading/.venv/bin/grad_student check-db
~/reading/.venv/bin/grad_student search "sea ice" -n 10
```

These commands use `~/reading/grad_student.db` by default. Pass `--db PATH` for a library in another directory. Search requires all query terms and returns ranked passages with a PDF page number and a printed label when available. Add `--json` for structured results.

With the Zotero API configured, sync refreshes collection memberships. Copy [scope.example.toml](scope.example.toml) to `~/.config/grad_student/scope.toml` and edit the double-quoted collection paths there. An exclusion covers a full collection path and descendants. A paper stays in scope if at least one membership is outside the exclusions. Unfiled papers are included by default.

Search reports the number of papers in scope. Repeat `--collection PREFIX` to match any of the requested collections or their descendants within your scope. Use `--all` to ignore the private scope, including when selecting a collection excluded by default.

Run `extract` and `index` again after syncing new PDFs. Use `extract --force` to retry failures or rebuild all extracted pages. The basic extractor reads text already present in the PDF and can capture text captions. Scanned pages may have empty text. `check-db` reports extraction coverage and exits nonzero on interface violations. The [extraction interface](docs/EXTRACTION_INTERFACE.md) defines the tables for replacement extractors.

## Read and render PDF pages

```sh
grad_student pages example2026 3-5
grad_student page-image example2026 3 --quote "a phrase from the page" > page.png
```

Both commands accept a paper ID or a case-insensitive citekey and use 1-based
PDF page numbers. `pages` reads up to 10 extracted pages per call and includes
page labels when available. `page-image` renders the synced PDF at 110 DPI by
default and reduces resolution as needed to fit within 1 MB. It tries the whole
quote, then its first eight words, and reports a hit or miss on stderr. Use
`--json` for page metadata and a base64 PNG.

## MCP for Claude Desktop, Codex, and Antigravity

The laptop server runs over stdio and calls `grad_student` over SSH. It offers
`search`, `pages`, and `show_page` with citations such as `[@example2026, p. 3]`.
`show_page` returns a PNG image block and quote status. See the [app plan](docs/PLAN-app.md)
for the viewer milestones.

Install the Python CLI with the `extract` extra on the server that holds the
synced library. Verify its SSH host key and confirm the laptop can run the CLI
over noninteractive SSH. Install the laptop package with Node.js 22 or newer.

```sh
npm --prefix mcp ci
```

Set `GRAD_STUDENT_SSH_TARGET` to the server user and host. Set
`GRAD_STUDENT_REMOTE_CLI` to the absolute path of the executable if
`grad_student` is outside the server's noninteractive PATH.

For Codex, add this to `~/.codex/config.toml`. [Codex MCP documentation](https://developers.openai.com/codex/mcp)

```toml
[mcp_servers.grad-student]
command = "/absolute/path/to/node"
args = ["/absolute/path/to/grad_student/mcp/server.mjs"]

[mcp_servers.grad-student.env]
GRAD_STUDENT_SSH_TARGET = "server-user@library-host.example"
GRAD_STUDENT_REMOTE_CLI = "/absolute/path/to/venv/bin/grad_student"
```

For Antigravity (`agy`), merge this entry into the workspace's
`.agents/mcp_config.json`. Claude Desktop uses the same `mcpServers` shape
in its local configuration. [Antigravity MCP documentation](https://antigravity.google/docs/mcp/)

```json
{
  "mcpServers": {
    "grad-student": {
      "command": "/absolute/path/to/node",
      "args": ["/absolute/path/to/grad_student/mcp/server.mjs"],
      "env": {
        "GRAD_STUDENT_SSH_TARGET": "server-user@library-host.example",
        "GRAD_STUDENT_REMOTE_CLI": "/absolute/path/to/venv/bin/grad_student"
      }
    }
  }
}
```

## Running tests

```sh
python -m pip install '.[extract,metadata]' pytest
python -m pytest
npm --prefix mcp ci
npm --prefix mcp test
```

This repo never contains papers, extracted text, secrets, or personal library paths; those stay on the machine that runs it.
