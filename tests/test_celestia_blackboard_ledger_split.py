from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys

from core import celestia_autonomy
from core.bus import Event
from core.celestia_autonomy.audit_ledger import (
    MAX_AUDIT_ENTRIES,
    MAX_OVERSIGHT_REPORTS,
    ShadeAuditLedger,
)
from core.celestia_autonomy.blackboard import (
    MAX_BLACKBOARD_ITEMS,
    VALID_BB_KINDS,
    VALID_BB_PRIORITIES,
    CelestiaBlackboard,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_reexports_and_parent_monolith_no_longer_defines_extracted_classes() -> None:
    assert celestia_autonomy.CelestiaBlackboard is CelestiaBlackboard
    assert celestia_autonomy.ShadeAuditLedger is ShadeAuditLedger
    assert celestia_autonomy.MAX_BLACKBOARD_ITEMS == MAX_BLACKBOARD_ITEMS
    assert celestia_autonomy.MAX_AUDIT_ENTRIES == MAX_AUDIT_ENTRIES
    assert celestia_autonomy.MAX_OVERSIGHT_REPORTS == MAX_OVERSIGHT_REPORTS
    assert celestia_autonomy.VALID_BB_KINDS == VALID_BB_KINDS
    assert celestia_autonomy.VALID_BB_PRIORITIES == VALID_BB_PRIORITIES

    assert (REPO_ROOT / "core" / "celestia_autonomy" / "__init__.py").is_file()

    parent_src = (REPO_ROOT / "core" / "celestia_autonomy.py").read_text(encoding="utf-8")
    assert "__path__" not in parent_src
    assert "submodule_search_locations" not in parent_src
    tree = ast.parse(parent_src)
    defined_classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    assert "CelestiaBlackboard" not in defined_classes
    assert "ShadeAuditLedger" not in defined_classes
    assert "CelestiaAutonomyEngine" in defined_classes


def test_package_and_submodule_import_orders() -> None:
    for code in (
        "from core.celestia_autonomy.blackboard import CelestiaBlackboard; "
        "from core.celestia_autonomy.audit_ledger import ShadeAuditLedger; "
        "import core.celestia_autonomy as m; "
        "assert m.CelestiaBlackboard is CelestiaBlackboard; "
        "assert m.ShadeAuditLedger is ShadeAuditLedger; "
        "assert m.CelestiaAutonomyEngine is not None",
        "import core.celestia_autonomy as m; "
        "from core.celestia_autonomy.blackboard import CelestiaBlackboard; "
        "from core.celestia_autonomy.audit_ledger import ShadeAuditLedger; "
        "assert m.CelestiaBlackboard is CelestiaBlackboard; "
        "assert m.ShadeAuditLedger is ShadeAuditLedger; "
        "assert m.CelestiaAutonomyEngine is not None",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}"


def test_blackboard_crud_dedupe_compaction_and_events(tmp_path: Path) -> None:
    seen_actions: list[str] = []

    class _RecorderBus:
        def emit_nowait(self, ev: Event) -> None:
            if ev.topic == "celestia.blackboard.updated":
                seen_actions.append(str(ev.payload.get("action")))

    bb_path = tmp_path / "blackboard.json"
    bb = CelestiaBlackboard(bb_path, event_bus=_RecorderBus())

    item = bb.post(
        "logos",
        "Verify cache invalidation",
        "Initial note",
        kind="handoff",
        target_shade_id="istaroth",
        priority="high",
    )
    assert item["author_id"] == "reason"
    assert item["target_shade_id"] == "time"
    assert bb.get_item(item["id"]) is not None
    assert bb.count_open() == 1

    # Advisory dedupe updates in place and bumps occurrences
    adv1 = bb.post("gremory", "Token Soft-Cap Advisory -> reason", "85%", kind="warning")
    adv2 = bb.post("economy", "Token Soft-Cap Advisory -> reason", "92%", kind="warning")
    assert adv1["id"] == adv2["id"]
    assert adv2["occurrences"] == 2

    # Claim, assign, resolve, list filters, context formatting
    claimed = bb.claim(item["id"], "istaroth")
    assert claimed is not None and claimed["status"] == "claimed" and claimed["claimed_by"] == "time"

    untargeted = bb.post("hp", "Global directive", "Stay lean", kind="directive", priority="critical")
    assigned = bb.assign(untargeted["id"], "ronova")
    assert assigned is not None and assigned["target_shade_id"] == "death"

    ctx = bb.format_context_for_entity("time")
    assert "Verify cache invalidation" in ctx

    assert len(bb.list_items(target_shade_id="time")) == 1
    assert len(bb.list_items(kind="directive")) == 1
    assert len(bb.list_items(status="claimed")) == 2

    resolved = bb.resolve(item["id"], "time", "All clear")
    assert resolved is not None and resolved["status"] == "resolved"
    assert bb.count_open() == 2

    # Reload compaction merges pre-existing duplicate advisories on disk
    raw = json.loads(bb_path.read_text(encoding="utf-8"))
    raw["items"].append(
        {
            "id": "bb_dup1",
            "ts": "2026-01-01T00:00:00Z",
            "kind": "warning",
            "author_id": "economy",
            "target_shade_id": "reason",
            "title": "Token Soft-Cap Advisory -> reason",
            "body": "old",
            "priority": "normal",
            "status": "open",
        }
    )
    bb_path.write_text(json.dumps(raw), encoding="utf-8")
    reloaded = CelestiaBlackboard(bb_path)
    advisories = [i for i in reloaded.list_items() if i["author_id"] == "economy"]
    assert len(advisories) == 1
    assert advisories[0]["occurrences"] == 3
    assert "post" in seen_actions and "update" in seen_actions and "claim" in seen_actions and "resolve" in seen_actions


def test_audit_ledger_crud_filters_and_reload(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    oversight_path = tmp_path / "oversight.json"
    ledger = ShadeAuditLedger(audit_path=audit_path, oversight_path=oversight_path)

    e1 = ledger.record_action(shade_id="logos", tool_name="fs_read", ok=True, source="interactive")
    e2 = ledger.record_action(
        shade_id="ronova",
        tool_name="fs_write",
        mutating=True,
        ok=False,
        denied=True,
        error="denied",
    )
    assert e1["shade_id"] == "reason"
    assert e2["shade_id"] == "death"
    assert ledger.count_unaudited() == 2
    assert len(ledger.list_entries(unaudited_only=True)) == 2
    assert len(ledger.list_entries(shade_id="death")) == 1

    ledger.mark_audited(
        [e1["id"], e2["id"]],
        audit_id="ov_test01",
        verdicts_by_id={e2["id"]: "confirmed_damage"},
    )
    assert ledger.count_unaudited() == 0
    flagged = ledger.list_entries(flagged_only=True)
    assert len(flagged) == 1 and flagged[0]["id"] == e2["id"]

    ledger.record_oversight_report({"id": "ov_test01", "findings": 1})
    assert ledger.list_oversight_reports(limit=5) == [{"id": "ov_test01", "findings": 1}]

    # Reload merges latest JSONL record per ID and restores oversight reports
    reloaded = ShadeAuditLedger(audit_path=audit_path, oversight_path=oversight_path)
    assert reloaded.count_unaudited() == 0
    assert len(reloaded.list_entries(flagged_only=True)) == 1
    assert reloaded.list_oversight_reports(limit=5) == [{"id": "ov_test01", "findings": 1}]
