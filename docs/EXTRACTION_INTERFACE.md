# Extraction interface (draft v1)

This is the contract between the **extractor** (the owner builds it) and the rest of `grad_student`: search, reranking, the `ask` skill and exports. If the extractor writes these tables as described, everything else works without knowing how it extracts.

## Where things live (on the Mac mini, under the server user)

| What | Path | Written by |
|---|---|---|
| Database | `~/reading/grad_student.db` (SQLite, WAL mode) | sync, extractor, search |
| PDFs (input) | `~/reading/papers/<Title>/<Title>.pdf` | sync |
| Figure images | `~/reading/figures/<paper_id>/<figure_id>.png` | extractor |

- Paths stored in the database are relative to `~/reading/`, so the database can move along with the folder.
- Schema version: `PRAGMA user_version = 1`. A breaking change bumps it.

## Who owns which table

| Table | Owner | Others |
|---|---|---|
| `papers`, `paper_collections` | sync | read only |
| `extraction_runs`, `pages`, `figures` | extractor | read only |
| `passages`, `passages_fts`, `index_runs`, plus later search indexes | search | read only |

- Each tool writes only its own tables. Search rebuilds its index from `pages` and `figures.caption`, so the extractor never touches it.

## `papers` (written by sync)

| Column | Type | Notes |
|---|---|---|
| `paper_id` | TEXT PK | Zotero attachment key, e.g. `ABCD1234`. The stable ID everywhere. |
| `citekey` | TEXT NULL | Better BibTeX citekey, if known |
| `title` | TEXT | |
| `authors` | TEXT | JSON list of `"Last, First"` strings |
| `year` | INTEGER NULL | |
| `doi` | TEXT NULL | |
| `pdf_path` | TEXT | relative to `~/reading/` |
| `pdf_sha256` | TEXT | hash of the copy at `pdf_path`. It changes when the file or its embedded metadata changes. |
| `updated_at` | TEXT | ISO 8601 UTC |

- Duplicate PDFs collapsed by sync appear once, under their primary `paper_id`.
- A paper removed from Zotero is deleted from `papers`. Extractor rows for it cascade away (foreign keys, `ON DELETE CASCADE`).

## `paper_collections` (written by sync)

| Column | Type | Notes |
|---|---|---|
| `paper_id` | TEXT, FK → papers | Deleted with the paper (`ON DELETE CASCADE`) |
| `collection_key` | TEXT | Zotero collection key |
| `collection_path` | TEXT | Full collection name, such as `Parent/Child` |
| PK | (`paper_id`, `collection_key`) | |

- Sync uses the parent item's collections for child attachments and refreshes them with the Zotero API even when the PDF is unchanged.

## What the extractor must do

1. **Pick work.** Choose papers where there's no `extraction_runs` row, or where the row's `pdf_sha256`, `extractor`, or `extractor_version` differs from now:

   ```sql
   SELECT p.paper_id, p.pdf_path, p.pdf_sha256
   FROM papers p LEFT JOIN extraction_runs r ON r.paper_id = p.paper_id
   WHERE r.paper_id IS NULL OR r.pdf_sha256 != p.pdf_sha256
      OR r.extractor != :extractor OR r.extractor_version != :version;
   ```

2. **Extract outside any transaction.** Read the PDF and write the figure images to a temp folder first.
3. **Write each paper in one short transaction.**
   - Delete that paper's old `pages` and `figures`.
   - Insert the new rows.
   - Upsert `extraction_runs`.
   - Move the new figure folder into place, and remove the old one.

   Readers never see half a paper. Keep each transaction under a second.
4. **Failures:** write an `extraction_runs` row with `status = 'failed'` and the error, and keep any previous good rows. Never crash the whole run on one bad PDF.
5. **Never modify the PDF**, the Zotero WebDAV folder, or another tool's tables.

## `extraction_runs`

| Column | Type | Notes |
|---|---|---|
| `paper_id` | TEXT PK, FK → papers | |
| `pdf_sha256` | TEXT | the hash that was extracted |
| `extractor` | TEXT | name, e.g. `pymupdf-basic` |
| `extractor_version` | TEXT | bump it to force re-extraction |
| `status` | TEXT | `ok`, `partial` (some pages failed) or `failed` |
| `error` | TEXT NULL | short message. No document text. |
| `page_count` | INTEGER | pages in the PDF |
| `started_at`, `finished_at` | TEXT | ISO 8601 UTC |

## `pages`

| Column | Type | Notes |
|---|---|---|
| `paper_id` | TEXT, FK → papers | |
| `page` | INTEGER | 1-based PDF page index (what a PDF viewer jumps to) |
| `label` | TEXT NULL | printed page label if the PDF has one, e.g. `S3` or `1024` |
| `text` | TEXT | the page's text in reading order, UTF-8 NFC. Empty string if the page has no text. |
| `ocr` | INTEGER | 1 if the text came from OCR, else 0 |
| PK | (`paper_id`, `page`) | |

**Text rules** (what search and quotes rely on):
- Reading order: two-column layouts read column by column.
- Join words hyphenated across a line break when sure (`thick-\nness` becomes `thickness`). Otherwise keep the line break.
- Paragraphs are separated by a blank line (`\n\n`). Within a paragraph, line breaks are fine.
- Running headers, footers and page numbers: remove them if you can detect them. Leaving them in is acceptable.
- Equations: any readable text form is fine. LaTeX is a bonus.
- Don't put figure captions in `text` when they're also in `figures`. Search indexes captions separately.

## `figures`

| Column | Type | Notes |
|---|---|---|
| `figure_id` | TEXT PK | `<paper_id>-p<page>-<n>`, n = 1, 2, … in reading order on that page |
| `paper_id` | TEXT, FK → papers | |
| `page` | INTEGER | 1-based |
| `kind` | TEXT | `figure` or `table` |
| `label` | TEXT NULL | as printed, e.g. `Figure 3` or `Table S2` |
| `caption` | TEXT NULL | full caption text |
| `image_path` | TEXT NULL | relative to `~/reading/`, a PNG. NULL for a table extracted only as text. |
| `bbox` | TEXT NULL | JSON `[x0, y0, x1, y1]` in PDF points, origin top-left |
| `table_text` | TEXT NULL | for tables: the content as Markdown or TSV, if extracted |

- Subfigures (a, b, c) stay one figure unless they have separate captions.

## Optional (search uses these if present, but they're not required)

- `sections(paper_id, ordinal, page, level, heading)`: headings with their page, so search results can say "Methods, p. 4".
- `references(paper_id, ordinal, raw, doi)`: the reference list, for a later citation graph.

## How to check an extractor

- `grad_student check-db` (to be built with search) validates:
  - the tables, columns and keys above;
  - that every `figures.image_path` exists;
  - that each `ok` paper has exactly `page_count` pages;
  - that text is valid UTF-8 NFC.
- A stand-in extractor (`pymupdf-basic`) ships with search, so search and `ask` can be built and tested before the real extractor exists. The real extractor replaces it by writing the same tables with a different `extractor` name. The stand-in leaves rows owned by a different extractor in place unless run with `--force`.

## Open questions

- **Scanned papers:** OCR inside the extractor, or a separate pass that fills in pages with empty text?
- **Units in text:** should the extractor normalize symbols (`°`, `µ`, `W m⁻²`), or keep them exactly as printed?
- **Figure images:** is PNG at the PDF's native resolution enough, or should it render at a fixed DPI (for example 200)?
