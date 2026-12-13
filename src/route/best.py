"""Read-only role selection for the session coordinating a handover."""

from __future__ import annotations

import json
import shlex

from . import eligibility, roster
from .pools import Pool, pool_family, pools_for_host
from .public_scores import LONG, ROLES, SINGLE
from .ultra_select import pace_coefficient, pace_key

ROLE_NAMES = {role: role for role in ROLES}
ROLE_NAMES.update(plan="planning", long=LONG, code=SINGLE, write="writing")
HANDOVER_GAP = 5


def _dispatch(arm: str, role: str, host: str, sensitive: bool) -> str:
    if arm == host:
        return "stay here"
    # A pool pin lets a delegate plan without routing orchestration back to the host.
    shape = {"planning": "orchestration", "review": "coding:review",
             LONG: "coding:implement", SINGLE: "coding:implement"}.get(role, role)
    args = ["auto", "--pool", arm, "--host", host, "--shape", shape]
    if role == LONG:
        args.extend(["--tier", "hard"])
    if sensitive:
        args.append("--sensitive")
    return shlex.join([*args, "<brief>"])


def _handover(role: str, winner: Pool, host: Pool, gap: float) -> str | None:
    family = pool_family(winner)
    if family == pool_family(host) or gap < HANDOVER_GAP:
        return None
    reason = f"{gap:.2f} blend points ahead of {host.name}"
    if role in ("planning", "review"):
        return f"Hand {role} over to {winner.name} ({reason})."
    if role == LONG:
        session = "codex" if family == "openai" else winner.name
        if winner.name.startswith("claude-work"):
            session = "/cs"
        return f"Move the whole job to the {session} session with {winner.model.name} ({reason})."
    # Single-shot coding, writing and research: hand the unit over rather than the session.
    return f"Hand this {role} work to {winner.name} ({reason})."


def recommend(role: str, pools: dict[str, Pool], quota: dict[str, str], *, host: str,
              exclude_family: str = "", pin: str | None = None, sensitive: bool = False,
              host_only: bool = False) -> dict:
    """Keep the host's blend for comparison even when it cannot take the job."""
    pools = pools_for_host(pools, host)
    if pin and pin not in pools:
        raise ValueError(f"unknown pinned pool: {pin}")
    rows = roster.live_rows(role, pools, roster.current(preview=True))
    k = pace_coefficient(quota)
    pace = {}
    excluded = {}
    for pool in roster.role_pools(pools):
        arm = pool.name
        keys = eligibility.gate_keys(arm, pools)
        critical = [key for key in keys if quota.get(key) == "critical"]
        if pin and arm != pin:
            excluded[arm] = f"pinned to {pin}"
        elif pool_family(pool).casefold() == exclude_family.casefold():
            excluded[arm] = f"excluded family {exclude_family}"
        elif host_only and arm != host:
            excluded[arm] = "private or needs host context"
        elif sensitive and eligibility.is_remote(arm, pools, host):
            excluded[arm] = "sensitive data"
        elif critical:
            excluded[arm] = f"critical quota or cap on {', '.join(critical)}"
        elif arm != host and not pool.dispatch:
            excluded[arm] = "no dispatch command"
        elif not eligibility.pool_ready(pool):
            excluded[arm] = "prerequisite check failed"
        else:
            low = any(quota.get(key) == "low" for key in keys)
            pace[arm] = pace_key(eligibility.quota_keys(arm, pools), quota, k, low)

    eligible = eligibility.apply_backstop(list(pace), pools)
    excluded.update({arm: "paid backstop" for arm in pace if arm not in eligible})
    result = dict(role=role, host=host, excluded=excluded, arm=None, runner_up=None, handover=None)
    if not eligible:
        reasons = ", ".join(f"{arm} ({reason})" for arm, reason in excluded.items())
        return dict(result, why=f"No eligible arm for {role}. {reasons}")

    # Stable sorts keep pace strictly within equal roster priorities.
    eligible.sort(key=lambda arm: (pace[arm], arm))
    eligible.sort(key=lambda arm: roster.priority(rows[arm]), reverse=True)
    winner = eligible[0]

    def describe(arm: str) -> dict:
        row = rows[arm]
        pool = pools[arm]
        return dict(arm=arm, model=pool.model.name, family=pool_family(pool), blend=row["strength"])

    why = f"highest eligible {role} rank ({rows[winner]['why']})"
    if len(eligible) > 1:
        second = eligible[1]
        result["runner_up"] = describe(second)
        if roster.priority(rows[winner]) == roster.priority(rows[second]):
            why += ", " + ("quota pace broke the tie" if pace[winner] != pace[second] else "tied on pace")
    if pools[winner].cost == "paid":
        why += ", paid backstop"
    provider = eligibility.quota_provider(winner, pools)
    if provider and provider not in quota:
        why += f", {provider} quota unavailable"
    gap = round(rows[winner]["strength"] - rows[host]["strength"], 10)
    result.update(describe(winner), why=why, dispatch=_dispatch(winner, role, host, sensitive),
                  handover=_handover(role, pools[winner], pools[host], gap))
    return result


def display(result: dict, as_json: bool) -> int:
    def label(item: dict) -> str:
        return f"{item['arm']} ({item['model']}, {item['family']}, blend {item['blend']:.2f})"

    if as_json:
        print(json.dumps(result, allow_nan=False))
    elif result["arm"] is None:
        print(result["why"])
    else:
        print(f"{label(result)} — {result['why']}")
        print("Runner-up:", label(result["runner_up"]) if result["runner_up"] else "none")
        print("Dispatch:", result["dispatch"])
        if result["handover"]:
            print(result["handover"])
    return 3 if result["arm"] is None else 0
