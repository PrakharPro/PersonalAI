"""MDL Metabolic Anti-Bloat Fitness Judge.

Evaluates code and prompt-rule mutations using Minimum Description Length (MDL)
economics: rewarding structural compression when IQ holds steady, approving
productive growth with sufficient IQ density per 100 LOC, and blocking zero-IQ
bloat, low-density growth, and IQ regressions.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any


@dataclass(frozen=True)
class MDLPolicy:
    """Economic weights and anti-bloat thresholds for MDL fitness judgment."""

    iq_weight: float = 10.0
    loc_cost_per_line: float = 0.05
    compression_bonus_per_line: float = 0.08
    zero_iq_bloat_cap_loc: int = 25
    min_iq_per_100_loc: float = 0.5
    max_iq_regression: float = 0.0
    token_cost_weight: float = 0.02


@dataclass(frozen=True)
class MDLJudgment:
    """Structured MDL fitness verdict for a single mutation or rule batch."""

    approve: bool
    verdict: str
    mdl_score: float
    delta_iq: float
    delta_loc: int
    delta_tokens: int
    compression_bonus: float
    metabolic_cost: float
    iq_density_per_100_loc: float | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "approve": self.approve,
            "verdict": self.verdict,
            "mdl_score": self.mdl_score,
            "delta_iq": self.delta_iq,
            "delta_loc": self.delta_loc,
            "delta_tokens": self.delta_tokens,
            "compression_bonus": self.compression_bonus,
            "metabolic_cost": self.metabolic_cost,
            "iq_density_per_100_loc": self.iq_density_per_100_loc,
            "reason": self.reason,
        }


DEFAULT_MDL_POLICY = MDLPolicy()


def judge_mdl_fitness(
    delta_iq: float,
    delta_loc: int,
    *,
    delta_tokens: int = 0,
    policy: MDLPolicy | None = None,
) -> dict[str, Any]:
    """Judge whether a change improves MDL metabolic fitness.

    Args:
        delta_iq: Change in capability/IQ score (positive is improvement).
        delta_loc: Net change in non-test lines of code (negative is compression).
        delta_tokens: Net change in prompt/context token footprint.
        policy: Optional custom :class:`MDLPolicy`.

    Returns:
        Dictionary representation of :class:`MDLJudgment`.
    """
    pol = policy if policy is not None else DEFAULT_MDL_POLICY
    d_iq = float(delta_iq)
    d_loc = int(delta_loc)
    d_tok = int(delta_tokens)

    if math.isnan(d_iq) or math.isinf(d_iq):
        return MDLJudgment(
            approve=False,
            verdict="invalid_metrics",
            mdl_score=0.0,
            delta_iq=d_iq,
            delta_loc=d_loc,
            delta_tokens=d_tok,
            compression_bonus=0.0,
            metabolic_cost=0.0,
            iq_density_per_100_loc=None,
            reason=f"Non-finite delta_iq ({delta_iq!r}) cannot be judged.",
        ).to_dict()

    compression_bonus = (
        round(abs(d_loc) * pol.compression_bonus_per_line, 4)
        if d_loc < 0 and d_iq >= -pol.max_iq_regression
        else 0.0
    )
    metabolic_cost = round(
        max(0, d_loc) * pol.loc_cost_per_line + max(0, d_tok) * pol.token_cost_weight,
        4,
    )
    token_savings = max(0, -d_tok) * (pol.token_cost_weight * 0.5)
    mdl_score = round(
        (d_iq * pol.iq_weight) + compression_bonus + token_savings - metabolic_cost,
        4,
    )
    iq_density = round(d_iq / (d_loc / 100.0), 4) if d_loc > 0 else None

    if d_iq < -pol.max_iq_regression:
        approve = False
        verdict = "iq_regression"
        reason = (
            f"IQ regressed by {d_iq:.2f} (max allowed regression {pol.max_iq_regression:.2f})."
        )
    elif d_loc < 0:
        if mdl_score >= 0.0:
            approve = True
            verdict = "compression_reward"
            reason = (
                f"Compressed {-d_loc} LOC with delta_iq={d_iq:+.2f} "
                f"(compression_bonus={compression_bonus:.2f}, mdl_score={mdl_score:+.2f})."
            )
        else:
            approve = False
            verdict = "metabolic_deficit"
            reason = (
                f"Compression of {-d_loc} LOC still yields negative MDL score ({mdl_score:+.2f}) "
                f"due to metabolic cost ({metabolic_cost:.2f})."
            )
    elif d_iq <= 0.0 and d_loc > 0:
        if d_loc > pol.zero_iq_bloat_cap_loc or mdl_score < 0.0:
            approve = False
            verdict = "zero_iq_bloat"
            reason = (
                f"Rejected zero-IQ bloat: +{d_loc} LOC with delta_iq={d_iq:+.2f} "
                f"(cap={pol.zero_iq_bloat_cap_loc}, mdl_score={mdl_score:+.2f})."
            )
        else:
            approve = True
            verdict = "neutral_pass"
            reason = f"Minor neutral change (+{d_loc} LOC, delta_iq={d_iq:+.2f}) within cap."
    elif d_iq > 0.0 and d_loc > 0:
        if (
            d_loc > pol.zero_iq_bloat_cap_loc
            and iq_density is not None
            and iq_density < pol.min_iq_per_100_loc
        ):
            approve = False
            verdict = "low_iq_density_bloat"
            reason = (
                f"Rejected low-density growth: +{d_loc} LOC yielded {iq_density:.2f} IQ/100 LOC "
                f"(min={pol.min_iq_per_100_loc:.2f})."
            )
        elif mdl_score >= 0.0:
            approve = True
            verdict = "productive_growth"
            reason = (
                f"Approved productive growth: delta_iq={d_iq:+.2f} across +{d_loc} LOC "
                f"(density={iq_density:.2f} IQ/100 LOC, mdl_score={mdl_score:+.2f})."
            )
        else:
            approve = False
            verdict = "metabolic_deficit"
            reason = (
                f"Growth of +{d_loc} LOC with delta_iq={d_iq:+.2f} produced negative "
                f"MDL score ({mdl_score:+.2f})."
            )
    else:
        if mdl_score >= 0.0:
            approve = True
            verdict = "productive_growth" if d_iq > 0.0 else "neutral_pass"
            reason = f"Zero net LOC change with delta_iq={d_iq:+.2f} (mdl_score={mdl_score:+.2f})."
        else:
            approve = False
            verdict = "metabolic_deficit"
            reason = (
                f"Zero net LOC change produced negative MDL score ({mdl_score:+.2f}) "
                f"from token cost."
            )

    return MDLJudgment(
        approve=approve,
        verdict=verdict,
        mdl_score=mdl_score,
        delta_iq=d_iq,
        delta_loc=d_loc,
        delta_tokens=d_tok,
        compression_bonus=compression_bonus,
        metabolic_cost=metabolic_cost,
        iq_density_per_100_loc=iq_density,
        reason=reason,
    ).to_dict()


def judge_autopsy_rule_batch(
    *,
    active_rules: Sequence[Mapping[str, Any]],
    pruned_rules: Sequence[Mapping[str, Any]],
    prevented_credited: int = 0,
    tokens_pruned: int = 0,
    prompt_tokens_used: int = 0,
    policy: MDLPolicy | None = None,
) -> dict[str, Any]:
    """Evaluate the MDL metabolic fitness of a failure-autopsy rule batch."""
    active_count = len(active_rules)
    pruned_count = len(pruned_rules)
    verified_rules = [r for r in active_rules if r.get("verified")]
    verified_count = len(verified_rules)
    verified_prevented = sum(int(r.get("prevented_errors") or 0) for r in verified_rules)

    delta_iq = round(
        float(max(0, prevented_credited)) * 1.0
        + float(verified_count) * 0.5
        + float(max(0, verified_prevented)) * 0.25,
        4,
    )
    eff_tokens_used = int(prompt_tokens_used)
    eff_tokens_pruned = int(tokens_pruned)
    delta_loc = eff_tokens_used - eff_tokens_pruned

    judgment = judge_mdl_fitness(
        delta_iq=delta_iq,
        delta_loc=delta_loc,
        delta_tokens=delta_loc,
        policy=policy,
    )
    judgment.update(
        {
            "active_count": active_count,
            "pruned_count": pruned_count,
            "verified_count": verified_count,
            "tokens_pruned": eff_tokens_pruned,
            "prompt_tokens_used": eff_tokens_used,
        }
    )
    return judgment
