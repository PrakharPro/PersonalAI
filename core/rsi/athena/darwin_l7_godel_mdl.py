"""Darwin-Bench Level 7: Darwin Gödel Lineage Vault & Auto-MDL Anti-Bloat (4 exams)."""

from __future__ import annotations

import importlib
from pathlib import Path
import tempfile
from typing import Any

from core.rsi.athena.codebase_map import scan_codebase_health
from core.rsi.athena.darwin_l5_mcts import _eval_specs, _txt


def _l7_map_elites_cognitive_lineage(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "godel_lineage_archive.py").is_file():
        return False, "missing core/cognition/godel_lineage_archive.py"
    if not any("godel_lineage_archive" in _txt(root / r) for r in ("core/prompt_evolver.py", "core/rsi/athena/chancellery.py")):
        return False, "godel_lineage_archive not wired into prompt_evolver.py or chancellery.py"
    cls = getattr(importlib.import_module("core.cognition.godel_lineage_archive"), "GodelLineageArchive", None)
    if cls is None:
        return False, "GodelLineageArchive class missing"
    with tempfile.TemporaryDirectory() as td:
        arc = cls(db_path=Path(td) / "lineage.sqlite3")
        a1 = arc.record_variant(domain="code", gear="fast", loc_bin="small", score=0.72, parent_id=None, summary="v1")
        a2 = arc.record_variant(domain="code", gear="mcts", loc_bin="medium", score=0.86, parent_id=a1, summary="v2")
        a3 = arc.record_variant(domain="math", gear="mcts", loc_bin="small", score=0.81, parent_id=a2, summary="v3")
        sampled = arc.sample_diverse(limit=3)
        lineage = arc.lineage_chain(a3)
        ok = len(sampled) >= 2 and len(lineage) == 3
        return ok, f"cells={len(sampled)}, lineage_depth={len(lineage)}"


def _l7_tamper_sealed_held_out_swe_vault(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "held_out_vault.py").is_file():
        return False, "missing core/cognition/held_out_vault.py"
    if not any("held_out_vault" in _txt(root / r) for r in ("core/rsi/verifier.py", "core/cognition/replay_arena.py")):
        return False, "held_out_vault not wired into verifier.py or replay_arena.py"
    mod = importlib.import_module("core.cognition.held_out_vault")
    verify_fn = getattr(mod, "verify_vault_integrity", None)
    eval_fn = getattr(mod, "evaluate_policy_on_vault", None)
    if not callable(verify_fn) or not callable(eval_fn):
        return False, "verify_vault_integrity() or evaluate_policy_on_vault() missing"
    with tempfile.TemporaryDirectory() as td:
        vf = Path(td) / "vault.json"
        seal = mod.create_sealed_vault(vf, [{"id": "t1", "input": 4, "expected": 8}])
        intact = bool(verify_fn(vf, seal))
        vf.write_text('[{"id":"t1","input":4,"expected":999}]', encoding="utf-8")
        tampered_caught = not bool(verify_fn(vf, seal))
        return intact and tampered_caught, f"intact={intact}, tampered_caught={tampered_caught}"


def _l7_mdl_metabolic_bloat_judge(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "mdl_metabolic_judge.py").is_file():
        return False, "missing core/cognition/mdl_metabolic_judge.py"
    if not any("mdl_metabolic_judge" in _txt(root / r) for r in ("core/rsi/athena/pr_reviewer.py", "core/cognition/failure_autopsy.py")):
        return False, "mdl_metabolic_judge not wired into pr_reviewer.py or failure_autopsy.py"
    fn = getattr(importlib.import_module("core.cognition.mdl_metabolic_judge"), "judge_mdl_fitness", None)
    if not callable(fn):
        return False, "judge_mdl_fitness() missing"
    shrink = fn(delta_iq=0.0, delta_loc=-180)
    bloat = fn(delta_iq=0.0, delta_loc=+420)
    gain = fn(delta_iq=5.0, delta_loc=+150)
    ok = bool(shrink.get("approve")) and not bool(bloat.get("approve")) and bool(gain.get("approve"))
    return ok, f"shrink={shrink.get('approve')}, bloat={bloat.get('approve')}, gain={gain.get('approve')}"


def _l7_structural_monolith_reduction_milestone(root: Path) -> tuple[bool, str]:
    rep = scan_codebase_health(root, max_monoliths=10, max_islands=10)
    hs = int(rep.get("health_score") or 0)
    crit = int(rep.get("critical_monolith_count") or 0)
    return (hs >= 40 or crit <= 10), f"health_score={hs}/100 (target>=40), critical_monoliths={crit} (target<=10)"


_L7_SPECS: tuple[dict[str, Any], ...] = (
    {"id": "l7_map_elites_cognitive_lineage", "slug": "epic13-godel-lineage-archive", "track": "cognitive_intelligence", "title": "Epic 13.1: Darwin Gödel MAP-Elites Lineage Archive", "files_in_scope": ["core/prompt_evolver.py", "core/cognition/godel_lineage_archive.py", "tests/test_epic13_godel_lineage.py"], "arch": "Create core/cognition/godel_lineage_archive.py with GodelLineageArchive(db_path) storing (domain, gear, loc_bin) cells and parent-child chains.", "fn": _l7_map_elites_cognitive_lineage},
    {"id": "l7_tamper_sealed_held_out_swe_vault", "slug": "epic13-held-out-swe-vault", "track": "cognitive_intelligence", "title": "Epic 13.1b: SHA-256 Tamper-Sealed Held-Out SWE Vault", "files_in_scope": ["core/cognition/replay_arena.py", "core/cognition/held_out_vault.py", "tests/test_epic13_held_out_vault.py"], "arch": "Create core/cognition/held_out_vault.py with create_sealed_vault, verify_vault_integrity, and evaluate_policy_on_vault.", "fn": _l7_tamper_sealed_held_out_swe_vault},
    {"id": "l7_mdl_metabolic_bloat_judge", "slug": "epic13-mdl-metabolic-judge", "track": "cognitive_intelligence", "title": "Epic 13.1c: MDL Metabolic Anti-Bloat Fitness Judge", "files_in_scope": ["core/cognition/failure_autopsy.py", "core/cognition/mdl_metabolic_judge.py", "tests/test_epic13_mdl_judge.py"], "arch": "Create core/cognition/mdl_metabolic_judge.py exposing judge_mdl_fitness(delta_iq, delta_loc) rewarding compression and blocking zero-IQ bloat.", "fn": _l7_mdl_metabolic_bloat_judge},
    {"id": "l7_structural_monolith_reduction_milestone", "slug": "epic13-monolith-health-milestone", "track": "monolith_split", "title": "Epic 13.2: Structural Monolith Compression Milestone (Health >= 40)", "files_in_scope": ["core/brain.py", "core/memory.py", "tests/test_epic13_health_milestone.py"], "arch": "Split critical monoliths cleanly until health_score >= 40 or critical_monolith_count <= 10.", "fn": _l7_structural_monolith_reduction_milestone},
)


def _pick_near_threshold_critical_monolith(root: Path) -> tuple[str, str, int]:
    """Return `(src_path, sibling_path, loc)` for the smallest critical monolith closest to <3,500 LOC."""
    rep = scan_codebase_health(root, max_monoliths=20, max_islands=5)
    cands = [
        m for m in (rep.get("monoliths") or ())
        if isinstance(m, dict)
        and str(m.get("severity") or "") == "critical"
        and int(m.get("loc") or 0) >= 3500
        and str(m.get("path") or "") != "ui/overlay.py"
        and not str(m.get("path") or "").startswith("core/rsi/")
    ]
    cands.sort(key=lambda m: (int(m.get("loc") or 0), str(m.get("path") or "")))
    if not cands:
        return ("web/src/slices/celestiaSlice.ts", "web/src/slices/celestiaSlice_helpers.ts", 3737)
    src = str(cands[0]["path"]).replace("\\", "/")
    loc = int(cands[0]["loc"])
    p = Path(src)
    parent = p.parent.as_posix()
    sib = f"{parent}/{p.stem}_helpers{p.suffix}" if parent != "." else f"core/{p.stem}_helpers{p.suffix}"
    return (src, sib, loc)


def run_darwin_l7_godel_mdl(repo_root: Path) -> dict[str, Any]:
    """Run Level-7 Darwin Gödel Lineage, Held-Out Vault & MDL Anti-Bloat exams."""
    root = Path(repo_root).resolve()
    src_path, sibling_path, src_loc = _pick_near_threshold_critical_monolith(root)
    trim_target = min(430, max(250, src_loc - 3450))
    stem_snake = "".join(ch if ch.isalnum() else "_" for ch in Path(src_path).stem.lower()).strip("_")
    dyn_specs = [
        dict(sp) if sp["id"] != "l7_structural_monolith_reduction_milestone" else {
            **sp,
            "slug": f"epic13-diet-{stem_snake.replace('_', '-')}",
            "title": f"Epic 13.2: Trim {Path(src_path).name} Below 3,500 LOC",
            "files_in_scope": [src_path, sibling_path, f"tests/test_epic13_{stem_snake}_diet.py"],
            "arch": f"Extract ~{trim_target} LOC from {src_path} ({src_loc} LOC) into {sibling_path} and import cleanly so {src_path} drops below 3,500 LOC.",
        }
        for sp in _L7_SPECS
    ]
    return _eval_specs(root, tuple(dyn_specs), level=7, epic_id="epic_l7_godel_mdl_vault")
