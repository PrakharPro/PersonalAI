from __future__ import annotations

from pathlib import Path

from core.cognition.claim_verifier import verify_draft_claims
from core.synapses.code_graph_claim_synapse import query_reachable_symbols


def _seed_call_graph_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "entry.py").write_text(
        "from pkg.worker import dispatch\n"
        "\n"
        "def main(x: int) -> int:\n"
        "    return dispatch(x)\n",
        encoding="utf-8",
    )
    (pkg / "worker.py").write_text(
        "def leaf_task(x: int) -> int:\n"
        "    return x * 2\n"
        "\n"
        "def dispatch(x: int) -> int:\n"
        "    return leaf_task(x + 1)\n"
        "\n"
        "class Engine:\n"
        "    def step(self, x: int) -> int:\n"
        "        return x + 1\n"
        "\n"
        "    def run(self, x: int) -> int:\n"
        "        return self.step(x)\n"
        "\n"
        "def dead_orphan() -> int:\n"
        "    return 0\n",
        encoding="utf-8",
    )
    return tmp_path


def test_query_reachable_symbols_multihop_and_dead_symbol(tmp_path: Path) -> None:
    repo = _seed_call_graph_repo(tmp_path)
    res = query_reachable_symbols(repo, "pkg/entry.py::main", max_hops=4)

    assert res["hop_map"]["pkg.worker.dispatch"] == 1
    assert res["hop_map"]["pkg.worker.leaf_task"] == 2
    assert "pkg.worker.dead_orphan" not in res["reachable_symbols"]
    assert "pkg/worker.py" in res["reachable_files"]

    eng_res = query_reachable_symbols(repo, "pkg/worker.py::Engine.run", max_hops=2)
    assert eng_res["hop_map"]["pkg.worker.Engine.step"] == 1


def test_verify_draft_claims_verifies_reachable_call_paths(tmp_path: Path) -> None:
    repo = _seed_call_graph_repo(tmp_path)
    draft = (
        "`pkg/entry.py::main` calls `pkg/worker.py::dispatch`. "
        "`pkg/entry.py::main` reaches `pkg/worker.py::leaf_task`. "
        "`pkg/worker.py::dispatch` is called by `pkg/entry.py::main`. "
        "`pkg/worker.py::leaf_task` is reachable from `pkg/entry.py::main`. "
        "`pkg/worker.py::leaf_task` is called."
    )
    report = verify_draft_claims(draft, repo)

    assert report.passed is True
    assert report.falsified == ()
    reach_verified = [f for f in report.verified if f.kind == "call_reachability"]
    assert len(reach_verified) == 5


def test_verify_draft_claims_falsifies_unreachable_and_dead_functions(tmp_path: Path) -> None:
    repo = _seed_call_graph_repo(tmp_path)
    draft = (
        "`pkg/entry.py::main` calls `pkg/worker.py::dead_orphan`. "
        "`pkg/worker.py::dead_orphan` is reachable from `pkg/entry.py::main`. "
        "`pkg/worker.py::dead_orphan` is wired."
    )
    report = verify_draft_claims(draft, repo)

    assert report.passed is False
    unreach = [f for f in report.falsified if f.kind == "unreachable_symbol"]
    assert len(unreach) == 3


def test_verify_draft_claims_ignores_fenced_and_plain_existence_citations(tmp_path: Path) -> None:
    repo = _seed_call_graph_repo(tmp_path)
    draft = (
        "See `pkg/worker.py::dead_orphan` for reference.\n"
        "```python\n"
        "# `pkg/entry.py::main` calls `pkg/worker.py::dead_orphan`\n"
        "```\n"
    )
    report = verify_draft_claims(draft, repo)

    assert report.passed is True
    assert report.falsified == ()
    assert all(f.kind not in {"call_reachability", "unreachable_symbol"} for f in report.verified)


def test_determinism_and_distinct_verdicts(tmp_path: Path) -> None:
    repo = _seed_call_graph_repo(tmp_path)
    good_draft = "`pkg/entry.py::main` reaches `pkg/worker.py::leaf_task`."
    bad_draft = "`pkg/entry.py::main` reaches `pkg/worker.py::dead_orphan`."

    r1 = verify_draft_claims(good_draft, repo)
    r2 = verify_draft_claims(good_draft, repo)
    r_bad = verify_draft_claims(bad_draft, repo)

    assert r1.to_dict() == r2.to_dict()
    assert r1.passed is True
    assert r_bad.passed is False
    assert r1.falsified != r_bad.falsified


def test_bare_symbol_reachability_uses_verified_findings(tmp_path: Path) -> None:
    repo = _seed_call_graph_repo(tmp_path)
    draft = (
        "See `pkg/entry.py::main`, `pkg/worker.py::leaf_task`, and `pkg/worker.py::dead_orphan`. "
        "Here `main` reaches `leaf_task`, while `main` calls `dead_orphan`."
    )
    report = verify_draft_claims(draft, repo)

    assert report.passed is False
    reach_ok = [f for f in report.verified if f.kind == "call_reachability"]
    reach_bad = [f for f in report.falsified if f.kind == "unreachable_symbol"]
    assert len(reach_ok) == 1
    assert reach_ok[0].path == "pkg/worker.py"
    assert reach_ok[0].symbol == "pkg.worker.leaf_task"
    assert len(reach_bad) == 1
    assert reach_bad[0].path == "pkg/worker.py"
    assert reach_bad[0].symbol == "pkg.worker.dead_orphan"
