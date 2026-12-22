"""One evidence-based order per role. Never change an arm's model pin."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from typing import Iterable, NamedTuple

from .eligibility import fetch_quota, gate_keys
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
ROSTER_VERSION = 4


def role_for(shape: str, tier: str, horizon: str = "short") -> str | None:
    if shape in ("coding:implement", "coding:refactor", "coding:debug", "coding:test"):
        return LONG if tier in ("hard", "open-ended") or horizon == "long" else SINGLE
    return {"orchestration": "planning", "coding:review": "review",
            "writing": "writing", "research": "research"}.get(shape)


def _release(model: str):
    """Compare numeric releases within a product line, preserving size and variant."""
    match = re.fullmatch(r"([a-z-]+)(\d+(?:\.\d+)*)(.*)", model.rsplit("/", 1)[-1].removeprefix("kimi-"))
    if not match:
        return None
    prefix, version, variant = match.groups()
    if prefix.startswith("claude-") and re.fullmatch(r"-\d+", variant):
        version, variant = version + variant, ""
    return (prefix, variant), tuple(map(int, re.split(r"[.-]", version)))


def _newest(line: tuple, known: Iterable[str], *, before: tuple | None = None) -> str | None:
    """The newest known release in a product line, or the newest one before a given version."""
    releases = [(release[1], model) for model in known if (release := _release(model)) and release[0] == line]
    return max((r for r in releases if before is None or r[0] < before), default=(None, None))[1]


def _previous(model: str, known: Iterable[str]) -> str | None:
    release = _release(model)
    return _newest(release[0], known, before=release[1]) if release else None


def catalogue_id(pool: Pool, known: Iterable[str] = ()) -> str:
    """The name the public boards use. A bare tier such as "opus" is its newest known release."""
    name = pool.model.name.lower().removeprefix("kimi-code/")
    if name == "deepseek" and pool.model.version == "v4-pro+flash":
        return "deepseek-v4-pro"  # flash only runs batch shapes
    if name in known:
        return name
    if name.startswith("kimi-k"):
        return name.removeprefix("kimi-")
    return _newest((f"claude-{name}-", ""), known) or name


def _renamed(pool: Pool, name: str) -> Pool:
    return replace(pool, model=replace(pool.model, name=name))


def _releases(pools: dict[str, Pool], boards: Boards) -> dict[str, bool]:
    """Every known model, and whether it has public scores. A pinned release is known before it has any."""
    known = {}
    for board in boards.values():
        for model, item in board.items():
            known[model] = known.get(model, False) or item.evidence > 0
    for pool in pools.values():
        model = catalogue_id(pool, known)
        if _release(model):  # an unresolved bare tier is not a release
            known.setdefault(model, False)
    return known


def _outcomes(router: Router) -> dict:
    """Aggregate real trial mass, including partial grades, without counting a log row twice.

    Retired models stay under their own identity, so a new release can start from the previous one.
    """
    totals = defaultdict(lambda: [0.0, 0.0])
    # The bandit keys omit horizon. Split out long tasks whose explicit tier
    # bypassed the usual hard floor, using the final settled share in the log.
    long = defaultdict(lambda: [0.0, 0.0])
    for row in Stats(router.storage.path.parent).decisions():
        if row.get("horizon") != "long" and "+long-horizon" not in (row.get("why") or ""):
            continue
        arm, weight, score = row.get("chosen"), row.get("trial_weight"), row.get("final_score")
        if not weight or score is None or not row.get("model"):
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
            if not model:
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


def _entry(pool: Pool, model: str, public: Score | None, inferred: Score | None, wins: float, n: float,
           inherited: str | None = None, own: tuple | None = None) -> dict:
    # Subtracting fractional seeds and swarm shares can leave e.g. 19.999999999999996
    # trials. Keep roundoff out of both the approval boundary and rank ties.
    wins, n = round(wins, 10), round(n, 10)
    # A new release can also borrow trials. Its own results are kept apart from those.
    own = [round(value, 10) for value in own or (wins, n)]
    if public and not public.evidence:
        public = None
    if public:
        inferred = None
        why = "public"
    else:
        why = (f"inherited from {inherited}" if inherited
               else "inferred from other roles" if inferred else "fallback")
    estimate = public or inferred
    prior = (_shrink(estimate.score, estimate.evidence) if estimate
             else FALLBACK_STRENGTH[name_rank(pool)])
    strength = round((LOCAL_WEIGHT * prior + 100 * wins) / (LOCAL_WEIGHT + n), 10)
    rank = _rank(strength)
    if own[1]:
        why += " + outcomes"
    if pool.rank is not None:
        rank = pool.rank
        why = f"manual rank {rank} ({why})"
    return dict(arm=pool.name, model=pool.model.ident(), catalogue=model,
                strength=strength, rank=rank, manual=pool.rank,
                public=public.score if public else None, inferred=inferred.score if inferred else None,
                evidence=estimate.evidence if estimate else 0, newest=estimate.newest if estimate else None,
                success_rate=wins / n if n else None, n=n, inherited=inherited, own=own, why=why)


def _older(pool: Pool, model: str, previous: str) -> Pool:
    """The same arm and quantisation on an earlier release. A bare tier keeps its name."""
    return _renamed(pool, pool.model.name.lower().replace(model, previous))


def _borrow(pool: Pool, model: str, donor: dict) -> dict:
    """The row a new release starts from: the earlier release's, at half its evidence and trials."""
    score = donor["public"] if donor["public"] is not None else donor["inferred"]
    estimate = Score(score, donor["evidence"] / 2, donor["newest"]) if score is not None else None
    # Trials only carry over when nothing but the release changed.
    same = donor["model"] == _older(pool, model, donor["catalogue"]).model.ident() != pool.model.ident()
    n = donor["n"] / 2 if same else 0
    inherited = donor["catalogue"] if estimate or n else None  # The old release may have proved nothing here.
    return _entry(pool, model, None, estimate, (donor["success_rate"] or 0) * n, n, inherited, own=(0, 0))


def _begin(pool: Pool, start: dict, wins: float = 0, n: float = 0) -> dict:
    """Add an arm's own results to its starting row, in place of borrowed trials one for one.

    Dropping them all at the first grade would send a strong model straight back to neutral.
    """
    estimate = (Score(start["inferred"], start["evidence"], start["newest"])
                if start["inferred"] is not None else None)
    kept = max(0, start["n"] - n)
    inherited = start["inherited"] if estimate or kept else None
    return _entry(pool, start["catalogue"], None, estimate, wins + (start["success_rate"] or 0) * kept, n + kept,
                  inherited, own=(wins, n))


def _own(row: dict) -> list:
    """Wins and trials, without any borrowed ones."""
    return row.get("own") or [(row["success_rate"] or 0) * row["n"], row["n"]]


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
    direct = row["public"] is not None or _own(row)[1] > 0
    estimated = row.get("inferred") is not None or bool(row.get("inherited"))
    return Priority(row["rank"], True, direct, not direct and estimated)


def role_pools(pools: dict[str, Pool]) -> list[Pool]:
    """Planning and review can use coding arms. Batch-only arms cannot take role jobs."""
    return [p for p in pools.values() if not p.shapes or any(not s.startswith("batch:") for s in p.shapes)]


def build(pools: dict[str, Pool], boards: Boards, active: dict | None = None) -> tuple[dict, dict]:
    """Each role's order, and the row every arm starts from there until its own evidence is approved.

    Some identities are hashed. The active rows are then the only record of the release behind them.
    """
    router = Router(models={arm: pool.model.ident() for arm, pool in pools.items()})
    counts = _outcomes(router)
    releases = _releases(pools, boards)
    scored = {model for model, has_scores in releases.items() if has_scores}
    remembered = {(role, row["arm"]): {row["catalogue"], row.get("inherited")} - {None}
                  for role, rows in (active or {}).items() for row in rows}

    def tried(pool: Pool, model: str, role: str) -> set[str]:
        """Earlier releases this arm has results for. A bare tier's trials are already its own."""
        idents = {old for (r, arm, old), (_, n) in counts.items() if r == role and arm == pool.name and n}
        idents.discard(pool.model.ident())
        names = {catalogue_id(_renamed(pool, old.split("@")[0]), scored) for old in idents}
        names |= remembered.get((role, pool.name), set())
        return {name for name in names if _older(pool, model, name).model.ident() in idents}

    def start(pool: Pool, model: str, role: str) -> dict:
        previous = None if model in scored else _previous(model, scored | tried(pool, model, role))
        if not previous:
            return _entry(pool, model, None, None, 0, 0)
        return _borrow(pool, model, measured(_older(pool, model, previous), previous, role))

    def measured(pool: Pool, model: str, role: str) -> dict:
        wins, n = counts.get((role, pool.name, pool.model.ident()), (0, 0))
        if model not in scored:
            return _begin(pool, start(pool, model, role), wins, n)
        # The estimate is only used where this role contributes no evidence.
        inferred = _infer([b[model] for b in boards.values() if model in b and b[model].evidence])
        return _entry(pool, model, boards[role].get(model), inferred, wins, n)

    arms = [(pool, catalogue_id(pool, releases)) for pool in sorted(role_pools(pools), key=lambda p: p.name)]
    roles = {role: sorted((measured(*arm, role) for arm in arms), key=priority, reverse=True) for role in ROLES}
    starts = {role: {pool.name: start(pool, model, role) for pool, model in arms} for role in ROLES}
    return roles, starts


def candidates(pools: dict[str, Pool], boards: Boards) -> list[dict]:
    suggestions = []
    releases = _releases(pools, boards)
    for arm, pool in pools.items():
        current = catalogue_id(pool, releases)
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


def _proven(active: list[dict], rows: list[dict], pools: dict[str, Pool], starts: dict[str, dict]) -> bool:
    """Would the order stand if every thinly evidenced arm kept the score it is using now?

    Being passed by a better-proven arm is no reason for a thin one to hold it back.
    """
    now = {row["arm"]: row for row in active}

    def unproven(arm: str) -> dict:
        row = _live_row(pools[arm], now.get(arm), starts[arm])
        # A borrowed score follows the earlier release. Only the arm's own results need proof.
        return _begin(pools[arm], starts[arm], *_own(row)) if starts[arm]["inherited"] else row

    kept = [unproven(row["arm"]) if row["evidence"] < MIN_EVIDENCE and row["n"] < MIN_TRIALS else row
            for row in rows]
    return _positions(sorted(kept, key=priority, reverse=True)) == _positions(rows)


def _same_order(old: list[dict], rows: list[dict]) -> bool:
    return _positions(old) == _positions(rows) and [r["model"] for r in old] == [r["model"] for r in rows]


class _QuotaNeeded(Exception):
    """Probing quota is slow, so it must not happen while the state lock is held."""


def _propose(state: dict, roles: dict, starts: dict, pools: dict[str, Pool], quota: dict | None, now: float) -> None:
    """Judge each role on its own evidence, with its own approval window."""
    active, old = state["active"], state["proposal"]
    moves = _moves(active, roles)
    if not state["held"]:
        active.update({role: rows for role, rows in roles.items() if role not in moves})

    def agree(check, *orders: list[dict]) -> bool:
        # An arm that cannot be chosen now has no say. Quota is only read when one could matter.
        if check(*orders):
            return True
        if quota is None:
            raise _QuotaNeeded
        return check(*([row for row in rows if not any(quota.get(key) == "critical"
                                                       for key in gate_keys(row["arm"], pools))] for rows in orders))

    solid, proposed_at = {}, {}
    for role in moves:
        rows = roles[role]
        solid[role] = agree(lambda before, after: _proven(before, after, pools, starts[role]), active[role], rows)
        # The same order must spend a full window continuously backed by solid
        # evidence. A refresh within that window must not extend it.
        waiting = (old and role in old["moves"] and old["solid"][role] == solid[role]
                   and agree(_same_order, old["roles"][role], rows))
        proposed_at[role] = old["proposed_at"][role] if waiting else now
    state["proposal"] = dict(roles=roles, moves=moves, proposed_at=proposed_at, solid=solid) if moves else None


def _due(state: dict, now: float) -> list[str]:
    proposal = state["proposal"]
    if not proposal or state["held"]:
        return []
    return [role for role in proposal["moves"]
            if proposal["solid"][role] and now >= proposal["proposed_at"][role] + AUTO_AFTER]


def _activate(state: dict, due: list[str]) -> None:
    proposal = state["proposal"]
    for role in due:
        state["active"][role] = proposal["roles"][role]
        for part in ("moves", "proposed_at", "solid"):
            del proposal[part][role]
    if proposal and not proposal["moves"]:
        state["proposal"] = None


def _read() -> dict | None:
    path = state_dir() / "roster.json"
    try:
        state = json.loads(path.read_bytes())
        if (type(state["held"]) is not bool or "inputs" not in state
                or not isinstance(state["active"], dict) or set(state["active"]) != set(ROLES)
                or "proposal" not in state or "candidates" not in state):
            raise ValueError
        proposal = state["proposal"]
        if proposal and type(proposal["solid"]) is bool:
            # Version 3 judged every role together. Each one starts from that shared verdict and clock.
            for part in ("solid", "proposed_at"):
                proposal[part] = dict.fromkeys(proposal["moves"], proposal[part])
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


def update(action: str, *, probe: bool = True) -> dict | None:
    """Serialize refresh, approval and lazy activation in one atomic file.

    Without ``probe``, a refresh that needs quota changes nothing and returns
    None. Guessing would restart a role's clock.
    """
    try:
        return _update(action, None)
    except _QuotaNeeded:
        if not probe:
            return None
        return _update(action, fetch_quota())


def _update(action: str, quota: dict | None) -> dict:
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
            roles, starts = build(pools, boards, state and state["active"])
            if not state:
                state = dict(active=roles, held=False, proposal=None)
            else:
                _propose(state, roles, starts, pools, quota, now)
                _activate(state, _due(state, now))
            state.update(inputs=inputs, starts=starts, candidates=candidates(pools, boards))
        atomic_write(directory / "roster.json", json.dumps(state, allow_nan=False) + "\n")
        return state


def current(*, preview: bool = False, probe: bool = True) -> dict | None:
    state = _read()
    if state and not preview:
        try:
            if _due(state, time.time()) or state["inputs"] != _inputs():
                return update("auto", probe=probe) or state
        except (ValueError, OSError) as exc:
            print(f"route: keeping the active roster after a refresh error ({exc})", file=sys.stderr)
    return state


def _starts(state: dict) -> dict:
    """Starting rows for today's pins and scores, even when this command must not save a refresh."""
    saved = state.get("starts", {})
    if state["inputs"] == _inputs():
        return saved
    try:
        return build(load_pools(), read_scores(), state["active"])[1]
    except (ValueError, OSError):
        return saved


def _live_row(pool: Pool, row: dict | None, start: dict | None) -> dict:
    """The approved row, or the arm's starting row once the approved one describes another release."""
    ident = pool.model.ident()
    if start and start["model"] != ident:
        start = None
    fresh = start or _entry(pool, catalogue_id(pool), None, None, 0, 0)
    # Recalculate pure fallbacks too. A pending proposal from an older
    # version must not leave a stale tier above Ultra's admission floor.
    if not row or not (row["evidence"] or row["n"]) or row["model"] != ident:
        return _begin(pool, fresh)
    # The pin can stay the same while a bare tier moves to a new release, or while
    # a release gets scores of its own. Neither may keep a borrowed or retired score.
    moved = start and row["catalogue"] != start["catalogue"]
    ended = start and row.get("inherited") and row["inherited"] != start["inherited"]
    if moved or ended:
        return _begin(pool, fresh, *_own(row))
    if pool.rank != row.get("manual"):
        public = Score(row["public"], row["evidence"], row["newest"]) if row["public"] is not None else None
        inferred = (Score(row["inferred"], row["evidence"], row["newest"])
                    if row.get("inferred") is not None else None)
        return _entry(pool, row["catalogue"], public, inferred, (row["success_rate"] or 0) * row["n"], row["n"],
                      row.get("inherited"), _own(row))
    return row


def live_rows(role: str, pools: dict[str, Pool], state: dict | None) -> dict[str, dict]:
    """Match active evidence to today's models. Any other arm uses its starting row until approval."""
    rows = {row["arm"]: row for row in state["active"].get(role, [])} if state else {}
    starts = _starts(state).get(role, {}) if state else {}
    return {arm: _live_row(pool, rows.get(arm), starts.get(arm)) for arm, pool in pools.items()}


def active_ranks(role: str | None, pools: dict[str, Pool], *, preview: bool = False,
                 probe: bool = True) -> dict[str, Priority]:
    """Only return live matches. Only a later release in the same line may inherit the old record."""
    if not role:
        return {}
    try:
        state = current(preview=preview, probe=probe)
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
        when = ["The current roster is held until you run route roster apply."]
    else:
        when, dates = [], defaultdict(list)
        for role, solid in proposal["solid"].items():
            dates[proposal["proposed_at"][role] + AUTO_AFTER if solid else math.inf].append(role)
        for at, roles in sorted(dates.items()):
            names = ", ".join(roles)
            if at == math.inf:
                when.append(f"Evidence is thin for {names}. Run route roster apply to accept every change now.")
            else:
                day = datetime.fromtimestamp(at, timezone.utc)
                when.append(f"From {day:%Y-%m-%d %H:%M} UTC the first use activates {names}, "
                            "unless you run route roster hold.")
    return f"Route proposes a new order. {'. '.join(changes)}. {' '.join(when)}"


def _outcome_text(row: dict) -> str:
    return f"{row['success_rate']:.1%} ({row['n']:g})" if row["n"] else "— (0)"


def _table(roles: dict, proposed: dict) -> str:
    """Share a line only for tied arms with identical evidence."""
    fields = ("rank", "strength", "public", "inferred", "evidence", "newest", "success_rate", "n", "why", "pending")
    lines = []
    for role, rows in roles.items():
        lines.append(("", role, "", "", "", ""))
        positions = _positions(rows)
        pending = {row["arm"]: _outcome_text(row) for row in proposed.get(role, [])}
        rows = [dict(row, pending=pending.get(row["arm"], _outcome_text(row))) for row in rows]
        for _, group in groupby(rows, key=lambda r: tuple(r.get(f) for f in fields)):
            row, *others = group
            arms = ", ".join(r["arm"] for r in [row, *others])
            place = positions[row["arm"]][0] + 1
            strength = f"{row['strength']:.2f}" if row["strength"] is not None else "—"
            score = row["public"] if row["public"] is not None else row.get("inferred")
            public = f"{score:.2f} ({row['evidence']:.2f}, {row['newest']})" if score is not None else "—"
            outcomes = _outcome_text(row)
            if row["pending"] != outcomes:
                outcomes += f" → {row['pending']}"
            lines.append((str(place), arms, strength, public, outcomes, row["why"]))
    header = ("#", "Arm", "Blend", "Score (evidence, newest)", "Outcomes (n) → pending", "Why")
    width, wide = (max(len(line[i]) for line in [header, *lines]) for i in (1, 4))
    return "\n".join(f"{place:>2}  {arms:<{width}}  {strength:>6}  {public:<25}  {outcomes:<{wide}}  {why}"
                     if place else f"\n{arms}" for place, arms, strength, public, outcomes, why in [header, *lines])


def command(action: str | None, as_json: bool) -> int:
    state = update(action) if action else current()
    if state:
        summary = _summary(state)
        pools = load_pools()
        starts = _starts(state)
        roles = {}
        for role, rows in state["active"].items():
            begin = starts.get(role, {})
            live = [_live_row(pools[r["arm"]], r, begin.get(r["arm"])) for r in rows if r["arm"] in pools]
            roles[role] = sorted(live, key=priority, reverse=True)
    else:
        summary = "Preview. Run route roster refresh to activate."
        roles, _ = build(load_pools(), read_scores())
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
        print(_table(roles, state["proposal"]["roles"] if state["proposal"] else {}))
    return 0
