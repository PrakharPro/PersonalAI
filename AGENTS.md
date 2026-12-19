---
description: Mandatory post-change git commit and push workflow for every chat in Personal AI.
---

# Personal AI — Workspace Agent Rules

## Mandatory Post-Change Git Commit & Push

Whenever you complete code, configuration, documentation, or test changes on the `main` branch in this repository and your verification checks pass:

1. **Stage only the files belonging to your task** (prefer explicit `git add <paths...>` whenever unrelated uncommitted edits exist in the working tree).
2. **Commit** with a concise, descriptive conventional commit message (e.g., `feat: ...`, `fix: ...`, `chore: ...`).
3. **Push immediately** to `origin/main` via `git push origin main` before ending your response.

### Why this is required
- Keeps GitHub (`origin/main`) in sync with every completed change.
- Keeps the local `main` working tree clean so Kiri's autonomous RSI engine never stalls on `[DIRTY_WORKING_TREE]` during auto-merge.

### Safety Boundaries (When NOT to commit or push)
- **RSI worktrees / branches:** NEVER run `git push` when operating inside `.rsi_worktrees/` or on any `rsi/*` branch — the RSI deployer manages its own local merges and watchdog rollbacks.
- **Secrets & runtime data:** NEVER stage or commit `.env`, `.env.*`, credentials, or runtime files under `data/` (databases, logs, `data/rsi_backlog.md`, backups, etc.).
- **Unrelated edits:** NEVER sweep unrelated uncommitted edits from other sessions into your commit; stage only your task's files.
- **Broken changes or force-pushes:** NEVER commit/push failing or unverified changes, and NEVER run `git push --force`.
- **Explicit user override:** If the user explicitly asks not to commit or push, follow the user's instruction.
