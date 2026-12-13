"""One evidence-based order per role. Never change an arm's model pin."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

from .pools import Pool, load_pools, name_rank
from .public_scores import LONG, ROLES, SINGLE, Boards, Score, read_scores, scores_path
from .router import Router, parse_cell
from .stats import Stats
from .storage import atomic_write, config_dir, state_dir, state_lock

LOCAL_WEIGHT = 20
AUTO_AFTER = 48 * 60 * 60
MIN_EVIDENCE = 0.5
MIN_TRIALS = 20
# Keep tiers 0 and 1 below Ultra's strength-50 admission threshold.
FALLBACK_STRENGTH = (40, 45, 55, 60)
ROSTER_VERSION = 3

ALIASES = {
    "fable": "claude-fable-5-2",
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "kimi-k3.1-pro": "k3.1-pro",
    "kimi-k3": "k3",
}


def role_for(shape: str, tier: str, horizon: str = "short") -> str | None:
    if shape in ("coding:implement", "coding:refactor", "coding:debug", "coding:test"):
        return LONG if tier in ("hard", "open-ended") or horizon == "long" else SINGLE
    return {"orchestration": "planning", "coding:review": "review",
            "writing": "writing", "research": "research"}.get(shape)


def catalogue_id(pool: Pool) -> str:
    name = pool.model.name.lower().removeprefix("kimi-code/")
    if name == "deepseek" and pool.model.version == "v4-pro+flash":
        return "deepseek-v4-pro"  # flash only runs batch shapes
    return ALIASES.get(name, name)


def _outcomes(router: Router) -> dict:
    """Aggregate real trial mass, including partial grades, without counting a log row twice."""
    totals = defaultdict(lambda: [0.0, 0.0])
    # The bandit keys omit horizon. Split out long tasks whose explicit tier
    # bypassed the usual hard floor, using the final settled share in the log.
    long = defaultdict(lambda: [0.0, 0.0])
    for row in Stats(router.storage.path.parent).decisions():
        if row.get("horizon") != "long" and "+long-horizon" not in (row.get("why") or ""):
            continue
        arm, weight, score = row.get("chosen"), row.get("trial_weight"), row.get("final_score")
        if not weight or score is None or row.get("model") != router.models.get(arm):
            continue
        split = long[row["shape"], row["tier"], arm, row["model"]]
        split[0] += score * weight
        split[1] += (1 - score) * weight

    cells = {parse_cell(key) for key in router.storage.keys("route:")}
    for shape, tier in sorted(cells - {None}):
        role = role_for(shape, tier)
        if not role:
            continue
        # Retain the bandit's full identity through the horizon split and the
        # final join. Unversioned legacy counts cannot identify today's model.
        for (arm, model), (wins, losses) in router.history(shape, tier).items():
            if not model or model != router.models.get(arm):
                continue
            if role == SINGLE:
                long_wins, long_losses = long[shape, tier, arm, model]
                long_wins, long_losses = min(wins, long_wins), min(losses, long_losses)
                totals[LONG, arm, model][0] += long_wins
                totals[LONG, arm, model][1] += long_wins + long_losses
                wins, losses = wins - long_wins, losses - long_losses
            totals[role, arm, model][0] += wins
            totals[role, arm, model][1] += wins + losses
    return totals


def _rank(strength: float) -> float:
    # Preserve Ultra's integer anchors, including its rank-2 admission floor
    # at neutral. Fractional ranks keep distinct strengths ahead of pacing.
    return strength / 25 if strength < 50 else 1 + strength / 50


def _shrink(score: float, evidence: float) -> float:
    return 50 + (score - 50) * evidence


def _infer(scores: list[Score]) -> Score | None:
    """Use only this model's measured public roles, never local results or other estimates."""
    if not scores:
        return None
    total = math.fsum(s.evidence for s in scores)
    mean = math.fsum(_shrink(s.score, s.evidence) * s.evidence for s in scores) / total
    return Score(mean, total / (2 * len(scores)), max(s.newest for s in scores))


def _entry(pool: Pool, public: Score | None, inferred: Score | None, wins: float, n: float) -> dict:
    # Subtracting fractional seeds and swarm shares can leave e.g. 19.999999999999996
    # trials. Keep roundoff out of both the approval boundary and rank ties.
    wins, n = round(wins, 10), round(n, 10)
    if public and not public.evidence:
        public = None
    if public:
        inferred = None
        why = "public"
    else:
        why = "inferred from other roles" if inferred else "fallback"
    estimate = public or inferred
    prior = (_shrink(estimate.score, estimate.evidence) if estimate
             else FALLBACK_STRENGTH[name_rank(pool)])
    strength = round((LOCAL_WEIGHT * prior + 100 * wins) / (LOCAL_WEIGHT + n), 10)
    rank = _rank(strength)
    if n:
        why += " + outcomes"
    if pool.rank is not None:
        rank = pool.rank
        why = f"manual rank {rank} ({why})"
    return dict(arm=pool.name, model=pool.model.ident(), catalogue=catalogue_id(pool),
                strength=strength, rank=rank, manual=pool.rank,
                public=public.score if public else None, inferred=inferred.score if inferred else None,
                evidence=estimate.evidence if estimate else 0, newest=estimate.newest if estimate else None,
                success_rate=wins / n if n else None, n=n, why=why)


class Priority(NamedTuple):
    """One ordering for display, proposal comparison, routing and escalation."""
    rank: float
    above_manual_zero: bool
    direct: bool
    inferred: bool = False


def priority(row: dict) -> Priority:
    manual = row.get("manual")
    if manual is not None:
        # An explicit zero stays below even an unmeasured model.
        return Priority(manual, manual != 0, True)
    direct = row["public"] is not None or row["n"] > 0
    return Priority(row["rank"], True, direct, not direct and row.get("inferred") is not None)


def role_pools(pools: dict[str, Pool]) -> list[Pool]:
    """Planning and review can use coding arms. Batch-only arms cannot take role jobs."""
    return [p for p in pools.values() if not p.shapes or any(not s.startswith("batch:") for s in p.shapes)]


def build(pools: dict[str, Pool], boards: Boards) -> dict:
    router = Router(models={arm: pool.model.ident() for arm, pool in pools.items()})
    counts = _outcomes(router)
    roles = {role: [] for role in ROLES}
    for pool in sorted(role_pools(pools), key=lambda p: p.name):
        model = catalogue_id(pool)
        # The estimate is only used where this role contributes no evidence.
        inferred = _infer([b[model] for b in boards.values() if model in b and b[model].evidence])
        for role in ROLES:
            trials = counts[role, pool.name, pool.model.ident()]
            roles[role].append(_entry(pool, boards[role].get(model), inferred, *trials))
    for rows in roles.values():
        rows.sort(key=priority, reverse=True)
    return roles


def _release(model: str):
    """Compare numeric releases within a product line, preserving size and variant."""
    match = re.fullmatch(r"([a-z-]+)(\d+(?:\.\d+)*)(.*)", model.rsplit("/", 1)[-1])
    if not match:
        return None
    prefix, version, variant = match.groups()
    if prefix.startswith("claude-") and re.fullmatch(r"-\d+", variant):
        version, variant = version + variant, ""
    return (prefix, variant), tuple(map(int, re.split(r"[.-]", version)))


def candidates(pools: dict[str, Pool], boards: Boards) -> list[dict]:
    suggestions = []
    for arm, pool in pools.items():
        current = catalogue_id(pool)
        release = _release(current)
        if not release:
            continue
        for role, board in boards.items():
            if current not in board:
                continue
            for model, item in board.items():
                newer = _release(model)
                if (not newer or newer[0] != release[0] or newer[1] <= release[1]
                        or not item.evidence or item.score <= board[current].score):
                    continue
                rank = 1 + sum(other.score > item.score for other in board.values())
                suggestions.append(dict(arm=arm, current=current, model=model, role=role, rank=rank,
                                        score=item.score, evidence=item.evidence, newest=item.newest))
    return suggestions


def _positions(rows: list[dict]) -> dict:
    """Positions include ties: splitting a pair changes which arms pace can switch."""
    positions = {}
    for _, peers in groupby(rows, key=priority):
        arms = [row["arm"] for row in peers]
        positions.update(dict.fromkeys(arms, (len(positions), len(arms))))
    return positions


def _moves(active: dict, roles: dict) -> dict:
    moves = {}
    for role, rows in roles.items():
        before, after = _positions(active.get(role, [])), _positions(rows)
        moved = sorted(arm for arm in before.keys() | after.keys() if before.get(arm) != after.get(arm))
        if moved:
            moves[role] = moved
    return moves


def _propose(state: dict, roles: dict, now: float) -> None:
    moves = _moves(state["active"], roles)
    old = state["proposal"]
    if not moves:
        state["proposal"] = None
        if not state["held"]:
            state["active"] = roles
        return

    solid = True
    for role, arms in moves.items():
        rows = {r["arm"]: r for r in roles[role]}
        for arm in arms:
            row = rows.get(arm)
            if not row or (row["evidence"] < MIN_EVIDENCE and row["n"] < MIN_TRIALS):
                solid = False

    # The same order must spend a full window continuously backed by solid
    # evidence. A refresh within that window must not extend it.
    proposed_at = now
    if old and old["solid"] == solid and not _moves(old["roles"], roles) and all(
        [r["model"] for r in old["roles"][role]] == [r["model"] for r in roles[role]] for role in moves
    ):
        proposed_at = old["proposed_at"]
    state["proposal"] = dict(roles=roles, moves=moves, proposed_at=proposed_at, solid=solid)


def _due(state: dict, now: float) -> bool:
    proposal = state["proposal"]
    return bool(proposal and proposal["solid"] and not state["held"]
                and now >= proposal["proposed_at"] + AUTO_AFTER)


def _read() -> dict | None:
    path = state_dir() / "roster.json"
    try:
        state = json.loads(path.read_bytes())
        if (type(state["held"]) is not bool or "inputs" not in state
                or not isinstance(state["active"], dict) or set(state["active"]) != set(ROLES)
                or "proposal" not in state or "candidates" not in state):
            raise ValueError
        return state
    except FileNotFoundError:
        return None
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid roster in {path}") from exc


def _inputs() -> list:
    # An installed roster learns on use. A normal selection need only stat
    # these files, even when many parallel workers are picking their arms.
    stamps = [ROSTER_VERSION, datetime.now(timezone.utc).date().isoformat()]
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    for path in (scores_path(), state_dir() / "bandits.json", config_dir() / "pools.toml",
                 home / ".claude/settings.json", home / ".kimi-code/config.toml", codex / "config.toml"):
        try:
            st = path.stat()
            stamps.append([st.st_ino, st.st_mtime_ns, st.st_size])
        except FileNotFoundError:
            stamps.append(None)
    return stamps


def update(action: str) -> dict:
    """Serialize refresh, approval and lazy activation in one atomic file."""
    directory = state_dir()
    with state_lock(directory):
        state = _read()
        now = time.time()
        if action in ("hold", "apply"):
            if not state:
                raise ValueError("run route roster refresh first")
            if action == "hold":
                state["held"] = True
            else:
                if state["proposal"]:
                    state["active"] = state["proposal"]["roles"]
                    state["proposal"] = None
                elif state["held"]:
                    state["inputs"] = []  # Recheck scores that changed without reordering during the hold.
                state["held"] = False
        else:
            inputs = _inputs()
            if action == "auto" and state and inputs == state["inputs"] and not _due(state, now):
                return state
            pools, boards = load_pools(), read_scores()
            roles = build(pools, boards)
            if not state:
                state = dict(active=roles, held=False, proposal=None)
            else:
                _propose(state, roles, now)
                if _due(state, now):
                    state["active"] = roles
                    state["proposal"] = None
            state.update(inputs=inputs, candidates=candidates(pools, boards))
        atomic_write(directory / "roster.json", json.dumps(state, allow_nan=False) + "\n")
        return state


def current(*, preview: bool = False) -> dict | None:
    state = _read()
    if state and not preview:
        try:
            if _due(state, time.time()) or state["inputs"] != _inputs():
                return update("auto")
        except (ValueError, OSError) as exc:
            print(f"route: keeping the active roster after a refresh error ({exc})", file=sys.stderr)
    return state


def _live_row(pool: Pool, row: dict | None) -> dict:
    """A pending or held snapshot may still contain a retired model's results."""
    # Recalculate pure fallbacks too. A pending proposal from an older
    # version must not leave a stale tier above Ultra's admission floor.
    if not row or pool.model.ident() != row["model"] or not (row["evidence"] or row["n"]):
        return _entry(pool, None, None, 0, 0)
    if pool.rank != row.get("manual"):
        public = Score(row["public"], row["evidence"], row["newest"]) if row["public"] is not None else None
        inferred = (Score(row["inferred"], row["evidence"], row["newest"])
                    if row.get("inferred") is not None else None)
        return _entry(pool, public, inferred, (row["success_rate"] or 0) * row["n"], row["n"])
    return row


def live_rows(role: str, pools: dict[str, Pool], state: dict | None) -> dict[str, dict]:
    """Match active evidence to today's model pins, falling back for new models."""
    rows = {row["arm"]: row for row in state["active"].get(role, [])} if state else {}
    return {arm: _live_row(pool, rows.get(arm)) for arm, pool in pools.items()}


def active_ranks(role: str | None, pools: dict[str, Pool], *, preview: bool = False) -> dict[str, Priority]:
    """Only return live matches. A new model must never inherit the old one's record."""
    if not role:
        return {}
    try:
        state = current(preview=preview)
        if not state:
            return {}
        return {arm: priority(row) for arm, row in live_rows(role, pools, state).items()}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        print(f"route: using fallback ranks ({exc})", file=sys.stderr)
        return {}


def _summary(state: dict) -> str:
    proposal = state["proposal"]
    if not proposal:
        return "Current roster held until route roster apply." if state["held"] else "Roster active."
    changes = []
    for role, arms in proposal["moves"].items():
        before = _positions(state["active"][role])
        after = _positions(proposal["roles"][role])
        start = len(changes)
        for arm in arms:
            if arm not in before:
                changes.append(f"{arm} joins {role}")
            elif arm not in after:
                changes.append(f"{arm} leaves {role}")
            elif after[arm][0] < before[arm][0]:
                changes.append(f"{arm} rises to #{after[arm][0] + 1} for {role}")
        if len(changes) == start:
            # A tie can split without any arm moving up.
            for arm in arms:
                if after[arm][0] > before[arm][0]:
                    changes.append(f"{arm} drops to #{after[arm][0] + 1} for {role}")
    if state["held"]:
        when = "The current roster is held until you run route roster apply."
    elif not proposal["solid"]:
        when = "Evidence is thin. Run route roster apply to accept the change."
    else:
        at = datetime.fromtimestamp(proposal["proposed_at"] + AUTO_AFTER, timezone.utc)
        when = f"Activates on the first use from {at:%Y-%m-%d %H:%M} UTC unless you run route roster hold."
    return f"Route proposes a new order. {'. '.join(changes)}. {when}"


def _table(roles: dict) -> str:
    """Share a line only for tied arms with identical evidence."""
    fields = ("rank", "strength", "public", "inferred", "evidence", "newest", "success_rate", "n", "why")
    lines = []
    for role, rows in roles.items():
        lines.append(("", role, "", "", "", ""))
        positions = _positions(rows)
        for _, group in groupby(rows, key=lambda r: tuple(r.get(f) for f in fields)):
            row, *others = group
            arms = ", ".join(r["arm"] for r in [row, *others])
            place = positions[row["arm"]][0] + 1
            strength = f"{row['strength']:.2f}" if row["strength"] is not None else "—"
            score = row["public"] if row["public"] is not None else row.get("inferred")
            public = f"{score:.2f} ({row['evidence']:.2f}, {row['newest']})" if score is not None else "—"
            rate = f"{row['success_rate']:.1%}" if row["n"] else "—"
            lines.append((str(place), arms, strength, public, f"{rate} ({row['n']:g})", row["why"]))
    width = max(len(line[1]) for line in lines)
    header = ("#", "Arm", "Blend", "Score (evidence, newest)", "Outcomes (n)", "Why")
    return "\n".join(f"{place:>2}  {arms:<{width}}  {strength:>6}  {public:<25}  {rate:>12}  {why}"
                     if place else f"\n{arms}" for place, arms, strength, public, rate, why in [header, *lines])


def command(action: str | None, as_json: bool) -> int:
    state = update(action) if action else current()
    if state:
        summary = _summary(state)
        pools = load_pools()
        roles = {}
        for role, rows in state["active"].items():
            live = [_live_row(pools[r["arm"]], r) for r in rows if r["arm"] in pools]
            roles[role] = sorted(live, key=priority, reverse=True)
    else:
        summary = "Preview. Run route roster refresh to activate."
        roles = build(load_pools(), read_scores())
        state = dict(held=False, proposal=None, candidates=[])
    if as_json:
        print(json.dumps(dict(roles=roles, summary=summary, held=state["held"],
                              proposal=state["proposal"], candidates=state["candidates"]), allow_nan=False))
        return 0
    print(summary)
    if action == "refresh":
        for c in state["candidates"]:
            print(f"{c['model']} would rank #{c['rank']} for {c['role']}. Pin it in pools.toml on the {c['arm']} arm.")
    if not action:
        print(_table(roles))
    return 0
