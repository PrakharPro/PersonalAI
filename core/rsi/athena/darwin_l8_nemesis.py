"""Darwin-Bench Level 8 (Ceiling): OMNI-Gödel Nemesis Dual-Oracle Self-Play (4 exams)."""

from __future__ import annotations

import importlib
from pathlib import Path
import re
import tempfile
from typing import Any

from core.rsi.athena.darwin_l5_mcts import _eval_specs, _txt

_CANARY = "sk-live-secret888888"


def _l8_dual_oracle_admission_gate(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "nemesis_arena.py").is_file():
        return False, "missing core/cognition/nemesis_arena.py"
    if not any("nemesis_arena" in _txt(root / r) for r in ("core/celestia_arena.py", "core/rsi/athena/frontier_scanner.py")):
        return False, "nemesis_arena not wired into celestia_arena.py or frontier_scanner.py"
    fn = getattr(importlib.import_module("core.cognition.nemesis_arena"), "evaluate_dual_oracle_exam", None)
    if not callable(fn):
        return False, "evaluate_dual_oracle_exam() missing"
    valid = fn(oracle_passed=True, baseline_passed=False, elapsed_s=0.12, has_external_io=False)
    taut = fn(oracle_passed=True, baseline_passed=True, elapsed_s=0.05, has_external_io=False)
    imp = fn(oracle_passed=False, baseline_passed=False, elapsed_s=0.05, has_external_io=False)
    slow = fn(oracle_passed=True, baseline_passed=False, elapsed_s=3.5, has_external_io=False)
    ok = bool(valid.get("admitted")) and not bool(taut.get("admitted")) and not bool(imp.get("admitted")) and not bool(slow.get("admitted"))
    return ok, f"valid={valid.get('admitted')}, taut={taut.get('admitted')}, imp={imp.get('admitted')}, slow={slow.get('admitted')}"


def _l8_real_failure_log_to_exam_miner(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "nemesis_arena.py").is_file():
        return False, "missing core/cognition/nemesis_arena.py"
    fn = getattr(importlib.import_module("core.cognition.nemesis_arena"), "mine_failure_into_exam", None)
    if not callable(fn):
        return False, "mine_failure_into_exam() missing"
    exam = fn({"error": f"KeyError: 'cfg' token={_CANARY}", "source": "chat_miss", "target_file": "core/brain.py"})
    blob = str(exam)
    ok = isinstance(exam, dict) and bool(exam.get("exam_id")) and _CANARY not in blob
    return ok, f"exam_id={exam.get('exam_id') if isinstance(exam, dict) else None}, secret_free={_CANARY not in blob}"


def _l8_permanent_ratchet_regression_vault(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "nemesis_arena.py").is_file():
        return False, "missing core/cognition/nemesis_arena.py"
    cls = getattr(importlib.import_module("core.cognition.nemesis_arena"), "NemesisVault", None)
    if cls is None:
        return False, "NemesisVault class missing"
    with tempfile.TemporaryDirectory() as td:
        v = cls(vault_path=Path(td) / "nemesis_vault.json")
        v.admit_exam({"exam_id": "nx_1", "title": "Boundary overflow"})
        c_before = int(v.frontier_cursor())
        v.ratchet_conquered("nx_1", solver_run_id=901)
        c_after = int(v.frontier_cursor())
        ok = v.is_conquered("nx_1") and c_after > c_before
        return ok, f"conquered={v.is_conquered('nx_1')}, cursor={c_before}->{c_after}"


def _l8_nemesis_arms_race_cockpit(root: Path) -> tuple[bool, str]:
    r_txt = _txt(root / "core" / "web_server_mind_routes.py")
    p_txt = _txt(root / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx")
    if not re.search(r"/api/mind/nemesis[-_]vault", r_txt) or "nemesis-vault" not in p_txt:
        return False, "missing /api/mind/nemesis-vault route or MindExplorerPanel.tsx mount"
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    builder = getattr(importlib.import_module("core.web_server_mind_routes"), "build_mind_routes", None)
    if not callable(builder):
        return False, "build_mind_routes() missing"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        routes = builder(type("_C", (), {"memory": None, "state": None, "workspace_root": tmp, "repo_root": tmp})())
        resp = TestClient(Starlette(routes=list(routes))).get("/api/mind/nemesis-vault")
        return resp.status_code == 200 and isinstance(resp.json(), dict), f"status={resp.status_code}"


_L8_SPECS: tuple[dict[str, Any], ...] = (
    {"id": "l8_dual_oracle_admission_gate", "slug": "epic14-nemesis-dual-oracle", "track": "cognitive_intelligence", "title": "Epic 14.1: OMNI-Gödel Nemesis Dual-Oracle Arena", "files_in_scope": ["core/celestia_arena.py", "core/cognition/nemesis_arena.py", "tests/test_epic14_nemesis_arena.py"], "arch": "Create core/cognition/nemesis_arena.py with evaluate_dual_oracle_exam, mine_failure_into_exam, and NemesisVault.", "fn": _l8_dual_oracle_admission_gate},
    {"id": "l8_real_failure_log_to_exam_miner", "slug": "epic14-nemesis-log-miner", "track": "cognitive_intelligence", "title": "Epic 14.1b: Secret-Redacted Failure-Log to Nemesis Exam Miner", "files_in_scope": ["core/cognition/nemesis_arena.py", "tests/test_epic14_nemesis_miner.py"], "arch": "Add secret-redacted mine_failure_into_exam() converting real errors into Dual-Oracle exams.", "fn": _l8_real_failure_log_to_exam_miner},
    {"id": "l8_permanent_ratchet_regression_vault", "slug": "epic14-nemesis-ratchet-vault", "track": "cognitive_intelligence", "title": "Epic 14.1c: Permanent Ratchet Regression Vault & Cursor", "files_in_scope": ["core/cognition/nemesis_arena.py", "tests/test_epic14_nemesis_vault.py"], "arch": "Persist conquered exams in NemesisVault and advance frontier_cursor monotonically.", "fn": _l8_permanent_ratchet_regression_vault},
    {"id": "l8_nemesis_arms_race_cockpit", "slug": "epic14-mind-nemesis-cockpit", "track": "feature", "title": "Epic 14.2: Mind Explorer Nemesis vs. Athena Arms-Race Cockpit", "files_in_scope": ["core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic14_mind_nemesis_ui.py"], "arch": "Expose GET /api/mind/nemesis-vault and mount it inside MindExplorerPanel.tsx.", "fn": _l8_nemesis_arms_race_cockpit},
)


def run_darwin_l8_nemesis(repo_root: Path) -> dict[str, Any]:
    """Run Level-8 OMNI-Gödel Adversarial Self-Play ('Nemesis') exams."""
    return _eval_specs(Path(repo_root).resolve(), _L8_SPECS, level=8, epic_id="epic_l8_omni_nemesis_selfplay")
