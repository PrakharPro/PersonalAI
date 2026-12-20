---
name: Deep Debugger & Root-Cause Fixer
description: Systematic workflow for diagnosing crashes, failing tests, regressions, race conditions, and performance bugs before applying minimal targeted fixes
triggers: ["debug", "bug", "crash", "traceback", "exception", "failing test", "regression", "stack trace", "not working", "fix error", "root cause", "broken"]
---

# Deep Debugger & Root-Cause Fixer Playbook

Follow a strict reproduce -> isolate -> fix -> verify loop so fixes solve the root cause on the first pass instead of masking symptoms.

## 1. Reproduce & Capture Ground Truth
- Get the **exact** error message, stack trace, exit code, or failing test command.
- Read the failing code path end-to-end (caller -> callee -> return value / exception site) using targeted file reads and symbol/grep searches.
- Check recent git history (`git log -n 10 --oneline`, `git diff`) when debugging a regression.

## 2. Form & Narrow Hypotheses
- Separate **symptoms** (e.g., `TypeError: NoneType`, timeout, UI stale state) from **causes** (wrong kwarg name, unawaited coroutine, swallowed exception, missing cleanup in `finally:`, stale cache, boolean precedence bug).
- Test the cheapest discriminating hypothesis first:
  - Run the single failing test or a minimal reproducer command instead of the entire suite.
  - Check boundary values: `None`, empty list/dict, Windows paths (`\` vs `/`), async loop ownership, SQLite locking, subprocess stdio/env.
- For multi-file or stubborn bugs inside a git repo, launch `project_run(project=..., task=..., isolate_worktree=True)` (or `rsi_run` for Kiri's own codebase).

## 3. Apply a Minimal, Root-Cause Fix
- Fix the defect at its true owner module — avoid broad try/except swallowing or speculative workarounds.
- Keep diffs tightly scoped to the bug and its regression test.
- Clean up any temporary debug prints, scratch files, or probes before finishing.

## 4. Prove It Is Fixed
- Write or update a focused regression test covering the exact failure mode.
- Re-run the original reproducer AND the impacted module's test suite.
- Summarize in 3 concise bullets: **Root Cause**, **Fix**, **Verification**.
