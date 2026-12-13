"""Deterministic selection keeps ultra on the strongest available model families."""

from __future__ import annotations

import re

from .eligibility import gate_keys, quota_keys
from .pools import Pool, pool_family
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


def model_rank(pool: Pool) -> int:
    """An explicit pools.toml rank wins; otherwise pinned tier words outrank arm defaults."""
    if pool.rank is not None:
        return pool.rank
    name, model = pool.name.lower(), pool.model.name.lower()
    words = set(re.findall(r"[a-z0-9]+", model))
    if "fable" in words:
        return 3
    if "opus" in words:
        return 2
    if words & {"sonnet", "kimi"}:
        return 1
    if "haiku" in words:
        return 0
    # Codex's pinned OpenAI model retains its existing rank-two tier.
    if name == "codex" and (words & {"gpt", "codex"}
                             or any(re.fullmatch(r"o\d+", word) for word in words)):
        return 2
    if model in {"", "unknown", "claude"}:
        if name in {"claude-work", "claude", "codex"}:
            return 2
        if name == "kimi":
            return 1
    return 0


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
    return weekly_adjustment(quota_keys(arm, pools), quota, _pace_coefficient(quota))


def _pace_coefficient(quota: dict[str, str]) -> float:
    """Keep the old order without weekly data, without reading config.toml."""
    return load_surplus_k() if getattr(quota, "pace", None) or getattr(quota, "weekly", None) else 0.0


def candidates(
    pools: dict[str, Pool],
    quota: dict[str, str],
    *,
    host: str = "claude",
    allow_lower: bool = False,
    exclude_families: set[str] = frozenset(),
    exclude_arms: set[str] = frozenset(),
) -> list[str]:
    """Apply account and model-window gates before allowing weaker fallback arms.

    Among peers, a live pace reading can recommend spending even a low pool
    just before reset. Without one, low headroom still beats a local projection.
    """
    k = _pace_coefficient(quota)
    ranked = []
    for arm, pool in pools.items():
        if arm in exclude_arms or pool_family(pool) in exclude_families:
            continue
        # gate_keys adds the arm's own cap key: an arm that reported a usage cap is out by name.
        headroom = [quota.get(key, "ok") for key in gate_keys(arm, pools)]
        if "critical" in headroom:
            continue
        rank = model_rank(pool)
        keys = quota_keys(arm, pools)
        adjustment = weekly_adjustment(keys, quota, k)
        low = "low" in headroom
        paced = k > 0 and any(key in getattr(quota, "pace", {}) for key in keys)
        ranked.append((-rank, low and not paced, -adjustment, low, arm == host, arm))
    best = [item for item in ranked if -item[0] >= ULTRA_MIN_RANK]
    usable = best if best else (ranked if allow_lower else [])
    return [item[-1] for item in sorted(usable)]


def pick(
    role: str,
    pools: dict[str, Pool],
    quota: dict[str, str],
    *,
    tier: str = "moderate",
    host: str = "claude",
    author_arm: str | None = None,
    allow_lower: bool = False,
) -> str | None:
    """Spend the strongest models on hard work and keep reviews independent.

    Selection only reads pools, quota (including weekly windows) and the run's
    pin; rankings are local. Concurrent callers share no counters or leases.
    Dispatch must enforce the chosen arm's parallel_limit separately.
    """
    if role not in {"planner", "worker", "reviewer", "fixer", "integrator"}:
        raise ValueError(f"unknown ultra role: {role}")
    excluded = {author_arm} if role == "reviewer" and author_arm is not None else set()
    available = pinned(candidates(pools, quota, host=host, allow_lower=allow_lower,
                                  exclude_arms=excluded), role)
    if not available:
        return None
    if role == "worker":
        preferred_rank = 3 if tier in {"hard", "open-ended"} else ULTRA_MIN_RANK
        return next((arm for arm in available if model_rank(pools[arm]) == preferred_rank),
                    available[0])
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
