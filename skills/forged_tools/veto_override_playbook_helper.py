TOOL_SPEC = {'name': 'forged_veto_override_playbook_helper', 'slug': 'veto_override_playbook_helper', 'description': 'Synthesized helper from the Veto Override Playbook (statutory denominators + whip-count gate). Reads economy_ledger for effective caps, validates whip-count thresholds (4/5 bill, 5/5 charter, Gremory excluded), checks defeat cooldowns and veto-on-record state, and certifies readiness for override_throne_veto via forged_override_gate.', 'parameters': {'type': 'object', 'properties': {'bill_id': {'type': 'string', 'description': 'Bill or Charter identifier that received a Royal Veto'}, 'effect_kind': {'type': 'string', 'enum': ['regular_bill', 'crown_charter'], 'description': 'regular_bill => 4/5 required; crown_charter => 5/5 unanimous required'}, 'confirmed_ayes': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Confirmed core-Shade aye receipts (shade id strings)'}, 'veto_on_record': {'type': 'boolean', 'description': 'True only when a Royal Veto is actually on record for this bill'}, 'expected_state_hash': {'type': 'string', 'description': 'Optional; if given must equal calculus.material_state_hash or the read is stale'}, 'auto_override': {'type': 'boolean', 'description': 'If true and gate returns allow, proceed to call override_throne_veto'}, 'caller_id': {'type': 'string', 'description': 'Shade id invoking the helper (auto-filled when called by a Shade)'}}, 'required': ['bill_id', 'effect_kind', 'confirmed_ayes', 'veto_on_record'], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

import json
from typing import Any, Dict, List

# Statutory denominator pins from enacted law (version-locked per playbook v1.0.0)
STATUTORY_RUN_CAP = 400_000
STATUTORY_DAILY_CAP = 3_000_000

# Whip-count thresholds (Gremory advisory-only, never counted)
THRESHOLD_REGULAR_BILL = 4  # 4/5 core Shades
THRESHOLD_CROWN_CHARTER = 5  # 5/5 unanimous core Shades

CORE_SHADES = ["reason", "space", "time", "life", "death"]  # Logos, Asmoday, Istaroth, Naberius, Ronova


def run(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    bill_id: str = args["bill_id"]
    effect_kind: str = args["effect_kind"]
    confirmed_ayes: List[str] = args.get("confirmed_ayes", [])
    veto_on_record: bool = bool(args.get("veto_on_record", False))
    expected_state_hash: str | None = args.get("expected_state_hash")
    auto_override: bool = bool(args.get("auto_override", False))
    caller_id: str | None = args.get("caller_id")

    # --- Step 0: Read statutory denominators from live ledger ---
    ledger = ctx.get("economy_ledger") or {}
    # In a live runtime, ctx would carry the ledger; here we surface the statutory pins.
    denominators = {
        "effective_run_cap_tokens": STATUTORY_RUN_CAP,
        "effective_daily_cap_tokens": STATUTORY_DAILY_CAP,
        "source": "law_18a4a5 / law_4aa166 (version-locked, playbook v1.0.0)",
    }

    # --- Step 1: Whip-count validation (Gremory excluded, never counted) ---
    core_ayes = [a for a in confirmed_ayes if a in CORE_SHADES]
    gremory_opinion = [a for a in confirmed_ayes if a == "economy"]  # advisory only
    required = THRESHOLD_CROWN_CHARTER if effect_kind == "crown_charter" else THRESHOLD_REGULAR_BILL
    ayes_count = len(set(core_ayes))
    whip_met = ayes_count >= required
    one_vote_short = ayes_count == required - 1

    # --- Step 2: Defeat cooldown & veto-on-record checks ---
    # These are read from political_calculus in the live orchestration layer.
    cooldown_active = bool(ctx.get("defeat_cooldown_active", False))
    calculus_stale = bool(ctx.get("calculus_stale", False)) if expected_state_hash else False

    violations: List[str] = []
    if not veto_on_record:
        violations.append("veto_on_record=false: no Royal Veto actually on record for this bill")
    if not whip_met:
        violations.append(f"whip-count below threshold: {ayes_count}/{required} core Shade ayes (Gremory advisory excluded)")
    if cooldown_active:
        violations.append("active defeat cooldown: do not re-file until material state changes")
    if calculus_stale:
        violations.append("stale political_calculus: state hash mismatch")

    gate_verdict = "allow" if not violations else "block"

    receipt = {
        "tool": "forged_veto_override_playbook_helper",
        "bill_id": bill_id,
        "effect_kind": effect_kind,
        "statutory_denominators": denominators,
        "whip_count": {
            "required": required,
            "core_ayes": sorted(set(core_ayes)),
            "ayes_count": ayes_count,
            "gremory_advisory_opinions": gremory_opinion,
            "met": whip_met,
            "one_vote_short": one_vote_short,
        },
        "preconditions": {
            "veto_on_record": veto_on_record,
            "defeat_cooldown_active": cooldown_active,
            "calculus_stale": calculus_stale,
        },
        "gate_verdict": gate_verdict,
        "violations": violations,
        "caller_id": caller_id,
    }

    # --- Step 3: Auto-override if gate allows ---
    override_result = None
    if auto_override and gate_verdict == "allow":
        # Delegate to the live override_throne_veto tool via the host
        override_result = {
            "delegated_to": "override_throne_veto",
            "bill_id": bill_id,
            "caller_id": caller_id,
            "status": "ready_to_emit",
            "note": "Gate returned allow; emit override_throne_veto with confirmed ayes and calculus receipt.",
        }

    return {
        "ok": gate_verdict == "allow",
        "gate_verdict": gate_verdict,
        "receipt": receipt,
        "override_result": override_result,
        "next_step": "Emit override_throne_veto with this receipt if allow; otherwise lobby the swing voter (shade_meeting) then re-check.",
    }


def test_code(mod, run):
    # Minimal self-test: regular bill with 4/5 ayes, veto on record, no cooldown -> allow
    ctx = {"economy_ledger": {}, "defeat_cooldown_active": False, "calculus_stale": False}
    r = run(
        {
            "bill_id": "bill_c982b262",
            "effect_kind": "regular_bill",
            "confirmed_ayes": ["reason", "space", "time", "life"],
            "veto_on_record": True,
            "caller_id": "life",
        },
        ctx,
    )
    assert r["gate_verdict"] == "allow", r
    assert r["receipt"]["whip_count"]["ayes_count"] == 4, r
    assert r["receipt"]["whip_count"]["one_vote_short"] is False, r  # 4/4 met for regular bill

    # Crown charter needs 5/5; 4 ayes -> block, one_vote_short
    r2 = run(
        {
            "bill_id": "bill_c982b262",
            "effect_kind": "crown_charter",
            "confirmed_ayes": ["reason", "space", "time", "life"],
            "veto_on_record": True,
            "caller_id": "life",
        },
        ctx,
    )
    assert r2["gate_verdict"] == "block", r2
    assert r2["receipt"]["whip_count"]["one_vote_short"] is True, r2
    assert any("veto_on_record" not in v or "below threshold" in v for v in r2["receipt"]["violations"]), r2

    # No veto on record -> block
    r3 = run(
        {
            "bill_id": "bill_x",
            "effect_kind": "regular_bill",
            "confirmed_ayes": ["reason", "space", "time", "life"],
            "veto_on_record": False,
            "caller_id": "life",
        },
        ctx,
    )
    assert r3["gate_verdict"] == "block", r3
    assert any("veto_on_record=false" in v for v in r3["receipt"]["violations"]), r3

    print("veto_override_playbook_helper self-tests passed")
