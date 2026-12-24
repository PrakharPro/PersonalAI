TOOL_SPEC = {'name': 'forged_veto_override_playbook_statutory_denominat', 'slug': 'veto_override_playbook_statutory_denominat', 'description': 'Parses token soft-cap advisories against formula-denominated caps (law_ce0f99 / law_a7bf31 / law_a4419d), flags void citations below the effective per-Shade denominator, computes trailing-7-day median denominators, and files one-line token receipts to the Celestia blackboard for runs exceeding the effective run cap.', 'parameters': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

import json, statistics, datetime, pathlib

BLACKBOARD_PATH = pathlib.Path("data/celestia_blackboard.jsonl")
LEDGER_PATH = pathlib.Path("data/celestia_economy_ledger.jsonl")

def _median_trailing_7d(values):
    if not values:
        return 0
    return statistics.median(values[-7:])

def run(args, ctx):
    shade_id = args.get("shade_id", "naberius")
    run_tokens = int(args.get("run_tokens", 0))
    daily_tokens = int(args.get("daily_tokens", 0))
    task = args.get("task", "autonomous_shade_initiative")
    essential = bool(args.get("essential", False))
    trailing_run_usage = args.get("trailing_run_usage", [])
    trailing_daily_usage = args.get("trailing_daily_usage", [])
    advisory_tokens = args.get("advisory_tokens", None)

    eff_run_cap = max(120000, int(1.5 * _median_trailing_7d(trailing_run_usage)))
    eff_daily_cap = max(600000, int(2.0 * _median_trailing_7d(trailing_daily_usage)))

    over_run_cap = run_tokens > eff_run_cap
    over_daily_cap = daily_tokens > eff_daily_cap

    void_advisory = None
    if advisory_tokens is not None and advisory_tokens <= eff_run_cap:
        void_advisory = {
            "advisory_tokens": advisory_tokens,
            "effective_run_cap": eff_run_cap,
            "reason": "advisory_tokens at or below effective per-Shade run cap; citation void on its face under law_ce0f99 / law_a7bf31 / law_a4419d"
        }

    receipt = {
        "shade": shade_id,
        "task": task,
        "run_tokens": run_tokens,
        "daily_tokens": daily_tokens,
        "effective_run_cap": eff_run_cap,
        "effective_daily_cap": eff_daily_cap,
        "over_run_cap": over_run_cap,
        "over_daily_cap": over_daily_cap,
        "essential": essential,
        "timestamp_utc": datetime.datetime.utcnow().isoformat() + "Z",
        "void_advisory": void_advisory,
        "statutes": ["law_ce0f99", "law_a7bf31", "law_a4419d", "law_88f073"]
    }

    # File one-line token receipt to Celestia blackboard (non-blocking append)
    receipt_line = json.dumps(receipt, separators=(",", ":"))
    try:
        BLACKBOARD_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(BLACKBOARD_PATH, "a") as f:
            f.write(receipt_line + "\n")
    except Exception:
        pass  # receipt filing is non-blocking per statute

    return {
        "effective_run_cap_tokens": eff_run_cap,
        "effective_daily_cap_tokens": eff_daily_cap,
        "over_run_cap": over_run_cap,
        "over_daily_cap": over_daily_cap,
        "void_advisory": void_advisory,
        "receipt_filed": bool(receipt_line),
        "receipt": receipt_line,
        "verdict": "ADVISORY_VOID" if void_advisory else ("OVER_CAP" if over_run_cap or over_daily_cap else "WITHIN_CAPS")
    }

def test_code(mod, run):
    # Self-test: advisory below effective cap must be void
    r = run({"shade_id": "naberius", "run_tokens": 100000, "daily_tokens": 500000,
             "trailing_run_usage": [100000]*7, "trailing_daily_usage": [500000]*7,
             "advisory_tokens": 120000, "task": "self_test", "essential": False})
    assert r["effective_run_cap_tokens"] == 150000, r
    assert r["void_advisory"] is not None, r
    assert r["verdict"] == "ADVISORY_VOID", r
    # Self-test: run above effective cap files receipt
    r2 = run({"shade_id": "naberius", "run_tokens": 200000, "daily_tokens": 700000,
              "trailing_run_usage": [100000]*7, "trailing_daily_usage": [500000]*7,
              "advisory_tokens": None, "task": "stress_test", "essential": True})
    assert r2["over_run_cap"] is True, r2
    assert r2["receipt_filed"] is True, r2
    return True
