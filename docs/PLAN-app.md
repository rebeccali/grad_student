# Plan: grad_student as an MCP server with a viewer

App milestones first drafted on 2026-12-18.

## Goal

- Ask questions about the papers from Claude Desktop on the Pro plan. Claude Desktop's chats are the threads.
- grad_student's tools show an inline viewer: the answer table, and the cited page with the quote highlighted.
- The same server works from Codex, agy and any other MCP client, so public users can use their own subscription, API key or local model.

## Shape

```
Claude Desktop (laptop) ──stdio──► grad-student-mcp (laptop, thin) ──ssh──► grad_student <cmd> --json (Mac mini)
        ▲                                   │
        └──── MCP Apps viewer (HTML) ◄──────┘  page images rendered on the Mac mini
```

- **The MCP server runs on the laptop and stays thin.** Each tool uses SSH to run `grad_student … --json` as the server user on the Mac mini. The Mac mini stays on Python 3.9. The laptop uses the Node MCP SDK from M0 so M2 can build on the same SDK.
- **The CLI stays the source of truth.** The server adds no logic beyond formatting and the viewer.
- **No LLM in the server.** The agent in the chat does all the thinking, following the `ask` steps.

## Tools

| Tool | Wraps | Viewer |
|---|---|---|
| `search(words, n, collection?, all?)` | `grad_student search` (phase A) | result list |
| `retrieve(queries, hypothesis, n \| threshold)` | `grad_student retrieve` (phase B) | papers with their best passages |
| `pages(paper, from, to)` | `grad_student pages` | page text |
| `show_page(paper, page, quote?)` | new `grad_student page-image` (PyMuPDF renders a PNG, with a box around the quote if found) | the page image |
| `check_quotes(answer)` | `grad_student check-quotes` (phase C) | the answer table, each quote marked exact, fuzzy or missing; clicking one opens `show_page` |

- **The `ask` steps** ship as an MCP prompt (`/ask` in clients that show prompts). The same text goes into a Claude Project's instructions for Claude Desktop.
- **Citations** stay Pandoc `[@citekey, p. 4]`, so answers paste into Obsidian.

## Steps

| # | Step | Agent | Estimate | Done when |
|---|---|---|---|---|
| M0 | Spike: a hello-world MCP App, launched over ssh, in Claude Desktop on Pro; then the same server from Codex and agy | light worker (Gemini hydrogen or Codex luna) | 30 min | Completed. The card and its button worked on Claude Desktop Pro. Codex and agy received text. |
| M1 | MCP server with `search`, `pages` and `show_page`, with plain text and an image from `show_page` | Codex sol | 1–2 h | From Claude Desktop, "find papers on sea ice" calls `search` and answers with page citations. `show_page` returns the image. |

| M2 | Viewer: one HTML MCP App with the result list, the answer table and the page image | Gemini neon (UI), after static mockup approval | 2–3 h | Clicking a citation in the table shows the page with the quote boxed. |
| M3 | Add `retrieve` and `check_quotes` as phases B and C land; ship the `ask` prompt | follows phases B and C | 1 h | The phase C victory test passes from Claude Desktop. |

- **Routing:** Use these tools only when Rebecca asks about her own paper library, including "my library," "my papers," "in Zotero," "using my paper library," "grad student," or a paper she has.
- If she specifies the web, online, or the internet, do not use these tools; if unclear, ask whether to search her library, the web, or both.
- Claude Desktop's own web search covers the web side.

- M0 and M1 can start once phase A (PR #4) is merged. M1 replaces phase C's `gs` wrapper.
- Every step is a separate PR, reviewed by the other model family.

## Not now

- A custom app or a page of our own. Claude Desktop is the app until it falls short.
- Bring-your-own-key backends. Public users bring their own MCP client instead.
- Running the server on the Mac mini over the network. Ssh is enough for one user.

## Risks

- **MCP Apps support on Pro, or in Codex and agy, may be missing or partial.** M0 checks this first. The fallback is plain text plus `show_page` images, with display support determined by the client.
- **An ssh round-trip per tool call** adds about 50–100 ms. That's fine at this scale.
- **The Mac mini is offline:** tools fail with a clear message.
