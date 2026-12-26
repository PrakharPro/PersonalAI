from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.cognition import verify_draft_claims
from core.council import CouncilEngine, CouncilSeat, register_council_tools
from core.tools.registry import ToolContext, ToolRegistry


def _seed_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text('"""Sample package."""\n', encoding="utf-8")
    (pkg / "mod.py").write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "",
                "DEFAULT_LIMIT = 42",
                "",
                "class Engine:",
                "    def run(self) -> bool:",
                "        return True",
                "",
                "    async def shutdown(self) -> None:",
                "        return None",
                "",
                "def real_fn(x: int) -> int:",
                "    return x + 1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    return tmp_path


def test_verifies_real_paths_lines_and_ast_symbols(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    draft = (
        "Check `pkg/mod.py`, Windows path `pkg\\mod.py`, and dotted `./README.md`. "
        "Lines `pkg/mod.py:5`, `pkg/mod.py:5-10`, and `pkg/mod.py#L12-L13` are valid. "
        "Symbols `pkg/mod.py::Engine`, `pkg/mod.py::Engine.run`, `pkg/mod.py::real_fn`, "
        "`pkg/mod.py:DEFAULT_LIMIT`, and `pkg.mod.Engine.shutdown` exist. "
        "Also function `real_fn()` and `Engine.run()` are defined there."
    )
    report = verify_draft_claims(draft, repo)
    assert report.passed is True
    assert report.falsified == ()
    assert report.checked_count >= 12


def test_falsifies_missing_paths_lines_and_renamed_symbols(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    draft = (
        "See `pkg/missing.py`, `pkg/mod.py:999`, `pkg/mod.py:5-999`, "
        "`pkg/mod.py::RenamedEngine`, `pkg.nope.Thing`, `pkg.mod.Engine.ghost`, "
        "method `missing_helper()`, and `Engine.vanished()`."
    )
    report = verify_draft_claims(draft, repo)
    assert report.passed is False
    kinds = {f.kind for f in report.falsified}
    assert "missing_path" in kinds
    assert "invalid_line" in kinds
    assert "missing_symbol" in kinds
    assert "missing_module" in kinds
    falsified_raws = {f.raw for f in report.falsified}
    assert "pkg/missing.py" in falsified_raws
    assert "pkg/mod.py:999" in falsified_raws
    assert "pkg/mod.py::RenamedEngine" in falsified_raws
    assert "pkg.nope.Thing" in falsified_raws
    assert "pkg.mod.Engine.ghost" in falsified_raws
    assert "missing_helper" in falsified_raws
    assert "Engine.vanished()" in falsified_raws


def test_rejects_path_traversal_and_absolute_escapes(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    outside = tmp_path.parent / "secret.txt"
    outside.write_text("do not read\n", encoding="utf-8")

    draft = (
        "Do not touch `../secret.txt`, `..\\..\\secret.txt`, `pkg/../../secret.txt`, "
        "`/etc/passwd`, or `C:\\Windows\\System32\\cmd.exe`."
    )
    report = verify_draft_claims(draft, repo)
    assert report.passed is False
    assert len(report.falsified) == 5
    assert all(f.kind == "path_escape" for f in report.falsified)
    assert all(f.status == "falsified" for f in report.falsified)


def test_ignores_non_claim_backticks_and_fenced_blocks(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    draft = (
        "Ignore URL `https://example.com/foo.py`, MIME `application/json`, glob `pkg/*.py`, "
        "command `pytest -q tests/test_fake.py`, and plain word `hello_world`.\n"
        "```python\n"
        "# `pkg/does_not_exist.py` inside a fenced code block must be ignored\n"
        "```\n"
    )
    report = verify_draft_claims(draft, repo)
    assert report.passed is True
    assert report.checked_count == 0


@pytest.mark.asyncio
async def test_council_deliberate_falsifies_bad_claims_and_passes_good_claims(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)

    async def _bad_runner(seat: CouncilSeat, phase: str, prompt: str) -> str:
        if phase == "synthesis":
            return json.dumps(
                {
                    "agreement_score": 90,
                    "consensus_md": "Edit `pkg/ghost.py` and rename `pkg/mod.py::Nope`.",
                    "key_agreements": ["Refactor module"],
                    "dissent_and_risks": [],
                }
            )
        if phase == "claim_repair":
            assert "pkg/ghost.py" in prompt
            return "Edit `pkg/ghost.py` and rename `pkg/mod.py::Nope`."
        return f"{seat.name} proposal"

    eng = CouncilEngine()
    bad_res = await eng.deliberate("Refactor engine?", workspace_path=str(repo), seat_runner=_bad_runner)
    assert bad_res["claim_gated"] is True
    assert bad_res["claim_verification"]["passed"] is False
    assert bad_res["claim_verification"]["gated"] is True
    assert bad_res["claim_verification"]["repair_attempted"] is True
    assert bad_res["claim_verification"]["repair_succeeded"] is False
    assert bad_res["consensus_md"].startswith("> **Claim Verification Gate")
    assert bad_res["agreement_score"] == 70
    assert any("Claim falsifier:" in d for d in bad_res["dissent_and_risks"])
    assert "Code-Fact Claim Verification" in bad_res["html_report"]
    assert "GATED" in bad_res["html_report"]

    async def _repaired_runner(seat: CouncilSeat, phase: str, prompt: str) -> str:
        if phase == "synthesis":
            return json.dumps(
                {
                    "agreement_score": 90,
                    "consensus_md": "Edit `pkg/ghost.py` directly.",
                    "key_agreements": ["Refactor"],
                    "dissent_and_risks": [],
                }
            )
        if phase == "claim_repair":
            assert "pkg/ghost.py" in prompt
            return json.dumps({"consensus_md": "Edit `pkg/mod.py::Engine.run` instead."})
        return f"{seat.name} proposal"

    rep_res = await eng.deliberate("Fix engine?", workspace_path=str(repo), seat_runner=_repaired_runner)
    assert rep_res["claim_gated"] is False
    assert rep_res["claim_verification"]["repair_attempted"] is True
    assert rep_res["claim_verification"]["repair_succeeded"] is True
    assert rep_res["claim_verification"]["passed"] is True
    assert "Claim Verification Gate" not in rep_res["consensus_md"]
    assert rep_res["agreement_score"] == 90
    assert "VERIFIED" in rep_res["html_report"]

    async def _good_runner(seat: CouncilSeat, phase: str, prompt: str) -> str:
        if phase == "synthesis":
            return json.dumps(
                {
                    "agreement_score": 90,
                    "consensus_md": "Keep `pkg/mod.py::Engine.run` as-is.",
                    "key_agreements": ["Keep interface"],
                    "dissent_and_risks": [],
                }
            )
        return f"{seat.name} proposal"

    good_res = await eng.deliberate("Keep engine?", workspace_path=str(repo), seat_runner=_good_runner)
    assert good_res["claim_gated"] is False
    assert good_res["claim_verification"]["passed"] is True
    assert good_res["claim_verification"]["repair_attempted"] is False
    assert good_res["agreement_score"] == 90
    assert good_res["dissent_and_risks"] == []
    assert "VERIFIED" in good_res["html_report"]

    # Verify downstream council_deliberate tool surfaces claim gating & action_required
    class _StubBrain:
        async def respond(self, prompt: str, **kwargs: object) -> object:
            class _R:
                bubble = (
                    "Edit `pkg/ghost.py`."
                    if "FINAL CONSENSUS SYNTHESIS" in prompt or "CLAIM REPAIR" in prompt
                    else "proposal"
                )
                raw_text = bubble
            return _R()

    reg = ToolRegistry()
    register_council_tools(reg, CouncilEngine(brain=_StubBrain()))
    tctx = ToolContext(registry=reg, active_workspace_path=str(repo))
    r_blocked = await reg.execute("council_deliberate", {"question": "Refactor?"}, tctx)
    assert r_blocked.ok is True
    assert "claims=BLOCKED:" in r_blocked.summary
    out_blocked = json.loads(r_blocked.output)
    assert "action_required" in out_blocked
    assert out_blocked["claim_gated"] is True

    class _GoodBrain:
        async def respond(self, prompt: str, **kwargs: object) -> object:
            class _R:
                bubble = "Keep `pkg/mod.py::Engine.run`." if "FINAL CONSENSUS SYNTHESIS" in prompt else "proposal"
                raw_text = bubble
            return _R()

    reg_ok = ToolRegistry()
    register_council_tools(reg_ok, CouncilEngine(brain=_GoodBrain()))
    r_ok = await reg_ok.execute("council_deliberate", {"question": "Keep?"}, ToolContext(registry=reg_ok, active_workspace_path=str(repo)))
    assert r_ok.ok is True
    assert "claims=verified" in r_ok.summary
    out_ok = json.loads(r_ok.output)
    assert "action_required" not in out_ok
    assert out_ok["claim_gated"] is False
