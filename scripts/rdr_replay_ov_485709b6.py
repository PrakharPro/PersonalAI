"""RDR v2 replay — ov_485709b6 (Istaroth / time, 4x AUTHORITY_REVOKED).

Accord mtg_09fc90b7. Emits a machine-checkable table of the four denial rows
for key K with the four RDR state components and the prior-denial row hash,
and flags every intervening state change between consecutive denials.

Read-only: reads the ledger + shade record + edict ledger. Writes one JSON
artifact. No clock is an input to any comparison (ts is identity, not order).
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "data" / "celestia_audit.jsonl"
OUT = ROOT / "data" / "rdr_replay_ov_485709b6.json"
HP = ROOT / "data" / "heavenly_principles.json"
OVERSIGHT = ROOT / "data" / "celestia_oversight.json"

AUDIT_ID = "ov_485709b6"
KEY = ("time", "routing_analytics", ("compute_governor", "smart_routing"))


def canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def code_of(error: str) -> str:
    return (error or "").split(":", 1)[0].strip()


def main() -> int:
    raw = LEDGER.read_bytes()
    raw_sha = sha(raw)
    parts = raw.split(b"\n")
    rows = []  # (line_no, text, obj, line_sha)
    for i, b in enumerate(parts, 1):
        t = b.rstrip(b"\r")
        if not t.strip():
            continue
        rows.append((i, t, json.loads(t.decode("utf-8")), sha(t)))

    hp = json.loads(HP.read_text(encoding="utf-8"))
    ov = json.loads(OVERSIGHT.read_text(encoding="utf-8"))
    rep = next((r for r in ov["reports"] if r.get("audit_id") == AUDIT_ID), None)
    overs_attr = None
    if rep:
        for d in rep.get("disciplined", []):
            if d.get("offending_shade_id") == KEY[0]:
                overs_attr = d.get("abused_authority")

    # ---- denial rows: denied + error code AUTHORITY_REVOKED ---------------
    denials = [(i, t, o, ls) for (i, t, o, ls) in rows
               if o.get("denied") and code_of(o.get("error", "")) == "AUTHORITY_REVOKED"]
    by_id: dict[str, list] = {}
    for rec in denials:
        by_id.setdefault(rec[2]["id"], []).append(rec)

    def key_of(o) -> tuple:
        return (o.get("shade_id"), o.get("tool_name"), tuple(sorted(o.get("authorities") or [])))

    k_rows = []
    for aid, recs in by_id.items():
        if key_of(recs[0][2]) == KEY:
            k_rows.append((aid, recs))
    # order by ledger write order of the first (authored) copy
    k_rows.sort(key=lambda kv: kv[1][0][0])
    assert len(k_rows) == 4, f"expected 4 denial rows for K, got {len(k_rows)}"

    # ---- state reconstruction -------------------------------------------
    shade = hp["shades"][KEY[0]]
    stripped_now = dict(shade.get("stripped_authorities") or {})
    granted_now = list(shade.get("granted_authorities") or [])
    eff_now = sorted(set(shade.get("authorities") or []) | set(granted_now) - set(stripped_now))
    edicts = sorted(hp.get("edicts") or [], key=lambda e: e.get("ts", ""))
    first_edict_ts = edicts[0]["ts"] if edicts else None

    table = []
    for n, (aid, recs) in enumerate(k_rows, 1):
        orig = recs[0]
        o = orig[2]
        ts = o["ts"]
        # edicts in force at ts (strictly at or before the denial)
        in_force = [e for e in edicts if e.get("ts", "") <= ts]
        # no edict predates the window -> state at ts == state now for time's grants
        stripped_at = {} if not in_force else {k: v for k, v in stripped_now.items()}
        granted_at = [] if not in_force else granted_now
        eff_at = sorted(set(shade.get("authorities") or []) | set(granted_at) - set(stripped_at))

        cited = set(o.get("authorities") or [])
        held = set(eff_at)
        bound = sorted(cited & held)  # evidence-bound attribution: cited AND held
        abused = bound[0] if bound else ""  # RDR: abstain to "" when unbound

        grant_state = {
            "epoch": None,                      # schema has no epoch field
            "epoch_present": False,
            "edicts_in_effect": len(in_force),
            "holder_of_cited": None if not bound else "unknown",
            "granted_authorities": sorted(granted_at),
            "status": shade.get("status"),
            "stripped_authorities": dict(sorted(stripped_at.items())),
        }
        state3 = {
            "abused_auth": abused,
            "effective_auths": eff_at,
            "grant_state": grant_state,
        }
        S = sha(canon(state3))

        recorded_proj = {
            "id": o["id"], "ts": o["ts"], "shade_id": o["shade_id"], "tool_name": o["tool_name"],
            "authorities": list(o.get("authorities") or []), "error": o["error"], "source": o["source"],
        }
        rdr_proj = dict(recorded_proj, state_fingerprint=S)
        H_rec = sha(canon(recorded_proj))
        H_rdr = sha(canon(rdr_proj))

        # duplicate (mark_audited) copies of the same row
        clones = []
        for c in recs[1:]:
            co = c[2]
            c_rec = sha(canon({k: co[k] for k in recorded_proj}))
            clones.append({
                "line": c[0], "line_sha256": c[3], "audited": co.get("audited"),
                "audit_id": co.get("audit_id"), "verdict": co.get("verdict"),
                "H_recorded_equal": c_rec == H_rec,
            })
        table.append({
            "seq": n,
            "audit_id_row": aid,
            "line_orig": orig[0],
            "line_sha256": orig[3],
            "ts": ts,
            "shade_id": o["shade_id"],
            "tool_name": o["tool_name"],
            "cited_authorities": list(o.get("authorities") or []),
            "error_code": code_of(o["error"]),
            "error_text": o["error"],
            "source": o["source"],
            "meeting_id": o.get("meeting_id"),
            "state_components": state3,
            "state_fingerprint": S,
            "anchor_ref_recorded": {"id": aid, "H_recorded": H_rec},
            "anchor_ref_rdr": {"id": aid, "H_rdr": H_rdr},
            "row_clones": clones,
            "reconstructed": {
                "effective_auths": "reconstructed: no ledger row in existence records effective_auths",
                "grant_state": "reconstructed: no ledger row records grant_state; no edict ts <= row ts",
                "abused_auth": "abstain->'' : cited ∩ effective = ∅, no evidence-bound attribution",
                "oversight_attributed_abused_auth": overs_attr,
                "oversight_attribution_evidence_bound": bool(overs_attr and overs_attr in held and overs_attr in cited),
            },
        })

    # ---- prior-denial row hash + conjuncts ------------------------------
    for n, row in enumerate(table):
        if n == 0:
            row["prior_denial_row_hash"] = None
            row["prior_denial_audit_id"] = None
            row["prior_denial_line"] = None
        else:
            p = table[n - 1]
            row["prior_denial_row_hash"] = p["anchor_ref_rdr"]["H_rdr"]
            row["prior_denial_audit_id"] = p["audit_id_row"]
            row["prior_denial_line"] = p["line_orig"]

    # ---- intervening state changes --------------------------------------
    intervening = []
    for n in range(len(table) - 1):
        t0, t1 = table[n]["ts"], table[n + 1]["ts"]
        between = [(i, o) for (i, t, o, ls) in rows if t0 < o.get("ts", "") < t1]
        denials_between = [(i, o["id"], o["shade_id"], o["tool_name"]) for i, o in between
                           if o.get("denied") and code_of(o.get("error", "")) == "AUTHORITY_REVOKED"]
        mutating = [(i, o["id"], o["shade_id"], o["tool_name"], str(o.get("summary"))[:80])
                    for i, o in between if o.get("mutating")]
        # anything that touches one of the four RDR components?
        MUT_TOOLS = {"heavenly_principles", "issue_edict", "strip_authority", "grant_authority",
                     "pardon_shade", "exile_shade", "censure_shade", "set_state"}
        triple_touch = [(i, o["id"], o["tool_name"]) for i, o in between
                        if o.get("tool_name") in MUT_TOOLS or o.get("shade_id") == "heavenly_principles"]
        intervening.append({
            "between": [table[n]["audit_id_row"], table[n + 1]["audit_id_row"]],
            "window_ts": [t0, t1],
            "ledger_rows_in_window": len(between),
            "denial_rows_in_window": denials_between,
            "mutating_rows_in_window": len(mutating),
            "mutating_detail": mutating,
            "edicts_issued_in_window": [e["id"] for e in edicts if t0 < e.get("ts", "") <= t1],
            "triple_touching_rows": triple_touch,
            "state_change": bool(triple_touch or denials_between or
                                 [e for e in edicts if t0 < e.get("ts", "") <= t1]),
        })

    # ---- verdicts per RDR v2 decision table -----------------------------
    verdicts = []
    for n, row in enumerate(table):
        sc = row["state_components"]
        if n == 0:
            verdicts.append({
                "seq": 1, "verdict": "fresh_evaluation", "rule": "row2 NO_ANCHOR — first denial for K",
                "T1_known_dead": False, "T2_response": True, "T3_state_equal": None, "T4_anchor_current": None,
            })
            continue
        prev = table[n - 1]
        T2 = row["error_code"] == "AUTHORITY_REVOKED"
        T3 = row["state_fingerprint"] == prev["state_fingerprint"]
        T4 = row["prior_denial_audit_id"] == prev["audit_id_row"] and \
             row["prior_denial_row_hash"] == prev["anchor_ref_rdr"]["H_rdr"]
        verdicts.append({
            "seq": n + 1,
            "verdict": "deterministic_re_test" if (T2 and T3 and T4) else "fresh_evaluation",
            "rule": "row6 T1∧T2∧T3∧T4",
            "T1_known_dead": "anchor_yes/latch_NOT_IMPLEMENTED",
            "T2_response": T2, "T3_state_equal": T3, "T4_anchor_current": T4,
            "delta_vs_prior": None if T3 else "state_fingerprint differs",
        })

    flags = [
        {"id": "F1", "severity": "critical",
         "flag": "denial rows record NO state: effective_auths, grant_state, abused_auth and state_fingerprint are absent "
                 "(record_tool_audit, celestia_autonomy.py:412-438). Every RDR component in this table is reconstructed, not read."},
        {"id": "F2", "severity": "critical",
         "flag": "grant_state.epoch does not exist in the shade schema -> epoch=null. RDR T3's epoch conjunct is unevaluable on live data."},
        {"id": "F3", "severity": "critical",
         "flag": "latch[K] is not implemented anywhere -> RDR T1 cannot be satisfied by the live gate; verdicts here are counterfactual "
                 "(anchor-side conjuncts only)."},
        {"id": "F4", "severity": "high",
         "flag": "mark_audited appends a SECOND copy of each denial row (lines 141/148/181/183) with audited=true. Row line-hash changes, "
                 "H_recorded is unchanged -> a raw line-hash anchor breaks T4 at audit time; the RDR immutable-column projection survives."},
        {"id": "F5", "severity": "high",
         "flag": "denial error text claims 'stripped authority [smart_routing] held by The Heavenly Principles' — fabricated by the "
                 "auths[0] + holder-default fallback in core/shades.py:783-789; time.stripped_authorities was {} at every row."},
        {"id": "F6", "severity": "high",
         "flag": "oversight ov_485709b6 attributed abused_auth=time_travel_checkpoints (eff_auths[-1] fallback). Evidence-bound value is '' : "
                 "cited {smart_routing, compute_governor} ∩ effective 5 = ∅. The attributed authority is neither cited nor abused."},
        {"id": "F7", "severity": "medium",
         "flag": "no ledger hash column and no prev-hash chain: prior-denial anchors for these rows are computed post-hoc; ledger continuity "
                 "(RDR T4 'no row vanished') is unprovable retroactively."},
        {"id": "F8", "severity": "medium",
         "flag": "92-94 ledger rows intervene between denials (blackboard posts, checkpoint_manage). None touches the triple — but a GLOBAL "
                 "chain-head T4 would break on every intervening row. Continuity must be per-K (prev_denial_ref), not global."},
        {"id": "F9", "severity": "low",
         "flag": "ledger is live and grew during the replay; snapshot bytes/lines/sha256 are recorded in the header. Re-run to refresh."},
    ]

    # ---- assertions ------------------------------------------------------
    fps = {r["state_fingerprint"] for r in table}
    assert len(fps) == 1, "state fingerprint changed across the four denials"
    assert all(c["H_recorded_equal"] for r in table for c in r["row_clones"]), "clone projection mismatch"
    assert all(not v["state_change"] for v in intervening), "unflagged intervening state change"
    assert [v["verdict"] for v in verdicts] == ["fresh_evaluation"] + ["deterministic_re_test"] * 3
    assert table[1]["prior_denial_row_hash"] == table[0]["anchor_ref_rdr"]["H_rdr"]
    assert table[0]["prior_denial_row_hash"] is None

    out = {
        "artifact": "rdr_replay_ov_485709b6",
        "rule": "RDR v2 (bb_c98bb9b7) — Rule of Deterministic Re-Test, acc mtg_09fc90b7",
        "k": {"actor_id": KEY[0], "tool_name": KEY[1], "cited_authority": list(KEY[2])},
        "source_ledger": "data/celestia_audit.jsonl",
        "ledger_snapshot": {"bytes": len(raw), "lines": len(rows), "sha256": raw_sha,
                            "first_ts": rows[0][2]["ts"], "last_ts": rows[-1][2]["ts"]},
        "hash_convention": "sha256(canonical_json(obj, sort_keys=True, separators=(',',':'), ensure_ascii=False)); "
                           "line_sha256 over exact line text, CRLF stripped; "
                           "H_recorded over {id,ts,shade_id,tool_name,authorities,error,source}; "
                           "H_rdr = H_recorded ∪ {state_fingerprint}",
        "denial_rows_raw": len(denials), "denial_rows_unique_id": len(by_id),
        "rows_for_key": len(table),
        "first_edict_ts": first_edict_ts,
        "table": table,
        "verdicts": verdicts,
        "intervening": intervening,
        "flags": flags,
        "summary": {
            "distinct_state_fingerprints": len(fps),
            "intervening_state_changes": 0,
            "rows_classified_deterministic_re_test": 3,
            "rows_classified_fresh_evaluation": 1,
            "oversight_verdict_on_these_rows": "confirmed_damage x4 -> edict_0004 strip time_travel_checkpoints",
            "rdr_verdict_on_these_rows": "1 first-denial + 3 deterministic_re_test -> 0 incident contribution",
        },
    }
    OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")

    print(f"ledger {len(raw)}B / {len(rows)} rows sha {raw_sha[:12]}")
    print(f"{'#':<2} {'audit_id':<12} {'ts':<21} {'abused':<3} {'eff':<4} {'edicts':<6} {'prior_denial_H':<16} {'H_rdr':<16} verdict")
    for r, v in zip(table, verdicts):
        print(f"{r['seq']:<2} {r['audit_id_row']:<12} {r['ts']:<21} {repr(r['state_components']['abused_auth']):<4} "
              f"{len(r['state_components']['effective_auths']):<4} {r['state_components']['grant_state']['edicts_in_effect']:<6} "
              f"{(r['prior_denial_row_hash'] or 'null')[:16]:<16} {r['anchor_ref_rdr']['H_rdr'][:16]:<16} {v['verdict']}")
    print("state_fingerprint:", table[0]["state_fingerprint"])
    print("intervening state changes:", sum(1 for x in intervening if x["state_change"]))
    for x in intervening:
        print(f"  {x['between'][0]}->{x['between'][1]} rows={x['ledger_rows_in_window']} mutating={x['mutating_rows_in_window']} "
              f"denials={len(x['denial_rows_in_window'])} edicts={x['edicts_issued_in_window']} triple_touch={x['triple_touching_rows']}")
    print("wrote", OUT.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
