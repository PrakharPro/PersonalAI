from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
import re
from typing import Any

_NON_ALPHA_RE = re.compile(r"[^a-zA-Z0-9]+")

KIRI_ORGAN_CATALOG: tuple[dict[str, str], ...] = (
    # Sensory lobe
    {"path": "plugins/senses/win32_window.py", "lobe": "sensory", "label": "Win32 Window Sense"},
    {"path": "plugins/senses/browser_bridge.py", "lobe": "sensory", "label": "Browser Bridge Sense"},
    {"path": "plugins/senses/system_vitals.py", "lobe": "sensory", "label": "System Vitals Sense"},
    {"path": "core/vision.py", "lobe": "sensory", "label": "Vision Capture & OCR"},
    {"path": "core/vision_som.py", "lobe": "sensory", "label": "Set-of-Mark Visual Grounding"},
    {"path": "plugins/rules/debug_spiral.py", "lobe": "sensory", "label": "Debug Spiral Detector"},
    # Motor / OS lobe
    {"path": "core/steward.py", "lobe": "motor_os", "label": "Autonomous OS Steward"},
    {"path": "core/computer_use.py", "lobe": "motor_os", "label": "Desktop Computer Use"},
    {"path": "core/automations.py", "lobe": "motor_os", "label": "Automations Scheduler"},
    {"path": "core/workflows.py", "lobe": "motor_os", "label": "Workflow Runner"},
    {"path": "core/remote_bridge.py", "lobe": "motor_os", "label": "Remote Control Bridge"},
    # Genesis / Tool-making lobe
    {"path": "core/miniapps.py", "lobe": "genesis", "label": "Live Mini-Apps Studio"},
    {"path": "core/tool_forge.py", "lobe": "genesis", "label": "Runtime Tool Forge"},
    {"path": "core/skills.py", "lobe": "genesis", "label": "Skills Engine"},
    {"path": "core/subagents.py", "lobe": "genesis", "label": "Subagent Manager"},
    {"path": "core/team.py", "lobe": "genesis", "label": "Team Coordinator"},
    # Prefrontal / Reasoning lobe
    {"path": "core/foresight.py", "lobe": "prefrontal", "label": "Neural Foresight"},
    {"path": "core/research.py", "lobe": "prefrontal", "label": "Deep Research Engine"},
    {"path": "core/council.py", "lobe": "prefrontal", "label": "Cognitive Council"},
    {"path": "core/celestia_reasoner.py", "lobe": "prefrontal", "label": "Celestia Reasoner (ToT)"},
    {"path": "core/planner.py", "lobe": "prefrontal", "label": "Task Planner"},
    {"path": "core/router_intel.py", "lobe": "prefrontal", "label": "Intelligent Router"},
    {"path": "core/brain.py", "lobe": "prefrontal", "label": "Hybrid Brain Cortex"},
    # Hippocampus / Voice lobe
    {"path": "core/memory.py", "lobe": "hippocampus_voice", "label": "Bi-Temporal Memory Store"},
    {"path": "core/indexer.py", "lobe": "hippocampus_voice", "label": "Hybrid RAG Indexer"},
    {"path": "core/recall.py", "lobe": "hippocampus_voice", "label": "Temporal Recall"},
    {"path": "core/learning.py", "lobe": "hippocampus_voice", "label": "Experience & Learning Engine"},
    {"path": "core/episodic.py", "lobe": "hippocampus_voice", "label": "Episodic Open Loops"},
    {"path": "core/user_twin.py", "lobe": "hippocampus_voice", "label": "Counterfactual User Twin"},
    {"path": "core/voice.py", "lobe": "hippocampus_voice", "label": "Voice Presence Engine"},
)

_DYNAMIC_INSTRUMENT_PATHS: tuple[dict[str, str], ...] = (
    {"path": "core/belief_graph.py", "lobe": "prefrontal", "label": "Epistemic Belief Graph"},
    {"path": "core/tools/code_graph.py", "lobe": "genesis", "label": "AST Code-Property Call Graph"},
    {"path": "core/tools/lab_bench.py", "lobe": "genesis", "label": "Empirical Lab Bench"},
    {"path": "core/tools/venv_introspector.py", "lobe": "genesis", "label": "Venv Signature Introspector"},
)

CURATED_HIGH_VOLTAGE_SYNAPSES: tuple[dict[str, str], ...] = (
    {
        "organ_a": "plugins/senses/browser_bridge.py",
        "organ_b": "core/research.py",
        "frontier": "desktop_browser",
        "thesis": "Auto-detect repeated doc/error tab thrashing in browser_bridge and queue a Key-2 background fix brief in research.py.",
    },
    {
        "organ_a": "core/user_twin.py",
        "organ_b": "core/tool_forge.py",
        "frontier": "genesis_skills",
        "thesis": "Compile recurring user multi-step habits learned by user_twin into verified, hot-loaded Python tools via tool_forge.",
    },
    {
        "organ_a": "core/steward.py",
        "organ_b": "core/miniapps.py",
        "frontier": "genesis_skills",
        "thesis": "Spawn a live interactive diagnostic/control Mini-App when Steward detects recurring system or dev-port friction.",
    },
    {
        "organ_a": "core/vision_som.py",
        "organ_b": "core/steward.py",
        "frontier": "desktop_browser",
        "thesis": "Attach grounded Set-of-Mark UI element targets from vision_som to Steward's 1-click Ring-1 visual desktop rescue proposals.",
    },
    {
        "organ_a": "core/foresight.py",
        "organ_b": "core/indexer.py",
        "frontier": "deep_mind",
        "thesis": "Pre-warm exact workspace code and memory RAG chunks predicted by foresight before the user sends their next turn.",
    },
    {
        "organ_a": "core/episodic.py",
        "organ_b": "core/voice.py",
        "frontier": "deep_mind",
        "thesis": "Trigger concise context-aware voice/bubble callbacks when a stalled episodic open loop resolves or nears its deadline.",
    },
    {
        "organ_a": "core/workflows.py",
        "organ_b": "core/automations.py",
        "frontier": "genesis_skills",
        "thesis": "Promote successful multi-step workflows into 1-click scheduled or event-driven automations automatically.",
    },
    {
        "organ_a": "plugins/rules/debug_spiral.py",
        "organ_b": "core/computer_use.py",
        "frontier": "desktop_browser",
        "thesis": "Launch a grounded, read-only diagnostic capture and guided step-previewed recovery plan when a debug spiral fires.",
    },
    {
        "organ_a": "core/planner.py",
        "organ_b": "core/subagents.py",
        "frontier": "deep_mind",
        "thesis": "Automatically fan out independent steps inside multi-step plans across parallel subagents with merged completion state.",
    },
    {
        "organ_a": "core/recall.py",
        "organ_b": "core/foresight.py",
        "frontier": "deep_mind",
        "thesis": "Feed temporal recall activity bursts directly into foresight intent prediction for sharper anticipatory actions.",
    },
    {
        "organ_a": "core/miniapps.py",
        "organ_b": "core/brain.py",
        "frontier": "genesis_skills",
        "thesis": "Auto-trigger interactive Mini-App synthesis when chat turns request a recurring tracker, calculator, or dashboard.",
    },
    {
        "organ_a": "core/council.py",
        "organ_b": "core/foresight.py",
        "frontier": "deep_mind",
        "thesis": "Stress-test high-confidence foresight recommendations through a fast Cognitive Council counter-argument check.",
    },
)


def _mod_dotted(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").strip()
    if norm.endswith(".py"):
        norm = norm[:-3]
    return norm.replace("/", ".")


def _pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _bridge_module_name(organ_a: str, organ_b: str) -> str:
    sa = _NON_ALPHA_RE.sub("_", Path(organ_a).stem).strip("_").lower()
    sb = _NON_ALPHA_RE.sub("_", Path(organ_b).stem).strip("_").lower()
    return f"core/synapses/{sa}_{sb}_synapse.py"


def _scan_file_imports_and_symbols(path: Path) -> tuple[set[str], list[str]]:
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set(), []
    imports: set[str] = set()
    symbols: list[str] = []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return imports, symbols
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            symbols.append(node.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(str(alias.name))
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(str(node.module))
    return imports, symbols[:5]


def _imports_organ(imports: set[str], organ_dotted: str) -> bool:
    stem = organ_dotted.rsplit(".", 1)[-1]
    for imp in imports:
        if imp == organ_dotted or imp.startswith(f"{organ_dotted}.") or organ_dotted.startswith(f"{imp}.{stem}"):
            return True
    return False


def scan_organ_synaptogenesis(
    repo_root: Path,
    *,
    claimed_text: str = "",
    cursor: int = 0,
) -> dict[str, Any]:
    """Scan cross-lobe AST imports & synapse bridges across Kiri's real production organs."""
    root = Path(repo_root).resolve()
    present_organs: list[dict[str, str]] = []
    dotted_by_path: dict[str, str] = {}
    lobe_by_path: dict[str, str] = {}
    imports_by_path: dict[str, set[str]] = {}
    symbols_by_path: dict[str, list[str]] = {}

    base_paths: set[str] = set()
    for entry in KIRI_ORGAN_CATALOG:
        rel = entry["path"]
        base_paths.add(rel)
        full = root / rel
        if not full.is_file():
            continue
        present_organs.append(entry)
        dotted_by_path[rel] = _mod_dotted(rel)
        lobe_by_path[rel] = entry["lobe"]
        imps, syms = _scan_file_imports_and_symbols(full)
        imports_by_path[rel] = imps
        symbols_by_path[rel] = syms

    # Dynamically discover newly forged cognitive organs, senses, and analytical instruments
    dynamic_entries: list[dict[str, str]] = list(_DYNAMIC_INSTRUMENT_PATHS)
    cog_dir = root / "core" / "cognition"
    if cog_dir.is_dir():
        for p in sorted(cog_dir.glob("*.py")):
            if p.name.startswith("_"):
                continue
            dynamic_entries.append(
                {
                    "path": p.relative_to(root).as_posix(),
                    "lobe": "prefrontal",
                    "label": f"Cognition: {p.stem}",
                }
            )
    senses_dir = root / "plugins" / "senses"
    if senses_dir.is_dir():
        for p in sorted(senses_dir.glob("*.py")):
            if p.name.startswith("_"):
                continue
            rel = p.relative_to(root).as_posix()
            if rel in base_paths or p.stem == "idle_hook":
                continue
            dynamic_entries.append(
                {
                    "path": rel,
                    "lobe": "sensory",
                    "label": f"Sense: {p.stem}",
                }
            )

    new_organs_count = 0
    for entry in dynamic_entries:
        rel = entry["path"]
        if rel in dotted_by_path:
            continue
        full = root / rel
        if not full.is_file():
            continue
        present_organs.append(entry)
        dotted_by_path[rel] = _mod_dotted(rel)
        lobe_by_path[rel] = entry["lobe"]
        imps, syms = _scan_file_imports_and_symbols(full)
        imports_by_path[rel] = imps
        symbols_by_path[rel] = syms
        new_organs_count += 1

    active_pairs: set[tuple[str, str]] = set()
    organ_paths = [e["path"] for e in present_organs]

    # 1. Direct AST imports between cross-lobe organs
    for src_rel in organ_paths:
        src_imps = imports_by_path[src_rel]
        src_lobe = lobe_by_path[src_rel]
        for dst_rel in organ_paths:
            if dst_rel == src_rel or lobe_by_path[dst_rel] == src_lobe:
                continue
            if _imports_organ(src_imps, dotted_by_path[dst_rel]):
                active_pairs.add(_pair_key(src_rel, dst_rel))

    # 2. Dedicated bridge modules under core/synapses/*.py connecting two organs
    syn_dir = root / "core" / "synapses"
    if syn_dir.is_dir():
        for p in sorted(syn_dir.glob("*.py")):
            if p.name == "__init__.py":
                continue
            bridge_imps, _ = _scan_file_imports_and_symbols(p)
            touched = [rel for rel in organ_paths if _imports_organ(bridge_imps, dotted_by_path[rel])]
            for i in range(len(touched)):
                for j in range(i + 1, len(touched)):
                    a, b = touched[i], touched[j]
                    if lobe_by_path[a] != lobe_by_path[b]:
                        active_pairs.add(_pair_key(a, b))

    # Count unique cross-lobe possible pairs
    possible_cross_lobe = 0
    for i in range(len(organ_paths)):
        for j in range(i + 1, len(organ_paths)):
            if lobe_by_path[organ_paths[i]] != lobe_by_path[organ_paths[j]]:
                possible_cross_lobe += 1

    synapse_density_pct = round(100.0 * len(active_pairs) / max(1, possible_cross_lobe), 1)
    claimed_low = str(claimed_text or "").lower()

    def _is_pair_claimed(a: str, b: str, bridge_path: str) -> bool:
        sa = Path(a).stem.lower()
        sb = Path(b).stem.lower()
        b_name = Path(bridge_path).stem.lower()
        if b_name and b_name in claimed_low:
            return True
        return sa in claimed_low and sb in claimed_low

    catalysts: list[dict[str, Any]] = []
    present_set = set(organ_paths)
    curated_ordered = list(CURATED_HIGH_VOLTAGE_SYNAPSES)
    if curated_ordered:
        rot = max(0, int(cursor)) % len(curated_ordered)
        curated_ordered = curated_ordered[rot:] + curated_ordered[:rot]

    seen_catalyst_keys: set[tuple[str, str]] = set()
    for syn in curated_ordered:
        a, b = syn["organ_a"], syn["organ_b"]
        if a not in present_set or b not in present_set:
            continue
        pk = _pair_key(a, b)
        if pk in active_pairs or pk in seen_catalyst_keys:
            continue
        bridge_mod = _bridge_module_name(a, b)
        if (root / bridge_mod).exists() or _is_pair_claimed(a, b, bridge_mod):
            continue
        seen_catalyst_keys.add(pk)
        catalysts.append(
            {
                "organ_a": a,
                "organ_b": b,
                "lobe_bridge": f"{lobe_by_path[a]} -> {lobe_by_path[b]}",
                "suggested_bridge_module": bridge_mod,
                "entrypoints_a": symbols_by_path.get(a, [])[:4],
                "entrypoints_b": symbols_by_path.get(b, [])[:4],
                "thesis": syn["thesis"],
                "frontier": syn.get("frontier", "cross_lobe"),
            }
        )

    # Supplement dynamically with unconnected cross-lobe pairs so catalysts never run dry
    if len(catalysts) < 6:
        for i in range(len(organ_paths)):
            if len(catalysts) >= 8:
                break
            a = organ_paths[i]
            for j in range(i + 1, len(organ_paths)):
                if len(catalysts) >= 8:
                    break
                b = organ_paths[j]
                if lobe_by_path[a] == lobe_by_path[b]:
                    continue
                pk = _pair_key(a, b)
                if pk in active_pairs or pk in seen_catalyst_keys:
                    continue
                bridge_mod = _bridge_module_name(a, b)
                if (root / bridge_mod).exists() or _is_pair_claimed(a, b, bridge_mod):
                    continue
                seen_catalyst_keys.add(pk)
                catalysts.append(
                    {
                        "organ_a": a,
                        "organ_b": b,
                        "lobe_bridge": f"{lobe_by_path[a]} -> {lobe_by_path[b]}",
                        "suggested_bridge_module": bridge_mod,
                        "entrypoints_a": symbols_by_path.get(a, [])[:4],
                        "entrypoints_b": symbols_by_path.get(b, [])[:4],
                        "thesis": f"Fuse {Path(a).stem} and {Path(b).stem} via a lean event-driven bridge module with live runtime wiring.",
                        "frontier": "dynamic_synapse",
                    }
                )

    return {
        "total_organs": len(present_organs),
        "new_organs_count": new_organs_count,
        "active_synapses_count": len(active_pairs),
        "possible_cross_lobe_pairs": possible_cross_lobe,
        "synapse_density_pct": synapse_density_pct,
        "active_synapses_preview": [f"{a} <-> {b}" for a, b in sorted(active_pairs)[:10]],
        "unwired_synergy_catalysts": catalysts[:8],
    }
