# Plan: search, `top` and `ask`

Draft 2026-12-18 by Grad Student (Orca bot, Opus 5.5). Phase A is approved.

## Goal

- Ask a question about the papers from Claude, Codex or agy, on the owner's normal subscriptions (no paid API), and get an answer with a page citation for every claim.
- "Which papers…" questions get a fast, local, non-agentic answer.

## Decisions so far

- **The owner builds the extractor.** It writes the tables in [EXTRACTION_INTERFACE.md](EXTRACTION_INTERFACE.md). Until it's ready, a basic stand-in extractor fills them.
- **The CLI never calls an LLM.** The retrieval steps (search, embeddings, reranking) all run locally on the Mac mini. LLM work happens in the agent that follows the `ask` skill.
- **Search is hybrid:** keyword search plus meaning search, merged, then reranked by a small local model.

## How a question flows

```
Q ──► [agent] 0. rewrite: kind + 2–4 phrasings + one "a matching passage would say…" sentence
        │
        ▼
     [CLI, local] 1. retrieve
        keyword search (FTS5)  ┐
        meaning search (embeddings) ┴─► fuse (RRF) ─► rerank top 50 passages ─► roll up to papers
        │
        ├─ kind = find   ──► stop: top n papers, best passage + page each
        ├─ kind = answer ──► [agent] 2. read top passages (+ neighbours, abstract) of top n ─► 3. answer table
        └─ kind = survey ──► every paper above a relevance threshold ─► fan out to cheap workers ─► merge tables
        │
        ▼
     [CLI] 4. check-quotes: every quoted span must appear on its cited page; mismatches flagged
```

- **The three kinds of question:**
  - *find* means "which papers talk about X" (top n).
  - *answer* means "what does the literature say about X" (read the top n).
  - *survey* means "for each paper, what is X" (all relevant papers, no cutoff).
- **The rewrite is printed** with every answer, so a misread question is visible.

## Pieces

### Database and indexing (CLI)

- **`papers` table:** the sync writes it, as the interface says. Today it keeps records in a JSON state file.
- **Passages:** split each page into overlapping passages of about 250 words, never crossing pages. Store them in `passages(passage_id, paper_id, page, ordinal, kind, text)`. Figure captions become their own passages.
- **Keyword index:** FTS5 over passages and captions, ranked with BM25.
- **Meaning index:**
  - A local embedding model runs once per passage when a paper is (re)extracted. Candidates are `BAAI/bge-small-en-v1.5` or `nomic-embed-text-v1.5`, through `fastembed` (ONNX, so no PyTorch).
  - Vectors are stored in SQLite as blobs.
  - At about 106 papers, roughly 10–20k passages, a numpy brute-force search takes milliseconds, so no vector database is needed.
- **Reranker:** a local cross-encoder through `fastembed`. Candidates are `BAAI/bge-reranker-base`, `jina-reranker-v1-turbo-en`, or `ms-marco-MiniLM-L-6-v2` as the fastest.
  - The candidates get compared on the test set (below).
  - Target: 50 passages reranked in under a second on the mini.
- **Rolling passages up to papers:** a paper's score is its best passage plus a small bonus for its second- and third-best. One lucky sentence shouldn't beat a paper that is actually about the topic.
- **Python on the mini** is 3.9. If `fastembed` needs newer, the venv uses a newer Python (from `uv`). The worker checks this first.

### Commands

- `grad_student index`: chunk, embed and update the indexes for new or changed papers. The pipeline runs it after the extractor.
- `grad_student search "<words>"`: keyword search only, for quick lookups.
- `grad_student retrieve --query "…" [--query "…"] [--hypothesis "…"] [-n 5 | --threshold 0.3] [--json]`: hybrid search plus rerank.
  - It returns papers (paper_id, citekey, title, year, score) and their best passages (page, text, score), plus each passage's neighbouring paragraphs and the abstract when asked.
- `grad_student top "<question>" -n 5`: `retrieve` with the question used as both query and hypothesis, for asking straight from a terminal with no agent.
- `grad_student pages <paper_id|citekey> <page>[-<page>]`: page text, for deep reads.
- `grad_student check-quotes <answer.json>`: checks every quote against its cited page and reports exact, fuzzy or missing matches.
- `grad_student check-db`: validates the extraction interface.

### Using it from the laptop

- The database lives on the mini. A tiny `gs` wrapper on the laptop runs `ssh <server-user>@<host> grad_student …`, so agents on the laptop call `gs retrieve …`.
- That works for Claude Code, Codex and agy alike.

### The `ask` skill

- Lives in the repo at `skills/grad-student-ask/SKILL.md`. Linked into Claude Code, Codex and Antigravity on the laptop. I write it (it's instructions, not code), and a worker wires it up.
- **Steps:**
  1. Rewrite the question and print the rewrite.
  2. Call `gs retrieve` with the phrasings and the hypothesis.
  3. *find*: show the papers and stop.
  4. *answer*: read the returned passages. Fetch whole pages with `gs pages` only when a passage is cut off. Pass `--deep` to read whole papers.
  5. *survey*: list every paper above the threshold, then hand batches of about 10 papers to Gemini or Codex workers. Each returns a paper → answer → page → quote table, and the agent merges them.
  6. Answer as a table (citekey, answer, page, quote). Run `gs check-quotes`, and mark or drop anything that fails.
- **Citations** use Pandoc format, `[@citekey, p. 4]`, so answers paste straight into Obsidian.

### Test set (the owner, about 20 minutes)

- 10 real questions, each with the papers that should come back, plus 2–3 survey questions where she knows the full list.
- Saved privately on the mini (`~/reading/eval/questions.yaml`), never in the public repo.
- `grad_student eval` reports, for each method (keyword, meaning, hybrid, hybrid + rerank):
  - **recall@5:** how many of the expected papers appear in the top 5.
  - **recall@20:** the same for the top 20.
- This is what decides the models and settings.

## Phases

| # | Phase | Builder → reviewer | Estimate | Victory |
|---|---|---|---|---|
| A | Database, `papers` table from sync, stand-in extractor, `check-db`, passages, keyword `search` | Gemini neon → Codex luna | 2–3 h | All 106 papers extracted by the stand-in. `check-db` passes. `search "sea ice"` returns page-cited snippets in under 100 ms. Sync and WebDAV are unchanged. |
| B | Embeddings, hybrid fusion, reranker, `retrieve`, `top`, `eval` | Codex sol (high) → Gemini neon | 3–4 h | On the owner's test set, hybrid + rerank beats keyword alone on recall@5. `top` answers in under 2 s on the mini. Indexing all papers takes under 10 minutes. |
| C | `ask` skill, `gs` wrapper, `check-quotes`, survey fan-out instructions | Grad Student writes the skill. Gemini neon wires up the wrapper and `check-quotes` → Codex luna review. | 2 h | From Claude Code on the laptop, the sea-ice instruments question returns a table where every quote passes `check-quotes`. A *find* question stops at the paper list. A survey question covers every expected paper in the test set. |
| D | The pipeline runs automatically: Zotero sync → extract → index | Codex sol → Gemini neon | 1–2 h | A PDF added in Zotero is searchable within 2 minutes, with no manual steps. |

- B can start once A is merged. the owner's test set is needed before B's victory check.
- D waits until the owner's extractor is ready, or uses the stand-in until then.

## Risks

- **Recall on rare terms:** if neither search finds a paper, the reranker can't rescue it. The test set shows this. The fix is more phrasings in step 0 or a lower fusion cutoff.
- **Scanned PDFs** with no text don't show up until OCR exists. `check-db` counts empty pages.
- **Subscription limits:** survey questions over many papers fan out to workers and use quota. The skill states the paper count first and asks before going over about 30 papers.
- **The mini is offline:** `gs` fails clearly. There's no offline copy on the laptop for now.

## What I need from the owner

The owner supplies the test set before phase B is judged.
