"""Thompson sampling per shape and tier, with separate evidence for each model.

The storage format includes the prior Beta(a, b) as a-1 successes in
a+b-2 trials. Only settled evidence contributes beyond these seeds.
"""

from __future__ import annotations

from importlib import resources
import random
from pathlib import Path
from typing import Iterable

from .pools import load_pools
from .storage import JsonStorage, config_dir, evidence_key
from .shapes import SHAPES
from .complexity import TIERS

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

REWARD_EVENT = "accepted"
IMPRESSION_EVENT = "impression"
SEED_EVENT = "seed"


class Priors:
    """The static rule table: favoured pools per shape, prior strengths."""

    def __init__(self, data: dict) -> None:
        self.schema = int(data.get("schema", 1))
        self.favoured = tuple(data.get("favoured", (8, 2)))
        self.unfavoured = tuple(data.get("unfavoured", (2, 8)))
        # A rule is either a list of favoured arms (all Beta(favoured)) or a
        # table of explicit per-arm priors: {codex = [8, 2], claude = [5, 5]}
        # — for cells where one arm should lead and another stay the clear
        # fallback rather than dropping to Beta(unfavoured).
        self.rules: dict[str, tuple[str, ...]] = {}
        self.explicit: dict[str, dict[str, tuple[float, float]]] = {}
        self.aliases: dict[str, str] = {}
        for key, rule in (data.get("rules") or {}).items():
            key = str(key)
            if isinstance(rule, dict):
                self.explicit[key] = {
                    str(arm): (float(ab[0]), float(ab[1])) for arm, ab in rule.items()
                }
                self.rules[key] = tuple(self.explicit[key])
            else:
                self.rules[key] = tuple(rule)

    def _key(self, shape: str, tier: str | None) -> str | None:
        """The rule key that governs a cell: ``shape:tier`` beats ``shape``."""
        if tier is not None and f"{shape}:{tier}" in self.rules:
            return f"{shape}:{tier}"
        return shape if shape in self.rules else None

    def favoured_arms(self, shape: str, tier: str | None = None) -> tuple[str, ...]:
        """Favoured arms for a cell: a ``shape:tier`` rule beats the shape rule."""
        key = self._key(shape, tier)
        return self.rules[key] if key else ()

    def prior(self, shape: str, tier: str | None, arm: str) -> tuple[float, float]:
        """Beta(a, b) an arm starts from in a cell."""
        named = self._rule_prior(shape, tier, arm)
        if named is not None:
            return named
        # One hop only: an alias borrows what the rules say about another arm,
        # never that arm's own alias, so a cycle in pools.toml cannot loop.
        like = self.aliases.get(arm)
        borrowed = self._rule_prior(shape, tier, like) if like else None
        return borrowed if borrowed is not None else tuple(self.unfavoured)

    def _rule_prior(self, shape: str, tier: str | None, arm: str) -> tuple[float, float] | None:
        key = self._key(shape, tier)
        if key and arm in self.explicit.get(key, {}):
            return self.explicit[key][arm]
        if arm in self.favoured_arms(shape, tier):
            return tuple(self.favoured)
        return None

    def with_aliases(self, aliases: dict[str, str]) -> "Priors":
        """Arms the rules don't name take another arm's priors (pools.toml ``prior_like``)."""
        self.aliases = {arm: like for arm, like in aliases.items() if like and like != arm}
        return self


def load_priors(path: str | Path | None = None) -> Priors:
    """Shipped rule table, optionally replaced by ~/.config/route/priors.toml."""
    if path is None:
        override = config_dir() / "priors.toml"
        path = override if override.is_file() else None
    if path is not None:
        return Priors(tomllib.loads(Path(path).read_text(encoding="utf-8")))
    text = resources.files("route").joinpath("data/priors.toml").read_text(encoding="utf-8")
    return Priors(tomllib.loads(text))


def cell_name(shape: str, tier: str) -> str:
    return f"route:{shape}:{tier}"


def parse_cell(key: str) -> tuple[str, str] | None:
    """'route:coding:refactor:hard[:event]' -> ('coding:refactor', 'hard')."""
    if not key.startswith("route:"):
        return None
    rest = key[len("route:"):]
    for shape in SHAPES:
        if rest.startswith(f"{shape}:"):
            tier = rest[len(shape) + 1:].split(":", 1)[0]
            if tier in TIERS:
                return shape, tier
    return None


class Router:
    """One Thompson-sampling bandit per context cell, priors from the rules."""

    def __init__(
        self,
        storage: JsonStorage | None = None,
        priors: Priors | None = None,
        *,
        community: dict[str, dict[str, tuple[float, float]]] | None = None,
        models: dict[str, str] | None = None,
        rng=None,
    ) -> None:
        self.storage = storage if storage is not None else JsonStorage()
        self.priors = priors if priors is not None else load_priors()
        # Discounted community/team counts, used as extra prior strength:
        # {cell: {arm: (alpha, beta)}}. Local observations grow past it.
        self.community = community or {}
        self.models = models if models is not None else {
            arm: pool.model.ident() for arm, pool in load_pools().items()
        }
        self._rng = rng if rng is not None else random.Random()

    # -- bandit construction ----------------------------------------------

    def key(self, arm: str) -> str:
        return evidence_key(arm, self.models.get(arm, "unknown"))

    def available(self, shape: str, tier: str, arms: Iterable[str]) -> list[str]:
        """Quarantine applies only to this cell and the current model."""
        cell = cell_name(shape, tier)
        blocked = self.storage.quarantined(cell)
        candidates = list(arms)
        usable = [arm for arm in candidates if self.key(arm) not in blocked]
        if candidates and not usable:
            names = ", ".join(candidates)
            raise ValueError(f"{cell} has no usable arm ({names} quarantined). Run route repair.")
        return usable

    def _known(self, arm: str) -> bool:
        return self.models.get(arm) not in (None, "", "unknown")

    def _seed_prior_counts(self, shape: str, cell: str, arm: str) -> tuple[float, float]:
        """(impressions, rewards) to seed so the effective prior is right.

        The sampler adds alpha=beta=1 on top of raw counts, so to land on the
        rule table's Beta(a, b) we seed a-1 rewards in a-1 + b-1 impressions.
        Community and benchmark-seed counts add prior strength on top of the
        rule seed; they may be fractional (already discounted), so the seed
        counts stay fractional too.
        """
        parsed = parse_cell(cell)
        tier = parsed[1] if parsed else None
        a, b = self.priors.prior(shape, tier, arm)
        # Community counts are keyed by federation context ("{shape}:{tier}"),
        # without the "route:" storage prefix.
        context = cell.split(":", 1)[1] if cell.startswith("route:") else cell
        extra_a, extra_b = self.community.get(context, {}).get(arm, (0.0, 0.0))
        rewards = a - 1 + extra_a
        impressions = a - 1 + b - 1 + extra_a + extra_b
        return impressions, rewards

    def _ensure_seeded(self, shape: str, cell: str, arms: Iterable[str]) -> None:
        with self.storage.transaction():
            seeds = self.storage.counts(f"{cell}:seed")
            for arm in set(arms):
                key = self.key(arm)
                if not self._known(arm) or key in seeds or (cell, key) in self.storage.problems:
                    continue
                imps, rewards = self._seed_prior_counts(shape, cell, arm)
                self.storage.incr(f"{cell}:impression", key, imps)
                self.storage.incr(f"{cell}:accepted", key, rewards)
                self.storage.incr(f"{cell}:seed", key, imps)
                self.storage.incr(f"{cell}:seed", f"{key}:rewards", rewards)

    def reseed(self, arms_for_shape: dict[str, Iterable[str]], *, apply: bool = True) -> list[dict]:
        with self.storage.transaction():
            return self._reseed(arms_for_shape, apply=apply)

    def _reseed(
        self, arms_for_shape: dict[str, Iterable[str]], *, apply: bool = True
    ) -> list[dict]:
        """Re-derive every live cell's seed pseudo-counts from the current rules.

        Seeding happens once per cell, so a cell touched under an older rule
        table keeps that table's priors forever — a new rule never reaches
        the cells you actually use. This moves each arm's seed to what the
        current table says, as a delta on the impression/reward counts, so
        real observations are untouched (``observed_counts`` is identical
        before and after). Arms the shape now accepts but that were never
        seeded in the cell are seeded fresh. Returns one record per change.
        """
        changes: list[dict] = []
        for key in self.storage.keys("route:"):
            if not key.endswith(f":{SEED_EVENT}"):
                continue
            cell = key[: -len(SEED_EVENT) - 1]
            parsed = parse_cell(cell)
            if parsed is None:
                continue
            shape, tier = parsed
            seeds = self.storage.counts(key)
            arms = {a for a in self.models if self.key(a) in seeds}
            arms |= set(arms_for_shape.get(shape, ()))
            for arm in sorted(arms):
                slot = self.key(arm)
                if not self._known(arm) or (cell, slot) in self.storage.problems:
                    continue
                old_imps = seeds.get(slot, 0.0)
                old_rewards = seeds.get(f"{slot}:rewards", 0.0)
                new_imps, new_rewards = self._seed_prior_counts(shape, cell, arm)
                if (old_imps, old_rewards) == (new_imps, new_rewards):
                    continue
                changes.append({
                    "cell": f"{shape}:{tier}", "arm": arm,
                    "from": f"Beta({old_rewards + 1:g},{old_imps - old_rewards + 1:g})",
                    "to": f"Beta({new_rewards + 1:g},{new_imps - new_rewards + 1:g})",
                })
                if not apply:
                    continue
                self.storage.incr(f"{cell}:{IMPRESSION_EVENT}", slot, new_imps - old_imps)
                self.storage.incr(f"{cell}:{REWARD_EVENT}", slot, new_rewards - old_rewards)
                self.storage.incr(key, slot, new_imps - old_imps)
                self.storage.incr(key, f"{slot}:rewards", new_rewards - old_rewards)
        return changes

    # -- selection and rewards ---------------------------------------------

    def select(
        self,
        shape: str,
        tier: str,
        eligible: Iterable[str],
        *,
        record_impression: bool = True,
        prefer: Iterable[str] | None = None,
        neighbours: list[dict] | None = None,
        quota_adjustment: dict[str, float] | None = None,
        surplus_bonus: dict[str, float] | None = None,
        model_ranks: dict[str, float] | dict[str, tuple] | None = None,
        prefer_strength: bool = False,
    ) -> str:
        # Check eligibility and read the distribution from the same locked state.
        with self.storage.transaction():
            eligible = self.available(shape, tier, eligible)
            if not eligible:
                raise ValueError("selection needs at least one eligible arm")
            if prefer:
                # Sensitive tasks prefer local arms when any survive the gates.
                preferred = set(prefer)
                eligible = [a for a in eligible if a in preferred] or eligible
            self._ensure_seeded(shape, cell_name(shape, tier), eligible)
            posterior = self.posterior(shape, tier)
        # Keep the old keyword as an alias for one release. The new name wins
        # if both are supplied; adjustments are now signed.
        adjustments = quota_adjustment if quota_adjustment is not None else surplus_bonus or {}
        for arm in eligible:
            if not self._known(arm):
                posterior[arm] = self.priors.prior(shape, tier, arm)
        for neighbour in neighbours or []:
            arm = neighbour["arm"]
            if arm not in eligible or not self._known(arm):
                continue
            weight = 0.5 * neighbour["similarity"] * neighbour.get("weight", 1)
            score = neighbour["score"]
            a, b = posterior[arm]
            posterior[arm] = (a + weight * score, b + weight * (1 - score))

        # Thompson sampling chooses the winning distribution. Independent draws almost
        # never tie, even for identical posteriors. Pace can switch only between peers
        # with that same evidence and model rank, never across a quality difference.
        draws = {arm: self._rng.betavariate(*posterior[arm]) for arm in eligible}
        winner = max(eligible, key=draws.get)
        ranks = model_ranks or {}
        if prefer_strength:
            # Keep the winning cell distribution. Among identical distributions
            # the role roster decides quality before quota can break a tie.
            equivalent = [arm for arm in eligible if posterior[arm] == posterior[winner]]
            winner = max(equivalent, key=lambda arm: ranks[arm])
        peers = (arm for arm in eligible if posterior[arm] == posterior[winner]
                 and ranks.get(arm) == ranks.get(winner))
        return max(peers, key=lambda arm: (adjustments.get(arm, 0.0), draws[arm]))

    def adjust(self, shape: str, tier: str, arm: str, trials: float, rewards: float) -> None:
        """Apply one settlement's change in trial mass and earned credit together."""
        if not self._known(arm):
            return
        cell, key = cell_name(shape, tier), self.key(arm)
        with self.storage.transaction():
            self._ensure_seeded(shape, cell, [arm])
            if (cell, key) in self.storage.problems:
                raise ValueError(f"{cell} {key} is quarantined. Run route repair before settling.")
            self.storage.incr(f"{cell}:impression", key, trials)
            self.storage.incr(f"{cell}:accepted", key, rewards)
            if not self._valid_delta(cell, key):
                raise ValueError(f"settlement would create impossible counts for {cell} {key}")

    def _valid_delta(self, cell: str, key: str) -> bool:
        seeds = self.storage.counts(f"{cell}:seed")
        n = self.storage.counts(f"{cell}:impression")[key] - seeds[key]
        w = self.storage.counts(f"{cell}:accepted")[key] - seeds[f"{key}:rewards"]
        return n >= -1e-9 and -1e-9 <= w <= n + 1e-9

    def reward(self, shape: str, tier: str, arm: str, event: str = REWARD_EVENT, by: float = 1) -> None:
        """Low-level callers supply a standalone settled score or an audit event."""
        if event == REWARD_EVENT:
            if not 0 <= by <= 1:
                raise ValueError("reward must be between 0 and 1")
            self.adjust(shape, tier, arm, 1, by)
        elif self._known(arm):
            self.storage.incr(f"{cell_name(shape, tier)}:{event}", self.key(arm), by)

    def record_impression(self, shape: str, tier: str, arm: str, by: float = 1) -> None:
        """A selection has no quality evidence until settlement."""
        self.observe(shape, tier, arm, [arm])

    def observe(self, shape: str, tier: str, arm: str, arms: Iterable[str]) -> None:
        """Seed pinned dispatches too. Pending work lives in the decision log."""
        with self.storage.transaction():
            self.available(shape, tier, [arm])
            self._ensure_seeded(shape, cell_name(shape, tier), set(arms) | {arm})

    def _counts(self, shape: str, tier: str, *, observed: bool, history: bool = False) -> dict:
        cell = cell_name(shape, tier)
        snapshot = self.storage.snapshot()
        seeds = snapshot.counts(f"{cell}:seed")
        impressions = snapshot.counts(f"{cell}:impression")
        rewards = snapshot.counts(f"{cell}:accepted")
        out = {}
        for key in impressions.keys() | rewards.keys():
            arm, _, model = key.partition("|")
            if not history and key != self.key(arm):
                continue
            if (cell, key) in snapshot.problems or model == "unknown":
                continue
            n, w = impressions.get(key, 0), rewards.get(key, 0)
            if observed:
                n -= seeds.get(key, 0)
                w -= seeds.get(f"{key}:rewards", 0)
                if n <= 1e-9:
                    continue
                # Roundoff only. Impossible observations were quarantined on load.
                w = min(n, max(0, w))
                counts = (w, n - w)
            else:
                counts = (w + 1, n - w + 1)
            out[(arm, model) if history else arm] = counts
        return out

    def posterior(self, shape: str, tier: str) -> dict[str, tuple[float, float]]:
        return self._counts(shape, tier, observed=False)

    def observed_counts(self, shape: str, tier: str) -> dict[str, tuple[float, float]]:
        """Settled successes and failures, excluding all seeds and other models."""
        return self._counts(shape, tier, observed=True)

    def history(self, shape: str, tier: str) -> dict[tuple[str, str], tuple[float, float]]:
        """Include retired identities. An empty model means unversioned legacy data."""
        return self._counts(shape, tier, observed=True, history=True)
