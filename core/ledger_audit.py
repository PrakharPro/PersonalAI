"""GLASS LEDGER — pure reconciliation detector for `routing_analytics` payloads.

Contract (bb_2c1cb7fe R1-R7, bb_5da917bd spec v1, bb_6e3213a4 canary contract):

- PURE. No storage engine, no network, no wall-clock reads, no module-level
  mutable state. The only import from the rest of the project is the rate card
  (R3: imported verbatim, never retyped).
- FIELD BINDING (R1): the per-turn list is ``recent_turns``; the model key is
  ``model``. Turn keys: id, provider, model, task_kind, ttft_ms, total_ms,
  input_tokens, cached_tokens, output_tokens, est_cost_usd, ok, error_kind,
  created_at.
- FAIL-CLOSED arithmetic (Ronova's contract): every tolerance test is written
  ``not (abs(x) <= TOL)``; a NaN can therefore never pass a check silently.
- R7: the residual is reported as a number PLUS a verdict. It is never
  assumed benign.

Finding codes (12 fatal, 2 warning)
-----------------------------------
fatal:   count_mismatch, cost_residual, token_sum_mismatch, cache_rate_mismatch,
         success_int_mismatch, rate_card_mismatch, residual_drift, nonfinite_value,
         negative_value, duplicate_id, unknown_model_label, error_kind_contradiction
warning: partial_coverage, clock_skew

Invariants (I1..I7)
-------------------
I1  count identity       Σ by_provider.turns == total_turns AND
                         Σ by_task_kind.turns == total_turns
I2  cost sum             |Σ est_cost_usd − total_cost_usd| <= 1e-6
I3  token sums           Σ input / cached / output == aggregates, each <= 1e-6
I4  cache-hit ratio      |cache_hit_rate − total_cached/total_input| <= 1e-4
I5  success integer      Σ ok == round(success_rate × total_turns)
I6  rate-card 6dp        per eligible turn |est_cost_usd − card_cost| <= 2e-6
I7  residual invariance  within any (card, task_kind) group of I6-conforming
                         turns: max(r) − min(r) <= 1e-6, r = est − card

``invariants[Ik]`` is True only when the check was EVALUATED and PASSED.
Checks that are suppressed (see ``suppressed_invariants``) report False, never
a false pass:

- non-finite value in a turn  -> that turn excluded from sums; I2/I3/I4
  suppressed (I5/I6/I7 still run on the remaining turns).
- partial coverage            -> I2/I3/I4/I5 suppressed; I6/I7 still run.

Severity of a suppressed invariant is carried by the findings that caused it
(``nonfinite_value`` / ``partial_coverage``), never by a silent True.

``ok`` is True only when coverage is complete AND no fatal finding exists.
``verdict`` is one of: clean | warnings | partial | fail.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from core.router_intel import MODEL_PRICING_PER_1M, _PROVIDER_DEFAULT_PRICING

__all__ = [
    "SEVERITY_FATAL",
    "SEVERITY_WARNING",
    "TOL_CACHE_RATE",
    "TOL_COST_USD",
    "TOL_RATE_CARD_USD",
    "TOL_RESIDUAL_DRIFT_USD",
    "TOL_TOKEN_SUM",
    "audit_ledger",
    "card_cost_usd",
    "resolve_card",
]

SEVERITY_FATAL = "fatal"
SEVERITY_WARNING = "warning"

TOL_COST_USD = 1e-6
TOL_TOKEN_SUM = 1e-6
TOL_CACHE_RATE = 1e-4
TOL_RATE_CARD_USD = 2e-6
TOL_RESIDUAL_DRIFT_USD = 1e-6

# Immutable module-level constants only (no mutable state).
_FREE_PROVIDERS = frozenset({"ollama", "local_fallback"})
_ZERO_CARD: tuple[float, float, float] = (0.0, 0.0, 0.0)
_CORE_NUMERIC_FIELDS = ("input_tokens", "cached_tokens", "output_tokens", "est_cost_usd")
_RESOLVED_SOURCES = frozenset({"local_free", "model_card"})

_SEVERITY_RANK = {SEVERITY_FATAL: 0, SEVERITY_WARNING: 1}


def _norm_label(value: Any) -> str:
    return str(value or "").strip().lower()


def _finite(value: Any) -> float | None:
    """Return a finite float, or None when absent/bool/non-numeric/NaN/inf."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def resolve_card(provider: Any, model: Any) -> tuple[tuple[float, float, float] | None, str]:
    """Resolve the price card for a turn using the engine's resolution order.

    Mirrors ``core.router_intel.estimate_cost_usd``:
      1. provider in {ollama, local_fallback}      -> zero card   ("local_free")
      2. longest MODEL_PRICING_PER_1M prefix found in the model
         label (case-insensitive substring, as the engine does)
                                                     -> that card  ("model_card")
      3. otherwise provider is known to the default table but the model label
         matches no card                              -> default    ("provider_default")
      4. otherwise                                      -> None      ("unresolved")

    Only sources 1 and 2 count as "the model label resolves to a card".
    Sources 3/4 are reported as ``unknown_model_label`` (R3: label != tier;
    ``deepseek-flash`` resolves via source 2 to its own (0.27, 0.07, 1.10) key).
    """
    prov = _norm_label(provider)
    mod = _norm_label(model)
    if prov in _FREE_PROVIDERS:
        return _ZERO_CARD, "local_free"
    if mod:
        for prefix, rates in sorted(MODEL_PRICING_PER_1M.items(), key=lambda kv: len(kv[0]), reverse=True):
            if prefix in mod:
                return (float(rates[0]), float(rates[1]), float(rates[2])), "model_card"
    if prov in _PROVIDER_DEFAULT_PRICING:
        rates = _PROVIDER_DEFAULT_PRICING[prov]
        return (float(rates[0]), float(rates[1]), float(rates[2])), "provider_default"
    return None, "unresolved"


def card_cost_usd(
    rates: tuple[float, float, float],
    input_tokens: Any,
    cached_tokens: Any,
    output_tokens: Any,
) -> float:
    """Re-derive a turn's cost with the exact formula of estimate_cost_usd."""
    in_tok = max(0, int(input_tokens))
    cache_tok = min(in_tok, max(0, int(cached_tokens)))
    uncached_in = max(0, in_tok - cache_tok)
    out_tok = max(0, int(output_tokens))
    cost = (uncached_in * rates[0] + cache_tok * rates[1] + out_tok * rates[2]) / 1_000_000.0
    return round(cost, 6)


def _turn_id_int(turn: Mapping[str, Any]) -> int | None:
    tid = turn.get("id")
    if isinstance(tid, bool) or not isinstance(tid, int):
        return None
    return tid


def audit_ledger(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Audit a routing-analytics payload against I1..I7.

    Accepts the full tool payload (``{"ok": True, "analytics": {...}}``) or the
    bare analytics dict. Pure: reads only the mapping handed to it.
    """
    if not isinstance(payload, Mapping):
        raise TypeError("audit_ledger expects a mapping payload")

    inner = payload.get("analytics")
    analytics: Mapping[str, Any] = inner if isinstance(inner, Mapping) else payload

    raw_turns = analytics.get("recent_turns")
    turns: list[Mapping[str, Any]] = [t for t in (raw_turns or []) if isinstance(t, Mapping)]

    findings: list[dict[str, Any]] = []

    def add(code: str, severity: str, detail: str, turn_id: int | None = None) -> None:
        item: dict[str, Any] = {"code": code, "severity": severity, "detail": detail}
        if turn_id is not None:
            item["turn_id"] = turn_id
        findings.append(item)

    total_turns_f = _finite(analytics.get("total_turns"))
    total_turns = int(total_turns_f) if total_turns_f is not None else 0

    # ------------------------------------------------------------------
    # Per-turn pass: R4 raw-value checks, error_kind coherence, I6, I7 groups
    # ------------------------------------------------------------------
    id_counts: dict[Any, int] = {}
    groups: dict[tuple[tuple[float, float, float], str], list[tuple[Any, float]]] = {}

    nonfinite_turns = 0
    sum_est = 0.0
    sum_in = 0.0
    sum_cached = 0.0
    sum_out = 0.0
    sum_ok = 0

    rate_card_mismatches = 0
    unknown_models = 0
    eligible_for_card = 0

    for idx, turn in enumerate(turns):
        tid = turn.get("id")
        tid_int = _turn_id_int(turn)
        if isinstance(tid, (int, str)) and not isinstance(tid, bool):
            key: Any = tid
        else:
            key = ("__missing_id__", idx)
        id_counts[key] = id_counts.get(key, 0) + 1

        # --- raw numeric values (R4) ---
        numeric: dict[str, float] = {}
        nonfinite_fields: list[str] = []
        for field in _CORE_NUMERIC_FIELDS:
            val = _finite(turn.get(field))
            if val is None:
                nonfinite_fields.append(field)
            else:
                numeric[field] = val
        created_at = _finite(turn.get("created_at"))
        if created_at is None:
            nonfinite_fields.append("created_at")

        if nonfinite_fields:
            nonfinite_turns += 1
            for field in nonfinite_fields:
                add(
                    "nonfinite_value",
                    SEVERITY_FATAL,
                    f"turn id={tid!r}: {field} is missing or non-finite (raw={turn.get(field)!r})",
                    tid_int,
                )

        negatives = [f for f, v in numeric.items() if v < 0]
        if negatives:
            add(
                "negative_value",
                SEVERITY_FATAL,
                f"turn id={tid!r}: negative raw value(s) {', '.join(f'{f}={numeric[f]!r}' for f in negatives)}",
                tid_int,
            )

        # --- ok / error_kind coherence ---
        ok_bool = bool(turn.get("ok"))
        err_raw = turn.get("error_kind")
        err_str = "" if err_raw is None else str(err_raw)
        if ok_bool and err_str.strip() != "":
            add(
                "error_kind_contradiction",
                SEVERITY_FATAL,
                f"turn id={tid!r}: ok=true but error_kind={err_str!r}",
                tid_int,
            )
        elif (not ok_bool) and err_str.strip() == "":
            add(
                "error_kind_contradiction",
                SEVERITY_FATAL,
                f"turn id={tid!r}: ok=false but error_kind is the empty sentinel",
                tid_int,
            )

        sum_ok += 1 if ok_bool else 0

        # --- sums: non-finite turns are excluded (R4 / Ronova contract) ---
        if nonfinite_fields:
            continue
        sum_est += numeric["est_cost_usd"]
        sum_in += numeric["input_tokens"]
        sum_cached += numeric["cached_tokens"]
        sum_out += numeric["output_tokens"]

        # negative turns stay in sums but are excluded from I6/I7
        if negatives:
            continue

        # --- I6: rate-card reproduction ---
        rates, source = resolve_card(turn.get("provider"), turn.get("model"))
        if source not in _RESOLVED_SOURCES or rates is None:
            unknown_models += 1
            fallback = _PROVIDER_DEFAULT_PRICING.get(_norm_label(turn.get("provider")))
            add(
                "unknown_model_label",
                SEVERITY_FATAL,
                f"turn id={tid!r}: model={turn.get('model')!r} (provider={turn.get('provider')!r}) "
                f"matches no MODEL_PRICING_PER_1M card (source={source}); engine fallback would be {fallback!r}",
                tid_int,
            )
            continue

        eligible_for_card += 1
        card = card_cost_usd(
            rates,
            numeric["input_tokens"],
            numeric["cached_tokens"],
            numeric["output_tokens"],
        )
        est = numeric["est_cost_usd"]
        residual_turn = est - card
        if not (abs(residual_turn) <= TOL_RATE_CARD_USD):
            rate_card_mismatches += 1
            add(
                "rate_card_mismatch",
                SEVERITY_FATAL,
                f"turn id={tid!r}: est_cost_usd={est!r} vs card={card!r} "
                f"(Δ={residual_turn:+.9g}) model={turn.get('model')!r}",
                tid_int,
            )
            # already fatal: excluded from I7 drift groups (spec bb_6e3213a4 C1)
            continue

        group_key = (rates, _norm_label(turn.get("task_kind")))
        groups.setdefault(group_key, []).append((tid, residual_turn))

    # ------------------------------------------------------------------
    # I7: residual invariance within (card, task_kind) over conforming turns
    # ------------------------------------------------------------------
    max_group_spread = 0.0
    groups_checked = 0
    for (rates, kind), members in groups.items():
        if len(members) < 2:
            continue
        groups_checked += 1
        residuals = [r for _, r in members]
        spread = max(residuals) - min(residuals)
        if spread > max_group_spread:
            max_group_spread = spread
        if not (spread <= TOL_RESIDUAL_DRIFT_USD):
            add(
                "residual_drift",
                SEVERITY_FATAL,
                f"group card={rates} task_kind={kind!r}: residual spread={spread:.9g} "
                f"over {len(members)} turns exceeds {TOL_RESIDUAL_DRIFT_USD}",
            )

    # ------------------------------------------------------------------
    # duplicate ids
    # ------------------------------------------------------------------
    for key, count in id_counts.items():
        if count > 1:
            add(
                "duplicate_id",
                SEVERITY_FATAL,
                f"id={key!r} appears {count} times in recent_turns",
                key if isinstance(key, int) and not isinstance(key, bool) else None,
            )

    # ------------------------------------------------------------------
    # clock coherence: created_at non-decreasing along id order
    # ------------------------------------------------------------------
    dated: list[tuple[int, float]] = []
    for turn in turns:
        tid_int = _turn_id_int(turn)
        ca = _finite(turn.get("created_at"))
        if tid_int is not None and ca is not None:
            dated.append((tid_int, ca))
    # Duplicate ids have no defined relative order, so each id collapses to its
    # earliest created_at before the monotonicity walk (C6 must not raise skew).
    earliest_by_id: dict[int, float] = {}
    for tid_int, ca in dated:
        prev = earliest_by_id.get(tid_int)
        earliest_by_id[tid_int] = ca if prev is None else min(prev, ca)
    ordered = sorted(earliest_by_id.items())
    for (id_a, ca_a), (id_b, ca_b) in zip(ordered, ordered[1:]):
        if ca_b < ca_a:
            add(
                "clock_skew",
                SEVERITY_WARNING,
                f"created_at decreases from id={id_a} ({ca_a!r}) to id={id_b} ({ca_b!r})",
                id_b,
            )

    # ------------------------------------------------------------------
    # R2 coverage: the turn list is a SAMPLE unless it equals total_turns
    # ------------------------------------------------------------------
    present_ids = sorted(k for k in id_counts if isinstance(k, int) and not isinstance(k, bool))
    rows_present = len(turns)
    ids_present = len(present_ids)
    complete = (rows_present == total_turns) and (ids_present == total_turns)
    expected_ids = set(range(1, total_turns + 1)) if total_turns > 0 else set()
    missing_ids = sorted(expected_ids - set(present_ids))
    if not complete:
        preview = missing_ids[:20]
        suffix = f" (+{len(missing_ids) - 20} more)" if len(missing_ids) > 20 else ""
        add(
            "partial_coverage",
            SEVERITY_WARNING,
            f"recent_turns carries {rows_present} rows / {ids_present} unique ids vs "
            f"total_turns={total_turns}; missing ids: {preview}{suffix}",
        )

    # ------------------------------------------------------------------
    # I1: count identity across the breakdown tables
    # ------------------------------------------------------------------
    by_provider_raw = analytics.get("by_provider") or []
    by_kind_raw = analytics.get("by_task_kind") or []
    provider_sum = sum(
        int(x.get("turns") or 0) for x in by_provider_raw if isinstance(x, Mapping)
    )
    kind_sum = sum(int(x.get("turns") or 0) for x in by_kind_raw if isinstance(x, Mapping))
    i1_ok = (provider_sum == total_turns) and (kind_sum == total_turns)
    if not i1_ok:
        add(
            "count_mismatch",
            SEVERITY_FATAL,
            f"by_provider sums to {provider_sum}, by_task_kind sums to {kind_sum}, "
            f"total_turns={total_turns}",
        )

    # ------------------------------------------------------------------
    # Aggregate checks. I2/I3/I4 need a census; non-finite values void the sums.
    # ------------------------------------------------------------------
    agg_cost = _finite(analytics.get("total_cost_usd"))
    agg_in = _finite(analytics.get("total_input_tokens"))
    agg_cached = _finite(analytics.get("total_cached_tokens"))
    agg_out = _finite(analytics.get("total_output_tokens"))
    agg_cache_rate = _finite(analytics.get("cache_hit_rate"))
    agg_success = _finite(analytics.get("success_rate"))

    suppress_agg = (not complete) or (nonfinite_turns > 0)

    # I2 — cost sum
    i2_ok = False
    if not suppress_agg:
        if agg_cost is None:
            add("cost_residual", SEVERITY_FATAL, "aggregate total_cost_usd missing or non-finite")
        else:
            cost_residual = sum_est - agg_cost
            i2_ok = abs(cost_residual) <= TOL_COST_USD
            if not i2_ok:
                add(
                    "cost_residual",
                    SEVERITY_FATAL,
                    f"Σ est_cost_usd={sum_est!r} vs total_cost_usd={agg_cost!r} "
                    f"(Δ={cost_residual:+.9g}) exceeds {TOL_COST_USD}",
                )

    # I3 — exact token sums
    i3_ok = False
    if not suppress_agg:
        columns = (
            ("input_tokens", sum_in, agg_in, "total_input_tokens"),
            ("cached_tokens", sum_cached, agg_cached, "total_cached_tokens"),
            ("output_tokens", sum_out, agg_out, "total_output_tokens"),
        )
        mismatches: list[tuple[str, float, float | None]] = []
        for name, got, expected in ((c[0], c[1], c[2]) for c in columns):
            if expected is None or not (abs(got - expected) <= TOL_TOKEN_SUM):
                mismatches.append((name, got, expected))
        i3_ok = not mismatches
        for name, got, expected in mismatches:
            add(
                "token_sum_mismatch",
                SEVERITY_FATAL,
                f"Σ {name}={got!r} vs aggregate {expected!r}",
            )

    # I4 — cache-hit ratio (aggregate integers are the source of truth)
    i4_ok = False
    if not suppress_agg:
        computed_cache_rate = (agg_cached / agg_in) if (agg_in is not None and agg_in > 0 and agg_cached is not None) else 0.0
        if agg_cache_rate is None:
            add("cache_rate_mismatch", SEVERITY_FATAL, "aggregate cache_hit_rate missing or non-finite")
        else:
            i4_ok = abs(agg_cache_rate - computed_cache_rate) <= TOL_CACHE_RATE
            if not i4_ok:
                add(
                    "cache_rate_mismatch",
                    SEVERITY_FATAL,
                    f"reported cache_hit_rate={agg_cache_rate!r} vs "
                    f"total_cached/total_input={computed_cache_rate!r}",
                )

    # I5 — success integer identity (needs a census, survives non-finite turns)
    i5_ok = False
    if complete:
        if agg_success is None:
            add("success_int_mismatch", SEVERITY_FATAL, "aggregate success_rate missing or non-finite")
        else:
            expected_ok = int(round(agg_success * total_turns))
            i5_ok = sum_ok == expected_ok
            if not i5_ok:
                add(
                    "success_int_mismatch",
                    SEVERITY_FATAL,
                    f"Σ ok={sum_ok} vs round(success_rate×total_turns)={expected_ok} "
                    f"(success_rate={agg_success!r}, total_turns={total_turns})",
                )

    i6_ok = (rate_card_mismatches == 0) and (unknown_models == 0)
    i7_ok = not any(f["code"] == "residual_drift" for f in findings)

    # ------------------------------------------------------------------
    # R7: residual as a number PLUS a verdict — never assumed benign
    # ------------------------------------------------------------------
    if agg_cost is None:
        residual_usd = sum_est
        residual_verdict = "unverifiable_missing_aggregate"
        residual_comparable = False
    else:
        residual_usd = sum_est - agg_cost
        residual_comparable = True
        if not complete:
            residual_verdict = "unverifiable_partial_coverage"
        elif nonfinite_turns > 0:
            residual_verdict = "unverifiable_nonfinite_value"
        elif abs(residual_usd) <= TOL_COST_USD:
            residual_verdict = "within_tolerance"
        else:
            residual_verdict = "exceeds_tolerance"

    # ------------------------------------------------------------------
    # verdict / ok
    # ------------------------------------------------------------------
    fatal_count = sum(1 for f in findings if f["severity"] == SEVERITY_FATAL)
    ok = (fatal_count == 0) and complete
    if fatal_count:
        verdict = "fail"
    elif not complete:
        verdict = "partial"
    elif findings:
        verdict = "warnings"
    else:
        verdict = "clean"

    findings.sort(
        key=lambda f: (
            _SEVERITY_RANK.get(f["severity"], 9),
            f["code"],
            f.get("turn_id", -1) if isinstance(f.get("turn_id"), int) else -1,
            f["detail"],
        )
    )

    suppressed: list[str] = []
    if suppress_agg:
        suppressed.extend(["I2", "I3", "I4"])
    if not complete:
        suppressed.append("I5")

    return {
        "ok": ok,
        "verdict": verdict,
        "findings": findings,
        "coverage": {
            "ids_present": ids_present,
            "rows_present": rows_present,
            "ids_expected_from_aggregates": total_turns,
            "complete": complete,
            "present_ids": present_ids,
            "missing_ids": missing_ids,
        },
        "totals": {
            "turns_present": rows_present,
            "turns_summed": rows_present - nonfinite_turns,
            "sum_est_cost_usd": round(sum_est, 6),
            "sum_input_tokens": sum_in,
            "sum_cached_tokens": sum_cached,
            "sum_output_tokens": sum_out,
            "sum_ok": sum_ok,
            "turns_eligible_for_card": eligible_for_card,
            "aggregates": {
                "total_turns": total_turns,
                "total_cost_usd": agg_cost,
                "total_input_tokens": agg_in,
                "total_cached_tokens": agg_cached,
                "total_output_tokens": agg_out,
                "cache_hit_rate": agg_cache_rate,
                "success_rate": agg_success,
            },
        },
        "residual": {
            "usd": residual_usd,
            "tolerance": TOL_COST_USD,
            "comparable": residual_comparable,
            "verdict": residual_verdict,
            "max_group_spread_usd": max_group_spread,
            "groups_checked": groups_checked,
        },
        "invariants": {
            "I1": i1_ok,
            "I2": i2_ok,
            "I3": i3_ok,
            "I4": i4_ok,
            "I5": i5_ok,
            "I6": i6_ok,
            "I7": i7_ok,
        },
        "suppressed_invariants": suppressed,
    }
