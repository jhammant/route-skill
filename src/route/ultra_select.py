"""Deterministic selection keeps ultra on the strongest available model families."""

from __future__ import annotations

import re

from .eligibility import apply_backstop, gate_keys, pool_ready, quota_keys
from .pools import Pool, fallback_rank, pool_family
from .roster import LONG, Priority, active_ranks, role_for
from .surplus import load_surplus_k, weekly_adjustment

ULTRA_MIN_RANK = 2

# `route ultra --pool ARM` pins planning and building to these arms for the whole run (one run per
# process). Reviewers ignore the pin so reviews stay cross-family; an empty pin means "any arm".
# set_pin runs before any workers start; the frozenset is read-only throughout their lifetime.
PIN: frozenset[str] = frozenset()


def set_pin(arms) -> None:
    """Pin planner, workers, fixers and the integrator to these arms (empty to clear)."""
    global PIN
    PIN = frozenset(arms or ())


def pinned(arms: list[str], role: str) -> list[str]:
    """The arms a role may use under the pin; reviewers are never pinned."""
    if not PIN or role == "reviewer":
        return arms
    return [arm for arm in arms if arm in PIN]


def model_rank(pool: Pool, role: str | None = None) -> float:
    """Manual overrides win even while a changed roster awaits approval."""
    ranks = active_ranks(role, {pool.name: pool})
    return ranks[pool.name].rank if ranks else fallback_rank(pool)


def model_label(pool: Pool) -> str:
    """The name people use for an arm's model: "Opus" for claude-opus-5-5, else the model's own name."""
    name = pool.model.name
    words = set(re.findall(r"[a-z0-9]+", name.lower()))
    for tier in ("fable", "opus", "sonnet", "haiku"):
        if tier in words:
            return tier.capitalize()
    return "" if name.lower() in {"", "unknown", "claude"} else name


def surplus_adjustment(arm: str, pools: dict[str, Pool], quota: dict[str, str]) -> float:
    """The router's signed weekly-pace adjustment, so ultra spends the same account it would."""
    return weekly_adjustment(quota_keys(arm, pools), quota, pace_coefficient(quota))


def pace_coefficient(quota: dict[str, str]) -> float:
    """Keep the old order without weekly data, without reading config.toml."""
    return load_surplus_k() if getattr(quota, "pace", None) or getattr(quota, "weekly", None) else 0.0


def pace_key(keys: list[str], quota: dict[str, str], k: float, low: bool) -> tuple[bool, float, bool]:
    """Order peers by weekly pace, putting unpaced low-headroom arms last."""
    paced = k > 0 and any(key in getattr(quota, "pace", {}) for key in keys)
    return low and not paced, -weekly_adjustment(keys, quota, k), low


def candidates(
    pools: dict[str, Pool],
    quota: dict[str, str],
    *,
    host: str = "claude",
    allow_lower: bool = False,
    exclude_families: set[str] = frozenset(),
    exclude_arms: set[str] = frozenset(),
    role: str | None = None,
    worker_tier: str | None = None,
) -> list[str]:
    """Apply account and model-window gates before allowing weaker fallback arms.

    Among peers, a live pace reading can recommend spending even a low pool
    just before reset. Without one, low headroom still beats a local projection.
    """
    k = pace_coefficient(quota)
    ranks = active_ranks(role, pools)
    ranked = []
    for arm, pool in pools.items():
        if arm in exclude_arms or pool_family(pool) in exclude_families:
            continue
        # gate_keys adds the arm's own cap key: an arm that reported a usage cap is out by name.
        headroom = [quota.get(key, "ok") for key in gate_keys(arm, pools)]
        if "critical" in headroom:
            continue
        priority = ranks[arm] if ranks else Priority(fallback_rank(pool), True, True)
        rank = priority.rank
        if ranks:
            # Benchmarks must not silently opt a run into a metered backstop.
            if pool.cost == "paid" and pool.rank is None and not allow_lower:
                continue
            if (rank < ULTRA_MIN_RANK and not allow_lower) or not pool_ready(pool):
                continue
        keys = quota_keys(arm, pools)
        ranked.append((priority, pace_key(keys, quota, k, "low" in headroom), arm == host, arm))
    if ranks:
        survivors = apply_backstop([item[-1] for item in ranked], pools)
        ranked = [item for item in ranked if item[-1] in survivors]
    best = [item for item in ranked if item[0].rank >= ULTRA_MIN_RANK]
    usable = best if best else (ranked if allow_lower else [])
    ordered = sorted(usable, key=lambda item: item[1:])
    ordered.sort(key=lambda item: item[0], reverse=True)
    if worker_tier and not ranks:
        preferred = 3 if worker_tier in {"hard", "open-ended"} else ULTRA_MIN_RANK
        ordered.sort(key=lambda item: item[0].rank != preferred)
    return [item[-1] for item in ordered]


def pick(
    role: str,
    pools: dict[str, Pool],
    quota: dict[str, str],
    *,
    tier: str = "moderate",
    host: str = "claude",
    author_arm: str | None = None,
    allow_lower: bool = False,
    shape: str | None = None,
    horizon: str = "short",
) -> str | None:
    """Spend the strongest models on hard work and keep reviews independent.

    Selection reads the active local roster, quota and the run's pin.
    Dispatch must enforce the chosen arm's parallel_limit separately.
    """
    if role not in {"planner", "worker", "reviewer", "fixer", "integrator"}:
        raise ValueError(f"unknown ultra role: {role}")
    excluded = {author_arm} if role == "reviewer" and author_arm is not None else set()
    task_role = {"planner": "planning", "reviewer": "review", "integrator": LONG}.get(role)
    if shape or not task_role:
        task_role = role_for(shape or "coding:implement", tier, horizon)
    available = pinned(candidates(pools, quota, host=host, allow_lower=allow_lower,
                                  exclude_arms=excluded, role=task_role,
                                  worker_tier=tier if role == "worker" else None), role)
    if not available:
        return None
    if author_arm is not None and role in {"reviewer", "fixer"}:
        family = pool_family(pools[author_arm])
        if role == "reviewer":
            return next((arm for arm in available if pool_family(pools[arm]) != family),
                        available[0])
        if author_arm in available:
            return author_arm
        return next((arm for arm in available if pool_family(pools[arm]) == family),
                    available[0])
    return available[0]


def review_independence(author_arm: str, reviewer_arm: str, pools: dict[str, Pool]) -> str:
    """Expose same-family fallback so callers cannot claim independent review."""
    if author_arm == reviewer_arm:
        return "self"
    if pool_family(pools[author_arm]) == pool_family(pools[reviewer_arm]):
        return "same-family"
    return "cross-family"


def dispatch_template(arm: str, pools: dict[str, Pool], *, host: str = "claude") -> str:
    """Resolve stay-here markers even when pools have not been adapted to the host."""
    template = pools[arm].dispatch
    if template:
        return template
    if arm == "claude":
        return "claude --print --permission-mode auto {task}"
    if arm == "codex":
        return "codex exec --sandbox workspace-write {task}"
    raise ValueError(f"no dispatch template for arm: {arm}")
