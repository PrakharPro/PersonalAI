from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from core.shade_conclave import (
    CORE_SHADE_IDS,
    ConclaveQuorumLedger,
    HANDOFF_COURTESY_STATUTE_ID,
    ShadeConclaveManager,
)
from core.shades import HeavenlyPrinciples


class _FixedClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def __call__(self) -> datetime:
        return self._now

    def advance_seconds(self, seconds: int) -> None:
        self._now = self._now + timedelta(seconds=seconds)


def test_record_round_appends_one_jsonl_record_per_shade_and_detects_quorum(tmp_path: Path) -> None:
    ledger_path = tmp_path / "quorum.jsonl"
    clock = _FixedClock(datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc))
    ledger = ConclaveQuorumLedger(ledger_path, clock=clock)

    res = ledger.record_round(
        ["logos", "@asmoday", "istaroth", "gremory"],
        round_id="round_1",
        topic="Verify cache invariants",
    )
    assert res["ok"] is True
    assert res["round_id"] == "round_1"
    assert res["quorum_met"] is True
    assert res["core_attended"] == ["reason", "space", "time"]
    assert res["absent_core_shades"] == ["life", "death"]
    assert res["records_appended"] == 6  # 5 Core Shades + advisory economy
    assert res["idempotent"] is False
    assert ledger.has_quorum("round_1") is True

    entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 6
    by_shade = {e["shade_id"]: e for e in entries}
    assert set(CORE_SHADE_IDS).issubset(by_shade.keys())
    assert "economy" in by_shade

    for sid, rec in by_shade.items():
        assert rec["round_id"] == "round_1"
        assert rec["shade_id"] == sid
        assert rec["attended"] is (sid in {"reason", "space", "time", "economy"})
        assert "vote_cast" in rec and rec["vote_cast"] is None
        assert rec["handoffs_issued"] == 0
        assert rec["handoffs_completed"] == 0
        assert rec["timestamp"] == "2026-12-25T18:00:00Z"
        assert "prev_hash" in rec and "entry_hash" in rec

    # Re-recording the exact same round is strictly idempotent
    dup = ledger.record_round(["reason", "space", "time"], round_id="round_1")
    assert dup["records_appended"] == 0
    assert dup["idempotent"] is True
    assert len(ledger.read_entries()) == 6

    # Only 2 Core Shades + advisory Gremory does NOT meet Core Shade quorum (threshold=3)
    clock.advance_seconds(60)
    r2 = ledger.record_round(["logos", "ronova", "economy"], round_id="round_2")
    assert r2["quorum_met"] is False
    assert r2["core_attended"] == ["reason", "death"]
    assert r2["absent_core_shades"] == ["space", "time", "life"]
    assert ledger.has_quorum("round_2") is False
    assert ledger.verify_integrity()["valid"] is True


def test_ghosting_shades_returns_missing_core_shades_and_aliases(tmp_path: Path) -> None:
    ledger = ConclaveQuorumLedger(tmp_path / "quorum.jsonl")
    ledger.record_round(["logos", "@istaroth", "economy"], round_id="round_1")

    expected = ["space", "life", "death"]
    assert ledger.ghosting_shades("round_1") == expected
    assert ledger.ghosted_shades("round_1") == expected
    assert ledger.ghost_shades("round_1") == expected
    assert ledger.absent_shades("round_1") == expected

    # Full Core Shade attendance yields empty ghost list
    ledger.record_round(list(CORE_SHADE_IDS), round_id="round_2")
    assert ledger.ghosting_shades("round_2") == []

    # Unrecorded round raises KeyError
    with pytest.raises(KeyError):
        ledger.ghosting_shades("round_999")


def test_record_vote_persists_idempotently_and_rejects_conflicts(tmp_path: Path) -> None:
    ledger = ConclaveQuorumLedger(tmp_path / "quorum.jsonl")
    ledger.record_round(["reason", "space", "time"], round_id="round_1")

    v1 = ledger.record_vote("logos", "round_1", "bill_101", "yes")
    assert v1["ok"] is True
    assert v1["idempotent"] is False
    assert v1["shade_id"] == "reason"
    assert v1["position"] == "aye"
    assert v1["vote_cast"] == "aye"

    # Duplicate identical ballot is idempotent
    v1_dup = ledger.record_vote("reason", "round_1", "bill_101", "aye")
    assert v1_dup["idempotent"] is True
    assert len([e for e in ledger.read_entries() if e["record_type"] == "vote"]) == 1

    # Conflicting vote on same (round_id, bill_id, shade_id) raises ValueError
    with pytest.raises(ValueError, match="Conflicting vote"):
        ledger.record_vote("reason", "round_1", "bill_101", "nay")

    # Same Shade may vote on a different bill in the same round
    v2 = ledger.record_vote("reason", "round_1", "bill_102", "no")
    assert v2["position"] == "nay"

    summary = ledger.get_round_summary("round_1")
    assert summary["votes"]["reason"] == {"bill_101": "aye", "bill_102": "nay"}


def test_handoff_courtesy_satisfied_within_same_round(tmp_path: Path) -> None:
    clock = _FixedClock(datetime(2026, 12, 25, 18, 10, tzinfo=timezone.utc))
    ledger = ConclaveQuorumLedger(tmp_path / "quorum.jsonl", clock=clock)
    ledger.record_round(["reason", "space", "time", "life", "death"], round_id="round_1")

    ack = ledger.ack_handoff("logos", "asmoday", "Patch overlay test", due_round="round_1")
    assert ack["ok"] is True
    assert ack["idempotent"] is False
    assert ack["statute_id"] == HANDOFF_COURTESY_STATUTE_ID
    assert ack["from_shade"] == "reason"
    assert ack["to_shade"] == "space"
    assert ack["status"] == "acked"
    assert ack["courtesy_satisfied"] is False
    assert ack["sla_breached"] is False

    # Idempotent ack returns the same handoff without duplicating
    ack_dup = ledger.ack_handoff("reason", "space", "Patch overlay test", due_round="round_1")
    assert ack_dup["idempotent"] is True
    assert ack_dup["handoff_id"] == ack["handoff_id"]

    # Complete within the same round satisfies courtesy SLA
    clock.advance_seconds(30)
    done = ledger.complete_handoff("reason", "space", "Patch overlay test")
    assert done["ok"] is True
    assert done["idempotent"] is False
    assert done["already_completed"] is False
    assert done["courtesy_satisfied"] is True
    assert done["sla_breached"] is False
    assert done["status"] == "completed"
    assert done["completed_round"] == "round_1"

    # Duplicate completion is idempotent
    done_dup = ledger.complete_handoff("reason", "space", "Patch overlay test")
    assert done_dup["idempotent"] is True
    assert done_dup["already_completed"] is True

    # Advancing to later rounds must NOT flag the completed handoff
    ledger.record_round(list(CORE_SHADE_IDS), round_id="round_2")
    assert ledger.overdue_handovers("space") == []
    assert ledger.overdue_handovers() == []

    # Counts propagate to issuer and completer attendance records
    assert ledger.get_shade_attendance_record("reason")["handoffs_issued"] == 1
    assert ledger.get_shade_attendance_record("space")["handoffs_completed"] == 1

    # Self-handoff and completing unknown handoff fail clearly
    with pytest.raises(ValueError, match="Self-handoff"):
        ledger.ack_handoff("reason", "logos", "Loop", due_round="round_2")
    with pytest.raises(KeyError):
        ledger.complete_handoff("reason", "death", "Nonexistent topic")


def test_overdue_handovers_flags_law_1cf06b_breaches_and_late_completion(tmp_path: Path) -> None:
    ledger = ConclaveQuorumLedger(tmp_path / "quorum.jsonl")
    ledger.record_round(list(CORE_SHADE_IDS), round_id="round_1")

    ack = ledger.ack_handoff("logos", "ronova", "Audit rollback guard", due_round="round_1")
    # Not overdue during its due round
    assert ledger.overdue_handovers("death") == []
    assert ledger.overdue_handovers() == []

    # Explicit future current_round peek detects overdue without mutating recorded rounds
    peek = ledger.overdue_handovers("death", current_round="round_2")
    assert len(peek) == 1
    assert peek[0]["status"] == "overdue"
    assert peek[0]["statute_id"] == HANDOFF_COURTESY_STATUTE_ID
    assert peek[0]["rounds_overdue"] == 1
    assert ledger.overdue_handovers("death") == []

    # Recording round_2 makes the uncompleted handoff durably overdue
    ledger.record_round(["reason", "space", "time", "life"], round_id="round_2")
    overdue_death = ledger.overdue_handovers("death")
    assert len(overdue_death) == 1
    assert overdue_death[0]["handoff_id"] == ack["handoff_id"]
    assert overdue_death[0]["completed"] is False
    assert overdue_death[0]["sla_breached"] is True
    assert overdue_death[0]["courtesy_satisfied"] is False
    assert overdue_death[0]["rounds_overdue"] == 1
    assert ledger.overdue_handovers() == overdue_death
    assert ledger.overdue_handovers("space") == []

    # Completing late in round_2 records completed_late breach
    late = ledger.complete_handoff("logos", "ronova", "Audit rollback guard")
    assert late["status"] == "completed_late"
    assert late["courtesy_satisfied"] is False
    assert late["sla_breached"] is True
    assert late["completed_round"] == "round_2"

    # Still surfaced by default for Throne complaints; excluded when include_completed_late=False
    breaches = ledger.overdue_handovers("death")
    assert len(breaches) == 1
    assert breaches[0]["status"] == "completed_late"
    assert breaches[0]["completed"] is True
    assert ledger.overdue_handovers("death", include_completed_late=False) == []


def test_reload_tamper_evidence_and_throne_complaint_evidence(tmp_path: Path) -> None:
    ledger_path = tmp_path / "quorum.jsonl"
    clock = _FixedClock(datetime(2026, 12, 25, 19, 0, tzinfo=timezone.utc))
    l1 = ConclaveQuorumLedger(ledger_path, clock=clock)
    l1.record_round(["reason", "space", "time", "life"], round_id="round_1")
    l1.record_vote("logos", "round_1", "bill_7", "aye")
    l1.ack_handoff("logos", "ronova", "Check leak probe", due_round="round_1")
    l1.record_round(["reason", "space", "time", "life"], round_id="round_2")

    # Reload a brand-new ledger instance from the same JSONL file
    l2 = ConclaveQuorumLedger(ledger_path, clock=clock)
    assert l2.ghosting_shades("round_1") == ["death"]
    assert l2.ghosting_shades("round_2") == ["death"]
    assert l2.get_round_summary("round_1")["votes"]["reason"]["bill_7"] == "aye"
    assert len(l2.overdue_handovers("death")) == 1
    assert l2.record_round(["reason", "space", "time", "life"], round_id="round_1")["idempotent"] is True

    # Appending after reload preserves hash chain
    l2.record_round(list(CORE_SHADE_IDS), round_id="round_3")
    integrity_ok = l2.verify_integrity()
    assert integrity_ok["valid"] is True
    assert integrity_ok["corrupted_lines"] == []

    # Substantiates Logos presence and Ronova complaint evidence
    logos_rec = l2.get_shade_attendance_record("logos")
    assert logos_rec["rounds_attended"] == ["round_1", "round_2", "round_3"]
    assert logos_rec["rounds_ghosted"] == []
    assert logos_rec["attendance_rate"] == 1.0

    evidence = l2.build_complaint_evidence("death")
    assert evidence["has_actionable_breach"] is True
    assert evidence["ghosted_rounds"] == ["round_1", "round_2"]
    assert len(evidence["overdue_handovers"]) == 1
    assert HANDOFF_COURTESY_STATUTE_ID in evidence["evidence_summary"]
    assert evidence["integrity"]["valid"] is True

    # Tamper with line 2 on disk and verify integrity check catches it
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[1])
    tampered["attended"] = not tampered["attended"]
    lines[1] = json.dumps(tampered, ensure_ascii=False)
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    integrity_bad = l2.verify_integrity()
    assert integrity_bad["valid"] is False
    assert integrity_bad["ok"] is False
    assert 2 in integrity_bad["corrupted_lines"]


def test_jsonl_idempotency_and_integrity_under_concurrent_writes(tmp_path: Path) -> None:
    ledger_path = tmp_path / "concurrent.jsonl"
    shared = ConclaveQuorumLedger(ledger_path)

    # 1. Concurrent duplicate round_1 across shared AND distinct instances on same file
    def _write_dup_round(idx: int) -> int:
        inst = shared if idx % 2 == 0 else ConclaveQuorumLedger(ledger_path)
        res = inst.record_round(["reason", "space", "time"], round_id="round_1")
        return int(res["records_appended"])

    with ThreadPoolExecutor(max_workers=12) as pool:
        appended_counts = list(pool.map(_write_dup_round, range(12)))

    assert sum(appended_counts) == 5
    assert len(shared.read_entries()) == 5
    assert shared.verify_integrity()["valid"] is True

    # 2. Concurrent duplicate vote, ack_handoff, and complete_handoff
    with ThreadPoolExecutor(max_workers=12) as pool:
        vote_results = list(
            pool.map(lambda _: shared.record_vote("logos", "round_1", "bill_concurrent", "aye"), range(12))
        )
        ack_results = list(
            pool.map(lambda _: shared.ack_handoff("logos", "asmoday", "Sync ledger", due_round="round_1"), range(12))
        )
    with ThreadPoolExecutor(max_workers=12) as pool:
        comp_results = list(
            pool.map(lambda _: shared.complete_handoff("logos", "asmoday", "Sync ledger"), range(12))
        )

    assert sum(1 for r in vote_results if not r["idempotent"]) == 1
    assert sum(1 for r in ack_results if not r["idempotent"]) == 1
    assert sum(1 for r in comp_results if not r["idempotent"]) == 1

    entries = shared.read_entries()
    assert len([e for e in entries if e["record_type"] == "vote"]) == 1
    assert len([e for e in entries if e["record_type"] == "handoff_ack"]) == 1
    assert len([e for e in entries if e["record_type"] == "handoff_complete"]) == 1
    assert shared.verify_integrity()["valid"] is True

    # 3. Concurrent distinct auto-numbered rounds maintain valid hash chain and zero corrupt lines
    def _write_auto_round(idx: int) -> str:
        inst = shared if idx % 2 == 0 else ConclaveQuorumLedger(ledger_path)
        res = inst.record_round(["reason", "space", "time", "life", "death"])
        return str(res["round_id"])

    with ThreadPoolExecutor(max_workers=12) as pool:
        auto_ids = list(pool.map(_write_auto_round, range(12)))

    assert len(set(auto_ids)) == 12
    # 5 (round_1) + 1 vote + 1 ack + 1 complete + 12 * 5 = 68 lines
    assert len(shared.read_entries()) == 68
    integrity = shared.verify_integrity()
    assert integrity["valid"] is True
    assert integrity["entries_checked"] == 68


@pytest.mark.asyncio
async def test_shade_conclave_manager_records_meeting_quorum_ledger(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    archive_path = tmp_path / "conclaves.jsonl"
    conclave = ShadeConclaveManager(hp, archive_path=archive_path)

    # Ledger path defaults beside archive_path in tmp_path, never repo data/
    assert conclave.quorum_ledger.ledger_path.parent == tmp_path

    def _offline_runner(speaker_id: str, topic: str, round_num: int, _tail, _iv) -> str:
        return f'<shade-stance stance="accept"/>{speaker_id} r{round_num}: ack {topic[:24]}'

    meeting = await conclave.call_meeting(
        "reason",
        ["space", "time"],
        "Verify quorum ledger integration",
        supervised=True,
        max_rounds=1,
        runner=_offline_runner,
    )
    mid = meeting["id"]
    assert conclave.quorum_ledger.has_quorum(mid) is True
    assert conclave.quorum_ledger.ghosting_shades(mid) == ["life", "death"]
    assert conclave.quorum_ledger.verify_integrity()["valid"] is True
    assert conclave.get_quorum_ledger() is conclave.quorum_ledger


@pytest.mark.asyncio
async def test_shade_conclave_manager_isolates_quorum_ledger_when_archive_path_omitted(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_only.json")
    conclave = ShadeConclaveManager(hp)
    assert conclave.quorum_ledger.ledger_path.parent == tmp_path
    assert conclave.quorum_ledger.ledger_path.name == "celestia_quorum_ledger.jsonl"

    data_dir = Path(__file__).resolve().parent.parent / "data"
    before = set(p.name for p in data_dir.glob("*quorum_ledger*")) if data_dir.is_dir() else set()

    def _offline_runner(speaker_id: str, topic: str, round_num: int, _tail, _iv) -> str:
        return f'<shade-stance stance="accept"/>{speaker_id} r{round_num}: ack {topic[:24]}'

    mtg = await conclave.call_meeting(
        "reason",
        ["space", "time"],
        "Ensure isolated ledger path",
        supervised=True,
        max_rounds=1,
        runner=_offline_runner,
    )
    assert conclave.quorum_ledger.has_quorum(mtg["id"]) is True
    assert conclave.quorum_ledger.ledger_path.is_file()

    after = set(p.name for p in data_dir.glob("*quorum_ledger*")) if data_dir.is_dir() else set()
    assert after == before

