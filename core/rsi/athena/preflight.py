from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
from typing import Any

from core.rsi.analyzer import RSIProposal
from core.rsi.athena.codebase_map import classify_engineering_track
from core.rsi.athena.pr_reviewer import (
    PRReviewConfig,
    _is_test_path,
    compute_effective_net_loc_cap,
    inspect_diff_engineering_gates,
)

_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")


def _count_lines(path: Path) -> int:
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)


def _slug_to_pascal(slug: str) -> str:
    parts = [p for p in _TOKEN_SPLIT_RE.split(str(slug or "").strip()) if p]
    if not parts:
        return "Feature"
    return "".join(p[:1].upper() + p[1:] for p in parts[:4])


def _slug_to_snake(slug: str) -> str:
    parts = [p.lower() for p in _TOKEN_SPLIT_RE.split(str(slug or "").strip()) if p]
    if not parts:
        return "feature"
    return "_".join(parts[:4])


def _synthesize_extraction_target(primary_existing: str, slug: str, *, track: str = "") -> str:
    if track == "cognitive_intelligence":
        return f"core/cognition/{_slug_to_snake(slug)}.py"
    if track == "new_instruments":
        return f"core/tools/{_slug_to_snake(slug)}.py"
    norm = primary_existing.replace("\\", "/").strip()
    low = norm.lower()
    if low.startswith("web/src/components/celestia/") and low.endswith(".tsx"):
        return f"web/src/components/celestia/modules/{_slug_to_pascal(slug)}Panel.tsx"
    if low.startswith("web/src/") and low.endswith(".tsx"):
        parent = str(Path(norm).parent.as_posix())
        return f"{parent}/{_slug_to_pascal(slug)}Panel.tsx"
    if low.startswith("core/") and low.endswith(".py"):
        return f"core/{_slug_to_snake(slug)}_helpers.py"
    if low.endswith(".py"):
        parent = str(Path(norm).parent.as_posix())
        return f"{parent}/{_slug_to_snake(slug)}_helpers.py"
    return f"{Path(norm).parent.as_posix()}/{_slug_to_snake(slug)}_module"


def compile_athena_contract(
    repo_root: Path,
    proposal: RSIProposal | Mapping[str, Any] | None,
    *,
    track: str | None = None,
    bundle_size: int | None = None,
    config: PRReviewConfig | None = None,
) -> dict[str, Any]:
    """Compile a deterministic pre-spawn Athena engineering contract from `proposal` against `repo_root`."""
    cfg = config or PRReviewConfig()
    root = Path(repo_root).resolve()
    prop_dict = (
        proposal.to_dict()
        if isinstance(proposal, RSIProposal)
        else (dict(proposal) if isinstance(proposal, Mapping) else {})
    )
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
    slug = str(prop_dict.get("slug") or title or "upgrade")
    raw_files = [
        str(f).replace("\\", "/").strip()
        for f in (prop_dict.get("files_in_scope") or ())
        if str(f).strip()
    ]
    eff_track = track or classify_engineering_track(
        title=title,
        problem_statement=str(prop_dict.get("problem_statement") or ""),
        proposed_architecture=str(prop_dict.get("proposed_architecture") or ""),
        files_in_scope=raw_files,
        explicit_track=str(prop_dict.get("track") or raw_bmeta.get("primary_track") or ""),
    )
    eff_new_cap = cfg.max_monolith_split_new_module_loc if eff_track == "monolith_split" else cfg.max_new_module_loc
    eff_total_cap = compute_effective_net_loc_cap(
        cfg,
        track=eff_track,
        bundle_size=eff_bundle_size,
        is_contract=True,
    )

    per_file_budgets: list[dict[str, Any]] = []
    has_new_sibling = False
    first_oversized_existing: str | None = None
    existing_prod_paths: list[str] = []

    for rel in raw_files:
        if _is_test_path(rel):
            continue
        p = root / rel
        if p.is_file():
            pre_loc = _count_lines(p)
            existing_prod_paths.append(rel)
            if pre_loc >= cfg.monolith_file_threshold_loc:
                tier = "monolith"
                max_net_loc = cfg.max_monolith_append_loc
                if first_oversized_existing is None:
                    first_oversized_existing = rel
            elif pre_loc >= cfg.large_file_threshold_loc:
                tier = "large_file"
                max_net_loc = cfg.max_large_file_append_loc
                if first_oversized_existing is None:
                    first_oversized_existing = rel
            else:
                tier = "standard"
                max_net_loc = eff_new_cap
            per_file_budgets.append(
                {
                    "path": rel,
                    "tier": tier,
                    "pre_loc": pre_loc,
                    "max_net_loc": max_net_loc,
                }
            )
        else:
            has_new_sibling = True
            per_file_budgets.append(
                {
                    "path": rel,
                    "tier": "new_module",
                    "pre_loc": 0,
                    "max_net_loc": eff_new_cap,
                }
            )

    recommended_extraction_target = (
        _synthesize_extraction_target(first_oversized_existing, slug, track=eff_track)
        if (first_oversized_existing is not None and not has_new_sibling)
        else ""
    )

    explicit_wiring = str(prop_dict.get("entry_point_wiring") or "").strip()
    if explicit_wiring:
        entry_point_wiring = explicit_wiring
    elif existing_prod_paths:
        preview = ", ".join(existing_prod_paths[:3])
        if any(p.lower().endswith(".tsx") for p in existing_prod_paths):
            entry_point_wiring = (
                f"Mount and wire all new exported components/helpers into live render paths in {preview} "
                "(visible, clickable UI control — zero unreachable toggles or hidden display:'none' wrappers)."
            )
        else:
            entry_point_wiring = (
                f"Import and invoke all new public helpers/classes from real live execution paths in {preview} "
                "(zero unit-test-only island code)."
            )
    else:
        entry_point_wiring = (
            "Wire every new public symbol, route, or React component into an existing live production caller or view "
            "(zero unit-test-only island code)."
        )

    return {
        "track": eff_track,
        "bundle_size": eff_bundle_size,
        "max_net_non_test_loc": eff_total_cap,
        "max_monolith_append_loc": cfg.max_monolith_append_loc,
        "max_large_file_append_loc": cfg.max_large_file_append_loc,
        "max_new_module_loc": eff_new_cap,
        "per_file_budgets": per_file_budgets,
        "recommended_extraction_target": recommended_extraction_target,
        "entry_point_wiring": entry_point_wiring,
    }


def format_athena_contract_for_prompt(
    contract: Mapping[str, Any],
    *,
    base_ref: str = "HEAD",
) -> str:
    """Format a compiled Athena contract + mandatory preflight CLI invocation for the builder prompt."""
    track = str(contract.get("track") or "feature")
    bundle_size = max(1, int(contract.get("bundle_size") or 1))
    total_cap = int(contract.get("max_net_non_test_loc") or 550)
    mono_cap = int(contract.get("max_monolith_append_loc") or 120)
    large_cap = int(contract.get("max_large_file_append_loc") or 180)
    new_cap = int(contract.get("max_new_module_loc") or 360)
    budgets = list(contract.get("per_file_budgets") or ())
    ext_target = str(contract.get("recommended_extraction_target") or "").strip()
    wiring = str(contract.get("entry_point_wiring") or "").strip()
    bundle_flag = f" --bundle-size {bundle_size}" if bundle_size > 1 else ""
    bundle_hdr = f", bundle_size={bundle_size}" if bundle_size > 1 else ""

    lines = [
        f"ATHENA PRE-SPAWN ENGINEERING CONTRACT (track={track}{bundle_hdr}):",
        f"- Total net non-test cap: <= +{total_cap} LOC | Monolith (>=2,000 LOC) append: <= +{mono_cap} LOC | "
        f"Large file (800-1,999 LOC) append: <= +{large_cap} LOC | Any new module: <= {new_cap} LOC (STRICT per-file modularity!).",
    ]
    if budgets:
        lines.append("- Per-file budgets on HEAD:")
        for b in budgets[:8]:
            tier = str(b.get("tier") or "standard")
            pre = int(b.get("pre_loc") or 0)
            cap = int(b.get("max_net_loc") or new_cap)
            if tier == "new_module":
                lines.append(f"  * {b.get('path')} [NEW MODULE]: max {cap} LOC")
            else:
                lines.append(f"  * {b.get('path')} [{tier.upper()} {pre} LOC]: max +{cap} net LOC")
    if ext_target:
        lines.append(f"- Recommended clean sibling extraction target: `{ext_target}`")
    if wiring:
        lines.append(f"- Locked entry_point_wiring: {wiring}")
    lines.append(
        "- NO ECHO STUBS / REAL COMPUTATION CONTRACT: synthesized tools, synapses, senses, and cognitive loops MUST execute real input-dependent logic or real organ/AST/SQLite/filesystem operations (Gate 5 rejects static dict-echo templates and hollow wrappers)."
    )
    lines.append(
        "- NO MODULE/PACKAGE SHADOWING (Gate 6): NEVER create '<pkg>/<submod>.py' when '<pkg>.py' already exists (or mutate '__path__' to hack around collisions); place new sub-modules in 'core/cognition/', 'core/tools/', 'core/synapses/', or flat sibling modules."
    )
    lines.append(
        "- NO THIN PASSTHROUGH WRAPPERS OR DIRECTORY SPRAWL (Gate 7): Place new backend modules inside canonical packages (core/cognition/, core/tools/, core/synapses/, core/security/, core/rag/) with real branching/domain computation — no thin forwarding wrappers."
    )
    lines.append(
        "- SHADE AUTHORITY COVERAGE (Gate 8): Every newly registered ToolSpec(name=\"...\") MUST be mapped in core/shades.py AUTHORITY_TOOL_MAP (or UNIVERSAL_SHADE_TOOLS) so Darwin L2 stays 100%."
    )
    lines.append(
        f"- MANDATORY PREFLIGHT CLI (run right after pytest inside Turn 1 and fix every violation before finishing): "
        f"`python -m core.rsi.athena.preflight --base {base_ref} --track {track}{bundle_flag}`"
    )
    return "\n".join(lines)


def run_preflight_cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m core.rsi.athena.preflight",
        description="Run Athena's deterministic static engineering gates locally inside an RSI worktree.",
    )
    parser.add_argument("--base", default="HEAD", help="Git base ref/SHA to diff against.")
    parser.add_argument(
        "--track",
        default="feature",
        help="Engineering track (cognitive_intelligence, new_instruments, iq_gauntlet, synaptogenesis, feature, wiring_polish, monolith_split).",
    )
    parser.add_argument("--bundle-size", type=int, default=1, dest="bundle_size", help="Number of bundled sub-upgrades (scales total net LOC cap).")
    parser.add_argument("--worktree", default=".", help="Path to the worktree root.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    wt = Path(args.worktree).resolve()
    res = inspect_diff_engineering_gates(
        wt,
        base_ref=str(args.base),
        track=str(args.track),
        bundle_size=max(1, int(args.bundle_size or 1)),
    )

    if args.as_json:
        serializable = {
            **res,
            "violations": list(res.get("violations") or ()),
            "repair_hints": list(res.get("repair_hints") or ()),
        }
        print(json.dumps(serializable, indent=2))
        return 0 if res["passed"] else 1

    if res["passed"]:
        print(
            f"ATHENA PREFLIGHT: PASS (track={args.track}, "
            f"net_non_test_loc={int(res['net_non_test_loc']):+d}, 0 violations)"
        )
        return 0

    violations = list(res.get("violations") or ())
    hints = list(res.get("repair_hints") or ())
    print(f"ATHENA PREFLIGHT: FAIL ({len(violations)} violation(s))")
    for idx, v in enumerate(violations):
        print(f"VIOLATION: {v}")
        if idx < len(hints):
            print(f"REQUIRED FIX: {hints[idx]}")
    return 1


if __name__ == "__main__":
    raise SystemExit(run_preflight_cli())
