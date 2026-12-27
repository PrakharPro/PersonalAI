from __future__ import annotations

from pathlib import Path

from core.cognition.dev_wingman import build_diagnostic_brief
from core.rsi.athena.darwin_crucible import _l3_wingman_blast_radius_patch_brief, run_darwin_crucible


def test_wingman_brief_includes_multihop_blast_radius_and_redacts_secrets(tmp_path: Path) -> None:
    (tmp_path / "leaf.py").write_text("def target(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "caller.py").write_text(
        "from leaf import target\ndef invoke(x: int) -> int:\n    return target(x)\n",
        encoding="utf-8",
    )
    (tmp_path / "entry.py").write_text(
        "from caller import invoke\ndef main() -> int:\n    return invoke(1)\n",
        encoding="utf-8",
    )
    secret = "sk-proj-blastSecret1234567890abcdef"
    brief = build_diagnostic_brief(
        traceback_text=f'File "leaf.py", line 2, in target\nRuntimeError: token={secret}',
        changed_files=["leaf.py"],
        repo_root=tmp_path,
    )
    assert brief["redacted"] is True
    assert secret not in str(brief)

    br = brief["blast_radius"]
    assert br
    affected = [a["rel_path"] for a in br["affected_files"]]
    assert "caller.py" in affected
    assert "entry.py" in affected
    assert any("blast radius" in a.lower() for a in brief["recommended_actions"])
    assert "**Blast radius" in brief["brief_markdown"]


def test_wingman_brief_populates_avoidance_rules_for_crashes_only(tmp_path: Path) -> None:
    crash_brief = build_diagnostic_brief(
        traceback_text='File "mod.py", line 10, in run\nKeyError: missing_key',
        repo_root=tmp_path,
    )
    rules = crash_brief["avoidance_rules"]
    assert isinstance(rules, list)
    assert len(rules) >= 1
    assert {"rule_id", "tool_name", "error_type", "avoidance_directive", "check_assertion", "occurrences"} <= set(rules[0])

    git_only_brief = build_diagnostic_brief(changed_files=["nonexistent.py"], repo_root=tmp_path)
    assert git_only_brief["avoidance_rules"] == []


def test_wingman_brief_excludes_blocked_paths_and_handles_missing_targets(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-proj-shouldneverberead123456\n", encoding="utf-8")
    brief = build_diagnostic_brief(
        changed_files=[".env", "credentials.json", "missing.py"],
        git_velocity={"thrashing": True, "thrash_score": 0.5},
        repo_root=tmp_path,
    )
    assert brief["blast_radius"] == {}
    assert ".env" not in str(brief)

    no_root_brief = build_diagnostic_brief(traceback_text="RuntimeError: boom")
    assert no_root_brief["blast_radius"] == {}


def test_darwin_crucible_l3_wingman_blast_radius_patch_brief_passes() -> None:
    root = Path(__file__).resolve().parent.parent
    passed, detail = _l3_wingman_blast_radius_patch_brief(root)
    assert passed is True, detail

    report = run_darwin_crucible(root)
    entry = next(r for r in report["challenges"] if r["id"] == "l3_wingman_blast_radius_patch_brief")
    assert entry["passed"] is True, entry["detail"]
