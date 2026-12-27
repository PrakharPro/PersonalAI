from __future__ import annotations

from pathlib import Path

from core.belief_graph import BeliefGraph
from core.cognition import failure_autopsy
from core.cognition.belief_ledger_synapse import ASTCallEdge, BeliefLedgerSynapse
from core.synapses import failure_autopsy_ledger_synapse


def test_extract_traceback_call_edges_and_grounded_file(tmp_path: Path) -> None:
    target = tmp_path / "sample_mod.py"
    target.write_text(
        "def helper(x):\n    return x + 1\n\ndef entry():\n    return helper(1)\n",
        encoding="utf-8",
    )
    tb = (
        'Traceback (most recent call last):\n'
        f'  File "{target}", line 5, in entry\n'
        f'  File "{target}", line 2, in helper\n'
        "ValueError: boom\n"
    )
    edges = failure_autopsy_ledger_synapse.extract_traceback_call_edges(tb, workspace_root=tmp_path)
    assert edges
    assert any(e["caller"] == "entry" and e["callee"] == "helper" and e["grounded"] for e in edges)
    assert failure_autopsy_ledger_synapse.ASTCallEdge is ASTCallEdge


def test_record_autopsy_evidence_persists_to_sqlite_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "belief.sqlite3"
    mod = tmp_path / "worker.py"
    mod.write_text("def run_job():\n    return fetch()\n\ndef fetch():\n    raise KeyError('k')\n", encoding="utf-8")
    tb = (
        'Traceback (most recent call last):\n'
        f'  File "{mod}", line 2, in run_job\n'
        f'  File "{mod}", line 5, in fetch\n'
        "KeyError: 'k'\n"
    )
    res = failure_autopsy_ledger_synapse.record_autopsy_evidence(
        active_rules=[
            {
                "rule_id": "avoid_k1",
                "tool_name": "python_exec",
                "error_type": "KeyError",
                "avoidance_directive": "Check key 'k' before indexing.",
                "verified": True,
                "raw_samples": [tb],
            }
        ],
        pruned_rules=[
            {
                "rule_id": "avoid_bad",
                "tool_name": "python_exec",
                "error_type": "ToolError",
                "avoidance_directive": "Overbroad rule",
                "overbroad": True,
            }
        ],
        topic="autopsy_test",
        db_path=db_path,
        workspace_root=tmp_path,
    )
    assert res["ok"] is True
    assert res["persisted"] is True
    assert res["hypotheses_recorded"] == 2
    assert res["edges_recorded"] >= 1
    assert res["grounded_edges"] >= 1

    ledger = BeliefLedgerSynapse(db_path=db_path)
    saved_edges = ledger.list_hypothesis_edges(topic="autopsy_test")
    assert saved_edges
    assert any(e["caller"] == "run_job" and e["callee"] == "fetch" for e in saved_edges)

    bg = BeliefGraph(db_path=db_path)
    assert bg.get_hypothesis("hyp_avoid_k1") is not None
    assert bg.get_hypothesis("hyp_avoid_bad") is not None
    assert bg.get_hypothesis("hyp_avoid_bad").status == "disproven"


def test_failure_autopsy_post_mortem_emits_ast_edges_in_memory_and_persisted(tmp_path: Path) -> None:
    tb = (
        'Traceback (most recent call last):\n'
        '  File "app/main.py", line 10, in handle_request\n'
        '  File "app/service.py", line 25, in load_config\n'
        "FileNotFoundError: 'cfg.json'\n"
    )
    engine = failure_autopsy.FailureAutopsyEngine()
    in_mem = engine.post_mortem(
        tool_errors=[{"tool": "fs_read", "error": tb}],
        ledger_topic="mem_only_autopsy",
    )
    assert "ledger_evidence" in in_mem
    assert in_mem["ledger_evidence"]["persisted"] is False
    assert in_mem["ledger_evidence"]["edges_recorded"] >= 1
    assert any(e["caller"] == "handle_request" and e["callee"] == "load_config" for e in in_mem["ast_call_edges"])

    db_path = tmp_path / "post_mortem.sqlite3"
    persisted = engine.post_mortem(
        tool_errors=[{"tool": "fs_read", "error": tb}],
        belief_db_path=db_path,
        ledger_topic="persisted_autopsy",
    )
    assert persisted["ledger_evidence"]["persisted"] is True
    assert db_path.is_file()
    ledger = BeliefLedgerSynapse(db_path=db_path)
    assert ledger.list_hypothesis_edges(topic="persisted_autopsy")
