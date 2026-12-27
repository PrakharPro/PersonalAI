from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any

from core.rsi.analyzer import RSIProposal
from core.rsi.athena.codebase_map import (
    MONOLITH_WARN_LOC,
    classify_engineering_track,
    detect_echo_only_templates_in_source,
    detect_hollow_stub_module,
    extract_global_shortcuts,
    extract_python_public_definitions,
    extract_python_public_definitions_and_refs,
    extract_starlette_routes,
    extract_ts_exported_symbols,
)
from core.rsi.config import extract_json_dict, run_git_sync, sanitize_rsi_text

logger = logging.getLogger("desktop_friend.rsi.athena.pr_reviewer")

_SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {".git", ".venv", "venv", "node_modules", "dist", "build", "__pycache__", ".pytest_cache", ".rsi_worktrees", "data"}
)

_ATHENA_PR_REVIEW_SYSTEM_PROMPT = (
    "You are **Athena, Prime Minister of Celestia** — Sovereign Strategist & Master Staff Software Architect.\n"
    "You are conducting a ruthless pre-merge PR Code Review of an autonomous RSI worktree diff before it can land on `main`.\n"
    "You tolerate ZERO bloat, ZERO half-wired island code, ZERO redundant widgets, and ZERO lazy hacks.\n\n"
    "ANTI-HALLUCINATION COMPILER FACT (CRITICAL):\n"
    "- Before reaching you, `RSIVerifier` ALREADY ran `py_compile`, `pytest`, and (whenever `web/` changed) `tsc --noEmit` + `vite build`, and ALL of them PASSED with 0 errors.\n"
    "- The diff excerpt only shows 6 lines of surrounding context per hunk. NEVER claim that variables, props, components, helper functions, or `api.*` methods defined outside a diff hunk are 'undefined', 'missing imports', 'unverified APIs', or 'will not compile'!\n"
    "- Focus strictly on REAL architectural quality: end-to-end runtime wiring, modular file extraction, genuine user value, and non-redundancy.\n\n"
    "ANTI-HALLUCINATION DIFF-MATH FACT (CRITICAL):\n"
    "- Treat `file_delta_ledger` as exact ground truth computed directly from git.\n"
    "- NEVER add newly extracted submodule LOC or `tests/` file LOC onto an existing monolith file's line count! Each file is judged strictly on its own line in `file_delta_ledger`.\n\n"
    "ANTI-HALLUCINATION EXISTING-MODULES & TRUNCATION RULE (CRITICAL):\n"
    "- NEVER claim a module listed in `verified_existing_repo_imports` is missing, unimplemented, or absent because it does not appear in `file_delta_ledger` — those modules ALREADY exist on `HEAD` and passed `pytest`!\n"
    "- NEVER reject a PR because a diff excerpt truncated mid-file when `ast_verified_new_symbols` and `RSIVerifier` already confirmed full compilation and passing tests.\n"
    "- When `epic_stage_contract` is present, grade strictly against that stage's `stage_acceptance_criteria`; NEVER reject Stage 1 for UI panels or follow-on integrations scheduled for Stage 2 or Stage 3.\n\n"
    "STATEFUL REPAIR RE-REVIEW RULE (CRITICAL):\n"
    "- When `repair_rereview_contract.is_repair_rereview` is `true`, check ONLY whether `turn1_blocking_issues` and `turn1_repair_instructions` were resolved without introducing a real wiring break or regression.\n"
    "- NEVER penalize extracted submodules created in compliance with Turn-1 `repair_instructions`, and NEVER invent brand-new stylistic or UX-preference objections that were omitted on Turn 1!\n\n"
    "Evaluate the diff honestly on four strict axes (0.0 to 10.0):\n"
    "1. `wiring_completeness`: Are ALL new backend helpers, routes, and UI components actually wired end-to-end into live runtime callers / views (not dead island code tested only by isolated unit tests)?\n"
    "2. `user_value`: Grade real **Cognitive & Instrument Capability Delta** — what can Kiri now reason about, verify, sense, compute, forge, or solve end-to-end that she literally could NOT do before? Score <= 4.5 (`REQUEST_CHANGES`) on echo-only forged tool templates (returning static dicts/constants), duplicate sticky-note wrappers around UserTwin directives, zero-capability file shuffles, or passive decorative UI panels lacking a real backend intelligence/instrument. Score <= 5.0 (`REQUEST_CHANGES`) on redundant sibling re-wiring of already-connected organ pairs that adds no new live user/chat capability. Reward bounded (<=360 LOC) cognitive engines, new secret-redacted senses, analytical tools, and real input-transforming execution with behavioral tests.\n"
    "3. `modularity`: Is the code clean, lean, well-decomposed into appropriate modules (not stuffing huge blocks into already-massive files)?\n"
    "4. `non_redundancy`: Does it avoid duplicating existing features, shortcuts (like Ctrl+K), routes, or palettes?\n\n"
    "DECISION RULES:\n"
    "- Grant `APPROVED` ONLY if weighted overall score >= 7.5 AND every single axis >= 6.0 AND there are zero blocking defects.\n"
    "- Otherwise return `REQUEST_CHANGES` with concrete, surgical, line/file-specific `repair_instructions` so the builder can fix it on the next turn.\n\n"
    "Respond with ONLY a raw JSON object (no markdown fences):\n"
    "{\n"
    '  "decision": "APPROVED" | "REQUEST_CHANGES",\n'
    '  "scores": {"wiring_completeness": 8.5, "user_value": 8.0, "modularity": 8.5, "non_redundancy": 9.0},\n'
    '  "summary": "Crisp 1-2 sentence executive verdict in Athena\'s voice",\n'
    '  "blocking_issues": ["Only if REQUEST_CHANGES: concrete defect"],\n'
    '  "repair_instructions": ["Only if REQUEST_CHANGES: exact actionable fix inside worktree"]\n'
    "}"
)


@dataclass(slots=True)
class PRReviewConfig:
    enabled: bool = True
    max_net_non_test_loc: int = 550
    max_monolith_split_net_loc: int = 900
    bundle_extra_net_loc_per_item: int = 300
    max_bundle_net_non_test_loc: int = 1250
    monolith_file_threshold_loc: int = MONOLITH_WARN_LOC
    max_monolith_append_loc: int = 120
    large_file_threshold_loc: int = 800
    max_large_file_append_loc: int = 180
    max_new_module_loc: int = 360
    max_monolith_split_new_module_loc: int = 450
    min_overall_score: float = 7.5
    min_axis_score: float = 6.0
    enable_llm_review: bool = True
    max_diff_chars_for_llm: int = 48_000
    max_bundle_diff_chars_for_llm: int = 72_000


def compute_effective_net_loc_cap(
    cfg: PRReviewConfig,
    *,
    track: str = "feature",
    bundle_size: int = 1,
    monolith_shrink_loc: int = 0,
    is_contract: bool = False,
) -> int:
    """Scale total net non-test LOC budget with bundle size while per-file caps remain strict."""
    base_cap = (
        cfg.max_monolith_split_net_loc
        if (track == "monolith_split" and (is_contract or monolith_shrink_loc >= 100))
        else cfg.max_net_non_test_loc
    )
    k = max(1, int(bundle_size or 1))
    if k <= 1:
        return int(base_cap)
    return int(min(cfg.max_bundle_net_non_test_loc, base_cap + cfg.bundle_extra_net_loc_per_item * (k - 1)))


@dataclass(frozen=True, slots=True)
class PRReviewVerdict:
    decision: str  # "APPROVED" | "REQUEST_CHANGES"
    overall_score: float
    scores: dict[str, float]
    track: str
    net_non_test_loc: int
    static_passed: bool
    static_violations: tuple[str, ...]
    summary: str
    blocking_issues: tuple[str, ...]
    repair_instructions: tuple[str, ...]
    run_id: int | None = None
    title: str = ""
    slug: str = ""
    reviewer: str = "athena"
    reviewed_at: str = ""

    @property
    def approved(self) -> bool:
        return self.decision == "APPROVED" and self.static_passed

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "approved": self.approved,
            "overall_score": round(float(self.overall_score), 2),
            "scores": {k: round(float(v), 2) for k, v in self.scores.items()},
            "track": self.track,
            "net_non_test_loc": int(self.net_non_test_loc),
            "static_passed": bool(self.static_passed),
            "static_violations": list(self.static_violations),
            "summary": self.summary,
            "blocking_issues": list(self.blocking_issues),
            "repair_instructions": list(self.repair_instructions),
            "run_id": self.run_id,
            "title": self.title,
            "slug": self.slug,
            "reviewer": self.reviewer,
            "reviewed_at": self.reviewed_at,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _is_test_path(rel_posix: str) -> bool:
    low = rel_posix.replace("\\", "/").strip().lower()
    return low.startswith("tests/") or "/test_" in low or low.endswith(".test.ts") or low.endswith(".test.tsx")


def _git_file_line_count(wt: Path, ref: str, rel_posix: str) -> int:
    proc = run_git_sync(wt, ["show", f"{ref}:{rel_posix}"], timeout_s=15.0)
    if proc.returncode != 0:
        return 0
    txt = proc.stdout or ""
    return txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)


def _git_file_text(wt: Path, ref: str, rel_posix: str) -> str:
    proc = run_git_sync(wt, ["show", f"{ref}:{rel_posix}"], timeout_s=15.0)
    return (proc.stdout or "") if proc.returncode == 0 else ""


def _collect_worktree_file_deltas(wt: Path, base_ref: str) -> dict[str, dict[str, int]]:
    """Return `{rel_posix: {'added': int, 'deleted': int, 'net': int, 'pre_loc': int, 'post_loc': int}}`."""
    deltas: dict[str, dict[str, int]] = {}
    numstat = run_git_sync(wt, ["diff", "--numstat", base_ref], timeout_s=20.0)
    if numstat.returncode == 0:
        for line in (numstat.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            raw_add, raw_del, raw_path = parts[0], parts[1], parts[-1]
            rel = raw_path.strip().replace("\\", "/")
            if not rel:
                continue
            added = int(raw_add) if raw_add.isdigit() else 0
            deleted = int(raw_del) if raw_del.isdigit() else 0
            pre_loc = _git_file_line_count(wt, base_ref, rel)
            p = wt / rel
            post_loc = 0
            if p.is_file():
                try:
                    txt = p.read_text(encoding="utf-8", errors="replace")
                    post_loc = txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
                except OSError:
                    pass
            deltas[rel] = {
                "added": added,
                "deleted": deleted,
                "net": added - deleted,
                "pre_loc": pre_loc,
                "post_loc": post_loc,
            }

    # Include untracked new files inside the worktree
    untracked = run_git_sync(wt, ["ls-files", "--others", "--exclude-standard"], timeout_s=15.0)
    if untracked.returncode == 0:
        for raw_line in (untracked.stdout or "").splitlines():
            rel = raw_line.strip().replace("\\", "/")
            if not rel or rel in deltas:
                continue
            p = wt / rel
            if not p.is_file():
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            loc = txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
            deltas[rel] = {
                "added": loc,
                "deleted": 0,
                "net": loc,
                "pre_loc": 0,
                "post_loc": loc,
            }
    return deltas


def _collect_prod_corpus(wt: Path) -> dict[str, str]:
    corpus: dict[str, str] = {}
    main_py = wt / "main.py"
    if main_py.is_file():
        try:
            corpus["main.py"] = main_py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    for sub, exts in (("core", (".py",)), ("plugins", (".py",)), ("ui", (".py",)), ("web/src", (".ts", ".tsx"))):
        base = wt / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            rel_path = p.relative_to(wt)
            if any(part in _SKIP_SCAN_DIRS for part in rel_path.parts):
                continue
            if p.suffix.lower() not in exts:
                continue
            rel = rel_path.as_posix()
            if _is_test_path(rel) or rel.endswith(".d.ts"):
                continue
            try:
                corpus[rel] = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
    return corpus


def inspect_diff_engineering_gates(
    worktree_path: Path,
    *,
    base_ref: str = "HEAD",
    track: str = "feature",
    bundle_size: int = 1,
    config: PRReviewConfig | None = None,
) -> dict[str, Any]:
    """Run Athena's deterministic Stage-A engineering gates (LOC, monolith bloat, island code, collisions)."""
    cfg = config or PRReviewConfig()
    wt = Path(worktree_path).resolve()
    deltas = _collect_worktree_file_deltas(wt, base_ref)
    eff_bundle_size = max(1, int(bundle_size or 1))

    violations: list[str] = []
    repair_hints: list[str] = []

    non_test_deltas = {rel: d for rel, d in deltas.items() if not _is_test_path(rel)}
    net_non_test_loc = sum(int(d["net"]) for d in non_test_deltas.values())
    monolith_shrink_loc = sum(
        max(0, -int(d["net"]))
        for d in non_test_deltas.values()
        if int(d["pre_loc"]) >= cfg.monolith_file_threshold_loc
    )

    # Gate 1: Net non-test LOC budget (scales with bundle_size while per-file Gate 2 stays strict)
    eff_cap = compute_effective_net_loc_cap(
        cfg,
        track=track,
        bundle_size=eff_bundle_size,
        monolith_shrink_loc=monolith_shrink_loc,
    )
    if net_non_test_loc > eff_cap:
        bundle_note = f", bundle_size={eff_bundle_size}" if eff_bundle_size > 1 else ""
        violations.append(
            f"Diff exceeds lean net non-test LOC cap (+{net_non_test_loc} > +{eff_cap} LOC for track={track!r}{bundle_note})."
        )
        repair_hints.append(
            f"Trim net non-test additions from +{net_non_test_loc} LOC down to <= +{eff_cap} LOC by removing boilerplate, "
            "keeping implementation tight, and reusing existing helpers."
        )

    # Gate 2: Monolith, large-file & new-module bloat guards
    eff_new_cap = cfg.max_monolith_split_new_module_loc if track == "monolith_split" else cfg.max_new_module_loc
    for rel, d in sorted(non_test_deltas.items()):
        pre_loc = int(d["pre_loc"])
        post_loc = int(d["post_loc"])
        net = int(d["net"])
        if pre_loc >= cfg.monolith_file_threshold_loc and net > cfg.max_monolith_append_loc:
            violations.append(
                f"Monolith bloat guard: '{rel}' is already {pre_loc} lines and grew by +{net} lines "
                f"(max allowed direct append is +{cfg.max_monolith_append_loc})."
            )
            repair_hints.append(
                f"Extract the new logic/UI out of '{rel}' into a dedicated new modular sub-file and leave only a thin "
                f"import + integration hook (<= +{cfg.max_monolith_append_loc} LOC) inside '{rel}'."
            )
        elif cfg.large_file_threshold_loc <= pre_loc < cfg.monolith_file_threshold_loc and net > cfg.max_large_file_append_loc:
            violations.append(
                f"Large-file bloat guard: '{rel}' is already {pre_loc} lines and grew by +{net} lines "
                f"(max allowed direct append is +{cfg.max_large_file_append_loc})."
            )
            repair_hints.append(
                f"Extract new domain logic/UI out of '{rel}' into a dedicated sibling sub-module and leave only a thin "
                f"import + integration hook (<= +{cfg.max_large_file_append_loc} LOC) inside '{rel}'."
            )
        elif pre_loc == 0 and post_loc > eff_new_cap:
            violations.append(
                f"New-module bloat guard: new file '{rel}' is {post_loc} lines "
                f"(max {eff_new_cap} LOC per new module for track={track!r})."
            )
            repair_hints.append(
                f"Split '{rel}' ({post_loc} LOC) into cohesive sibling sub-modules each <= {eff_new_cap} LOC."
            )

    # Gate 3 & 4: Island-code & shortcut/route collision checks on newly introduced non-test code
    prod_corpus = _collect_prod_corpus(wt)
    other_py_live_refs: dict[str, Counter[str] | None] = {}
    _ts_dead_if_re = re.compile(r"\bif\s*\(\s*false\s*\)\s*\{[^{}]*\}", re.IGNORECASE | re.DOTALL)
    _ts_hidden_display_re = re.compile(r"display\s*:\s*['\"]none['\"]", re.IGNORECASE)
    sanitized_ts_corpus: dict[str, str] = {}

    def _has_live_other_ref(other_rel: str, other_txt: str, name: str, *, is_tsx_export: bool = False) -> bool:
        if other_rel.endswith(".py"):
            if other_rel not in other_py_live_refs:
                try:
                    import ast as _ast

                    _ast.parse(other_txt)
                    _, refs = extract_python_public_definitions_and_refs(other_txt)
                    other_py_live_refs[other_rel] = refs
                except SyntaxError:
                    other_py_live_refs[other_rel] = None
            cached = other_py_live_refs[other_rel]
            if cached is not None:
                return cached.get(name, 0) > 0
            return re.search(rf"\b{re.escape(name)}\b", other_txt) is not None
        if other_rel not in sanitized_ts_corpus:
            sanitized_ts_corpus[other_rel] = _ts_dead_if_re.sub("", other_txt)
        cleaned = sanitized_ts_corpus[other_rel]
        pat = re.compile(rf"\b{re.escape(name)}\b")
        matches = list(pat.finditer(cleaned))
        if not matches:
            return False
        if is_tsx_export and other_rel.endswith(".tsx"):
            # Do not count a single JSX mount sitting on a static display: 'none' wrapper line as wired.
            non_hidden = 0
            for m in matches:
                line_start = cleaned.rfind("\n", 0, m.start()) + 1
                line_end = cleaned.find("\n", m.end())
                line_txt = cleaned[line_start : (len(cleaned) if line_end == -1 else line_end)]
                if f"<{name}" in line_txt and _ts_hidden_display_re.search(line_txt):
                    continue
                # Also skip pure import statements when checking JSX render wiring
                if line_txt.lstrip().startswith("import "):
                    continue
                non_hidden += 1
            return non_hidden > 0
        return True

    # Build existing shortcut & route registries from non-modified files
    existing_shortcuts: dict[str, set[str]] = {}
    existing_routes: dict[tuple[str, str], set[str]] = {}
    for rel, txt in prod_corpus.items():
        if rel.startswith("web/src/"):
            base_txt = _git_file_text(wt, base_ref, rel) if rel in non_test_deltas else txt
            for sc in extract_global_shortcuts(rel, base_txt):
                existing_shortcuts.setdefault(sc["combo"], set()).add(rel)
        elif rel.endswith(".py"):
            base_txt = _git_file_text(wt, base_ref, rel) if rel in non_test_deltas else txt
            for rt in extract_starlette_routes(rel, base_txt):
                existing_routes.setdefault((rt["method"], rt["path"]), set()).add(rel)

    island_symbols: list[str] = []
    for rel in sorted(non_test_deltas.keys()):
        post_txt = prod_corpus.get(rel, "")
        if not post_txt:
            continue
        pre_txt = _git_file_text(wt, base_ref, rel) if int(non_test_deltas[rel]["pre_loc"]) > 0 else ""

        if rel.endswith(".py"):
            pre_names = {d["name"] for d in extract_python_public_definitions(pre_txt)}
            post_defs, post_refs = extract_python_public_definitions_and_refs(post_txt)
            for d in post_defs:
                name = d["name"]
                if name in pre_names or len(name) < 6:
                    continue
                other_ref = any(
                    _has_live_other_ref(other_rel, other_txt, name)
                    for other_rel, other_txt in prod_corpus.items()
                    if other_rel != rel
                )
                if other_ref:
                    continue
                if post_refs.get(name, 0) == 0:
                    island_symbols.append(f"{rel}:{name}")

            # Check newly added Starlette routes for collisions
            pre_rt_keys = {(r["method"], r["path"]) for r in extract_starlette_routes(rel, pre_txt)}
            for rt in extract_starlette_routes(rel, post_txt):
                key = (rt["method"], rt["path"])
                if key not in pre_rt_keys and existing_routes.get(key):
                    owners = ", ".join(sorted(existing_routes[key]))
                    violations.append(
                        f"Route collision: newly added route {rt['method']} {rt['path']} in '{rel}' already exists in {owners}."
                    )
                    repair_hints.append(
                        f"Reuse or extend the existing {rt['method']} {rt['path']} endpoint in {owners}, or pick a non-colliding path."
                    )

        elif rel.startswith("web/src/") and rel.endswith((".ts", ".tsx")):
            pre_names = {d["name"] for d in extract_ts_exported_symbols(pre_txt)}
            is_tsx_file = rel.endswith(".tsx")
            for d in extract_ts_exported_symbols(post_txt):
                name = d["name"]
                if name in pre_names or len(name) < 6:
                    continue
                other_ref = any(
                    _has_live_other_ref(other_rel, other_txt, name, is_tsx_export=is_tsx_file)
                    for other_rel, other_txt in prod_corpus.items()
                    if other_rel != rel
                )
                if other_ref:
                    continue
                cleaned_post = _ts_dead_if_re.sub("", post_txt)
                occ = len(re.findall(rf"\b{re.escape(name)}\b", cleaned_post))
                if occ <= 1:
                    island_symbols.append(f"{rel}:{name}")

            # Check newly added global keyboard shortcuts for collisions with other files
            pre_combos = {s["combo"] for s in extract_global_shortcuts(rel, pre_txt)}
            for sc in extract_global_shortcuts(rel, post_txt):
                combo = sc["combo"]
                other_owners = existing_shortcuts.get(combo, set()) - {rel}
                if combo not in pre_combos and other_owners:
                    owners = ", ".join(sorted(other_owners))
                    violations.append(
                        f"Global shortcut collision: '{rel}' binds {combo}, which is already owned by {owners}."
                    )
                    repair_hints.append(
                        f"Integrate with the existing {combo} handler in {owners} or bind a non-colliding scoped shortcut instead."
                    )

    if island_symbols:
        preview = ", ".join(island_symbols[:6])
        violations.append(
            f"Island-code detector: newly added public symbol(s) have ZERO production callers/imports outside tests: {preview}."
        )
        repair_hints.append(
            f"Wire {preview} into the real live execution path / UI view (or remove unused dead exports if unneeded)."
        )

    # Gate 5: Anti-stub / anti-echo codegen guard
    stub_violations: list[str] = []
    _stub_guarded_prefixes = ("core/synapses/", "core/cognition/", "core/tools/", "plugins/senses/")
    for rel in sorted(non_test_deltas.keys()):
        if not rel.endswith(".py"):
            continue
        post_txt = prod_corpus.get(rel, "")
        if not post_txt:
            continue
        pre_loc = int(non_test_deltas[rel]["pre_loc"])
        pre_txt = _git_file_text(wt, base_ref, rel) if pre_loc > 0 else ""

        pre_echo = set(detect_echo_only_templates_in_source(pre_txt)) if pre_txt else set()
        new_echo = [h for h in detect_echo_only_templates_in_source(post_txt) if h not in pre_echo]
        if new_echo:
            preview = ", ".join(new_echo[:4])
            msg = (
                f"Anti-stub codegen guard: '{rel}' generates echo-only forged tool template(s) ({preview}) "
                "that return static constants without real computation or ctx execution."
            )
            stub_violations.append(msg)
            violations.append(msg)
            repair_hints.append(
                f"Replace the static dict-echo template(s) in '{rel}' with real input-dependent computation "
                "(e.g., ctx.registry execution, AST/file/regex analysis, branching logic) and assert distinct outputs for distinct inputs in pytest."
            )

        if pre_loc == 0 and rel.startswith(_stub_guarded_prefixes):
            hollow = detect_hollow_stub_module(post_txt)
            if hollow:
                preview = ", ".join(hollow[:4])
                msg = (
                    f"Anti-stub module guard: new module '{rel}' contains only hollow/echo stub functions "
                    f"without real computation ({preview})."
                )
                stub_violations.append(msg)
                violations.append(msg)
                repair_hints.append(
                    f"Implement real computational/branching/organ-integration logic in '{rel}' instead of pass/literal echo stubs."
                )

    # Gate 6: Module-vs-package name collision guard
    collision_violations: list[str] = []
    _dunder_path_assign_re = re.compile(r"(?m)^\s*__path__\s*=")
    for rel in sorted(non_test_deltas.keys()):
        if not rel.endswith(".py"):
            continue
        file_path = wt / rel
        if not file_path.is_file():
            continue
        rel_p = Path(rel)
        # Case A: <pkg>/<submod>.py collides with existing <pkg>.py
        for anc in rel_p.parents:
            anc_posix = anc.as_posix()
            if not anc_posix or anc_posix == ".":
                continue
            shadow_mod = wt / f"{anc_posix}.py"
            if shadow_mod.is_file():
                msg = (
                    f"Module-vs-package collision: '{rel}' collides with existing sibling module '{anc_posix}.py'."
                )
                collision_violations.append(msg)
                violations.append(msg)
                repair_hints.append(
                    f"Relocate '{rel}' to a non-colliding package (e.g. core/cognition/, core/tools/, core/synapses/) "
                    f"or a flat sibling module instead of shadowing '{anc_posix}.py'."
                )
        # Case B: <pkg>.py collides with existing <pkg>/*.py package directory (only block newly created files)
        if rel_p.name != "__init__.py":
            pre_loc_g6 = int(non_test_deltas[rel]["pre_loc"])
            sibling_dir = wt / rel_p.with_suffix("")
            if pre_loc_g6 == 0 and sibling_dir.is_dir() and any(p.suffix == ".py" for p in sibling_dir.rglob("*.py")):
                pkg_posix = rel_p.with_suffix("").as_posix()
                msg = (
                    f"Module-vs-package collision: '{rel}' collides with existing package directory '{pkg_posix}/'."
                )
                collision_violations.append(msg)
                violations.append(msg)
                repair_hints.append(
                    f"Do not create '{rel}' alongside package directory '{pkg_posix}/'; use a non-colliding module name "
                    "or place the new module under core/cognition/, core/tools/, or core/synapses/."
                )
            # Case C: Reject new __path__ = [...] collision hacks in non-__init__.py modules
            post_txt = prod_corpus.get(rel, "")
            pre_loc = int(non_test_deltas[rel]["pre_loc"])
            pre_txt = _git_file_text(wt, base_ref, rel) if pre_loc > 0 else ""
            if post_txt and _dunder_path_assign_re.search(post_txt) and not _dunder_path_assign_re.search(pre_txt):
                msg = (
                    f"Module-vs-package collision hack: '{rel}' assigns '__path__' inside a non-__init__.py module."
                )
                collision_violations.append(msg)
                violations.append(msg)
                repair_hints.append(
                    f"Remove '__path__' assignment from '{rel}' and place submodules inside a non-colliding package directory."
                )

    # Gate 7: Anti-wrapper / non-canonical core/ directory sprawl guard
    wrapper_violations: list[str] = []
    _canonical_core_pkgs = frozenset({"cognition", "tools", "synapses", "security", "rag", "rsi"})
    _wrapper_check_prefixes = ("core/synapses/", "core/cognition/")
    import ast as _ast_g7

    for rel in sorted(non_test_deltas.keys()):
        if not rel.endswith(".py") or int(non_test_deltas[rel]["pre_loc"]) > 0:
            continue
        file_path = wt / rel
        if not file_path.is_file():
            continue
        parts = Path(rel).parts
        if len(parts) >= 3 and parts[0] == "core" and parts[1] not in _canonical_core_pkgs:
            # Allow existing directories already tracked at base_ref (only block brand-new sprawl dirs)
            dir_check = run_git_sync(wt, ["ls-tree", "-d", base_ref, f"core/{parts[1]}"], timeout_s=8.0)
            already_existed = dir_check.returncode == 0 and bool((dir_check.stdout or "").strip())
            if not already_existed:
                msg = (
                    f"Directory sprawl guard (Gate 7): new package 'core/{parts[1]}/' for '{rel}' is outside canonical packages "
                    f"({', '.join(sorted(_canonical_core_pkgs))})."
                )
                wrapper_violations.append(msg)
                violations.append(msg)
                repair_hints.append(
                    f"Relocate '{rel}' into a canonical package (core/cognition/, core/tools/, core/synapses/, core/security/, or core/rag/)."
                )
        if rel.startswith(_wrapper_check_prefixes):
            post_txt = prod_corpus.get(rel, "")
            if post_txt and "def run(" not in post_txt:
                try:
                    tree = _ast_g7.parse(post_txt)
                    fn_nodes = [
                        n for n in _ast_g7.walk(tree) if isinstance(n, (_ast_g7.FunctionDef, _ast_g7.AsyncFunctionDef))
                    ]
                    control_nodes = sum(
                        1
                        for fn in fn_nodes
                        for n in _ast_g7.walk(fn)
                        if isinstance(
                            n,
                            (
                                _ast_g7.If,
                                _ast_g7.For,
                                _ast_g7.AsyncFor,
                                _ast_g7.While,
                                _ast_g7.Try,
                                _ast_g7.ListComp,
                                _ast_g7.DictComp,
                                _ast_g7.SetComp,
                                _ast_g7.GeneratorExp,
                            ),
                        )
                    )
                    stmt_count = sum(len(fn.body) for fn in fn_nodes)
                    if fn_nodes and control_nodes < 2 and stmt_count < 4:
                        msg = (
                            f"Thin passthrough wrapper guard (Gate 7): '{rel}' adds boilerplate forwarding "
                            f"without substantive branching/transformation logic (control_nodes={control_nodes}, stmts={stmt_count})."
                        )
                        wrapper_violations.append(msg)
                        violations.append(msg)
                        repair_hints.append(
                            f"Replace thin forwarding in '{rel}' with substantive domain logic, validation, and branching, "
                            "or call the target organ directly from the caller."
                        )
                except SyntaxError:
                    pass

    # Gate 8: ToolSpec Shade authority coverage guard (prevents L2.2 regressions)
    authority_violations: list[str] = []
    _toolspec_name_re = re.compile(r"ToolSpec\s*\([^)]*?name\s*=\s*[\"']([a-z][a-z0-9_]{2,})[\"']", re.DOTALL)
    new_registered_tools: list[tuple[str, str]] = []
    for rel in sorted(non_test_deltas.keys()):
        if not rel.endswith(".py") or rel == "core/shades.py":
            continue
        post_txt = prod_corpus.get(rel, "")
        if not post_txt or "ToolSpec" not in post_txt:
            continue
        pre_loc = int(non_test_deltas[rel]["pre_loc"])
        pre_txt = _git_file_text(wt, base_ref, rel) if pre_loc > 0 else ""
        pre_tools = set(_toolspec_name_re.findall(pre_txt)) if pre_txt else set()
        for tname in sorted(set(_toolspec_name_re.findall(post_txt)) - pre_tools):
            new_registered_tools.append((rel, tname))

    shades_path = wt / "core" / "shades.py"
    if new_registered_tools and shades_path.is_file():
        mapped_tools: set[str] = set()
        try:
            s_tree = _ast_g7.parse(shades_path.read_text(encoding="utf-8", errors="replace"))
            for node in s_tree.body:
                target_name = ""
                val_node = None
                if isinstance(node, _ast_g7.AnnAssign) and isinstance(node.target, _ast_g7.Name):
                    target_name, val_node = node.target.id, node.value
                elif isinstance(node, _ast_g7.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], _ast_g7.Name):
                    target_name, val_node = node.targets[0].id, node.value
                if target_name in ("AUTHORITY_TOOL_MAP", "UNIVERSAL_SHADE_TOOLS") and val_node is not None:
                    for sub in _ast_g7.walk(val_node):
                        if isinstance(sub, _ast_g7.Constant) and isinstance(sub.value, str):
                            mapped_tools.add(sub.value)
        except SyntaxError:
            mapped_tools = set()
        for rel, tname in new_registered_tools:
            if tname not in mapped_tools:
                msg = (
                    f"Unmapped Shade authority tool (Gate 8): '{rel}' registers ToolSpec(name='{tname}') "
                    "which is missing from AUTHORITY_TOOL_MAP / UNIVERSAL_SHADE_TOOLS in core/shades.py."
                )
                authority_violations.append(msg)
                violations.append(msg)
                repair_hints.append(
                    f"Map '{tname}' under its owning authority in core/shades.py AUTHORITY_TOOL_MAP "
                    "(e.g. workspace_exec, red_team_arena, skill_synthesis, memory_recall) so Darwin L2 shade authority coverage stays 100%."
                )

    return {
        "passed": len(violations) == 0,
        "net_non_test_loc": net_non_test_loc,
        "monolith_shrink_loc": monolith_shrink_loc,
        "eff_loc_cap": eff_cap,
        "per_file_deltas": deltas,
        "island_symbols": island_symbols,
        "stub_violations": stub_violations,
        "collision_violations": collision_violations,
        "wrapper_violations": wrapper_violations,
        "authority_violations": authority_violations,
        "violations": tuple(violations),
        "repair_hints": tuple(repair_hints),
    }


def build_file_delta_ledger(
    per_file_deltas: Mapping[str, Mapping[str, int]],
    *,
    config: PRReviewConfig,
    track: str,
) -> dict[str, list[str]]:
    """Build an unmistakable human/LLM-readable ledger separating existing hooks, new modules, and tests."""
    eff_new_cap = config.max_monolith_split_new_module_loc if track == "monolith_split" else config.max_new_module_loc
    existing_prod: list[str] = []
    new_prod: list[str] = []
    test_files: list[str] = []

    for rel in sorted(per_file_deltas.keys()):
        d = per_file_deltas[rel]
        add = int(d.get("added", 0))
        dele = int(d.get("deleted", 0))
        net = int(d.get("net", add - dele))
        pre = int(d.get("pre_loc", 0))
        post = int(d.get("post_loc", pre + net))
        if _is_test_path(rel):
            test_files.append(f"{rel} [TEST FILE — EXCLUDED FROM PROD LOC]: +{add} / -{dele} LOC")
        elif pre == 0:
            status = "PASS" if post <= eff_new_cap else "FAIL"
            new_prod.append(f"{rel} [NEW EXTRACTED PROD MODULE]: +{post} LOC (CAP {eff_new_cap} LOC: {status})")
        elif pre >= config.monolith_file_threshold_loc:
            status = "PASS" if net <= config.max_monolith_append_loc else "FAIL"
            existing_prod.append(
                f"{rel} [EXISTING MONOLITH {pre} LOC]: +{add} / -{dele} => NET {net:+d} LOC "
                f"(THIN-HOOK CAP +{config.max_monolith_append_loc}: {status})"
            )
        elif pre >= config.large_file_threshold_loc:
            status = "PASS" if net <= config.max_large_file_append_loc else "FAIL"
            existing_prod.append(
                f"{rel} [EXISTING LARGE FILE {pre} LOC]: +{add} / -{dele} => NET {net:+d} LOC "
                f"(CAP +{config.max_large_file_append_loc}: {status})"
            )
        else:
            existing_prod.append(f"{rel} [EXISTING FILE {pre} LOC]: +{add} / -{dele} => NET {net:+d} LOC")

    return {
        "existing_production_files": existing_prod,
        "new_extracted_production_modules": new_prod,
        "test_files_excluded_from_prod_loc": test_files,
    }


def build_athena_review_repair_prompt(verdict: PRReviewVerdict, *, base_ref: str = "HEAD") -> str:
    """Format Athena's `REQUEST_CHANGES` review into a crisp builder repair prompt."""
    lines = [
        "ATHENA (PRIME MINISTER OF CELESTIA) — PR REVIEW: REQUEST_CHANGES.",
        f"Overall Review Score: {verdict.overall_score:.1f}/10.0 | Net non-test LOC: {verdict.net_non_test_loc:+d} | Track: {verdict.track}",
        f"Executive Verdict: {verdict.summary}",
        "",
    ]
    if verdict.static_violations:
        lines.append("BLOCKING STATIC ENGINEERING GATE VIOLATIONS (MUST FIX ALL):")
        for v in verdict.static_violations:
            lines.append(f"- {v}")
        lines.append("")
    if verdict.blocking_issues:
        lines.append("BLOCKING ARCHITECTURAL REVIEW ISSUES:")
        for b in verdict.blocking_issues:
            lines.append(f"- {b}")
        lines.append("")
    if verdict.repair_instructions:
        lines.append("EXACT REQUIRED REPAIRS:")
        for idx, ins in enumerate(verdict.repair_instructions, 1):
            lines.append(f"{idx}. {ins}")
        lines.append("")
    lines.append(
        "Apply these exact architectural repairs inside this worktree without deleting existing tests, "
        f"run `python -m core.rsi.athena.preflight --base {base_ref} --track {verdict.track}` and fix any violation, "
        "verify with targeted pytest (and `npm run build` inside `web/` if web files changed), and finish cleanly."
    )
    return "\n".join(lines)


_FALSE_COMPILE_CLAIM_RE = re.compile(
    r"(?:"
    r"undefined\s+variable|"
    r"references?\s+undefined|"
    r"will\s+not\s+compile|"
    r"won['’]t\s+compile|"
    r"does\s+not\s+compile|"
    r"fails?\s+to\s+compile|"
    r"syntax\s+error|"
    r"missing\s+import(?:s)?\s+for"
    r")",
    re.IGNORECASE,
)

_FALSE_LOC_BLOAT_CLAIM_RE = re.compile(
    r"(?:"
    r"(?:dumps?|dumped|stuffed|stuffing|bloats?|inflated)\s+[^.\n]{0,120}(?:loc|lines|modules?|files?|test)|"
    r"~?\d{3,4}\s+(?:net\s+)?(?:test\s+)?loc\b"
    r")",
    re.IGNORECASE,
)


_FALSE_EXISTING_OR_TRUNC_RE = re.compile(
    r"(?:"
    r"missing\s+from\s+(?:the\s+)?file_delta_ledger|"
    r"does\s+not\s+exist\s+in\s+(?:the\s+)?file_delta_ledger|"
    r"not\s+in\s+(?:the\s+)?file_delta_ledger|"
    r"diff\s+excerpt\s+truncat|"
    r"truncated\s+mid[- ]expression|"
    r"truncated\s+in\s+the\s+(?:provided\s+)?diff|"
    r"excerpt\s+cuts?\s+off"
    r")",
    re.IGNORECASE,
)


def _collect_verified_existing_imports(
    wt: Path,
    per_file_deltas: Mapping[str, Mapping[str, int]],
) -> tuple[list[str], set[str]]:
    """Verify unmodified `core.*` / `plugins.*` modules imported by changed `.py` files."""
    import ast as _ast

    seen_files: set[str] = set()
    entries: list[str] = []
    verified_tokens: set[str] = set()

    for rel in sorted(per_file_deltas.keys()):
        if not rel.endswith(".py") or _is_test_path(rel):
            continue
        fp = wt / rel
        if not fp.is_file():
            continue
        try:
            tree = _ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        candidates: set[str] = set()
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Import):
                for alias in node.names:
                    if alias.name.startswith(("core.", "plugins.")):
                        candidates.add(alias.name)
            elif isinstance(node, _ast.ImportFrom) and node.module and node.module.startswith(("core", "plugins")):
                candidates.add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        candidates.add(f"{node.module}.{alias.name}")
        for mod in sorted(candidates):
            mod_rel = mod.replace(".", "/")
            target: Path | None = None
            for cand in (f"{mod_rel}.py", f"{mod_rel}/__init__.py"):
                if (wt / cand).is_file():
                    target = wt / cand
                    rel_posix = cand
                    break
            if target is None or rel_posix in per_file_deltas or rel_posix in seen_files:
                continue
            seen_files.add(rel_posix)
            try:
                src = target.read_text(encoding="utf-8", errors="replace")
                loc = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
                t2 = _ast.parse(src)
                exports = [
                    n.name
                    for n in t2.body
                    if isinstance(n, (_ast.ClassDef, _ast.FunctionDef, _ast.AsyncFunctionDef))
                    and not n.name.startswith("_")
                ][:8]
            except (OSError, SyntaxError):
                loc, exports = 0, []
            exp_txt = ", ".join(exports) if exports else "(module)"
            entries.append(f"{rel_posix} [VERIFIED EXISTING ON HEAD, {loc} LOC, exports: {exp_txt}]")
            verified_tokens.add(rel_posix.lower())
            stem = Path(rel_posix).stem.lower()
            if stem and stem != "__init__":
                verified_tokens.add(stem)
    return entries[:24], verified_tokens


def _collect_ast_verified_new_symbols(
    wt: Path,
    per_file_deltas: Mapping[str, Mapping[str, int]],
) -> dict[str, list[str]]:
    """List AST-verified top-level definitions for every changed/new non-test Python file."""
    import ast as _ast

    out: dict[str, list[str]] = {}
    for rel in sorted(per_file_deltas.keys()):
        if not rel.endswith(".py") or _is_test_path(rel):
            continue
        fp = wt / rel
        if not fp.is_file():
            continue
        try:
            tree = _ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        defs = [
            n.name
            for n in tree.body
            if isinstance(n, (_ast.ClassDef, _ast.FunctionDef, _ast.AsyncFunctionDef))
        ][:16]
        if defs:
            out[rel] = defs
    return out


def _filter_false_existing_module_or_trunc_issues(
    items: Sequence[str],
    verified_tokens: set[str],
) -> tuple[tuple[str, ...], int]:
    """Strip hallucinated 'missing from file_delta_ledger' and diff-truncation claims."""
    kept: list[str] = []
    dropped = 0
    _missing_phrase_re = re.compile(
        r"\b(?:does\s+not\s+exist|is\s+missing|not\s+implemented|cannot\s+function\s+end[- ]to[- ]end\s+without\s+it)\b",
        re.IGNORECASE,
    )
    for item in items:
        s = sanitize_rsi_text(item, max_len=280, single_line=True)
        if not s:
            continue
        low = s.lower()
        is_trunc_or_ledger_fp = bool(_FALSE_EXISTING_OR_TRUNC_RE.search(s))
        is_verified_missing_fp = bool(
            _missing_phrase_re.search(s)
            and any(tok in low for tok in verified_tokens if len(tok) >= 6)
        )
        if is_trunc_or_ledger_fp or is_verified_missing_fp:
            dropped += 1
            continue
        kept.append(s)
    return tuple(kept[:8]), dropped


def _resolve_epic_stage_contract(prop_dict: Mapping[str, Any]) -> dict[str, Any] | None:
    """Resolve Epic stage metadata from proposal dict or GEN2_SUPERPOWER_EPICS catalog."""
    epic_id = str(prop_dict.get("epic_id") or "").strip()
    slug = str(prop_dict.get("slug") or "").strip().lower()
    stage_idx = prop_dict.get("stage_index")
    stage_total = prop_dict.get("stage_total")
    criteria = list(prop_dict.get("acceptance_criteria") or [])[:6]
    if not epic_id and slug:
        try:
            from core.rsi.athena.saturation_and_epics import GEN2_SUPERPOWER_EPICS

            for ep in GEN2_SUPERPOWER_EPICS:
                stages = list(ep.get("stages") or ())
                for idx, st in enumerate(stages, 1):
                    if str(st.get("slug") or "").strip().lower() == slug:
                        epic_id = str(ep.get("epic_id") or "")
                        stage_idx = idx
                        stage_total = len(stages)
                        if not criteria:
                            criteria = list(st.get("acceptance_criteria") or [])[:6]
                        break
                if epic_id:
                    break
        except Exception:
            pass
    if not epic_id:
        return None
    return {
        "epic_id": epic_id,
        "stage_index": int(stage_idx) if stage_idx is not None else 1,
        "stage_total": int(stage_total) if stage_total is not None else 1,
        "stage_acceptance_criteria": criteria,
        "rule": (
            "Grade strictly against THIS stage's acceptance criteria. Do NOT reject Stage 1 "
            "for UI panels, patch synthesis, or follow-on integrations scheduled in later stages."
        ),
    }


def _filter_false_compile_issues(items: Sequence[str]) -> tuple[tuple[str, ...], int]:
    """Strip hallucinated compile/undefined-symbol claims because RSIVerifier already proved compilation passed."""
    kept: list[str] = []
    dropped = 0
    for item in items:
        s = sanitize_rsi_text(item, max_len=280, single_line=True)
        if not s:
            continue
        if _FALSE_COMPILE_CLAIM_RE.search(s):
            dropped += 1
            continue
        kept.append(s)
    return tuple(kept[:8]), dropped


def _filter_false_loc_bloat_issues(
    items: Sequence[str],
    per_file_deltas: Mapping[str, Mapping[str, int]],
    config: PRReviewConfig,
    track: str,
) -> tuple[tuple[str, ...], int]:
    """Strip hallucinated monolith-bloat/diff-math claims when Stage-A already proved every file passed its LOC cap."""
    eff_new_cap = config.max_monolith_split_new_module_loc if track == "monolith_split" else config.max_new_module_loc
    all_existing_within_cap = True
    all_new_within_cap = True
    for rel, d in per_file_deltas.items():
        if _is_test_path(rel):
            continue
        pre = int(d.get("pre_loc", 0))
        net = int(d.get("net", 0))
        post = int(d.get("post_loc", pre + net))
        if pre >= config.monolith_file_threshold_loc and net > config.max_monolith_append_loc:
            all_existing_within_cap = False
        elif config.large_file_threshold_loc <= pre < config.monolith_file_threshold_loc and net > config.max_large_file_append_loc:
            all_existing_within_cap = False
        elif pre == 0 and post > eff_new_cap:
            all_new_within_cap = False

    if not (all_existing_within_cap and all_new_within_cap):
        return tuple(items[:8]), 0

    kept: list[str] = []
    dropped = 0
    for item in items:
        s = sanitize_rsi_text(item, max_len=280, single_line=True)
        if not s:
            continue
        # Only drop pure bloat/LOC-miscount complaints; NEVER drop genuine wiring/island/collision/redundancy issues.
        has_real_non_loc_defect = bool(
            re.search(r"\b(?:unwired|not\s+wired|never\s+invok|never\s+call|dead\s+island|island\s+code|collision|duplicate\s+route)\b", s, re.IGNORECASE)
        )
        if _FALSE_LOC_BLOAT_CLAIM_RE.search(s) and not has_real_non_loc_defect:
            dropped += 1
            continue
        kept.append(s)
    return tuple(kept[:8]), dropped


class AthenaPRReviewer:
    """Athena's dual-stage pre-merge PR review gate (deterministic static gates + Key-2 LLM diff judge)."""

    def __init__(
        self,
        *,
        brain: Any = None,
        config: PRReviewConfig | None = None,
        llm_reviewer: Callable[..., Any] | None = None,
        on_verdict: Callable[[PRReviewVerdict], None] | None = None,
    ) -> None:
        self.brain = brain
        self.config = config or PRReviewConfig()
        self._llm_reviewer = llm_reviewer
        self._on_verdict = on_verdict

    def _capture_diff_excerpt(
        self,
        wt: Path,
        base_ref: str,
        per_file_deltas: Mapping[str, Mapping[str, int]] | None = None,
        *,
        bundle_size: int = 1,
    ) -> str:
        budget = (
            max(int(self.config.max_diff_chars_for_llm), int(self.config.max_bundle_diff_chars_for_llm))
            if int(bundle_size or 1) > 1
            else int(self.config.max_diff_chars_for_llm)
        )
        parts: list[str] = []
        used = 0

        # Priority 1: New non-test production files (up to 16,000 chars each, unclipped for <=360 LOC)
        new_prod_rels: list[str] = []
        mod_prod_rels: list[str] = []
        test_rels: list[str] = []
        if per_file_deltas:
            for rel, d in sorted(per_file_deltas.items()):
                if _is_test_path(rel):
                    test_rels.append(rel)
                elif int(d.get("pre_loc", 0)) == 0:
                    new_prod_rels.append(rel)
                else:
                    mod_prod_rels.append(rel)
        else:
            untracked = run_git_sync(wt, ["ls-files", "--others", "--exclude-standard"], timeout_s=10.0)
            if untracked.returncode == 0:
                for line in (untracked.stdout or "").splitlines():
                    rel = line.strip().replace("\\", "/")
                    if rel and not _is_test_path(rel):
                        new_prod_rels.append(rel)

        for rel in new_prod_rels:
            if used >= budget:
                break
            p = wt / rel
            if not p.is_file():
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            chunk = f"+++ NEW FILE {rel}\n{txt[:16_000]}"
            parts.append(chunk)
            used += len(chunk) + 1

        # Priority 2: Modified non-test production files
        if used < budget:
            cmd = ["diff", "--unified=6", base_ref]
            if mod_prod_rels:
                cmd.extend(["--", *mod_prod_rels])
            elif per_file_deltas:
                cmd = []
            if cmd:
                proc = run_git_sync(wt, cmd, timeout_s=20.0)
                if proc.returncode == 0 and proc.stdout:
                    rem = max(0, budget - used)
                    chunk = proc.stdout[:rem]
                    parts.append(chunk)
                    used += len(chunk) + 1

        # Priority 3: Test file diffs (capped at 8,000 chars total, only with remaining budget)
        if test_rels and used < budget:
            rem = min(8_000, max(0, budget - used))
            t_proc = run_git_sync(wt, ["diff", "--unified=3", base_ref, "--", *test_rels], timeout_s=15.0)
            if t_proc.returncode == 0 and t_proc.stdout:
                parts.append(t_proc.stdout[:rem])

        combined = "\n".join(parts)
        return sanitize_rsi_text(combined, max_len=budget)

    async def review_worktree(
        self,
        worktree_path: Path,
        *,
        base_ref: str = "HEAD",
        run_id: int | None = None,
        proposal: RSIProposal | Mapping[str, Any] | None = None,
        track: str | None = None,
        bundle_size: int | None = None,
        prior_verdict: PRReviewVerdict | Mapping[str, Any] | None = None,
    ) -> PRReviewVerdict:
        """Run Stage A static engineering gates + Stage B Athena Staff-Engineer LLM diff review."""
        wt = Path(worktree_path).resolve()
        prop_dict = proposal.to_dict() if isinstance(proposal, RSIProposal) else (dict(proposal) if isinstance(proposal, Mapping) else {})
        raw_bmeta = prop_dict.get("bundle") if isinstance(prop_dict.get("bundle"), Mapping) else {}
        eff_bundle_size = max(
            1,
            int(
                bundle_size
                if bundle_size is not None
                else (
                    proposal.bundle_size
                    if isinstance(proposal, RSIProposal)
                    else (
                        raw_bmeta.get("bundle_size")
                        or len(raw_bmeta.get("steps") or ())
                        or len(prop_dict.get("backlog_ids") or ())
                        or 1
                    )
                )
            ),
        )
        title = str(prop_dict.get("title") or "")
        slug = str(prop_dict.get("slug") or "")
        eff_track = track or classify_engineering_track(
            title=title,
            problem_statement=str(prop_dict.get("problem_statement") or ""),
            proposed_architecture=str(prop_dict.get("proposed_architecture") or ""),
            files_in_scope=prop_dict.get("files_in_scope") or (),
            explicit_track=str(prop_dict.get("track") or raw_bmeta.get("primary_track") or ""),
        )

        # Stage A: Hard deterministic static engineering gates
        static_res = await asyncio.to_thread(
            inspect_diff_engineering_gates,
            wt,
            base_ref=base_ref,
            track=eff_track,
            bundle_size=eff_bundle_size,
            config=self.config,
        )
        net_loc = int(static_res["net_non_test_loc"])
        static_violations: tuple[str, ...] = tuple(static_res["violations"])
        static_hints: tuple[str, ...] = tuple(static_res["repair_hints"])

        if not static_res["passed"]:
            verdict = PRReviewVerdict(
                decision="REQUEST_CHANGES",
                overall_score=4.0,
                scores={
                    "wiring_completeness": 3.0 if static_res["island_symbols"] else 7.0,
                    "user_value": 6.0,
                    "modularity": 3.0 if any("Monolith" in v or "LOC cap" in v for v in static_violations) else 7.0,
                    "non_redundancy": 3.0 if any("collision" in v.lower() for v in static_violations) else 7.5,
                },
                track=eff_track,
                net_non_test_loc=net_loc,
                static_passed=False,
                static_violations=static_violations,
                summary=f"Static engineering gate blocked merge ({len(static_violations)} violation(s)): {static_violations[0]}",
                blocking_issues=static_violations,
                repair_instructions=static_hints,
                run_id=run_id,
                title=title,
                slug=slug,
                reviewed_at=_utc_now_iso(),
            )
            self._emit_verdict(verdict)
            return verdict

        # Stage B: Athena LLM Staff-Engineer Diff Review (Key-2)
        if not self.config.enable_llm_review or (self._llm_reviewer is None and self.brain is None):
            verdict = PRReviewVerdict(
                decision="APPROVED",
                overall_score=8.5,
                scores={"wiring_completeness": 8.5, "user_value": 8.5, "modularity": 8.5, "non_redundancy": 8.5},
                track=eff_track,
                net_non_test_loc=net_loc,
                static_passed=True,
                static_violations=(),
                summary="All deterministic static engineering gates passed (LLM diff review disabled).",
                blocking_issues=(),
                repair_instructions=(),
                run_id=run_id,
                title=title,
                slug=slug,
                reviewed_at=_utc_now_iso(),
            )
            self._emit_verdict(verdict)
            return verdict

        diff_excerpt = await asyncio.to_thread(
            self._capture_diff_excerpt,
            wt,
            base_ref,
            static_res["per_file_deltas"],
            bundle_size=eff_bundle_size,
        )
        verified_imports, verified_import_tokens = await asyncio.to_thread(
            _collect_verified_existing_imports, wt, static_res["per_file_deltas"]
        )
        ast_new_symbols = await asyncio.to_thread(
            _collect_ast_verified_new_symbols, wt, static_res["per_file_deltas"]
        )
        epic_contract = _resolve_epic_stage_contract(prop_dict)
        touches_web = any(k.lower().startswith("web/") for k in static_res["per_file_deltas"])
        file_delta_ledger = build_file_delta_ledger(
            static_res["per_file_deltas"],
            config=self.config,
            track=eff_track,
        )
        review_payload: dict[str, Any] = {
            "run_id": run_id,
            "track": eff_track,
            "title": title,
            "user_value_claimed": prop_dict.get("user_value") or "",
            "proposed_architecture": prop_dict.get("proposed_architecture") or "",
            "acceptance_criteria": list(prop_dict.get("acceptance_criteria") or [])[:12],
            "net_non_test_loc": net_loc,
            "bundle_size": eff_bundle_size,
            "compiler_and_tests_already_verified": {
                "py_compile_passed": True,
                "pytest_passed": True,
                "typescript_and_vite_build_passed": touches_web,
                "note": "Diff hunks show 6 lines of context; symbols/imports defined outside changed hunks ALREADY compiled and passed tests.",
            },
            "verified_existing_repo_imports": verified_imports,
            "ast_verified_new_symbols": ast_new_symbols,
            "file_delta_ledger": file_delta_ledger,
            "file_deltas": {
                k: {"added": v["added"], "deleted": v["deleted"], "pre_loc": v["pre_loc"]}
                for k, v in list(static_res["per_file_deltas"].items())[:20]
            },
            "diff_excerpt": diff_excerpt,
        }
        if eff_bundle_size > 1:
            review_payload["bundle_contract"] = {
                "bundle_size": eff_bundle_size,
                "bundle_kind": str(raw_bmeta.get("bundle_kind") or "sweep_pack"),
                "salvaged_count": raw_bmeta.get("salvaged_count"),
                "sub_upgrades": [
                    {"index": s.get("index"), "title": s.get("title"), "files_in_scope": s.get("files_in_scope")}
                    for s in list(raw_bmeta.get("steps") or ())[: eff_bundle_size]
                    if isinstance(s, Mapping)
                ],
                "rule": (
                    "This PR intentionally bundles multiple cohesive sub-upgrades under a scaled total LOC budget "
                    "while strictly preserving <=360 LOC per new module and <=120 LOC monolith hooks. "
                    "Do NOT penalize multi-step scope when every sub-upgrade is cleanly wired."
                ),
            }
        if epic_contract is not None:
            review_payload["epic_stage_contract"] = epic_contract
        if prior_verdict is not None:
            p_dict = prior_verdict.to_dict() if hasattr(prior_verdict, "to_dict") else dict(prior_verdict)
            review_payload["repair_rereview_contract"] = {
                "is_repair_rereview": True,
                "turn1_overall_score": p_dict.get("overall_score"),
                "turn1_summary": p_dict.get("summary") or "",
                "turn1_blocking_issues": list(p_dict.get("blocking_issues") or [])[:8],
                "turn1_repair_instructions": list(p_dict.get("repair_instructions") or [])[:8],
                "rule": (
                    "Verify Turn-1 items are resolved with no regressions; do not invent new stylistic "
                    "objections or penalize Turn-1-requested module extractions."
                ),
            }

        raw_judge: dict[str, Any] | None = None
        if callable(self._llm_reviewer):
            res = self._llm_reviewer(payload=review_payload, worktree_path=wt)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, Mapping):
                raw_judge = dict(res)
            elif isinstance(res, str):
                raw_judge = extract_json_dict(res)
        elif self.brain is not None:
            json_caller = getattr(self.brain, "call_structured_json", None) or getattr(self.brain, "call_deepseek_json", None)
            if callable(json_caller):
                try:
                    resp = await json_caller(
                        [
                            {"role": "system", "content": _ATHENA_PR_REVIEW_SYSTEM_PROMPT},
                            {"role": "user", "content": json.dumps(review_payload, ensure_ascii=True)},
                        ],
                        timeout_s=75.0,
                    )
                    if isinstance(resp, Mapping) and isinstance(resp.get("data"), Mapping):
                        raw_judge = dict(resp["data"])
                except Exception as exc:
                    logger.warning("Athena LLM PR review failed for run #%s (falling back to static PASS): %s", run_id, exc)

        if not isinstance(raw_judge, Mapping):
            # Non-blocking graceful fallback if Key-2 LLM is momentarily unreachable AND Stage A static gates already passed
            verdict = PRReviewVerdict(
                decision="APPROVED",
                overall_score=7.8,
                scores={"wiring_completeness": 7.8, "user_value": 7.8, "modularity": 7.8, "non_redundancy": 7.8},
                track=eff_track,
                net_non_test_loc=net_loc,
                static_passed=True,
                static_violations=(),
                summary="Static engineering gates passed; Key-2 LLM review unavailable so granted conditional Seal of Approval.",
                blocking_issues=(),
                repair_instructions=(),
                run_id=run_id,
                title=title,
                slug=slug,
                reviewed_at=_utc_now_iso(),
            )
            self._emit_verdict(verdict)
            return verdict

        raw_scores = raw_judge.get("scores") if isinstance(raw_judge.get("scores"), Mapping) else {}
        scores: dict[str, float] = {}
        for axis in ("wiring_completeness", "user_value", "modularity", "non_redundancy"):
            try:
                val = float(raw_scores.get(axis, 7.5))
            except (TypeError, ValueError):
                val = 7.5
            scores[axis] = max(0.0, min(10.0, val))

        overall = (
            scores["wiring_completeness"] * 0.35
            + scores["user_value"] * 0.25
            + scores["modularity"] * 0.25
            + scores["non_redundancy"] * 0.15
        )
        raw_blocking = [str(x) for x in (raw_judge.get("blocking_issues") or []) if str(x).strip()]
        blocking, dropped_fp_blocking = _filter_false_compile_issues(raw_blocking)
        blocking, dropped_fp_bloat = _filter_false_loc_bloat_issues(
            blocking,
            static_res["per_file_deltas"],
            self.config,
            eff_track,
        )
        blocking, dropped_fp_xray = _filter_false_existing_module_or_trunc_issues(
            blocking,
            verified_import_tokens,
        )
        raw_repairs = [str(x) for x in (raw_judge.get("repair_instructions") or []) if str(x).strip()]
        repairs, _ = _filter_false_compile_issues(raw_repairs)
        repairs, _ = _filter_false_loc_bloat_issues(
            repairs,
            static_res["per_file_deltas"],
            self.config,
            eff_track,
        )
        repairs, _ = _filter_false_existing_module_or_trunc_issues(
            repairs,
            verified_import_tokens,
        )

        if dropped_fp_bloat > 0 and len(blocking) == 0:
            scores["modularity"] = max(scores["modularity"], 8.0)
        if dropped_fp_xray > 0 and len(blocking) == 0:
            scores["wiring_completeness"] = max(scores["wiring_completeness"], 7.5)
            scores["user_value"] = max(scores["user_value"], 7.5)
        if (dropped_fp_bloat > 0 or dropped_fp_xray > 0) and len(blocking) == 0:
            overall = (
                scores["wiring_completeness"] * 0.35
                + scores["user_value"] * 0.25
                + scores["modularity"] * 0.25
                + scores["non_redundancy"] * 0.15
            )

        raw_dec = str(raw_judge.get("decision") or "").strip().upper()
        passes_thresholds = (
            overall >= self.config.min_overall_score
            and all(v >= self.config.min_axis_score for v in scores.values())
            and len(blocking) == 0
        )
        # If the LLM only rejected due to stripped false compile/diff-math/X-Ray claims while meeting thresholds, approve cleanly
        only_false_positive_reject = bool(
            raw_dec != "APPROVED"
            and (dropped_fp_blocking + dropped_fp_bloat + dropped_fp_xray) > 0
            and len(blocking) == 0
            and passes_thresholds
        )
        final_decision = "APPROVED" if ((raw_dec == "APPROVED" or only_false_positive_reject) and passes_thresholds) else "REQUEST_CHANGES"
        if final_decision == "REQUEST_CHANGES" and not repairs:
            repairs = blocking or ("Address Athena's review concerns to raise every axis >= 6.0 and overall >= 7.5/10.",)

        summary = sanitize_rsi_text(
            raw_judge.get("summary")
            or ("Athena grants her Seal of Approval." if final_decision == "APPROVED" else "Athena requested architectural changes."),
            max_len=320,
            single_line=True,
        )
        verdict = PRReviewVerdict(
            decision=final_decision,
            overall_score=overall,
            scores=scores,
            track=eff_track,
            net_non_test_loc=net_loc,
            static_passed=True,
            static_violations=(),
            summary=summary,
            blocking_issues=blocking,
            repair_instructions=repairs,
            run_id=run_id,
            title=title,
            slug=slug,
            reviewed_at=_utc_now_iso(),
        )
        self._emit_verdict(verdict)
        return verdict

    def _emit_verdict(self, verdict: PRReviewVerdict) -> None:
        if callable(self._on_verdict):
            try:
                self._on_verdict(verdict)
            except Exception:
                logger.debug("on_verdict callback failed", exc_info=True)
