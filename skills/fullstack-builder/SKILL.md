---
name: Full-Stack App Builder
description: Workflow for scaffolding, building, verifying, and shipping full-stack web apps, APIs, and multi-module features using project_run DAG execution and live verification
triggers: ["build app", "full-stack", "fullstack", "scaffold", "create website", "web app", "frontend and backend", "fastapi", "react", "vite", "next.js", "new project", "project_run"]
---

# Full-Stack App Builder Playbook

Use this playbook when building a new application, multi-file feature, or full-stack service in a user project directory.

## 1. Pick the Right Execution Mode
- **Small single-file tweak**: Handle directly with workspace file tools.
- **Multi-file feature or new app**: Use `project_run` with `mode="auto"` (full dev toolchain access: `npm`/`pnpm`/`bun`, `pytest`, `ruff`, `tsc`, `cargo`, `go`, `dotnet`, `git`).
- **Parallel independent workstreams** (e.g., backend API + frontend UI + test suite): Pass `tasks=[{id, task, depends_on}, ...]` to `project_run` on a git-initialized repo. Each task executes in its own isolated sibling git worktree and merges serially back into the active branch.

Example DAG:
```json
{
  "project": "C:/path/to/app",
  "mode": "auto",
  "tasks": [
    {"id": "schema", "task": "Design database schema, Pydantic models, and FastAPI CRUD routes in backend/."},
    {"id": "ui", "task": "Build React + TypeScript UI views and API client in frontend/.", "depends_on": ["schema"]},
    {"id": "tests", "task": "Add backend pytest and frontend typecheck/build smoke tests.", "depends_on": ["schema", "ui"]}
  ]
}
```

## 2. Clean Architecture Defaults
- **Inspect first**: Check existing manifests (`package.json`, `pyproject.toml`, `Cargo.toml`, `go.mod`, `.env.example`) before adding dependencies or inventing conventions.
- **Templates over secrets**: Create/update `.env.example` documenting required env vars; never hardcode API keys or secrets.
- **Real integrations**: Wire frontend state cleanly to backend endpoints with typed request/response schemas and clear error states — no fake placeholder data left behind unless explicitly requested.
- **Co-locate configs and scripts**: Ensure `dev`, `build`, and `test` commands work from the repo root or clearly documented subfolder.

## 3. End-to-End Verification Before Reporting Done
- `ProjectOrchestrator` auto-runs `ProjectVerifier` (`pytest`, `ruff`, `npm/pnpm/yarn/bun` scripts, `tsc --noEmit`, `cargo`, `go`, `dotnet`) and keeps the coding session warm for up to 2 self-repair turns if checks fail.
- Always confirm:
  1. Changed files list matches the user's goal (`project_inspect(action="inspect_run", run_id=...)`).
  2. Backend tests / imports pass and frontend builds with zero TypeScript errors.
  3. Provide the exact command(s) to launch the app locally.
