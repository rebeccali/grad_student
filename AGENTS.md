# AGENTS.md

Rules for coding agents working in `grad_student`.

1. **Never write to the Zotero WebDAV source.** Treat the WebDAV folder as strictly read-only: never create, modify, touch, rename, or delete any file or directory under it. Always run syncs as an account with read-only permissions on the source, and keep the startup writability refusal check intact.
2. **Keep runtime dependencies at zero for `sync`.** The sync package targets Python 3.9+ standard library only so it runs directly on macOS system `python3`. Third-party tools like `pytest` are for tests/dev only.
3. **Stay out of `~/Library/`.** macOS APFS is case-insensitive, so `~/library` resolves to `~/Library`. Keep synced papers in `~/reading/papers/` and state in `~/reading/.grad_student/`.
4. **Never commit library content or personal data.** This repository is public. Never commit PDFs, extracted text, real Zotero filenames, personal filesystem paths, or API keys. All test fixtures must be invented.
5. **Preserve safe deletion boundaries.** Any cleanup logic must only delete tracked outputs strictly inside `--dest` (no symlink escapes, no `..` traversal, never removing `--dest` itself).
6. **Ship changes via PRs on a feature branch.** Never push straight to `main`, use `5642373+rebeccali@users.noreply.github.com` for commits, and sign PRs with the agent/model and orchestrator info.
