"""Settle each decision once, replacing its contribution on corrections."""

from __future__ import annotations

import math
from copy import copy

from .memory import TaskMemory
from .pools import Pool, fallback_rank
from .roster import active_ranks, role_for
from .router import Router
from .stats import Stats
from .storage import settlement_update

# Host acceptance cannot establish that tests or a review ran.
OUTCOME_EVENTS = {
    "completed": ("completed",),
    "accepted": ("completed", "accepted"),
    "checked": ("completed", "verified", "accepted"),
    "verified": ("completed", "verified"),
    "tests-passed": ("completed", "verified", "tests-passed"),
    "review-clean": ("completed", "verified", "review-clean"),
    "merged": ("completed", "verified", "accepted", "merged"),
    "kept": ("completed", "accepted", "kept"),
    "kept-edited": ("completed", "accepted", "kept-edited"),
    "failed": ("failed",),
    "abandoned": ("failed", "abandoned"),
    "infrastructure": ("infrastructure",),
    "capped": ("capped",),
}
HOST_WEIGHT = 0.5
EDITED_WEIGHT = 0.25


def validate_score(score: float) -> float:
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError("score must be a finite number between 0 and 1")
    return float(score)


def score_from_fix_passes(fix_passes: int = 0, *, abandoned: bool = False) -> float:
    """One rescue pass costs 0.3; abandonment or a rewrite earns zero."""
    if isinstance(fix_passes, bool) or not isinstance(fix_passes, int) or fix_passes < 0:
        raise ValueError("fix passes must be a non-negative integer")
    return 0.0 if abandoned else max(0.0, round(1.0 - 0.3 * fix_passes, 10))


def record_score(router: Router, shape: str, tier: str, arm: str, score: float, *,
                 previous_score: float = 0.0, previous_weight: float = 0.0,
                 weight: float = 1.0) -> None:
    """Adjust both Beta parameters, including changes in confidence."""
    score = validate_score(score)
    previous_score = validate_score(previous_score)
    if not 0 <= weight <= 1 or not 0 <= previous_weight <= 1:
        raise ValueError("weight must be in [0, 1]")
    mass = weight - previous_weight
    credit = score * weight - previous_score * previous_weight
    if mass or credit:
        router.adjust(shape, tier, arm, mass, credit)


def _grade(decision: dict, outcome: str, score: float | None, share: float) -> tuple:
    """A correction replaces a grade. A weaker signal cannot erase a stronger one."""
    if score is not None:
        return validate_score(score), share, "graded"
    previous = decision.get("final_score")
    status = decision.get("status", "pending")
    if outcome in ("infrastructure", "capped"):
        return None, 0.0, outcome
    if (status == "graded" or outcome == "completed"
            or (outcome in ("accepted", "kept", "kept-edited") and status in ("verified", "failed"))):
        return previous, decision.get("trial_weight", 0.0), status
    if outcome in ("failed", "abandoned"):
        return 0.0, share, "failed"
    if outcome == "kept-edited":
        return 1.0, share * EDITED_WEIGHT, "accepted"
    if outcome in ("accepted", "kept"):
        return 1.0, share * HOST_WEIGHT, "accepted"
    return 1.0, share, "verified"


def settle(router: Router, stats: Stats, decision_id: str, outcome: str, *,
           score: float | None = None, share: float = 1.0, within_swarm: str | None = None,
           automatic: bool = False, taste_scan: bool = False, **fields) -> dict:
    """Read the last grade and publish its replacement under the same lock."""
    with settlement_update(stats.decisions_path.parent):
        row = stats.decision(decision_id)
        if row.get("swarm") and row["swarm"] != within_swarm:
            raise ValueError(f"decision {decision_id} was settled as part of swarm {row['swarm']}")
        if row.get("swarm"):
            if row.get("status") in ("capped", "infrastructure", "no-change"):
                raise ValueError(f"decision {decision_id} had no quality observation")
            # Ultra stores a share before review without creating a trial.
            share = row.get("trial_weight") or row.get("swarm_share") or share
        if taste_scan and outcome == "abandoned":
            share *= HOST_WEIGHT
        shape, tier, arm = row["shape"], row["tier"], row["chosen"]
        already = set(row.get("outcome_events", []))
        if automatic and row.get("status") not in ("pending", "expired"):
            # A supervisor may have settled while the process was still running.
            outcome = "completed"
        events = list(OUTCOME_EVENTS[outcome]) if outcome else []
        if score is not None:
            events.append("graded")
        if fields.get("exit_code") == 0 and "completed" not in events:
            events.append("completed")
        value, weight, status = _grade(row, outcome, score, share)
        if not row.get("model") or row["model"] == "unknown":
            # Keep the grade for audit. We cannot attribute it to a model.
            weight = 0.0
        else:
            if router.models.get(arm) != row["model"]:
                router = copy(router)
                router.models = {**router.models, arm: row["model"]}
                router.community = {}
            with router.storage.transaction():
                record_score(router, shape, tier, arm, value or 0.0, weight=weight,
                             previous_score=row.get("final_score") or 0.0,
                             previous_weight=row.get("trial_weight", 0.0))
                for event in ("completed", "verified"):
                    if event in events and event not in already:
                        router.reward(shape, tier, arm, event, by=share)
        stats.annotate(decision_id, events=events, final_score=value, status=status, trial_weight=weight,
                       impression_recorded=True, **fields)
        if weight or row.get("trial_weight"):
            TaskMemory(stats.decisions_path.parent).settle(decision_id, value, weight)
        return {"recorded": "graded" if score is not None else outcome, "decision_id": decision_id,
                "arm": arm, "cell": row["cell"], "score": value, "weight": weight,
                **({} if score is not None else {"already": sorted(already),
                   "events": [event for event in events if event not in already]})}


def record_outcome(router: Router, shape: str, tier: str, arm: str, outcome: str) -> None:
    """Record one standalone outcome for callers without a decision log."""
    events = OUTCOME_EVENTS[outcome]
    value, weight, _ = _grade({}, outcome, None, 1.0)
    with router.storage.transaction():
        if weight:
            record_score(router, shape, tier, arm, value, weight=weight)
        for event in events:
            if event in ("completed", "verified"):
                router.reward(shape, tier, arm, event)


def record_failure(router: Router, shape: str, tier: str, arm: str) -> None:
    record_score(router, shape, tier, arm, 0.0)


def escalate(
    router: Router,
    shape: str,
    tier: str,
    failed_arm: str,
    eligible: list[str],
    pools: dict[str, Pool],
    *,
    already_escalated: bool = False,
    recorded: bool = False,
    horizon: str = "short",
    probe: bool = True,
) -> str | None:
    """Retry once on the next-stronger eligible arm; None when capped.

    Records a negative outcome for the arm being escalated away from.
    ``probe=False`` keeps a roster refresh from reading quota.
    """
    if already_escalated or failed_arm not in pools:
        return None
    if not recorded:
        record_failure(router, shape, tier, failed_arm)
    role = role_for(shape, tier, horizon)
    ranks = active_ranks(role, pools, probe=probe)
    if ranks:
        strengths = ranks
    elif role and any(pool.rank is not None for pool in pools.values()):
        strengths = {a: fallback_rank(p) for a, p in pools.items()}
    else:
        strengths = {a: p.strength for a, p in pools.items()}
    stronger = (a for a in eligible if a in pools and strengths[a] > strengths[failed_arm])
    return min(stronger, key=strengths.get, default=None)
