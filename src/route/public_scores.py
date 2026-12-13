"""Read Modelcheck's local cache or its already aggregated role boards."""

from __future__ import annotations

import json
import math
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

LONG = "long-horizon agentic coding"
SINGLE = "single-shot coding"

# Modelcheck's roles.toml (2026-12-13). Its on-disk cache contains observations,
# unlike the 'roles' export. Keep this adapter independent of a sibling checkout.
WEIGHTS = {
    "planning": {"livebench-reasoning": 0.60, "livebench-planning": 0.40},
    LONG: {"livebench-long": 0.45, "arena-agent-code": 0.30, "swe-verified": 0.15, "terminal-bench": 0.10},
    SINGLE: {"arena-coding": 0.70, "aider-first": 0.30},
    "review": {"codereviewbench": 1.0},
    "writing": {"arena-writing": 1.0},
    "research": {"livebench-research": 0.70, "arena-search": 0.30},
}
ROLES = tuple(WEIGHTS)


@dataclass(frozen=True)
class Score:
    score: float
    evidence: float
    newest: str


Boards = dict[str, dict[str, Score]]


def scores_path() -> Path:
    return Path(os.environ.get("MODELCHECK_STATE", "~/.local/state/modelcheck")).expanduser() / "scores.json"


def _recency(published: date, today: date) -> float:
    """Full weight through day 60, then linear decay to 25% on day 240."""
    age = (today - published).days
    return 1 - 0.75 * min(1, max(0, (age - 60) / (240 - 60)))


def _aggregate(rows: list[dict], today: date) -> Boards:
    """Match Modelcheck's best setting, min-max normalization and age discount."""
    best = defaultdict(dict)
    for row in rows:
        model = row["model"]
        if model is None:
            continue
        value = row["value"]
        if type(value) not in (float, int) or not math.isfinite(value):
            raise ValueError
        board = best[row["benchmark"]]
        result = (value, date.fromisoformat(row["published"]))
        if model not in board or result > board[model]:
            board[model] = result

    result = {}
    for role, weights in WEIGHTS.items():
        parts = defaultdict(list)
        for benchmark, weight in weights.items():
            board = best.get(benchmark)
            if not board:
                continue
            low, high = min(board.values())[0], max(board.values())[0]
            for model, (value, published) in board.items():
                normalized = 50 if high == low else round(100 * (value - low) / (high - low), 2)
                parts[model].append((normalized, weight * _recency(published, today), published))
        result[role] = {}
        for model, entries in parts.items():
            evidence = math.fsum(w for _, w, _ in entries)
            total = math.fsum(v * w for v, w, _ in entries)
            newest = max(day for _, _, day in entries)
            # Modelcheck gives a neutral score of 50 half a board's weight.
            result[role][model] = Score(round((total + 25) / (evidence + 0.5), 2), evidence, newest.isoformat())
    return result


def read_scores(*, today: date | None = None) -> Boards:
    path = scores_path()
    today = today or datetime.now(timezone.utc).date()
    try:
        data = json.loads(path.read_bytes())
        if "roles" in data:
            boards = {
                role: {r["model"]: Score(r["score"], r["evidence"], r["newest"])
                       for r in data["roles"].get(role, [])}
                for role in ROLES
            }
        else:
            if not isinstance(data["scores"], list):
                raise ValueError
            boards = _aggregate(data["scores"], today)
        for board in boards.values():
            for model, item in board.items():
                if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@+\[\]-]{0,255}", model)
                        or type(item.score) not in (float, int) or not 0 <= item.score <= 100
                        or type(item.evidence) not in (float, int) or not 0 <= item.evidence <= 1):
                    raise ValueError
                newest = date.fromisoformat(item.newest)
                if "roles" in data:
                    # Exports expose only the newest date. Always discount the
                    # original evidence on disk, never yesterday's adjusted value.
                    board[model] = Score(item.score, item.evidence * _recency(newest, today), item.newest)
        return boards
    except FileNotFoundError:
        return {role: {} for role in ROLES}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"cannot read Modelcheck scores from {path}") from exc
