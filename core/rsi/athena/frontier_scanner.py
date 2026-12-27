from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
import re
from typing import Any

from core.rsi.athena.codebase_map import extract_ts_exported_symbols
from core.rsi.athena.iq_gauntlet import evaluate_red_queen_gauntlet
from core.rsi.athena.noosphere_substrates import scan_noosphere_frontiers
from core.rsi.athena.saturation_and_epics import compute_saturation_ledger, scan_next_epic_stages
from core.rsi.athena.synaptogenesis import scan_organ_synaptogenesis
from core.rsi.config import run_git_sync
from core.rsi.conveyor import _blueprint_fingerprint, _slugify, title_similarity_jaccard

_SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {".git", ".venv", "venv", "node_modules", "dist", "build", "__pycache__", ".pytest_cache", ".rsi_worktrees", "data", "tests"}
)
_IMMUTABLE_FILES: frozenset[str] = frozenset(
    {"launcher.py", "core/tools/catastrophic_fuse.py"}
)
_NON_ALPHA_RE = re.compile(r"[^a-zA-Z0-9]+")
_CAMEL_TO_SNAKE_RE = re.compile(r"(?<!^)(?=[A-Z])")
_DIFF_STAT_PATH_RE = re.compile(r"([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx))")

PRODUCT_HORIZON_THEMES: tuple[dict[str, str], ...] = (
    {
        "id": "adaptive_test_time_compute",
        "title": "Entropy-Gated Test-Time Compute, Verify-Before-Speak & VoI Routing",
        "focus": "Shift hard/high-error turns into adaptive verification, Tree-of-Thought, and Value-of-Information feedback loops.",
    },
    {
        "id": "new_analytical_instruments",
        "title": "AST Call-Graph Index, Sandboxed Lab Bench & Venv Signature Introspection",
        "focus": "Give Kiri structural code-graph queries, empirical micro-experiment tooling, and exact .venv AST introspection.",
    },
    {
        "id": "closed_loop_failure_learning",
        "title": "Adversarial Failure Autopsy, Replay Verification & MDL Heuristic Pruning",
        "focus": "Convert repeated tool errors and user corrections into verified rules and starve zero-ROI prompt bloat.",
    },
    {
        "id": "high_bandwidth_senses",
        "title": "Secret-Redacted Semantic Clipboard, Git Thrash Velocity & Dev-Log Tailer Senses",
        "focus": "Expand Kiri's sensory cortex with mandatory secret-redacted local error, clipboard, and edit-thrash signals.",
    },
    {
        "id": "rem_memory_and_belief_graphs",
        "title": "REM Memory Consolidation, Stale-Fact Superseding & Epistemic Hypothesis Ledgers",
        "focus": "Consolidate noisy episodes into causal edges, supersede stale disk claims, and track competing hypotheses.",
    },
    {
        "id": "executable_program_synthesis",
        "title": "Real Input-Transforming Tool Synthesis, Skill Compilers & Anti-Echo Verification",
        "focus": "Replace static dict-echo habit stubs with real executable Python tools verified by input-varying behavioral tests.",
    },
    {
        "id": "grounded_desktop_perception",
        "title": "Windows UIA Semantic Control Trees, Set-of-Mark Rescue & Autonomous Verification",
        "focus": "Combine lightweight secret-redacted Windows UIA dialog/error trees with vision_som for fast desktop grounding.",
    },
    {
        "id": "adversarial_red_queen_trials",
        "title": "Pre-Answer Claim Falsification & Behavioral Red-Queen IQ Gauntlet Climbing",
        "focus": "Falsify cited paths, symbols, and quantitative claims against disk/AST before high-stakes responses.",
    },
)

ATTENDEE_DOMAIN_PATTERNS: dict[str, tuple[str, ...]] = {
    "heavenly_principles": ("core/router_intel.py", "core/celestia_reasoner.py", "core/council.py", "core/cognition/", "core/belief_graph.py"),
    "reason": ("core/cognition/", "core/celestia_reasoner.py", "core/council.py", "core/tools/code_graph.py", "core/tools/code_intel_tools.py"),
    "space": ("plugins/senses/", "core/tools/", "core/steward.py", "core/vision_som.py", "web/src/views/"),
    "time": ("core/recall.py", "core/episodic.py", "core/learning.py", "core/indexer.py", "core/memory.py"),
    "life": ("core/tool_forge.py", "core/user_twin.py", "core/prompt_evolver.py", "core/skills.py", "core/tools/lab_bench.py"),
    "death": ("core/cognition/failure_autopsy.py", "core/cognition/claim_verifier.py", "plugins/rules/debug_spiral.py", "core/celestia_arena.py", "core/immune_system.py"),
    "economy": ("core/router_intel.py", "core/tools/venv_introspector.py", "core/token_optimizer.py", "core/brain.py", "core/foresight.py"),
}


def _to_snake(name: str) -> str:
    s = _CAMEL_TO_SNAKE_RE.sub("_", str(name or "").strip())
    s = _NON_ALPHA_RE.sub("_", s).strip("_").lower()
    return s[:40] or "component"


def _to_pascal(name: str) -> str:
    parts = [p for p in _NON_ALPHA_RE.split(str(name or "").strip()) if p]
    if not parts:
        return "Enhancement"
    return "".join(p[:1].upper() + p[1:] for p in parts[:3])


def _extract_file_surface(path: Path, rel: str) -> tuple[int, list[str], list[dict[str, Any]]]:
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, [], []
    loc = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
    symbols: list[str] = []
    clusters: list[dict[str, Any]] = []

    if rel.endswith(".py"):
        try:
            tree = ast.parse(src)
            for node in tree.body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("_"):
                        symbols.append(node.name)
                if loc >= 1800 and isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                    start = int(getattr(node, "lineno", 0) or 0)
                    end = int(getattr(node, "end_lineno", start) or start)
                    span = end - start + 1
                    if span >= 120:
                        clusters.append(
                            {
                                "name": node.name,
                                "file": rel,
                                "file_loc": loc,
                                "start_line": start,
                                "end_line": end,
                                "loc": span,
                            }
                        )
        except SyntaxError:
            pass
    elif rel.endswith((".ts", ".tsx")):
        for d in extract_ts_exported_symbols(src):
            symbols.append(str(d["name"]))
        if loc >= 3500:
            clusters.append(
                {
                    "name": f"{Path(rel).stem}Helpers",
                    "file": rel,
                    "file_loc": loc,
                    "start_line": 1,
                    "end_line": min(loc, 320),
                    "loc": min(320, max(240, loc - 3450)),
                }
            )

    clusters.sort(key=lambda c: -int(c["loc"]))
    return loc, symbols[:6], clusters[:4]


def _collect_prod_files(repo_root: Path) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for sub, exts in (("core", (".py",)), ("plugins", (".py",)), ("web/src", (".ts", ".tsx"))):
        base = repo_root / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel_path = p.relative_to(repo_root)
            if any(part in _SKIP_SCAN_DIRS for part in rel_path.parts):
                continue
            if p.suffix.lower() not in exts:
                continue
            rel = rel_path.as_posix()
            if rel in _IMMUTABLE_FILES or rel.endswith((".d.ts", "__init__.py")):
                continue
            if "/test" in rel.lower() or rel.lower().endswith((".test.ts", ".test.tsx")):
                continue
            out.append((rel, p))
    return out


def _collect_recent_git_touched(repo_root: Path, limit_commits: int = 15) -> list[str]:
    try:
        proc = run_git_sync(repo_root, ["log", f"-n{max(1, limit_commits)}", "--name-only", "--pretty=format:"], timeout_s=8.0)
        if proc.returncode != 0 or not proc.stdout:
            return []
        return [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


def build_summit_frontier_packet(
    repo_root: Path,
    *,
    health_map: Mapping[str, Any],
    active_items: Sequence[Mapping[str, Any]] = (),
    blocked_items: Sequence[Mapping[str, Any]] = (),
    resolved_items: Sequence[Mapping[str, Any]] = (),
    recent_merged: Sequence[Mapping[str, Any]] = (),
    theme_cursor: int = 0,
) -> dict[str, Any]:
    """Build a de-baited, freshness-ranked frontier packet so Cabinet Summits never enter an echo chamber."""
    root = Path(repo_root).resolve()
    cursor = max(0, int(theme_cursor))
    active_theme = PRODUCT_HORIZON_THEMES[cursor % len(PRODUCT_HORIZON_THEMES)]

    # Build claimed text & file sets for de-baiting health_map candidates
    claimed_text_blobs: list[str] = []
    active_or_blocked_files: set[str] = set()
    recent_touched_order: dict[str, int] = {}

    for item in (*active_items, *blocked_items):
        claimed_text_blobs.append(f"{item.get('title') or ''} {item.get('problem_statement') or ''}".lower())
        for f in (item.get("suggested_files") or ()):
            norm = str(f).replace("\\", "/").strip().lower()
            if norm:
                active_or_blocked_files.add(norm)
                recent_touched_order.setdefault(norm, 0)

    for idx, item in enumerate(resolved_items):
        claimed_text_blobs.append(f"{item.get('title') or ''} {item.get('problem_statement') or ''}".lower())
        for f in (item.get("suggested_files") or ()):
            norm = str(f).replace("\\", "/").strip().lower()
            if norm:
                recent_touched_order.setdefault(norm, 10 + idx)

    for idx, run in enumerate(recent_merged):
        claimed_text_blobs.append(f"{run.get('title') or ''} {run.get('slug') or ''}".lower())
        for m in _DIFF_STAT_PATH_RE.findall(str(run.get("diff_stat") or "")):
            norm = m.replace("\\", "/").strip().lower()
            recent_touched_order.setdefault(norm, 5 + idx)

    for idx, rel in enumerate(_collect_recent_git_touched(root, limit_commits=15)):
        recent_touched_order.setdefault(rel.lower(), 1 + (idx // 4))

    claimed_blob = "\n".join(claimed_text_blobs)

    def _is_symbol_claimed(sym: str) -> bool:
        s_low = str(sym or "").strip().lower()
        return len(s_low) >= 4 and s_low in claimed_blob

    clean_islands = [
        c for c in (health_map.get("island_candidates") or ())
        if isinstance(c, Mapping) and not _is_symbol_claimed(str(c.get("symbol") or ""))
    ]
    clean_routes = [
        r for r in (health_map.get("route_collisions") or ())
        if isinstance(r, Mapping)
        and str(r.get("path") or "").lower() not in claimed_blob
    ]
    clean_shortcuts = [
        s for s in (health_map.get("shortcut_collisions") or ())
        if isinstance(s, Mapping)
        and str(s.get("combo") or "").lower() not in claimed_blob
    ]

    # Collect & freshness-rank all real production files
    prod_files = _collect_prod_files(root)
    existing_basenames_low = {p.name.lower() for _rel, p in prod_files}

    meta_by_rel: dict[str, dict[str, Any]] = {}
    unsplit_clusters: list[dict[str, Any]] = []
    for rel, path in prod_files:
        loc, syms, clusters = _extract_file_surface(path, rel)
        if loc < 25:
            continue
        rel_low = rel.lower()
        fresh_score = recent_touched_order.get(rel_low, 999)
        is_blocked_or_active = rel_low in active_or_blocked_files
        meta_by_rel[rel] = {
            "path": rel,
            "loc": loc,
            "key_symbols": syms[:5],
            "must_extract_sibling": loc >= 800,
            "fresh_rank": (1 if is_blocked_or_active else 0, -fresh_score, loc),
        }
        for cl in clusters:
            if rel.lower().startswith("core/rsi/"):
                continue
            c_name = str(cl["name"])
            c_snake = _to_snake(c_name)
            if _is_symbol_claimed(c_name) or _is_symbol_claimed(c_snake):
                continue
            if f"{c_snake}.py" in existing_basenames_low:
                continue
            unsplit_clusters.append(cl)

    def _cluster_diet_sort_key(c: Mapping[str, Any]) -> tuple[int, int, int, str]:
        floc = int(c.get("file_loc") or 0)
        if 3500 <= floc <= 4600:
            return (0, floc, -int(c.get("loc") or 0), str(c.get("file") or ""))
        if floc >= 3500:
            return (1, floc, -int(c.get("loc") or 0), str(c.get("file") or ""))
        return (2, -int(c.get("loc") or 0), -floc, str(c.get("file") or ""))

    unsplit_clusters.sort(key=_cluster_diet_sort_key)
    fresh_ordered = sorted(meta_by_rel.values(), key=lambda m: m["fresh_rank"])

    # Assign 3-4 fresh domain files per Cabinet attendee, rotated by theme_cursor
    dossiers: dict[str, list[dict[str, Any]]] = {}
    global_picked: set[str] = set()
    for speaker_id, patterns in ATTENDEE_DOMAIN_PATTERNS.items():
        candidates = [
            m for m in fresh_ordered
            if any(pat.lower() in m["path"].lower() for pat in patterns)
        ]
        if not candidates:
            candidates = list(fresh_ordered)
        offset = (cursor * 2) % max(1, len(candidates))
        rotated = candidates[offset:] + candidates[:offset]
        picked: list[dict[str, Any]] = []
        for cand in rotated:
            if cand["path"] in global_picked and len(candidates) > 6:
                continue
            picked.append(
                {
                    "path": cand["path"],
                    "loc": cand["loc"],
                    "key_symbols": cand["key_symbols"],
                    "must_extract_sibling": cand["must_extract_sibling"],
                }
            )
            global_picked.add(cand["path"])
            if len(picked) >= 4:
                break
        if not picked and rotated:
            for cand in rotated[:3]:
                picked.append(
                    {
                        "path": cand["path"],
                        "loc": cand["loc"],
                        "key_symbols": cand["key_symbols"],
                        "must_extract_sibling": cand["must_extract_sibling"],
                    }
                )
        dossiers[speaker_id] = picked

    synaptogenesis = scan_organ_synaptogenesis(root, claimed_text=claimed_blob, cursor=cursor)
    iq_gauntlet = evaluate_red_queen_gauntlet(root, synaptogenesis_report=synaptogenesis, claimed_text=claimed_blob)
    noosphere_frontiers = scan_noosphere_frontiers(root, claimed_text=claimed_blob, cursor=cursor)
    saturation_ledger = compute_saturation_ledger(root, recent_merged=recent_merged)
    frontier_lvl = int((iq_gauntlet.get("darwin_bench") or {}).get("active_frontier_level") or 4)
    next_epic_stages = scan_next_epic_stages(root, claimed_text=claimed_blob, cursor=cursor, max_unlocked_level=frontier_lvl)

    return {
        "theme_cursor": cursor,
        "product_horizon_theme": active_theme,
        "noosphere_frontiers": noosphere_frontiers,
        "saturation_ledger": saturation_ledger,
        "next_epic_stages": next_epic_stages,
        "synaptogenesis_catalysts": synaptogenesis["unwired_synergy_catalysts"][:6],
        "synapse_density_pct": synaptogenesis["synapse_density_pct"],
        "iq_gauntlet": iq_gauntlet,
        "debaited_health": {
            "health_score": health_map.get("health_score"),
            "top_monoliths": list(health_map.get("monoliths") or [])[:6],
            "unclaimed_island_candidates": clean_islands[:8],
            "unclaimed_shortcut_collisions": clean_shortcuts[:4],
            "unclaimed_route_collisions": clean_routes[:4],
        },
        "attendee_frontier_dossiers": dossiers,
        "unsplit_monolith_clusters": unsplit_clusters[:8],
        "fresh_unexplored_files": [m["path"] for m in fresh_ordered[:20]],
    }


def synthesize_evergreen_blueprints(
    repo_root: Path,
    *,
    packet: Mapping[str, Any],
    existing_fps: set[str],
    existing_titles_low: set[str],
    known_titles: Sequence[str],
    needed: int = 4,
) -> list[dict[str, Any]]:
    """Deterministically synthesize file-disjoint, charter-valid blueprints when LLM passes yield 0 open items."""
    root = Path(repo_root).resolve()
    target_n = max(1, min(6, int(needed)))
    results: list[dict[str, Any]] = []
    claimed_files: set[str] = set()
    fe_count = 0

    def _try_accept(bp: dict[str, Any]) -> bool:
        nonlocal fe_count
        files = [str(f).replace("\\", "/").strip() for f in (bp.get("files_in_scope") or ()) if str(f).strip()]
        if not files:
            return False
        norm_set = {f.lower() for f in files if not f.lower().startswith("tests/")}
        if norm_set & claimed_files:
            return False
        touches_fe = any(f.startswith("web/src/") for f in norm_set)
        if touches_fe and fe_count >= 1:
            return False
        title = str(bp.get("title") or "").strip()
        slug = str(bp.get("slug") or _slugify(title))
        fp = _blueprint_fingerprint(slug, files, title)
        if fp in existing_fps or title.lower() in existing_titles_low:
            return False
        if any(title_similarity_jaccard(title, kt) >= 0.38 for kt in known_titles):
            return False
        if any(title_similarity_jaccard(title, str(r.get("title") or "")) >= 0.38 for r in results):
            return False
        results.append(bp)
        claimed_files.update(norm_set)
        if touches_fe:
            fe_count += 1
        existing_fps.add(fp)
        existing_titles_low.add(title.lower())
        return True

    # Source 0: P10 Darwin-Bench live-fire cognitive organ repair blueprints (L1 + L2)
    gauntlet_p0 = packet.get("iq_gauntlet") if isinstance(packet.get("iq_gauntlet"), Mapping) else {}
    for d_bp in (gauntlet_p0.get("darwin_failing_blueprints") or ()):
        if len(results) >= target_n:
            break
        if isinstance(d_bp, Mapping):
            _try_accept(dict(d_bp))

    # Source 0.5: Gen-2 Superpower Epics — next unlocked stage in strict dependency order
    for epic_bp in (packet.get("next_epic_stages") or ()):
        if len(results) >= target_n:
            break
        if isinstance(epic_bp, Mapping):
            _try_accept(dict(epic_bp))

    # Source 1: Noosphere cognitive-intelligence catalysts (45% primary priority!)
    noosphere = packet.get("noosphere_frontiers") if isinstance(packet.get("noosphere_frontiers"), Mapping) else {}
    for cog_bp in (noosphere.get("cognitive_catalysts") or ()):
        if len(results) >= target_n:
            break
        if isinstance(cog_bp, Mapping):
            _try_accept(dict(cog_bp))

    # Source 2: Noosphere new analytical instruments & secret-redacted senses (35% substrate priority!)
    for inst_bp in (noosphere.get("instrument_blueprints") or ()):
        if len(results) >= target_n:
            break
        if isinstance(inst_bp, Mapping):
            _try_accept(dict(inst_bp))

    # Source 3: Red-Queen IQ Gauntlet frontier challenges
    gauntlet = packet.get("iq_gauntlet") if isinstance(packet.get("iq_gauntlet"), Mapping) else {}
    for ch in (gauntlet.get("frontier_challenges") or ()):
        if len(results) >= target_n:
            break
        files = [str(f).replace("\\", "/").strip() for f in (ch.get("files_in_scope") or ()) if str(f).strip()]
        if not files:
            continue
        _try_accept(
            {
                "slug": _slugify(f"iq-{ch.get('probe_id') or 'probe'}"),
                "track": "iq_gauntlet",
                "domain": "kiri_core",
                "priority": 9,
                "title": str(ch.get("title") or "IQ Gauntlet Frontier Upgrade"),
                "problem_statement": str(ch.get("detail") or "Red-Queen capability probe not yet passed."),
                "user_value": f"Advances Red-Queen Gauntlet probe '{ch.get('probe_id')}' from FAIL to PASS.",
                "proposed_architecture": str(ch.get("proposed_architecture") or ""),
                "entry_point_wiring": str(ch.get("entry_point_wiring") or ""),
                "files_in_scope": files,
                "acceptance_criteria": [
                    f"Red-Queen probe '{ch.get('probe_id')}' flips to PASS",
                    "Deterministic unit tests pass with zero regressions",
                ],
                "touches_overlay": False,
            }
        )

    # Source 4: Cross-lobe Synaptogenesis organ-fusion bridges (skip saturated pairs!)
    sat_ledger = packet.get("saturation_ledger") if isinstance(packet.get("saturation_ledger"), Mapping) else {}
    sat_pairs = {
        tuple(sorted((str(p[0]).lower(), str(p[1]).lower())))
        for p in (sat_ledger.get("saturated_pairs") or ())
        if len(p) == 2
    }
    for cat in (packet.get("synaptogenesis_catalysts") or ()):
        if len(results) >= target_n:
            break
        oa = str(cat.get("organ_a") or "").replace("\\", "/").strip()
        ob = str(cat.get("organ_b") or "").replace("\\", "/").strip()
        bridge = str(cat.get("suggested_bridge_module") or "").replace("\\", "/").strip()
        if not oa or not ob or not bridge or not (root / oa).is_file() or not (root / ob).is_file():
            continue
        if (root / bridge).exists():
            continue
        sa, sb = Path(oa).stem, Path(ob).stem
        if tuple(sorted((sa.lower(), sb.lower()))) in sat_pairs:
            continue
        slug = _slugify(f"synapse-{sa}-{sb}")
        _try_accept(
            {
                "slug": slug,
                "track": "synaptogenesis",
                "domain": "celestia" if any(k in f"{oa} {ob}".lower() for k in ("celestia", "shade", "arena", "foresight")) else "kiri_core",
                "priority": 9,
                "title": f"Synapse Bridge: Fuse {sa} and {sb}",
                "problem_statement": f"Organs {oa} and {ob} are unconnected across lobes ({cat.get('lobe_bridge')}).",
                "user_value": str(cat.get("thesis") or f"Unlocks cross-lobe capability bridging {sa} with {sb}."),
                "proposed_architecture": (
                    f"Create a lean <=280-LOC bridge module {bridge} connecting {oa} and {ob}, "
                    f"wire a thin <=40-LOC live hook in {oa}, and add focused behavioral pytest coverage."
                ),
                "entry_point_wiring": f"Invoke the bridge entry point inside {oa}'s live runtime flow targeting {ob}.",
                "files_in_scope": [oa, ob, bridge, f"tests/test_synapse_{_to_snake(sa)}_{_to_snake(sb)}.py"],
                "acceptance_criteria": [
                    f"{bridge} connects {oa} and {ob} with live non-dead-branch wiring",
                    "Behavioral pytest proves end-to-end cross-organ flow",
                ],
                "touches_overlay": False,
            }
        )

    # Source 5: Unclaimed zero-caller island symbols
    debaited = packet.get("debaited_health") if isinstance(packet.get("debaited_health"), Mapping) else {}
    for isl in (debaited.get("unclaimed_island_candidates") or ()):
        if len(results) >= target_n:
            break
        sym = str(isl.get("symbol") or "").strip()
        src_file = str(isl.get("file") or "").replace("\\", "/").strip()
        if not sym or not src_file or not (root / src_file).is_file():
            continue
        sym_snake = _to_snake(sym)
        slug = _slugify(f"wire-{sym_snake}-live-caller")
        _try_accept(
            {
                "slug": slug,
                "track": "wiring_polish",
                "domain": "celestia" if any(k in src_file.lower() for k in ("shade", "celestia", "ouroboros", "arena")) else "kiri_core",
                "priority": 8,
                "title": f"Wire {sym} into Live Execution Path",
                "problem_statement": f"Public symbol {sym} in {src_file} (line {isl.get('line')}) has zero live production callers.",
                "user_value": f"Activates dormant capability {sym} inside real runtime execution or removes dead surface cleanly.",
                "proposed_architecture": f"Wire {sym} into its natural live caller inside {src_file} via a lean helper call and verify with pytest.",
                "entry_point_wiring": f"Invoke {sym} from the active runtime path inside {src_file}.",
                "files_in_scope": [src_file, f"tests/test_wire_{sym_snake}.py"],
                "acceptance_criteria": [
                    f"{sym} has at least one live non-dead-branch production caller",
                    "Deterministic pytest passes with zero regressions",
                ],
                "touches_overlay": False,
            }
        )

    # Source 4: Auto-MDL Diet allows up to 2 disjoint monolith splits when codebase health < 60
    max_splits = 2 if int((packet.get("debaited_health") or {}).get("health_score") or 100) < 60 else 1
    split_added = 0
    for cl in (packet.get("unsplit_monolith_clusters") or ()):
        if len(results) >= target_n or split_added >= max_splits:
            break
        src_file = str(cl.get("file") or "").replace("\\", "/").strip()
        if src_file.lower().startswith("core/rsi/"):
            continue
        cls_name = str(cl.get("name") or "").strip()
        span = int(cl.get("loc") or 0)
        if not src_file or not cls_name or not (root / src_file).is_file():
            continue
        cls_snake = _to_snake(cls_name)
        parent_stem = Path(src_file).stem
        pkg_dir = Path(src_file).parent.as_posix()
        ext = Path(src_file).suffix or ".py"
        sibling_path = f"{pkg_dir}/{parent_stem}_{cls_snake}{ext}" if pkg_dir != "." else f"core/{cls_snake}{ext}"
        if (root / sibling_path).exists():
            continue
        is_ts = ext in (".ts", ".tsx")
        slug = _slugify(f"extract-{cls_snake}-from-{parent_stem}")
        if _try_accept(
            {
                "slug": slug,
                "track": "monolith_split",
                "domain": "celestia" if any(k in src_file.lower() for k in ("shade", "celestia", "ouroboros", "arena")) else "kiri_core",
                "priority": 7,
                "title": f"Extract {cls_name} from {parent_stem} Monolith",
                "problem_statement": f"{src_file} embeds {cls_name} (~{span} LOC) inline, increasing monolith maintenance bloat and diff risk.",
                "user_value": f"Reduces {src_file} monolith size by ~{span} LOC via a clean, reusable {sibling_path} module with full backward compatibility.",
                "proposed_architecture": (
                    f"Extract cohesive helper/sub-panel block (~{span} LOC) from {src_file} into {sibling_path} and import cleanly so {src_file} drops below 3,500 LOC."
                    if is_ts
                    else (
                        f"Move class {cls_name} (lines {cl.get('start_line')}-{cl.get('end_line')}) from {src_file} into "
                        f"{sibling_path} and re-export {cls_name} from {src_file} so all existing callers continue working unchanged."
                    )
                ),
                "entry_point_wiring": f"Import and re-export {cls_name} inside {src_file} so every existing caller resolves seamlessly.",
                "files_in_scope": [src_file, sibling_path, f"tests/test_extract_{cls_snake}.py"],
                "acceptance_criteria": [
                    f"{cls_name} lives in {sibling_path} and is re-exported cleanly by {src_file}",
                    "Deterministic unit tests verify import compatibility and core behavior",
                ],
                "touches_overlay": False,
            }
        ):
            split_added += 1

    # Source 3: Fresh untouched UI / backend dossiers (fallback feature track)
    dossiers = packet.get("attendee_frontier_dossiers") if isinstance(packet.get("attendee_frontier_dossiers"), Mapping) else {}
    for _speaker, items in dossiers.items():
        if len(results) >= target_n:
            break
        for d in (items or ()):
            if len(results) >= target_n:
                break
            rel = str(d.get("path") or "").replace("\\", "/").strip()
            if not rel or not (root / rel).is_file():
                continue
            loc = int(d.get("loc") or 0)
            stem = Path(rel).stem
            if rel.startswith("web/src/") and rel.endswith(".tsx"):
                sibling = f"{Path(rel).parent.as_posix()}/{_to_pascal(stem)}QuickFilterBar.tsx"
                if (root / sibling).exists():
                    continue
                slug = _slugify(f"{stem}-quick-filter-polish")
                _try_accept(
                    {
                        "slug": slug,
                        "track": "feature",
                        "domain": "celestia" if "celestia" in rel.lower() else "kiri_core",
                        "priority": 7,
                        "title": f"{_to_pascal(stem)} Interactive Quick Filter & Status Summary",
                        "problem_statement": f"Users viewing {rel} ({loc} LOC) lack a compact quick-filter/summary control for rapid scanning.",
                        "user_value": f"Adds an instant clickable filter & count summary bar mounted cleanly inside {stem}.",
                        "proposed_architecture": (
                            f"Create a compact sibling component {sibling} (<=220 LOC) with accessible search/status summary pills "
                            f"and mount it via a thin <=40 LOC hook inside {rel}."
                        ),
                        "entry_point_wiring": f"Render <{_to_pascal(stem)}QuickFilterBar /> inside the main toolbar/header of {rel}.",
                        "files_in_scope": [rel, sibling, f"tests/test_{_to_snake(stem)}_quick_filter.py"],
                        "acceptance_criteria": [
                            f"Filter & summary bar renders inside {rel}",
                            "TypeScript check, Vite build, and Python smoke test pass",
                        ],
                        "touches_overlay": False,
                    }
                )
            elif rel.startswith("core/") and rel.endswith(".py"):
                sibling = f"{Path(rel).parent.as_posix()}/{_to_snake(stem)}_diagnostics.py"
                if (root / sibling).exists():
                    continue
                slug = _slugify(f"{stem}-live-diagnostics-helper")
                _try_accept(
                    {
                        "slug": slug,
                        "track": "wiring_polish",
                        "domain": "celestia" if any(k in rel.lower() for k in ("shade", "celestia", "ouroboros", "arena")) else "kiri_core",
                        "priority": 7,
                        "title": f"Add Live Snapshot Diagnostics Helper for {stem}",
                        "problem_statement": f"{rel} ({loc} LOC) lacks a concise structured diagnostic summary helper for live status inspection.",
                        "user_value": f"Exposes accurate runtime health/state counts from {stem} without bloating the parent module.",
                        "proposed_architecture": (
                            f"Add a lean diagnostic formatter in {sibling} (<=180 LOC) and invoke it via a thin <=25 LOC hook in {rel}."
                        ),
                        "entry_point_wiring": f"Call the diagnostic helper from {rel}'s status/snapshot method.",
                        "files_in_scope": [rel, sibling, f"tests/test_{_to_snake(stem)}_diagnostics.py"],
                        "acceptance_criteria": [
                            f"{sibling} is invoked from live code inside {rel}",
                            "Focused deterministic pytest suite passes",
                        ],
                        "touches_overlay": False,
                    }
                )

    return results[:target_n]
