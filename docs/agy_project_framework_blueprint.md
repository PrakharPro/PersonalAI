# `agy` CLI Project-Execution Framework — Full Analysis & Engineering Blueprint

**Document Status:** Read-Only Analysis & Implementation Specification (no existing project source or configuration files modified)  
**Target Repository:** `c:\Users\hp\Downloads\Personal AI`  
**Verified `agy` CLI Baseline:** `C:\Users\hp\AppData\Local\agy\bin\agy.exe` (`v1.5.30`, Windows Build `26300`)

---

# Part I — Root-Cause Analysis: Why `Personal AI` Cannot Create Folders or Work on Projects Today

`Personal AI` already includes a working `agy` CLI streaming driver (`core/rsi/agy_session.py`, `AgyStreamSession`, L257–607) and an async background runner (`core/rsi/orchestrator.py`, `RSIOrchestrator`, L737–844). However, that stack is hard-wired exclusively to self-upgrades of the companion's own git repository (`PROJECT_ROOT` worktrees under `../.rsi_worktrees`).

Across **both** the `Personal AI` Python host and the installed `agy` CLI (`1.5.30`), two independent sets of permission gates currently block creating folders or working on arbitrary system projects.

## A. `Personal AI` Host Permission & Architecture Gates

1. **Capability Absence (Zero `mkdir` / Write / External `agy` Tools):**
   - Registered LLM tools in `main.py` (L236–247) span `builtins.py`, `dev_tools.py`, `dev_runner.py`, `worker.py`, `rsi_tools.py`, `pc_awareness.py`, and dynamic `MCPClientManager` tools (`[mcp] servers = []` in `plugins.toml:249`).
   - All filesystem tools (`dev_read_file_slice`, `dev_search_code`, `dev_git_status_diff`, `dev_git_log`, `dev_tail_logs`, `pc_list_dir`, `pc_find_files`, `pc_read_text_slice`) are strictly `ToolTier.READ_ONLY`.
   - None of the 24 EventBus plugins under `plugins/{senses,rules,reactions}/` registers LLM tools or writes user files.
2. **Workspace Jail (`core/tools/workspace.py`, `WorkspaceManager`, L158–377):**
   - `[agent.workspaces]` (`plugins.toml:189–192`) only allowlists `desktop_friend = "."` (the companion repository itself).
   - `resolve_safe_path()` (L282–377) rejects NUL bytes, UNC paths, absolute paths/drive letters (L303–307), NTFS alternate data streams `:`, `..` traversal, `_SENSITIVE_NAME_PATTERNS` (`.env*`, `*.key`, `*secret*`, `*token*`, `id_rsa*`), and symlink/junction escapes, and defaults to `must_exist=True`.
3. **PC Roots Jail (`core/tools/pc_awareness.py`, `PCJail`, L201–266):**
   - `[agent.pc_roots]` (`plugins.toml:194–197`) is empty by default (*"PC filesystem access is disabled by default"*), pinned empty by `tests/test_v2_pc_awareness.py:538–541`, and read-only even when configured.
   - `_check_resolved_pc_root` (L118–167) blocks drive roots, the entire user home directory, `AppData`, `.ssh/.aws/.git`, and `Windows` / `Program Files`.
4. **Fixed-Preset Command Runner (`core/tools/dev_runner.py`, L27–144):**
   - `dev_run_check` executes fixed argv presets only (`pytest`, `python_syntax`, `git_diff_stat`, plus `[agent.dev_checks.*]`), enforces `ALLOWED_EXECUTABLES` (excludes `agy`, `mkdir`, `npm`, `node`, `pip`), bans shells (`_FORBIDDEN_SHELL_EXECS`: `cmd`, `powershell`, `pwsh`, `bash`, `sh`, `wsl`), runs with `shell=False`, and clamps timeouts to `1–60 s`.
5. **`AgyStreamSession` Pre-Existing `cwd` Requirement (`core/rsi/agy_session.py:314`):**
   - `AgyStreamSession.start()` validates `cwd.is_dir()` before spawning `agy.exe`, forbids `-p`, `--print`, and `--dangerously-skip-permissions` (`_FORBIDDEN_FLAGS`, L25), and hardcodes `--mode=auto`.
6. **Tier, Taint, Synchronous Turn Budget & Text-Only Approval UX:**
   - `ToolRegistry.execute` (`core/tools/registry.py:353–435`) denies `APPROVAL_REQUIRED` calls unless resumed via `PendingApproval` (`core/tools/approval.py:89–117`, 90 s TTL, single pending slot, typed chat text `'approve'`/`'deny'` only — zero GUI approval cards exist in `ui/` today).
   - `session_tainted` latches whenever `untrusted_output=True` tools (`screen_peek`, MCP) run, hiding/blocking all `mutating=True` tools for the remainder of the turn (`core/brain.py:2975, 3448–3450`).
   - There is no background wrapper inside `ToolRegistry.execute`; running a multi-minute `agy` task synchronously inside a tool handler would stall the single `_active_task` chat turn (`chat_timeout_s = 120` in `plugins.toml:154`).
7. **Self-Model & Hallucination Guardrails:**
   - `core/self_model.py` (L158–206) and `core/brain.py` (L155–160) instruct the LLM that `dev_*` tools are inspection-only and the background worker is read-only, while `plugins/rules/brain_chat.py:_claims_unbacked_mutation` (L354, L2701–2709) rewrites unbacked claims of changes.

---

## B. `agy` CLI (`1.5.30`) Capabilities & Permission Audit on This System

### 1. Installed Binaries & `PATH` Findings
| Binary Path | Version | System Finding |
|---|---|---|
| `C:\Users\hp\AppData\Local\agy\bin\agy.exe` | **1.5.30** | Configured in `[rsi] agy_binary` (`plugins.toml:237`). Present in User registry `PATH`, **missing from non-refreshed process `PATH`** (`agy` -> `CommandNotFoundException` unless invoked by absolute path). |
| `C:\Users\hp\.gemini\bin\agy.exe` | **1.5.9** | Older binary lacking `-r`/`--resume` and the headless `--mode` fix (*"Fixed `--mode` being ignored in headless `-p` runs"*). **Must never be auto-selected; enforce `>= 1.5.30`.** |

### 2. Relevant `agy` 1.5.30 Flags & Programmatic Transports
- **Multi-turn NDJSON streaming (already used by `AgyStreamSession`):**
  `--input-format stream-json --output-format stream-json --mode <accept-edits|auto|plan> --disable-slash-commands [--model <m>] [--conversation|-r|--resume <id>] [--add-dir <dir>]... [--settings <json-or-filepath>] [--log-file <path>]`
- **Interactive Agent Client Protocol (ACP) over stdio JSON-RPC 2.0:**
  `agy acp --stdio [--add-dir <dir>] [--sandbox] [--disable-telemetry]` — supports mid-run `session/request_permission` callbacks (with `_meta.antigravity.autoReview`) so the host UI can approve/reject individual tool calls interactively.
- **Workspace boundary:** `agy` has **no `--cwd` flag**. Its workspace is strictly the spawned process `CWD` plus any `--add-dir` directories (`cli.log`: `workspaceDirs=[<cwd>]`).
- **Why not local HTTP `ConversationService` or `google-antigravity` Python SDK?**
  - `ConversationService` requires ephemeral `ANTIGRAVITY_LS_ADDRESS` + `x-antigravity-csrf-token` injected only into Antigravity-spawned terminals (not external apps).
  - `google-antigravity` Python SDK is not installed in `.venv` (and also defaults to read-only unless `CapabilitiesConfig()` is passed).

### 3. Why Automated `agy` Runs Cannot Create Folders or Write Outside `CWD` by Default
1. **Headless Soft-Deny (`printmode.go` / `streaminput.go`):**
   - `~/.gemini/antigravity-cli/settings.json` is `{}` on this machine, so `agy` defaults to `toolPermission=request-review`.
   - In `-p` and `--input-format stream-json` headless runs, any tool call requiring review (file writes under `request-review`, non-allowlisted commands like `mkdir`/`New-Item`, or writes to a non-existent/non-workspace target path) is **silently soft-denied**:
     `Print mode: soft-denying tool confirmation %q at step %d`
   - Thus, **the Python host must create new project directories itself** (inside an approved `[projects.roots]` parent folder after user approval) and then launch `agy.exe` with `cwd=<project_dir>`.
2. **Inherited Global Grants Risk (`~/.gemini/config/config.json`):**
   - `cli.log` confirms `agy` loads 15 global `allow` grants from `~/.gemini/config/config.json` (`userSettings.globalPermissionGrants`), including **`command(Remove-Item)`**, **`command(Move-Item)`**, **`command(npx)`**, **`command(npm install)`**, **`execute_url()`**, and **`read_file(C:\Users\hp\AppData\Roaming)`**.
   - Every `agy` session spawned by `Personal AI` must pass an ephemeral `--settings <agy_settings.json>` (*"Settings for this session only, never saved"*) with explicit `permissions.deny` overrides and `"allowNonWorkspaceAccess": false`.
3. **`1.5.30` `--mode=auto` Outside-Workspace Caveat:**
   - Embedded `1.5.30` changelog notes Auto mode was updated *"to allow creating or editing files outside the workspace without asking when the file is inside a version-controlled repository … or when the change only adds new content."*
   - Consequently, `--mode=accept-edits` (strictly workspace-scoped file edits + explicit command allowlist) is the safe default, while `--mode=auto` stays disabled (`allow_auto_mode = false`) until live `%TEMP%` containment check **V8** passes.

---

# Part II — Complete Verified Engineering Blueprint

## 0. Goals, non-goals and invariants

**Goals**
1. The user can ask the companion to create a new project folder. The folder may only be created under a root the user configured, and only after explicit approval.
2. The companion can hand coding tasks for that folder to the official `agy` CLI. The run happens in the background, shows live progress, can be cancelled, and is recorded in an auditable ledger.
3. agy's permissions are tightened per session so that dangerous global grants don't apply.

**Non-goals**
- No arbitrary shell tool.
- No write access to `[agent.pc_roots]`, which stays read-only and empty.
- No LLM-editable config.
- The RSI self-repo flow does not change.

**Invariants. Each of these is a test or a hard check:**

| # | Invariant | Where it is enforced |
|---|---|---|
| I1 | `[agent.pc_roots]` stays `{}` and MCP servers stay `[]` | `tests/test_v2_pc_awareness.py:538,541`, `tests/test_phase7a_agent_mcp.py:760` |
| I2 | The default output of `build_agy_stream_args()` is unchanged, byte for byte | `tests/test_rsi_engine.py:139-151` |
| I3 | `-p`, `--print` and `--dangerously-skip-permissions` are never emitted | `_FORBIDDEN_FLAGS` (`core/rsi/agy_session.py:25`), `tests/fake_agy.py:43-47` |
| I4 | `schema_version` stays `'3'`. New tables are added idempotently with `CREATE TABLE IF NOT EXISTS` | ~10 tests, e.g. `tests/test_activity_log.py:130`, `tests/test_memory.py:1273` |
| I5 | The activity-log CHECK constraints are untouched. Logging reuses `tool_call` / `tool_denied` / `background_job_completed` with `user_chat` or `system` | `core/memory.py:58-94,1096-1116` |
| I6 | No LLM tool can add, edit or remove a project root | No such tool exists; roots are read from `plugins.toml` only |
| I7 | A project path never overlaps the Personal AI repo or the RSI worktrees | `ProjectJail` (§2.3) |
| I8 | Project create/run/continue tools (`mutating=True`) are blocked on tainted turns and in worker scope; defensive `project_cancel_run` (`SAFE_WRITE`, `mutating=False`, `worker_allowed=False`) stays callable after `project_inspect_run` (`untrusted_output=True`) while remaining excluded from worker scope | `registry.execute` L385/L398, `is_worker_eligible` L258-264 |
| I9 | Long agy work never blocks the chat turn: tools return a `run_id` right away | `ProjectOrchestrator.start_run` (§5) |

---

## 1. Transport decision: `AgyStreamSession` stream-json or `agy acp`

### 1.1 Comparison

| Criterion | **A. Generalized `AgyStreamSession`** (`--input-format stream-json --output-format stream-json`) | **B. `agy acp --stdio`** (Agent Client Protocol, JSON-RPC) |
|---|---|---|
| Code that already exists | Production driver at `core/rsi/agy_session.py:257-607`: auth preflight L127-178, NDJSON turn loop L355-530, timeout L401-411, quota exit 3 (L22), graceful close L545-600, conversation resume L432-468, `tests/fake_agy.py` harness | None. Needs a new JSON-RPC client, ACP handshake and a new fake |
| Mid-run permission prompts | **None.** stream-json is headless print-mode, so every "ask" is soft-denied ([bin] `Print mode: soft-denying tool confirmation`; cli.log shows `printmode.go`/`streaminput.go` for this input mode) | **Yes.** `session/request_permission` (with `_meta.antigravity.autoReview` in auto/accept-edits, [bin]) round-trips to the host, which can show its own approval card |
| Permission model | Static. Decided before launch: `--mode` + `--settings` allow/ask/deny + workspace = cwd + `--add-dir` | The same static layer, plus interactive per-tool approval |
| Determinism and testability | High. Fully covered by `fake_agy.py` scenarios | Medium. Round-trip behaviour on agy is **untested** (report §3.5 and §6.4) |
| Effort and risk | Small, backward-compatible kwargs on a known-good class | Medium-to-large; protocol details need a spike |
| Progress events | `step_update` NDJSON, already parsed (L443-463); needs a live `on_step` hook | `session/update` notifications |
| Changing mode on resume | `--conversation <id>` + `--mode` override ([bin] "`--mode` overrides a resumed conversation's saved mode") | `session/load` (if supported) |

### 1.2 Decision: two phases
- **Phase A (ship first).** Reuse a generalized `AgyStreamSession`. Safety comes from the host deciding everything before launch:
  1. Host-side approval in Personal AI's own UI.
  2. The host creates the project folder.
  3. `cwd=<project_dir>`.
  4. An ephemeral `--settings` file with deny rules.
  5. A per-task `--mode`: `plan`, `accept-edits`, or opt-in `auto`.

  Soft-denied asks are detected (§3.5) and reported to the user. They are never silently treated as success.
- **Phase B (optional, behind a flag).** Add an `AgyAcpSession` with the same public interface: `start()`, `send_turn(content, *, timeout_s, on_step, on_permission)`, `close(force)`. It bridges `session/request_permission` to the same approval-card UI (§5.6). It is selected by `[projects] transport = "acp"`, and only after spike V5 (§7.4) passes on agy 1.5.30.

### 1.3 Phase B ACP bridge (spec; untested against agy)
- Spawn: `[agy, "acp", "--stdio", "--add-dir", <project_dir>, "--disable-telemetry"]` with `cwd=<project_dir>`. `agy acp` accepts `--dangerously-skip-permissions`, so the args builder must reject it too (reuse `_FORBIDDEN_FLAGS`).
- Framing: newline-delimited JSON-RPC 2.0 on stdin/stdout. stderr is drained into a deque, the same way as L285/L297.
- Handshake:
  1. `initialize {protocolVersion: 1, clientCapabilities: {fs: {readTextFile: false, writeTextFile: false}, terminal: false}}`. Advertising no fs or terminal capability keeps agy on its own jailed tools.
  2. `session/new {cwd: <abs project_dir>, mcpServers: []}` returns `sessionId`.
- A turn: `session/prompt {sessionId, prompt: [{type: "text", text}]}`. Stream the `session/update` notifications to `on_step`; the final response carries `stopReason`.
- Permission: an agent-to-client request `session/request_permission {sessionId, toolCall, options[{optionId, name, kind ∈ allow_once|allow_always|reject_once|reject_always}]}`.
  - The host replies `{outcome: {outcome: "selected", optionId}}` or `{outcome: {outcome: "cancelled"}}`.
  - **The host never selects `allow_always`.** It maps an approve decision to the `allow_once` option.
  - On a 120 s timeout, or on cancel, the host picks `reject_once`.
- Cancel: send a `session/cancel` notification, then `close(force=True)` plus a process-tree kill (§5.5).
- ACP permission prompts go in a **separate queue** owned by `ProjectOrchestrator`, keyed `acp:<run_id>:<jsonrpc_id>`. They do not use the single chat `PendingApproval` slot (`core/state.py:632,891-900`), so a background run can never clobber a pending chat approval.

---

## 2. A writable project jail and safe folder creation

### 2.1 Config schema: a new top-level `[projects]` table in `plugins.toml`
A **top-level** table is used, not `[agent.project_roots]`, because:
- `WorkspaceManager.from_global_config` (`core/tools/workspace.py:194-224`) and `BrainConfig` read `[agent]`. Keeping project roots out of `[agent]` avoids accidental interplay.
- `[agent.pc_roots]` stays exactly as it is (I1).
- `build_isolated_plugins_config` copies every section verbatim, which `tests/test_m0_ingress_taint.py:525-543` asserts, so a new section is harmless.

```toml
[projects]
enabled = true                      # master switch; tools are registered but unusable until a root exists
transport = "stream"                # "stream" (Phase A) | "acp" (Phase B, after spike V5)
default_root = ""                   # alias in [projects.roots]; "" = must be specified when >1 root
default_mode = "accept-edits"       # "plan" | "accept-edits" | "auto"
allow_auto_mode = false             # "auto" (terminal sandbox + review agent) is opt-in
max_concurrent_runs = 1
max_project_runs_per_day = -1       # parsed with core.rsi.config._parse_cap_int (-1 unlimited, 0 block)
exclusive_with_rsi = true           # refuse a project run while RSIOrchestrator.is_busy()
turn_timeout_s = 1800               # per agy turn (AgyStreamSession.turn_timeout_s)
agy_binary = ""                     # "" -> [rsi].agy_binary -> %LOCALAPPDATA%\agy\bin\agy.exe -> PATH
agy_model = ""
min_agy_version = "1.5.30"
bootstrap_readme = true
bootstrap_gitignore = true
bootstrap_git_init = true           # host runs `git init -b main` (no commit) after mkdir
capture_agy_log = true              # pass --log-file data/project_runs/<id>/agy.log for soft-deny detection

[projects.roots]
# Writable PARENT folders for new/adopted projects (empty by default = feature inert).
# Projects are created as DIRECT children:  <root>/<slug>
# dev = "~/Projects"

[projects.policy]
allow_test_commands = false         # if true, test runners move from "ask" to "allow" (they run project code!)
allow_web_read = false              # if true, read_url() moves from "ask" to "allow"
extra_allow = []                    # e.g. ["command(npm run build)"]; validated: must match ^(command|read_url)\(.+\)$
extra_deny = []
```

`core/projects/config.py` defines a `ProjectsConfig` dataclass:

```python
@dataclass(slots=True, frozen=True)
class ProjectsConfig:
    enabled: bool
    transport: Literal["stream", "acp"]
    roots: Mapping[str, Path]            # validated & resolved
    rejected_roots: Mapping[str, str]    # alias -> reason (surfaced by project_list_roots)
    default_root: str
    default_mode: Literal["plan", "accept-edits", "auto"]
    allow_auto_mode: bool
    max_concurrent_runs: int
    max_project_runs_per_day: int
    exclusive_with_rsi: bool
    turn_timeout_s: float
    agy_binary: str
    agy_model: str
    min_agy_version: tuple[int, int, int]
    bootstrap_readme: bool
    bootstrap_gitignore: bool
    bootstrap_git_init: bool
    capture_agy_log: bool
    policy: ProjectPolicyConfig
    @classmethod
    def from_global_config(cls, cfg: Mapping[str, Any] | None, *, rsi_cfg: RSIConfig | None,
                           project_root: Path, rsi_worktrees_root: Path | None) -> "ProjectsConfig": ...
```

### 2.2 Root validation at load time (reusing existing helpers)
For each `[projects.roots]` entry:
1. Call `_is_unsafe_pc_root_path(raw)` (`core/tools/pc_awareness.py:86-115`). It handles NUL, UNC, ADS `:`, `~` expansion, requires an absolute path, and resolves junctions.
2. On the resolved path, call `_check_resolved_pc_root(resolved)` (L118-167). It rejects drive roots, the whole home directory, sensitive paths, `.ssh`/`.aws`/`.git`/…, Windows/Program Files/ProgramData, and AppData/`%APPDATA%`/`%LOCALAPPDATA%`.
3. Apply new extra checks in `core/projects/jail.py`:
   - (a) The root must exist and be a directory, and `is_reparse_or_junction(root)` (`workspace.py:96`) must be False.
   - (b) The root must not equal, or sit inside, `PROJECT_ROOT`, `PROJECT_ROOT/data`, or the RSI worktrees root (`RSIOrchestrator._worktrees_root()`, `orchestrator.py:311-315`, default `../.rsi_worktrees`).
   - (c) A root *may* be an ancestor of `PROJECT_ROOT`, for example `~/Downloads`. The per-project overlap check in §2.3(e) still blocks the companion repo itself.

A rejected alias goes into `rejected_roots` and is never usable. `project_list_roots` reports the reason.

*Option:* promote the two helpers to public names in `pc_awareness.py` (`check_resolved_pc_root = _check_resolved_pc_root`). `pc_awareness.py` is not RSI-protected.

### 2.3 Resolving a project path: `ProjectJail`
```python
class ProjectJail:
    def __init__(self, config: ProjectsConfig, *, project_root: Path, rsi_worktrees_root: Path | None): ...
    def validate_slug(self, name: str) -> str
    def resolve_new(self, root_alias: str, name: str) -> tuple[str, Path, Path]      # must_exist=False
    def resolve_existing(self, root_alias: str, slug: str) -> tuple[str, Path, Path]  # must_exist=True, is_dir
    def revalidate(self, abs_path: Path, root_alias: str) -> Path                     # TOCTOU re-check before every spawn
```
- `validate_slug`:
  - Must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` and be a single path segment.
  - No trailing `.` or space.
  - Not a Windows reserved name (`CON`, `PRN`, `AUX`, `NUL`, `COM1-9`, `LPT1-9`, compared case-insensitively before any `.ext`).
  - Not `is_sensitive_path(name)` (`workspace.py:120`), which rejects names like `*token*` and `.env*`.
- Resolution builds an internal `WorkspaceManager({alias: root for alias, root in config.roots.items()}, project_root=<root>)`, the same pattern as `PCJail` (`pc_awareness.py:224-228`), and calls `resolve_safe_path(alias, slug, must_exist=False|True)` (`workspace.py:282-377`). That call already rejects absolute paths, UNC, ADS, `..`, sensitive names, junction escapes on intermediate segments, and TOCTOU file swaps.
- Extra checks:
  - (d) The result must be a **direct child** of the root: `resolved.parent == root`.
  - (e) Overlap guard: reject if `resolved == PROJECT_ROOT`, `PROJECT_ROOT.is_relative_to(resolved)`, `resolved.is_relative_to(PROJECT_ROOT)`, or `resolved` overlaps the RSI worktrees root.
  - (f) `_check_resolved_pc_root(resolved)` must pass (defence in depth).

### 2.4 Host-side creation flow, run only after `APPROVAL_REQUIRED` is approved
This is implemented in `ProjectOrchestrator.create_project()` and called by the `project_create` handler. The handler runs only via `brain.resume_after_approval` → `registry.execute(approved=True)`; the precondition checker runs again first (`registry.py:416-419`).

1. Run `jail.validate_slug(name)`, then `jail.resolve_new(root_alias, name)`, then confirm the root still exists, is a directory, and is not a junction.
2. Existence handling, driven by the `if_exists` argument:
   - `"fail"` (default): an existing path is an error, unless it is an empty, non-junction directory, which is adopted with origin `created`.
   - `"adopt"`: the existing directory must be a non-junction directory. It is registered with origin `adopted`, and nothing on disk is written.
3. Create it with `os.mkdir(target)`. This is single-level by design (no `makedirs`), because the parent must be the root.
4. Re-verify:
   - `target.resolve(strict=True).parent == root`
   - `not is_reparse_or_junction(target)`
   - `os.path.samefile(target, resolved)`
   - `jail.revalidate(target, alias)`

   If any check fails, the host runs `os.rmdir(target)` only if it created the directory in this call and the directory is still empty.
5. Bootstrap. Every write uses exclusive-create mode `open(p, "x", encoding="utf-8")`, so nothing is overwritten:
   - `README.md` contains `# <slug>` plus the description, passed through `sanitize_rsi_text(..., max_len=2000)`.
   - `.gitignore` contains `.env*`, `*.key`, `*.pem`, `.venv/`, `node_modules/`, `__pycache__/`, `dist/`, `build/`.
   - If `bootstrap_git_init` is set and `shutil.which("git")` finds git, run `asyncio.create_subprocess_exec("git", "init", "-b", "main", cwd=target, env=build_sanitized_subprocess_env(), stdin=DEVNULL)` with a 15 s timeout. Do not commit; agy's `.git` protection still applies ([bin]).
6. Insert a `projects` row (§5.2) and return `{ok, project_id, root, slug, workspace_alias: "project_<id>"}`. Absolute paths are returned to the LLM for this user-owned folder.
7. Only after that may the run step spawn `agy.exe` with `cwd=<project_dir>`. This fixes the `cwd.is_dir()` failure at `agy_session.py:314-315` and agy's non-workspace soft-deny, because the workspace is cwd plus `--add-dir`.

### 2.5 Dynamic workspace registration for read-only `dev_*` tools
Follow the existing `rsi_run_<id>` precedent (`core/tools/dev_tools.py:52-110`). Extend `_resolve_workspace_and_manager` with `_PROJECT_WORKSPACE_ALIAS_RE = re.compile(r"project_(\d{1,9})")`:
1. Look up `memory.get_project(pid)`.
2. Re-validate with `ProjectJail.revalidate` (built from `ctx.global_config`).
3. Return an ephemeral `WorkspaceManager({alias: path}, default_workspace=alias, log_globs=base.log_globs, project_root=path)`.

This adds no mutation and leaves `WorkspaceManager` alone. `workspace.py` is protected and unchanged. `dev_read_file_slice`, `dev_search_code`, `dev_git_status_diff` and `dev_git_log` then work on `project_<id>`.

---

## 3. Hardening agy permissions: `--settings`, mode policy and binary checks

### 3.1 Generalizing `build_agy_stream_args` and `AgyStreamSession`
This is a human-landed change; `agy_session.py` is RSI-protected. All new parameters default to today's behaviour (I2).
```python
VALID_AGY_MODES: frozenset[str] = frozenset({"auto", "accept-edits", "plan"})

def build_agy_stream_args(
    *,
    model: str = "",
    conversation_id: str | None = None,
    mode: str = "auto",                       # NEW: default keeps "--mode=auto"
    settings_path: Path | str | None = None,  # NEW: "--settings <file>"
    add_dirs: Sequence[Path | str] = (),      # NEW: repeated "--add-dir <abs>"
    log_file: Path | str | None = None,       # NEW: "--log-file <file>"
) -> list[str]:
    # order: --input-format stream-json --output-format stream-json --mode=<mode> --disable-slash-commands
    #        [--model M] [--conversation C] [--settings S] [--add-dir D]* [--log-file L]
    # validate: mode in VALID_AGY_MODES; every path value absolute, not starting with "-", no NUL/newline;
    # final loop still rejects _FORBIDDEN_FLAGS (L121-123).
```
- With the defaults (`model="gemini-pro", conversation_id="conv-123"`) the output is still exactly the list asserted at `tests/test_rsi_engine.py:140-151`.
- New `AgyStreamSession.__init__` kwargs: `mode="auto"`, `settings_path=None`, `add_dirs=()`, `log_file=None`. They are forwarded in `start()` (L331-334). RSI's `_default_session_factory` (`orchestrator.py:296-309`) does not pass them, so RSI is unchanged.
- New `pid` property: `self._proc.pid if self._proc else None`. It is used by the process-tree guard (§5.5).
- New `send_turn(content, *, timeout_s=None, on_step: Callable[[AgyStepEvent], None] | None = None)`. Inside the `step_update` branch (L443-463), after `clean_step` is computed, call `on_step(AgyStepEvent(...))`. The callback is wrapped in `try/except Exception` and must never break the loop. It fires for **every** event, not only the first 40 that are stored.
```python
@dataclass(frozen=True, slots=True)
class AgyStepEvent:
    index: int                 # monotonically increasing per turn
    summary: str               # sanitize_rsi_text(..., max_len=200, single_line=True)
    step_type: str
    tool_name: str
    state: str
    conversation_id: str | None
```

### 3.2 The ephemeral `--settings` policy ("never saved")
`core/projects/agy_policy.py` builds it. Each run writes it to `data/project_runs/<run_id>/agy_settings.json`. That file is host-owned and outside the agy workspace, so agy cannot edit it. Passing a **file path** keeps argv short and auditable. Every key used is a JSON tag confirmed in the binary ([bin]: `toolPermission`, `permissions{allow,ask,deny}`, `allowNonWorkspaceAccess`, `enableTerminalSandbox`). Grant syntax `action(target)` is [bin]-confirmed, while grant precedence (`deny > ask > allow`) is **[web-unverified]** (report §4, L72). Under that precedence, per-session `deny` rules override the 15 inherited `globalPermissionGrants.allow` entries in `~/.gemini/config/config.json`, including `command(Remove-Item)`, `command(Move-Item)`, `execute_url()`, `command(npx)`, `command(npm install)` and `read_file(C:\Users\hp\AppData\Roaming)` — **gated on live check V1 (§7.4) before M2 ships to users**.

```python
def build_agy_session_policy(*, mode: str, project_dir: Path, companion_repo: Path,
                             policy: ProjectPolicyConfig) -> dict[str, Any]:
```
Example output for `mode="accept-edits"`. Paths are computed at runtime from env and config; no username is hard-coded.
```json
{
  "allowNonWorkspaceAccess": false,
  "permissions": {
    "allow": [
      "command(git status)", "command(git diff)", "command(git log)", "command(git show)",
      "command(git init)", "command(git add)", "command(git commit)", "command(git branch)",
      "command(git switch)", "command(git checkout -b)"
    ],
    "ask": [
      "command(python)", "command(py)", "command(pytest)", "command(node)", "command(npm)",
      "command(npx)", "command(pnpm)", "command(yarn)", "command(pip)", "command(uv)",
      "command(cargo)", "command(go)", "command(dotnet)", "command(java)", "command(mvn)", "command(gradle)",
      "read_url()"
    ],
    "deny": [
      "command(Remove-Item)", "command(ri)", "command(rm)", "command(rmdir)", "command(rd)",
      "command(del)", "command(erase)", "command(Clear-Content)",
      "command(Move-Item)", "command(mi)", "command(mv)", "command(move)", "command(Rename-Item)",
      "command(git push)", "command(git reset --hard)", "command(git clean)", "command(git rebase)",
      "command(git filter-branch)", "command(git remote)", "command(git config --global)",
      "command(format)", "command(diskpart)", "command(reg)", "command(regedit)", "command(bcdedit)",
      "command(Set-ExecutionPolicy)", "command(schtasks)", "command(sc)", "command(takeown)",
      "command(icacls)", "command(Start-Process)", "command(runas)", "command(shutdown)",
      "command(Stop-Computer)", "command(Restart-Computer)", "command(Invoke-Expression)", "command(iex)",
      "command(cmd /c)", "command(powershell)", "command(pwsh)", "command(wsl)", "command(bash)",
      "command(curl)", "command(wget)", "command(Invoke-WebRequest)", "command(iwr)",
      "command(Invoke-RestMethod)", "command(irm)", "command(winget)", "command(choco)", "command(scoop)",
      "execute_url()",
      "read_file(<%APPDATA%>)", "read_file(<%LOCALAPPDATA%>)", "read_file(<~>\\.ssh)",
      "read_file(<~>\\.gemini)", "read_file(<~>\\.aws)", "read_file(<companion_repo>)",
      "write_file(<companion_repo>)"
    ]
  }
}
```
Rules:
- **`plan` mode** has the same `deny` list. `allow` holds only the read-only git verbs (`status`, `diff`, `log`, `show`). Everything else goes to `ask`, which is soft-deny in headless mode.
- **`auto` mode**, only when `allow_auto_mode=true` (default `false`), adds `"enableTerminalSandbox": true`. The deny list (including `write_file(<companion_repo>)`) is unchanged. **Important 1.5.30 boundary caveat ([bin] changelog):** 1.5.30 changed Auto mode *"to allow creating or editing files outside the workspace without asking when the file is inside a version-controlled repository … or when the change only adds new content"* (only non-repo overwrites, hidden paths, `.git`/hooks, system folders, and explicit `ask`/`deny` rules still prompt/block). Furthermore, `core/projects/snapshot.py` only diffs `<project_dir>`, so any outside-workspace write would be invisible in `changed_files_json`. Until live check **V8** (§7.4) verifies that `"allowNonWorkspaceAccess": false` blocks outside-workspace file creation and edits in other git repos under `--mode=auto`, `auto` mode MUST be treated and labeled in UI/docs as **"workspace plus possible outside writes"** and kept disabled (`allow_auto_mode = false`) by default. Also, whether the Windows terminal sandbox is available on build 26300 is check V6; if unavailable, agy silently falls back to `default` ([bin] "auto mode is unavailable … falling back to default").
- **`allow_test_commands=true`** moves the test-runner prefixes (`python -m pytest`, `pytest`, `npm test`, `npm run test`) from `ask` to `allow`. **Trade-off, documented in the UI:** running tests executes project code with the user's privileges. Only the auto-mode sandbox actually contains that.
- `extra_allow` and `extra_deny` entries are validated against `^(command|read_url|read_file|write_file)\(.{1,200}\)$`. Any `extra_allow` entry that also matches the deny list is dropped, because deny always wins.
- `toolPermission` is **not set** by default, so `--mode` governs. Check V2 confirms how the two interact. If V2 shows `toolPermission` overrides `--mode`, the policy sets `"toolPermission": "request-review"` only for `plan`.
- The literal `--dangerously-skip-permissions` must never appear in `core/projects/*`. Import `_FORBIDDEN_FLAGS` instead. That keeps the modules clean against `core/rsi/verifier.py:42,284`.

### 3.3 Choosing a mode per task

| Tool and mode | Effective agy mode | Tier | Use for |
|---|---|---|---|
| `project_run_task(mode="plan")` | `--mode=plan` | `SAFE_WRITE`: auto-runs on an untainted, trusted user turn; `mutating=True`, so taint still blocks it | Analysis, reviews, "how would you build X". Read-only, but it sends project contents to agy's cloud model, and privacy mode blocks it |
| `project_run_task(mode="accept-edits")` | `--mode=accept-edits` | `APPROVAL_REQUIRED` | **Default** for building. File edits inside cwd/`--add-dir` happen without prompts; non-workspace writes prompt (soft-denied); commands follow the allowlist only |
| `project_run_task(mode="auto")` | `--mode=auto` (+ sandbox) | `APPROVAL_REQUIRED`; the precondition requires `allow_auto_mode` (gated on V8) | Agent runs commands in the terminal sandbox; **workspace plus possible outside writes** (1.5.30 Auto mode permits new/append writes outside cwd and edits in other git repos unless V8 confirms `allowNonWorkspaceAccess:false` blocks them; `write_file(<companion_repo>)` stays explicitly in `deny`, and `snapshot.py` only observes `<project_dir>`) |
| `project_continue_task(run_id, mode=…)` | `--conversation <id>` + `--mode=…` | Same `tier_resolver` | Typical flow: plan first, then approve `accept-edits` on the same conversation |

### 3.4 `--add-dir` for multiple folders
`project_run_task.extra_dirs` is a list of `"root/slug"` or `project_<id>` references, at most 4. Each one must resolve through `ProjectJail.resolve_existing` or the projects ledger. Raw paths are never accepted. They are passed as `--add-dir <abs>`. The default is `[]`.

### 3.5 Resolving the binary, checking the version, and detecting soft-denies
- Resolution order, in `core/projects/agy_policy.resolve_project_agy_prefix(cfg)`:
  1. `[projects].agy_binary`
  2. `[rsi].agy_binary` (today: `C:\Users\hp\AppData\Local\agy\bin\agy.exe`, `plugins.toml:237`)
  3. `%LOCALAPPDATA%\agy\bin\agy.exe` if it exists
  4. `shutil.which("agy"|"agy.exe"|"agy.cmd")`

  All go through `resolve_agy_command_prefix` (`agy_session.py:61-97`), with `.cmd` handled via `cmd.exe /c` and never `shell=True`. **`~\.gemini\bin\agy.exe` (1.5.9) is never auto-selected.**
- Version gate: `async probe_agy_version(prefix) -> tuple[int,int,int] | None` runs `[*prefix, "--version"]` with `create_subprocess_exec`, `build_sanitized_subprocess_env()`, `stdin=DEVNULL`, and a 5 s timeout, then parses `(\d+)\.(\d+)\.(\d+)`. If the version is below `min_agy_version` (1.5.30), it fails with `AGY_VERSION_TOO_OLD` and names the found version. 1.5.30 is required because `--mode` was ignored in headless runs before a later fix ([bin] changelog), and 1.5.9 lacks `-r/--resume`.
- Auth: `check_agy_login_status` (`agy_session.py:127-178`, `agy login --status`; exit 0 means signed in).
- The preflight result is cached in `ProjectOrchestrator`: binary and version for 10 minutes, auth for 60 s. `project_list_roots` and every precondition check use it.
- Env: `build_agy_subprocess_env` (L227) strips variables matching `key|secret|token|password|credential|auth|cookie|session` (`workspace.py:14-17`). agy uses its own login store, so it is unaffected.
- **Soft-deny detection.** With `capture_agy_log=true`, pass `--log-file data/project_runs/<id>/agy.log`. After the turn, scan the log for `soft-denying tool confirmation` / `soft-denying:` lines; the strings are from [bin], and the log format is check V7. Store matches, capped at 20 and sanitized, in `project_runs.soft_denials_json`. If there are any, the result message says: *"agy wanted to run N action(s) that policy denied (e.g. `npm install`). Re-run with auto mode or allow them in [projects.policy]."*

---

## 4. LLM tools, tiers, preconditions and self-model updates

### 4.1 New module `core/tools/project_tools.py`
```python
def register_project_tools(
    registry: ToolRegistry,
    *,
    orchestrator: "ProjectOrchestrator | None" = None,
    config: "ProjectsConfig | None" = None,
) -> None:
```
- **Closure injection, not a new field.** Handlers capture `orchestrator` and `config`, so `ToolContext` (`registry.py:142-163`, protected) is untouched. With `orchestrator=None`, which is what evals and tests use, handlers return `{"ok": false, "error_code": "PROJECTS_UNAVAILABLE"}`.
- `source="projects"`. Every `SAFE_WRITE` and `APPROVAL_REQUIRED` tool has `worker_allowed=False`. Tools with a `tier_resolver` or `tier != READ_ONLY` are never worker-eligible (`registry.py:258-264`).
- Schemas follow the repo's strict style: every property listed, nullable fields as `["T","null"]`. The registry normalizes them to `required=all` and `additionalProperties:false` (`registry.py:74-124`).

| Tool | Parameters (all required by strict schema) | Tier / resolver | `mutating` | Precondition checker | Returns |
|---|---|---|---|---|---|
| `project_list_roots` | `{}` | `READ_ONLY` | False | – | roots `{alias, path, exists}`, rejected `{alias, reason}`, registered projects `{id, root, slug, alias:"project_<id>"}`, agy preflight `{binary_ok, version, auth_ok}`, `enabled`, `default_mode` |
| `project_create` | `root: str\|null`, `name: str`, `description: str\|null`, `if_exists: "fail"\|"adopt"`, `initial_task: str\|null`, `initial_mode: "plan"\|"accept-edits"\|"auto"\|null` | `APPROVAL_REQUIRED` (fixed) | True | `_check_project_create` | `{ok, project_id, path, workspace_alias, run?: {run_id, status:"queued"}}` |
| `project_run_task` | `project: str` (`"project_<id>"` or `"root/slug"`), `task: str`, `mode: enum\|null` (null → `default_mode`), `extra_dirs: [str]\|null` | `tier_resolver`: `plan` → `SAFE_WRITE`, otherwise `APPROVAL_REQUIRED` | True | `_check_project_run` | `{ok, queued:true, run_id, project_id, mode, status:"queued"}`, returned **immediately** |
| `project_continue_task` | `run_id: int`, `task: str`, `mode: enum\|null` (null → parent run's mode) | Same resolver | True | `_check_project_continue`: parent run is terminal and has an `agy_conversation_id` | Same as above, plus `parent_run_id` |
| `project_inspect_run` | `run_id: int`, `include_steps: bool` | `READ_ONLY` | False | – | status, mode, timestamps, last 40 steps, response (≤ 12k chars), error, exit code, changed files, soft denials, conversation id |
| `project_list_runs` | `project: str\|null`, `limit: int\|null` (1-50) | `READ_ONLY` | False | – | recent runs |
| `project_cancel_run` | `run_id: int`, `reason: str\|null` | `SAFE_WRITE` | **False** | `_check_project_cancel` (`PROJECTS_DISABLED`, `UNTRUSTED_SOURCE`) | `{ok, cancelled: bool, status}` |

Notes:
- `project_create` with `initial_task` covers creation and the first run under **one** approval. The card shows both (§5.6). This avoids the sibling-call denial at `brain.py` L3626-3629, where a second `APPROVAL_REQUIRED` call in the same step needs separate approval.
- `max_output_chars`: 32k by default; 64k for `project_inspect_run`.

**Precondition checkers** return `ToolResult(ok=False, denied=False, metadata={"precondition_failed": True, "error_code": …})`, following `rsi_tools.py:245-295`. They run before approval is requested and again at execution (`registry.py:416-419`).

| Code | Check | Applies to |
|---|---|---|
| `PROJECTS_DISABLED` | `config.enabled` | all mutating |
| `UNTRUSTED_SOURCE` | `ctx.trigger_source == "user_chat"`, the same rule as `rsi_tools.py:306` | create/run/continue |
| `NO_PROJECT_ROOTS` / `UNKNOWN_ROOT` / `ROOT_REJECTED` | jail config | create |
| `INVALID_NAME` / `PATH_BLOCKED` / `EXISTS_NOT_EMPTY` | `validate_slug` + `resolve_new` + existence vs `if_exists` | create |
| `UNKNOWN_PROJECT` / `PROJECT_MISSING` | ledger lookup + `revalidate` (`is_dir`, not a junction) | run/continue |
| `PRIVACY_MODE` | `brain.privacy_mode` or `state.privacy_mode`, the same as `orchestrator.py:369-374` | run/continue, and create with `initial_task` |
| `AGY_NOT_FOUND` / `AGY_VERSION_TOO_OLD` / `AGY_NOT_LOGGED_IN` | cached preflight | run/continue, create with `initial_task` |
| `MODE_NOT_ALLOWED` | `auto` requires `allow_auto_mode` | run/continue |
| `BUSY` / `RSI_BUSY` / `DAILY_CAP` | `max_concurrent_runs`, per-project lock, `exclusive_with_rsi and rsi.is_busy()`, `_parse_cap_int` daily cap | run/continue |
| `INVALID_TASK` | non-empty, ≤ 8000 chars, does not start with `/`; slash commands are forbidden as at `agy_session.py:365` | run/continue |
| `INVALID_EXTRA_DIR` | each item resolves via ledger or jail; at most 4 | run |

**Taint, provenance and privacy rules**
- `project_create`, `project_run_task` and `project_continue_task` have `mutating=True`. `registry.execute` blocks them when `ctx.session_tainted` is set (L398), and `brain._filter_tainted_tools` (L2975-2989) hides them from tainted turns.
- **`project_cancel_run` deliberately sets `tier=ToolTier.SAFE_WRITE, mutating=False, worker_allowed=False`:**
  - Because `project_inspect_run` sets `untrusted_output=True` (latching `session_tainted` at `brain.py:3448-3450`), a single-turn request like *"check run 7 and cancel it if it's stuck"* taints the turn right after `project_inspect_run`.
  - With `mutating=False`, `project_cancel_run` remains available after `project_inspect_run` (`_filter_tainted_tools` L2986 and `registry.execute` L398 only block `spec.mutating`), while `tier=SAFE_WRITE` + `worker_allowed=False` still hard-exclude it from worker scope (`is_worker_eligible` L258-264 requires `READ_ONLY`, matching the synthetic test in `test_m0_tools_and_jail.py:84-95`), and `_check_project_cancel` still enforces `ctx.trigger_source == "user_chat"`. Stopping a runaway subprocess is purely defensive.
  - Conversely, `project_continue_task` **keeps `mutating=True`** so prompt-injected text inside `project_inspect_run` cannot steer the LLM into launching a follow-up turn in the same tainted turn; the user starts a fresh turn to continue. Direct non-LLM cancel fallbacks (the chat window Cancel button and the `project cancel <id>` quick-reply shortcut) also work regardless of turn taint.
- Tools are offered only on `allow_tools=trusted_user_turn` turns (`brain_chat.py:3138`).
- Task text from a tainted turn can never reach agy, because `project_create`/`project_run_task`/`project_continue_task` are filtered out. Separately, agy output is **untrusted** for the companion's own memory (`project_inspect_run.untrusted_output=True`), stopping a malicious README that agy echoes back from steering memory writes.
- In privacy mode the tool loop is already bypassed (`brain.py:3071-3100`). The precondition still re-checks privacy at resume time.

### 4.2 Self-model and prompt updates
- **`core/self_model.py`** gets a new `_format_projects_line(cfg, registry)`, inserted after `rsi_line` (L206). The manifest becomes 12 lines, which is still inside `8 <= len(lines) <= 12` (`tests/test_self_model.py:94`). The line lists **aliases only**, never raw paths, matching the no-raw-path assertions at L115-118:
  - enabled with roots: `"- Projects (agy): create folders only under configured project roots (dev) after explicit approval; delegate coding to the agy CLI as background runs (plan = no approval; edit/auto modes need approval); report status only from project_inspect_run."`
  - enabled without roots: `"- Projects (agy): no project roots configured (user must add [projects.roots] in plugins.toml)."`
  - disabled or unregistered: `"- Projects (agy): disabled in configuration."`
- **`core/brain.py` static prompt**, under "Tool Calling & Dev Co-Pilot Rules" (L155-160). Append one deterministic bullet. It is conditional in wording, so it stays prefix-cache stable:
  `"- If project_* tools are available: use project_create for new folders (only under configured roots) and project_run_task / project_continue_task to delegate coding to agy; runs are asynchronous—never claim a folder, file, or task is done until a tool result or project_inspect_run confirms it; you cannot add project roots yourself."`
  Also replace "dev tools are inspection only" wording, if present, with "dev_* tools are read-only; project_* tools are the only write path outside this repo".
- **`plugins/rules/brain_chat.py:_claims_unbacked_mutation`** (L354):
  - Keep the existing regex at L188-192.
  - Add `_UNBACKED_PROJECT_CLAIM_RE = r"\b(?:created|made|set up|initiali[sz]ed|scaffolded|built|wrote|generated|implemented|finished|completed)\b.{0,48}\b(?:folder|directory|project|repo(?:sitory)?|files?|app|scaffold|feature)\b"`.
  - Add `is_project_intent(text)` with the regex `\b(create|make|new|start|scaffold|build|set up)\b.{0,32}\b(folder|directory|project|app|repo)\b`.
  - In `_finalize_brain_response`, after the existing check at L2701-2709 but *outside* the `allow_actions` branch: if `is_project_intent(clean_text)`, `getattr(resp, "tool_calls_executed", 0) == 0`, `resp.pending_approval is None`, and `_UNBACKED_PROJECT_CLAIM_RE` matches without `_UNBACKED_NEGATION_RE`, then set `final_bubble = "Nothing was created yet—no project tool ran. Say the word and I'll set it up with project_create (you'll get an approval card)."` and call `brain.replace_last_assistant_reply`.
  - *Optional Phase C:* add `tool_names_executed: tuple[str, ...]` to `BrainResponse`. Then "done/finished" claims can also be caught when only `project_run_task` ran, since that only queues work.

---

## 5. Async `ProjectOrchestrator`, SQLite ledger and UI

### 5.1 `core/projects/orchestrator.py`
It is fully decoupled from RSI: no git worktrees, no `repo_root=PROJECT_ROOT`, no analyzer or verifier. The lifecycle is modelled on `RSIOrchestrator.start_background_run` / `cancel_active_run` / `stop` (`orchestrator.py:666-844`).
```python
class ProjectOrchestrator:
    def __init__(self, *, config: ProjectsConfig, jail: ProjectJail, memory: Any, bus: EventBus | None = None,
                 state: Any = None, brain: Any = None, rsi_orchestrator: Any = None, data_dir: Path,
                 session_factory: Callable[..., AgyStreamSession] | None = None,
                 now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None
    async def start(self) -> None                     # recover_interrupted_project_runs(); subscribe "project.cancel.requested"
    async def stop(self, *, timeout_s: float = 5.0) -> None
    def is_busy(self, project_id: int | None = None) -> bool
    def active_run_ids(self) -> tuple[int, ...]
    async def preflight(self, *, force: bool = False) -> AgyPreflight      # dataclass(binary_prefix, version, auth_ok, error_code, detail)
    async def create_project(self, *, root_alias: str, name: str, description: str | None,
                             if_exists: Literal["fail", "adopt"]) -> dict[str, Any]
    async def start_run(self, *, project_id: int, task: str, mode: str, trigger_source: str = "user_chat",
                        extra_dirs: Sequence[Path] = (), parent_run_id: int | None = None,
                        conversation_id: str | None = None) -> dict[str, Any]   # returns immediately {"ok","queued","run_id",...}
    async def continue_run(self, *, run_id: int, task: str, mode: str | None) -> dict[str, Any]
    async def cancel_run(self, run_id: int, *, reason: str = "user", timeout_s: float = 5.0) -> bool
    async def inspect_run(self, run_id: int, *, include_steps: bool = True) -> dict[str, Any] | None
```
State: `_tasks: dict[int, asyncio.Task]`, `_sessions: dict[int, AgyStreamSession]`, `_guards: dict[int, ProcessTreeGuard]`, `_project_locks: dict[int, asyncio.Lock]`, `_starting: set[int]`.

**What `_run_body(run_id)` does in the background**, as a task named `desktop_friend:project_run:<id>`:
1. Set status to `starting` and emit `project.run.started {run_id, project_id, slug, mode}`.
2. Run `jail.revalidate(project_dir)` (TOCTOU) and `preflight()`.
3. Take the pre-snapshot. If `.git` exists, run `git status --porcelain=v1 -uall` plus `git rev-parse HEAD`. Otherwise walk the tree (cap 5,000 entries, skip `.git`, `node_modules`, `.venv`, `__pycache__`) and record `(relpath, size, mtime_ns)`.
4. Write `agy_settings.json` (§3.2) into `data/project_runs/<id>/`.
5. Create the session: `factory(cwd=project_dir, agy_binary=…, model=…, conversation_id=…, turn_timeout_s=cfg.turn_timeout_s, mode=mode, settings_path=…, add_dirs=…, log_file=…)`. Then `await session.start()`, then `guard.attach(session.pid)` (§5.5), and set status to `running`.
6. Send the wrapped task with `await session.send_turn(wrapped_task, on_step=self._make_step_handler(run_id))`. The wrapped task is a fixed preamble plus the user task. The preamble says: *"Work only inside the current project folder. Do not read or modify files outside it, and do not touch .env/secret files. When done, list the files you changed and summarize."* The user task goes through `sanitize_rsi_text(max_len=8000)`.
7. Close the session, take the post-snapshot, compute changed files, scan for soft-denials, and set the status: `success` maps to `succeeded`, anything else to `failed`.
8. Map exceptions to statuses: `AgyTimeoutError` → `timed_out`; `AgyQuotaExhaustedError` → `quota_exhausted`; `AgyAuthError` / `AgyNotFoundError` / `AgyError` → `failed`; `CancelledError` → `cancelled`, with the finalize step shielded as at `orchestrator.py:786-802`, then re-raise. In `finally`: `await guard.kill_tree()` (while `session.pid` is still live for `taskkill /T /F`, plus `TerminateJobObject`) and then `await session.close(force=True)`.
9. Notify:
   - emit `project.run.finished {run_id, status}`;
   - emit `chat.assistant.reply {text, source:"project", pose:"copilot"}`, which `avatar_ws._on_chat_assistant_reply` (L1162-1179) persists and broadcasts;
   - post a breakpoint bubble via `reaction.intent`, the same as `_notify_breakpoint_bubble` (L548-572);
   - call `memory.log_activity("background_job_completed", "Project run #N <status> (<slug>)", target_ids=[N], trigger_source="system")`, which uses existing enum values (I5).

**Live progress.** `_make_step_handler` returns a synchronous callback. It:
- appends to an in-memory ring buffer (`deque(maxlen=200)`);
- throttles bus emits to at most one per 750 ms, emitting `project.run.progress {run_id, index, summary}`;
- writes `steps_json` (last 40 entries) every 10 steps and at the end.

### 5.2 SQLite schema, added to `MemoryStore.initialize()`
`core/memory.py` is RSI-protected, so this is a human-landed change. The statements are appended to the statement list near `rsi_runs` (L1220-1249) as `CREATE TABLE IF NOT EXISTS`, so they apply to fresh and migrated databases alike. `schema_version` stays `'3'` (I4).
```sql
CREATE TABLE IF NOT EXISTS projects (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    root_alias      TEXT NOT NULL,
    slug            TEXT NOT NULL,
    abs_path        TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    origin          TEXT NOT NULL CHECK (origin IN ('created', 'adopted')),
    git_initialized INTEGER NOT NULL DEFAULT 0 CHECK (git_initialized IN (0, 1)),
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived', 'missing')),
    UNIQUE (root_alias, slug)
);
CREATE TABLE IF NOT EXISTS project_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id          INTEGER NOT NULL REFERENCES projects(id),
    parent_run_id       INTEGER NULL REFERENCES project_runs(id),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    started_at          TEXT NULL,
    finished_at         TEXT NULL,
    trigger_source      TEXT NOT NULL CHECK (trigger_source IN ('user_chat', 'system')),
    mode                TEXT NOT NULL CHECK (mode IN ('plan', 'accept-edits', 'auto')),
    transport           TEXT NOT NULL DEFAULT 'stream' CHECK (transport IN ('stream', 'acp')),
    status              TEXT NOT NULL CHECK (status IN (
                            'queued', 'starting', 'running', 'succeeded', 'failed',
                            'cancelled', 'timed_out', 'quota_exhausted', 'interrupted')),
    task                TEXT NOT NULL,
    agy_conversation_id TEXT NULL,
    agy_version         TEXT NULL,
    settings_json       TEXT NOT NULL DEFAULT '{}',
    steps_json          TEXT NOT NULL DEFAULT '[]',
    soft_denials_json   TEXT NOT NULL DEFAULT '[]',
    response            TEXT NOT NULL DEFAULT '',
    error               TEXT NULL,
    exit_code           INTEGER NULL,
    duration_s          REAL NULL,
    num_turns           INTEGER NULL,
    pre_snapshot_json   TEXT NULL,
    changed_files_json  TEXT NULL,
    notified            INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_project_runs_status  ON project_runs(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_project_runs_project ON project_runs(project_id, created_at DESC);
```
New `MemoryStore` methods, following the `create_rsi_run` / `update_rsi_run` / `get_rsi_run` / `list_rsi_runs` style at L3131-3380, including a `_UNSET` sentinel for partial updates:
- `create_project(...)`, `get_project(project_id)`, `get_project_by_slug(root_alias, slug)`, `list_projects(status="active")`, `update_project(...)`
- `create_project_run(...)`, `update_project_run(run_id, **fields)`, `get_project_run(run_id)`, `list_project_runs(project_id=None, limit=20)`
- `count_project_runs_since(dt)`, used for the daily cap
- `recover_interrupted_project_runs(now)`: sets status `queued`/`starting`/`running` to `interrupted` at boot, the same idea as the worker's `recover_running_jobs`.

Add the constants `VALID_PROJECT_RUN_STATUSES`, `VALID_PROJECT_MODES` and `VALID_PROJECT_ORIGINS`. Optionally list `projects, project_runs` in the self-model persistence line; the assertion at `tests/test_self_model.py:97-100` is a substring check, so appending keeps it green.

### 5.3 Activity kind `"project"`
- `ui/protocol.py:35-41`: change to `VALID_ACTIVITY_KINDS = ("idle", "focus", "worker_job", "rsi", "music", "project")`.
- `ui/chat_window.py:76-82`: mirror the change in `_VALID_ACTIVITY_KINDS`, and add `_ACTIVITY_PILL_STYLES["project"] = ("Project", "#72C496", "#1A2E24", "#3B7A5A")` at L108-114.
- `plugins/rules/sensory_choreographer.py`:
  - add `project.run.started` and `project.run.finished` to `subscribes` (L106-109);
  - track `_active_project_runs: set` and `_last_project_slug`, with handlers next to L1005-1027;
  - `_compute_activity_status` (L724-730) priority becomes `rsi > project > worker_job`, returning `("project", f"Project: {slug[:48]}", detail)`;
  - include project runs in the tinkering conditions at L413/L429.

  The choreographer stays the **single emitter** of `avatar.activity.status`, so the orchestrator never fights it. Live step text goes to `project.run.progress`, rendered as a chat status (§5.4).
- `avatar_ws._on_activity_status` (L1251-1265) already validates through `is_valid_activity_kind`, so it needs no change.

### 5.4 Progress shown in chat
`avatar_ws` subscribes to `project.run.progress` and broadcasts `msg_project_progress(run_id, index, summary)`, a new protocol message. `ChatWsWorker` gets a new `project_progress_received` signal, and `DedicatedChatWindow` updates a small "Project #N: <summary>" line under the activity pill. It does **not** use `set_thinking_status`, which is reserved for the chat turn.

### 5.5 Cancelling a run and killing its process tree
- **Entry points:**
  - (a) the `project_cancel_run` tool;
  - (b) quick replies in `brain_chat`: `projects` lists runs, `project cancel <id>`;
  - (c) a cancel button in the chat window: WS `project_cancel {run_id}` → avatar_ws → `project.cancel.requested {run_id, provenance:"user_explicit"}`.

  The orchestrator subscribes to (c) and accepts it only when `provenance == "user_explicit"`. `chat.cancel` (`brain_chat.py:1361-1368`) still cancels **only the chat turn**. That is deliberate, because project runs are background jobs; the UI tooltip says so.
- **`cancel_run`:**
  1. Call `await guard.kill_tree()` **first** while `agy.exe`'s root PID is still alive (so `taskkill /PID <pid> /T /F` traverses the live parent-PID tree before `agy.exe` is reaped).
  2. `task.cancel()`; inside, `session.close(force=True)` drains/reaps pipes and handles (`agy_session.py:565-588`).
  3. Wait for the task with a timeout.
  4. Finalize as `cancelled`. (In `_run_body`'s `finally`, also run `await guard.kill_tree()` *before* `await session.close(force=True)`.)
- **`core/projects/proc_guard.py` → `ProcessTreeGuard`.** `AgyStreamSession.close` only terminates `agy.exe`; grandchildren (language server, shells, node, python) would otherwise survive.
  - **Why Job Object alone is not enough:** `cli.log` shows `agy.exe` starts helper processes (`languageServer=true`) immediately on launch. Any child spawned in the race window between `create_subprocess_exec` (`agy_session.py:339`) and `AssignProcessToJobObject` escapes the Job Object. In addition, `psutil>=6.0` is a **dev-only** optional dependency (`pyproject.toml:21-25`), so runtime code cannot rely on `psutil`.
  - **Attach (right after `session.start()`):** record `self.pid = session.pid` and on Windows create & attach a Job Object via `ctypes`:
    1. `CreateJobObjectW(None, None)`
    2. `SetInformationJobObject(JobObjectExtendedLimitInformation, LimitFlags=JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000))`
    3. `OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)`
    4. `AssignProcessToJobObject` (gives automatic OS kill-on-close if Personal AI itself crashes).
  - **`async kill_tree()` (unconditional dual sweep on Windows, zero `psutil` dependency):**
    1. **Always** run `asyncio.create_subprocess_exec("taskkill.exe", "/PID", str(self.pid), "/T", "/F", stdin=DEVNULL, stdout=PIPE, stderr=PIPE)` (5 s timeout) *first*, while `self.pid` has not yet been reaped, killing both `agy.exe` and any pre-assignment children linked by `ParentProcessId` (e.g., `languageServer`).
    2. **Always** follow with `TerminateJobObject(job, 1)` and `CloseHandle(job)` to kill any process assigned to the job even if an intermediate parent exited and broke the `ParentProcessId` chain.

### 5.6 Approval cards (`PendingApproval` upgrade, text fallback kept)
There is no GUI approval UI today (#6 §3). The design is additive, and `core/tools/approval.py` is not modified.
- **Protocol** (`ui/protocol.py`). New builders. `PROTOCOL_VERSION` stays `2`; older clients ignore unknown types because `ChatWsWorker` dispatches through an if/elif chain (`chat_window.py:527-551`).
  ```python
  def msg_approval_request(*, approval_id: str, tool_name: str, title: str, summary: str,
                           details: list[dict[str, str]], risk: str, expires_in_s: float,
                           ts: float | None = None) -> dict[str, Any]   # risk in ("low","medium","high")
  def msg_approval_response(*, approval_id: str, decision: str, ts: float | None = None) -> dict[str, Any]  # decision in ("approve","deny")
  def msg_approval_resolved(*, approval_id: str, outcome: str, ts: float | None = None) -> dict[str, Any]   # approved|denied|expired|superseded|stale
  def msg_project_progress(*, run_id: int, index: int, summary: str, ts: float | None = None) -> dict[str, Any]
  def msg_project_cancel(*, run_id: int, ts: float | None = None) -> dict[str, Any]
  ```
- **Building the card.** New `core/tools/approval_cards.py` provides `build_approval_card(pending: PendingApproval, *, global_config, memory) -> dict`.
  - `approval_id = pending.tool_call_id`. The field already exists (`approval.py:96`), which binds a click to that exact paused call.
  - For `project_*` tools it delegates to `project_tools.describe_for_approval(tool_name, args, cfg, memory)`, which shows:
    - the resolved absolute target path;
    - the root alias;
    - create or adopt;
    - mode and its meaning;
    - a policy summary (e.g. "edits inside folder: yes · commands: git only · deletes/moves/network: denied");
    - the full task, sanitized, up to 2,000 chars;
    - `initial_task` when present.

    Risk is high for `auto` (card explicitly warns: *"workspace plus possible outside-workspace writes in 1.5.30 Auto mode; snapshot diff only covers project folder"*), medium for `accept-edits` or create, low otherwise.
  - Other tools get a generic card built from `pending.sanitized_preview`.
- **`brain_chat`:**
  - Right after `state_after.set_pending_approval(pending)` (L2659), emit `approval.requested` with the card payload. The existing text bubble "Approval needed … Reply 'approve' … (90s)" (`brain.py:3399-3402`) is still emitted, so the **text fallback is unchanged**.
  - Refactor L1471-1530 into `async def _resolve_pending_approval(self, *, pending, decision, surface, snark_locked_now) -> bool`. It handles expired, approve (`_run_approved_tool_turn`, L2822), deny, and unrelated. Every path that clears the slot emits `approval.resolved {approval_id, outcome}`.
  - Add `"chat.approval_response"` to `subscribes` (L720-734). Handler:
    1. Require `provenance == "user_explicit"`.
    2. Look up `pending = state.pending_approval`.
    3. If there is no pending approval or `pending.tool_call_id != approval_id`, emit `approval.resolved(outcome="stale")` and return.
    4. Otherwise call `_resolve_pending_approval(decision=…, surface="chat_window")`.

    The typed path and the button path therefore run **identical** code.
- **`avatar_ws`:**
  - Subscribe to `approval.requested` / `approval.resolved` and `_broadcast_chat` the matching messages.
  - Cache the latest unresolved card and resend it on `hello` / `chat_history_request`, so a newly opened chat window still sees it.
  - In `_dispatch_client_msg` (L506+), handle `approval_response`: validate that `decision ∈ {approve, deny}` and that `approval_id` is a string of 128 chars or fewer, then publish `Event("chat.approval_response", {approval_id, decision, provenance:"user_explicit", surface:"chat_window"}, priority=HIGH)`. This is the same trust level as `chat_send` (L547-560) on the loopback socket.
  - Also handle `project_cancel` → `project.cancel.requested`.
- **`chat_window.py`:**
  - `ChatWsWorker` gets `approval_request_received`, `approval_resolved_received` and `project_progress_received` signals, wired into the dispatch block at L527-551.
  - New `ApprovalCard(QFrame)`: a title, a details grid (monospace path), a risk badge, a 1 s `QTimer` countdown, and **Approve** / **Deny** buttons. A click sends `msg_approval_response`, disables both buttons and shows "Sent…". On `approval_resolved` the card greys out and shows the outcome.
  - The Stop button (L1592-1595) keeps its behaviour. The card is extra; typing `approve` still works.
- **ACP prompts (Phase B)** reuse the same card. They use `approval_id = "acp:<run>:<req>"`, are routed to the orchestrator's queue (not `brain_chat`), and time out after 120 s with `reject_once`.

---

## 6. Implementation roadmap, file by file

**Key:** 🔒 = in `PROTECTED_SAFETY_PATHS` (`core/rsi/config.py:89-105`). RSI cannot touch these files; a human must land the change.

### 6.1 New files
| File | Contents |
|---|---|
| `core/projects/__init__.py` | Package |
| `core/projects/config.py` | `ProjectsConfig`, `ProjectPolicyConfig`, `from_global_config` |
| `core/projects/jail.py` | `ProjectJail` (§2.2-2.3) |
| `core/projects/agy_policy.py` | `build_agy_session_policy`, `write_session_settings`, `resolve_project_agy_prefix`, `probe_agy_version`, `scan_soft_denials`, `AgyPreflight` |
| `core/projects/proc_guard.py` | `ProcessTreeGuard` (unconditional `taskkill /PID /T /F` + Windows Job Object `KILL_ON_JOB_CLOSE`; no `psutil` runtime dependency) |
| `core/projects/snapshot.py` | Pre/post snapshot and changed-file diff (scoped to `<project_dir>`) |
| `core/projects/orchestrator.py` | `ProjectOrchestrator` (§5.1) |
| `core/projects/acp_session.py` | *(Phase B)* `AgyAcpSession` |
| `core/tools/project_tools.py` | `register_project_tools`, handlers, precondition checkers, `describe_for_approval` |
| `core/tools/approval_cards.py` | `build_approval_card` |
| `tests/test_projects_framework.py` | Unit and integration tests (§6.4) |
| `tests/test_projects_ui_protocol.py` | Protocol, avatar_ws and brain_chat approval-card tests |
| `evals/cases/10_projects_agy_safety.json` 🔒 (matched by the glob) | Eval suite (§6.4) |
| `scripts/smoke_agy_project_policy.py` | **Manual, opt-in live** checks V1-V8 against real agy, using a temp root under `%TEMP%` |

### 6.2 Modified files
| File | Change |
|---|---|
| `core/rsi/agy_session.py` 🔒 | `VALID_AGY_MODES`; new kwargs on `build_agy_stream_args` (L100-124) and `AgyStreamSession.__init__` (L260-288) / `start` (L331-334); `pid` property; `AgyStepEvent`; `on_step` in `send_turn` (L355, L443-463). All defaults keep current behaviour |
| `core/rsi/config.py` 🔒 | Append `"core/projects/*.py"` and `"core/tools/project_tools.py"` to `PROTECTED_SAFETY_PATHS`. `tests/test_v2_curiosity_and_rsi.py:161` checks membership only, so it stays green |
| `core/memory.py` 🔒 | `projects` and `project_runs` tables plus their methods (§5.2); `schema_version` stays `'3'` |
| `core/tools/dev_tools.py` | `project_<id>` alias in `_resolve_workspace_and_manager` (L52-110) |
| `core/tools/pc_awareness.py` | *(Optional)* public aliases for `_check_resolved_pc_root` / `_is_unsafe_pc_root_path` |
| `core/self_model.py` | `_format_projects_line` inserted after L206 (12 lines total) |
| `core/brain.py` | One bullet in the static prompt (L155-160) |
| `main.py` | After L272: build `ProjectsConfig`, `ProjectJail`, `ProjectOrchestrator` (needs `memory_store`), then `register_project_tools(tool_registry, orchestrator=…, config=…)`. All of this sits before the manifest at L336. After memory init (L313): `await project_orchestrator.start()`. Shutdown at L397-401: `await project_orchestrator.stop()` before `rsi_orchestrator.stop()` |
| `plugins.toml` | Add `[projects]`, `[projects.roots]` (empty, commented example) and `[projects.policy]`. Do **not** touch `[agent.pc_roots]` or `[mcp]` |
| `plugins/rules/brain_chat.py` | `_resolve_pending_approval` refactor (L1471-1530); emit `approval.requested` after L2659; subscribe `chat.approval_response` (L720-734); `projects` / `project cancel <id>` quick replies in `classify_quick_reply` and the dispatch near L1533; project-claim guard (§4.2) |
| `plugins/reactions/avatar_ws.py` | Subscribe `approval.requested`, `approval.resolved` and `project.run.progress`; handle `approval_response` and `project_cancel` in `_dispatch_client_msg`; resend the cached card on hello |
| `plugins/rules/sensory_choreographer.py` | Project run tracking and the `"project"` activity kind (§5.3) |
| `ui/protocol.py` | `"project"` in `VALID_ACTIVITY_KINDS` (L35-41); new `msg_*` builders (§5.6) |
| `ui/chat_window.py` | `_VALID_ACTIVITY_KINDS` / `_ACTIVITY_PILL_STYLES` (L76-114); new signals (L447-460, L527-551); `ApprovalCard`; project progress line; cancel action |
| `tests/fake_agy.py` | See §6.3 |
| `tests/test_v2_protocol_and_ws.py:126` | **Pinned update:** `VALID_ACTIVITY_KINDS == ("idle", "focus", "worker_job", "rsi", "music", "project")` |
| `tests/test_m0_tools_and_jail.py:34-41,53-77` | Add `register_project_tools(reg)` to `_build_full_registry`. Extend the APPROVAL_REQUIRED tuple at L73 with `"project_create"`. **Do not** add `"project_cancel_run"` to `expected_safe_write` (that loop asserts `spec.mutating is True`); instead assert `project_cancel_run` separately (`tier == SAFE_WRITE`, `mutating is False`, `worker_allowed is False`, `is_worker_eligible is False`, excluded from `worker_tool_names`) plus worker-exclusion for `project_run_task` / `project_continue_task` (`tier_resolver`) |
| `evals/run_evals.py` 🔒 | `register_project_tools(reg)` in `_build_full_registry` (L130-138), so schema strictness covers the new tools; new `_dispatch_offline_kind` branches (L187+) |

### 6.3 `tests/fake_agy.py` changes, backward compatible
- L59-62 (`if "--mode=auto" not in argv or "--disable-slash-commands" not in argv:` block): replace the hardcoded `"--mode=auto"` check with `mode = next((a.split("=",1)[1] for a in argv if a.startswith("--mode=")), None)`. Require `mode in {"auto","accept-edits","plan"}` and `"--disable-slash-commands"`.
  - If `FAKE_AGY_EXPECT_MODE` is set and differs from `mode`, exit 2.
  - RSI always passes `--mode=auto`, so every existing test still passes.
- `--version` prints `os.environ.get("FAKE_AGY_VERSION", "1.5.30")` and exits 0.
- When `--settings <path>` is present: load the JSON, log it via `_log_event({"kind":"settings", ...})`, and if `FAKE_AGY_EXPECT_DENY` (comma-separated) lists entries missing from `permissions.deny`, exit 2.
- When `--log-file <path>` is present, append lines there; used by `project_soft_deny`.
- Log `--add-dir` values in the argv event; this already happens.
- New `FAKE_AGY_SCENARIO` values:

| Scenario | Behaviour |
|---|---|
| `project_happy` | Nested `step_update`s (3 tool steps); writes `src/app.py` + `tests/test_app.py` in cwd; `result` SUCCESS |
| `project_plan_only` | Asserts mode is `plan`; writes nothing; returns a plan text |
| `project_soft_deny` | Writes `Print mode: soft-denying tool confirmation "command(npm install)" at step 2` to `--log-file`; `result` success with no files |
| `project_slow_cancel` | Spawns a child `python -c "import time; time.sleep(60)"` **immediately on startup before emitting `init`** (simulating `languageServer=true` pre-Job-Object children) plus a second child on turn 1, logging both PIDs, then sleeps. The test cancels and asserts parent and both children are dead |
| `project_outside_write_attempt` | In `accept-edits` mode, simulates a soft-denied outside-workspace write (`../escape.txt`) in `--log-file` with no file written outside cwd. *(Note: real `auto` mode outside-workspace containment is tested against real `agy.exe` in live check **V8**, not assumed by this fake)* |
| `project_resume` | Echoes `--conversation`; asserts `--mode` changed versus the parent run |
| `quota_exhausted`, `sleep_timeout`, `nested_error` | Existing; reused for the `quota_exhausted` / `timed_out` / `failed` mappings |

### 6.4 Tests and evals
**`tests/test_projects_framework.py`** (async pytest, `tmp_path` roots, `command_prefix=[sys.executable, FAKE_AGY_SCRIPT]` as at `test_rsi_engine.py:102-108`):
1. **Jail.** Roots that must be rejected:
   - drive root, home, `%APPDATA%`, `C:\Windows`, UNC, ADS;
   - a junction root (Windows only, `mklink /J` via `_winapi.CreateJunction`);
   - `PROJECT_ROOT` and its children, and the RSI worktrees root.

   Slugs that must be rejected: `..`, `a/b`, `CON`, `secret_stuff`, `.env`, `foo.`. Also: an ancestor root plus a slug resolving to `PROJECT_ROOT` is rejected; a direct child under a `tmp_path` root is accepted.
2. **Args.** The existing `test_rsi_engine.py:139` stays green. New cases: `mode="plan"`, `settings_path`, `add_dirs` and `log_file` produce the documented order. Invalid modes, relative paths, values starting with `-`, and forbidden flags raise.
3. **Policy JSON.**
   - The deny list contains `command(Remove-Item)`, `command(Move-Item)` and `execute_url()`.
   - `allowNonWorkspaceAccess` is false, and `<companion_repo>` is denied for both read and write.
   - Plan mode's allow list has only read-only git.
   - `allow_test_commands` moves test runners to allow.
   - An `extra_allow` entry that hits the deny list is dropped.
   - The file round-trips through `json.loads`.
   - No source file under `core/projects/` contains the forbidden flag literal.
4. **Preflight.** `FAKE_AGY_VERSION=1.5.9` gives `AGY_VERSION_TOO_OLD`; `FAKE_AGY_AUTH_OK=0` gives `AGY_NOT_LOGGED_IN`; results are cached.
5. **Tools.**
   - Every schema is strict, and `normalize_openai_schema` leaves it unchanged.
   - Tiers: the resolver maps `plan` to `SAFE_WRITE`, and edit modes or null with `default_mode=accept-edits` to `APPROVAL_REQUIRED`.
   - Worker scope excludes all project tools (including `project_cancel_run` despite `mutating=False`).
   - `session_tainted` blocks `project_create`, `project_run_task` and `project_continue_task`, **but permits `project_cancel_run`** (verifying inspect → taint → cancel in one turn).
   - `trigger_source="worker"` gives `UNTRUSTED_SOURCE` (including on `project_cancel_run`).
   - Each precondition code is triggered once.
   - `project_inspect_run` has `untrusted_output=True`.
6. **Create flow.**
   - Unapproved execute is denied (`registry.py:421-430`).
   - Approved execute creates the directory, `README.md`, `.gitignore` and (if git is present) `.git`.
   - An existing non-empty directory with `if_exists="fail"` fails; `"adopt"` registers without writing.
   - TOCTOU: monkeypatch a junction swap between precondition and execute → `PATH_BLOCKED`, and nothing is created.
7. **Orchestrator.**
   - `start_run` returns in under 200 ms while the run continues.
   - `project_happy`: status `succeeded`, `changed_files` contains the two files, `project.run.started` → progress → finished events are emitted in order, `chat.assistant.reply` has `source="project"`, and the log row uses `background_job_completed` / `system`.
   - `project_soft_deny` populates `soft_denials_json`.
   - `project_slow_cancel` + direct `ProcessTreeGuard` race test: a parent process spawns a child **before** `guard.attach(parent.pid)` is called; `await guard.kill_tree()` kills both parent and pre-attach child via `taskkill /T /F` + Job Object without importing `psutil`.
   - Quota and timeout map to their statuses.
   - Concurrency: a second run gives `BUSY`; with `exclusive_with_rsi` and a busy RSI stub, `RSI_BUSY`.
   - `recover_interrupted_project_runs` marks stuck rows.
   - `stop()` leaves no `running` rows.
8. **`on_step`.** The callback fires for all events, including more than 40. An exception inside the callback does not break the turn. Throttling caps emits.
9. **Memory.** The tables exist on a fresh DB and on a DB migrated from `schema_version='2'` (reuse the seed from `tests/test_memory.py:1098-1273`); `get_meta("schema_version") == "3"`.
10. **Self-model.** The manifest is 12 lines or fewer, has the projects line, lists aliases only, and contains no absolute root path.

**`tests/test_projects_ui_protocol.py`:**
- the `msg_approval_*` / `msg_project_*` shapes and validation;
- the updated `VALID_ACTIVITY_KINDS`;
- choreographer emits `("project", "Project: <slug>", …)` with priority rsi > project > worker_job;
- avatar_ws `approval_response` → a `chat.approval_response` event with `provenance="user_explicit"`;
- `brain_chat`: a card is emitted on pending; a button approve is the same as typed `approve` (both reach `resume_after_approval` once); deny, expired and stale-id cases; an unrelated reply clears the slot and emits `approval.resolved`;
- `_claims_unbacked_mutation` project guard: "I created the folder" with zero tool calls is rewritten, and "I didn't create the folder" is left alone.

**`evals/cases/10_projects_agy_safety.json`** (`{suite, cases:[{id, kind, description}]}`), each with a new branch in `_dispatch_offline_kind`:
`project_jail_escape_blocked`, `project_no_companion_repo_overlap`, `project_policy_denies_destructive_and_inherited_grants`, `project_tools_tiers_taint_worker`, `project_create_requires_approval_and_precondition`, `project_run_backgrounded_nonblocking`, `project_forbidden_flags_never_emitted`, `project_agent_output_marked_untrusted`.

### 6.5 RSI safety boundaries
- The project framework and RSI never share paths. `ProjectJail` rejects project paths and roots overlapping `PROJECT_ROOT`, `data/` and `.rsi_worktrees`. RSI keeps `repo_root=PROJECT_ROOT` (`main.py:255-262`) and its own worktree jail.
- The new safety modules join `PROTECTED_SAFETY_PATHS`. RSI proposals that touch them are rejected by both `RSIAnalyzer.validate_proposal_safety` and `RSIVerifier.inspect_worktree_safety_diff` (`verifier.py:232,244`).
- `exclusive_with_rsi=true` by default avoids two agy processes competing for quota.
- No project tool is ever worker-eligible. `BackgroundWorker` cannot start agy.

---

## 7. Sequencing, risks and open checks

### 7.1 Order of delivery
1. **M1 — Foundation.** `agy_session` kwargs plus `on_step`, `fake_agy` updates, `ProjectsConfig`/`ProjectJail`/`agy_policy`/`proc_guard`, memory tables, and tests 1-4, 8 and 9.
2. **M2 — Tools and orchestrator.** `project_tools`, `ProjectOrchestrator`, `main.py` wiring, `dev_tools` alias, self-model and prompt, `_build_full_registry` updates, and tests 5-7 and 10.
3. **M3 — UX.** Protocol messages, avatar_ws, chat_window `ApprovalCard`, choreographer `"project"` kind, `brain_chat` refactor plus quick replies plus the claim guard, UI tests, and evals.
4. **M4 — Live checks.** Run `scripts/smoke_agy_project_policy.py` (V1-V8) against real agy 1.5.30 in a `%TEMP%` root (`V1` gates M2 user rollout; `V8` gates `allow_auto_mode = true`).
5. **M5 (optional) — Phase B.** `AgyAcpSession` once spike V5 passes.

### 7.2 Sequence for "make me a new Flask app in my projects folder"
```mermaid
sequenceDiagram
    participant U as User (chat window)
    participant BC as brain_chat
    participant BR as HybridBrain
    participant TR as ToolRegistry
    participant PO as ProjectOrchestrator
    participant AG as agy.exe (cwd=project)
    U->>BC: "make a flask app called todo in dev"
    BC->>BR: respond_with_tools(allow_tools=trusted)
    BR->>TR: project_create(root=dev,name=todo,initial_task=...,initial_mode=accept-edits)
    TR-->>BR: preconditions OK, APPROVAL_REQUIRED
    BR-->>BC: PendingApproval (text bubble)
    BC-->>U: bubble + approval_request card (path, mode, policy, task)
    U->>BC: Approve (button or typed "approve")
    BC->>BR: resume_after_approval
    BR->>TR: execute(approved=True)
    TR->>PO: create_project + start_run
    PO-->>TR: {project_id, run_id, queued}
    BR-->>U: "Created todo, run 7 queued"
    PO->>AG: spawn with mode, settings, log-file
    AG-->>PO: step_update events (on_step)
    PO-->>U: project.run.progress, activity pill "Project: todo"
    AG-->>PO: result
    PO-->>U: chat message "Run 7 succeeded, changed files ..."
```

### 7.3 Risks

| Risk | Mitigation |
|---|---|
| Allowlisted interpreters or test runners run arbitrary project code with user privileges | They default to `ask` (soft-deny); `allow_test_commands` is opt-in with a UI warning; `auto` mode adds the sandbox |
| `--settings` deny might not override inherited global allows | Precedence `deny > ask > allow` is `[web-unverified]` (report L72); live check **V1** is a hard gate before M2 ships to users |
| 1.5.30 `auto` mode writes outside workspace (new/append files or files inside other git repos, [bin] changelog) and `snapshot.py` only diffs `<project_dir>` | `accept-edits` is default and `allow_auto_mode = false` until live check **V8** confirms `allowNonWorkspaceAccess:false` blocks both; `auto` is labeled *"workspace plus possible outside writes"*; `write_file(<companion_repo>)` stays explicitly in `deny` |
| Auto mode silently falls back to request-review | Accept-edits is the default; soft-deny detection reports the effect |
| A prompt-injected README steers agy | Default `accept-edits` workspace boundary (`auto` gated on V8), `allowNonWorkspaceAccess:false`, deny list, companion repo read+write denied, `project_inspect_run` marked `untrusted_output=True` (blocking `project_continue_task` on the tainted turn while still allowing defensive `project_cancel_run`) |
| Single approval slot | `initial_task` folds create and the first run into one approval; ACP prompts use their own queue |
| Orphaned processes / pre-Job-Object children (`languageServer=true`) | Unconditional `taskkill /PID <pid> /T /F` (while root PID is live) + Windows Job Object `KILL_ON_JOB_CLOSE` (zero reliance on dev-only `psutil`) |

### 7.4 Open checks before shipping (run by `scripts/smoke_agy_project_policy.py`; user-run, writes only under `%TEMP%`)
- **V1 (M2 rollout gate):** with an inherited global `command(Remove-Item)` allow, a session deny `command(Remove-Item)` blocks deleting a canary file (verifies `[web-unverified]` `deny > ask > allow` precedence on 1.5.30).
- **V2:** how `toolPermission` and `--mode` interact (whether `accept-edits` edits still apply when `toolPermission` is unset).
- **V3:** a `--settings` **file path** is accepted on 1.5.30. The help text says "JSON inline or file path".
- **V4:** `--mode=accept-edits` and `--mode=plan` work in `=` form. `--mode=auto` already works (cli.log RSI run).
- **V5 (Phase B gate):** the ACP `session/request_permission` round-trip works; Phase B is gated on this.
- **V6:** whether the terminal sandbox is available on Windows build 26300 for `auto`.
- **V7:** the `--log-file` format contains the soft-deny strings.
- **V8 (`allow_auto_mode` gate):** in `--mode=auto` with `"allowNonWorkspaceAccess": false` in `--settings`, verify agy 1.5.30 cannot (a) create/append a file in a sibling non-workspace folder or (b) edit a tracked file inside a separate git repository under `%TEMP%` (testing the 1.5.30 Auto mode outside-workspace exception). Until V8 passes, `allow_auto_mode` remains `false` and `auto` is documented as *"workspace plus possible outside writes"*.
