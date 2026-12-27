from __future__ import annotations

import asyncio
from pathlib import Path

from core.belief_graph import BeliefGraph
from core.celestia_reasoner import CelestiaReasoner
from core.cognition.bughunt_investigator import has_traceback, investigate_failure
from core.cognition.claim_verifier import verify_draft_claims
from core.rsi.athena.darwin_crucible import run_darwin_crucible

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_multihop_localization_and_decoy_refutation(tmp_path: Path) -> None:
    (tmp_path / "parser.py").write_text(
        "def parse_payload(raw: str) -> dict:\n    return {'v': int(raw)}\n",
        encoding="utf-8",
    )
    (tmp_path / "service.py").write_text(
        "from parser import parse_payload\ndef handle(raw: str) -> dict:\n    return parse_payload(raw)\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "from service import handle\ndef route(raw: str) -> dict:\n    return handle(raw)\n",
        encoding="utf-8",
    )
    for decoy in ("auth.py", "cache.py", "metrics.py"):
        (tmp_path / decoy).write_text(f"def {decoy[:-3]}_noop() -> int:\n    return 0\n", encoding="utf-8")

    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    res = investigate_failure(
        tmp_path,
        traceback_text='File "api.py", line 3, in route\nValueError: invalid literal for int()',
        belief_graph=bg,
    )

    assert res["ok"] is True
    assert res["suspects"][0] == "parser.py"
    assert set(res["disproven_decoys"]) == {"auth.py", "cache.py", "metrics.py"}

    ranked = bg.rank_hypotheses(include_disproven=True)
    assert any(h.status == "supported" and h.support_count >= 1 and "parser.py" in h.title for h in ranked)
    assert any(h.status == "disproven" and h.refute_count >= 1 and "auth.py" in h.title for h in ranked)

    ver = verify_draft_claims(res["diagnosis"], repo_root=tmp_path)
    assert len(ver.falsified) == 0
    assert len(ver.verified) >= 1


def test_single_hop_division_error_localization(tmp_path: Path) -> None:
    (tmp_path / "math_util.py").write_text(
        "def ratio(a: int, b: int) -> float:\n    return a / b\n",
        encoding="utf-8",
    )
    (tmp_path / "unrelated.py").write_text("def noop() -> None:\n    return None\n", encoding="utf-8")

    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    tb = 'Traceback (most recent call last):\n  File "math_util.py", line 2, in ratio\nZeroDivisionError: division by zero'
    assert has_traceback(tb) is True
    res = investigate_failure(tmp_path, traceback_text=tb, belief_graph=bg)
    assert res["suspects"][0] == "math_util.py"
    assert res["disproven_decoys"] == ["unrelated.py"]
    assert verify_draft_claims(res["diagnosis"], repo_root=tmp_path).falsified == ()


def test_celestia_reasoner_wiring_attaches_bughunt(tmp_path: Path) -> None:
    (tmp_path / "leaf.py").write_text(
        "def parse_num(x: str) -> int:\n    return int(x)\n",
        encoding="utf-8",
    )
    (tmp_path / "entry.py").write_text(
        "from leaf import parse_num\ndef run(x: str) -> int:\n    return parse_num(x)\n",
        encoding="utf-8",
    )
    (tmp_path / "decoy.py").write_text("def idle() -> int:\n    return 1\n", encoding="utf-8")

    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", belief_graph=bg)
    tb = 'File "entry.py", line 3, in run\nValueError: invalid literal for int()'

    direct = reasoner.investigate_failure(tb, repo_root=tmp_path, belief_graph=bg)
    assert direct["suspects"][0] == "leaf.py"

    async def _fake_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        return {"title": strategy, "proposal": "Inspect `leaf.py:2` for input validation.", "scores": {"correctness": 85}}

    res = asyncio.run(
        reasoner.reason(
            tb,
            branches=2,
            depth=1,
            verify_code=False,
            workspace_path=str(tmp_path),
            branch_runner=_fake_runner,
            belief_graph=bg,
        )
    )
    assert "bughunt_investigation" in res
    assert res["bughunt_investigation"]["suspects"][0] == "leaf.py"


def test_darwin_crucible_passes_l3_multihop_bughunt() -> None:
    res = run_darwin_crucible(PROJECT_ROOT)
    by_id = {c["id"]: c for c in res["challenges"]}
    assert by_id["l3_multihop_bughunt_localization"]["passed"] is True, by_id["l3_multihop_bughunt_localization"]["detail"]
