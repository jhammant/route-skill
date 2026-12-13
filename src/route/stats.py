"""Local stats: record every decision from the first run, report it.

Per decision: context cell, eligible arms, chosen arm, why (veto / prior /
posterior), outcome events, wall-clock, tokens, escalations. NEVER task
text — the log is counts and enum values only, so it can feed federation
without leaking content.

Local runs also record throughput: (model, quant, context_length, hardware)
-> tok/s, items/s, load seconds, peak GB.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .router import Router, parse_cell
from .storage import atomic_write, evidence_write, recover, state_dir, state_lock


@dataclass
class Decision:
    cell: str
    shape: str
    tier: str
    eligible: list[str]
    chosen: str
    why: str  # "veto:<name>" | "prior" | "posterior"
    ts: float = field(default_factory=time.time)
    outcome_events: list[str] = field(default_factory=list)
    wall_clock_s: float | None = None
    tokens: int | None = None
    escalations: int = 0
    #: Per-unit accept/reject detail for a swarm dispatch. Counts only —
    #: the posterior sees one weighted observation, never this list.
    units: list[bool] | None = None
    #: Quota cost of the dispatch, from quotamax snapshots either side of it:
    #: {"provider", "before", "after", "delta"} with {limit_label: percent}.
    #: Percentages are coarse and shared with whatever else ran meanwhile,
    #: so a single delta is noisy; the per-arm mean in `stats --quota` is not.
    quota: dict | None = None
    decision_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    impression_recorded: bool = False
    final_score: float | None = None
    model: str = "unknown"
    effort: str = "default"
    source: str = "route"
    host: str | None = None
    parent_id: str | None = None
    swarm: str | None = None
    trial_weight: float = 0.0
    status: str = "pending"
    data_class: str = "open"
    no_quota: bool = False
    context: str = "brief"
    allow_network: bool = False
    horizon: str = "short"


PENDING_SECONDS = 7 * 24 * 60 * 60


@dataclass
class Throughput:
    model: str
    quant: str
    context_length: int
    hardware: str
    tok_s: float
    items_s: float = 0.0
    load_s: float = 0.0
    peak_gb: float = 0.0
    ts: float = field(default_factory=time.time)


def _append_jsonl(path: Path, record: dict) -> None:
    line = json.dumps(record, sort_keys=True).encode() + b"\n"
    with state_lock(path.parent):
        # Copy the existing bytes without parsing or reserializing the log.
        try:
            previous = path.read_bytes()
        except FileNotFoundError:
            previous = b""
        if previous and not previous.endswith(b"\n"):
            line = b"\n" + line
        atomic_write(path, previous + line)


def _read_jsonl(path: Path) -> list[dict]:
    try:
        lines = path.read_bytes().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                out.append(row)
        except ValueError:
            continue
    return out


class Stats:
    def __init__(self, directory: str | Path | None = None) -> None:
        base = Path(directory) if directory is not None else state_dir()
        self.decisions_path = base / "decisions.jsonl"
        self.throughput_path = base / "throughput.jsonl"

    def record_decision(self, decision: Decision) -> None:
        _append_jsonl(self.decisions_path, asdict(decision))

    def decision(self, decision_id: str) -> dict:
        for row in self.decisions():
            if row.get("decision_id") == decision_id:
                return row
        raise ValueError(f"unknown decision: {decision_id}")

    def record_outcome_events(self, events: list[str], *, decision_id: str | None = None) -> None:
        """Attach events to a specific decision, or the most recent for legacy callers."""
        self.annotate(decision_id, events=events)

    def annotate(self, decision_id: str | None, *, events: list[str] = (), **fields) -> None:
        with state_lock(self.decisions_path.parent):
            # Replace only the target line. Preserve pre-ID rows and even
            # unrelated malformed lines byte-for-byte for later recovery.
            try:
                log = self.decisions_path.read_bytes().decode("utf-8", errors="surrogateescape")
                lines = log.splitlines(keepends=True)
            except FileNotFoundError:
                lines = []
            for index in reversed(range(len(lines))):
                try:
                    row = json.loads(lines[index])
                except ValueError:
                    continue
                if not isinstance(row, dict) or decision_id is not None and row.get("decision_id") != decision_id:
                    continue
                row.update(fields)
                if events:
                    row["outcome_events"] = sorted(set(row.get("outcome_events", [])) | set(events))
                lines[index] = json.dumps(row, sort_keys=True) + "\n"
                evidence_write(self.decisions_path, "".join(lines))
                return
            if decision_id is not None:
                raise ValueError(f"unknown decision: {decision_id}")

    def annotate_last(self, **fields) -> None:
        """Set fields (wall clock, quota cost) on the most recent decision."""
        self.annotate(None, **fields)

    def record_throughput(self, sample: Throughput) -> None:
        _append_jsonl(self.throughput_path, asdict(sample))

    def decisions(self) -> list[dict]:
        recover(self.decisions_path.parent)
        rows = _read_jsonl(self.decisions_path)
        cutoff = time.time() - PENDING_SECONDS
        for row in rows:
            if row.get("status") == "pending" and row.get("ts", 0) < cutoff:
                row["status"] = "expired"
        return rows

    def throughput(self) -> list[dict]:
        return _read_jsonl(self.throughput_path)


def _prior_of(router: Router, shape: str, tier: str, arm: str) -> tuple[float, float]:
    a, b = router.priors.prior(shape, tier, arm)
    return float(a), float(b)


def _bench_obs(router: Router) -> dict[tuple[str, str, str], float]:
    """{(shape, tier, arm): benchmark observations} from the bench namespace."""
    from .benchmark import parse_bench_key  # local import: stats <-> benchmark

    totals: dict[tuple[str, str, str], float] = {}
    for key in router.storage.keys("bench:"):
        parsed = parse_bench_key(key)
        if parsed is None:
            continue
        shape, tier, event = parsed
        if event != "impression":
            continue
        for arm, count in router.storage.counts(key).items():
            arm, _, model = arm.partition("|")
            if not model or model != router.models.get(arm) or (key.rsplit(":", 1)[0], router.key(arm)) in router.storage.problems:
                continue
            slot = (shape, tier, arm)
            totals[slot] = totals.get(slot, 0.0) + count
    return totals


def report_cells(router: Router, *, history: bool = False) -> list[dict]:
    """Per-cell, per-arm: observations, success rate, prior vs posterior.

    Showing prior and posterior side by side is the transparency that makes
    an adaptive router trustworthy — you can see exactly when evidence took
    over from the rules. Real vs benchmark observations are reported in
    SEPARATE columns, so it is always visible how much of a cell's
    confidence is manufactured.
    """
    cells: dict[tuple[str, str], list[str]] = {}
    for key in router.storage.keys("route:"):
        parsed = parse_cell(key)
        if parsed is None:
            continue
        shape, tier = parsed
        cells.setdefault((shape, tier), [])
    bench = _bench_obs(router)
    rows = []
    for shape, tier in sorted(cells):
        posterior = router.posterior(shape, tier)
        observed = router.observed_counts(shape, tier)
        if history:
            for (arm, model), (wins, losses) in sorted(router.history(shape, tier).items()):
                if model and model == router.models.get(arm):
                    continue
                rows.append({"cell": f"{shape}:{tier}", "arm": arm, "model": model or "legacy",
                             "active": False, "obs": wins + losses, "rewards": wins,
                             "success_rate": round(wins / (wins + losses), 4) if model else None})
        blocked = router.storage.quarantined(f"route:{shape}:{tier}")
        quarantined = {arm for arm in router.models if router.key(arm) in blocked}
        for arm in sorted(posterior.keys() | quarantined):
            oa, ob = observed.get(arm, (0, 0))
            prior_a, prior_b = _prior_of(router, shape, tier, arm)
            distribution = None
            if arm in posterior:
                pa, pb = posterior[arm]
                distribution = f"Beta({pa:g},{pb:g})"
            rows.append({
                "cell": f"{shape}:{tier}",
                "arm": arm,
                "model": router.models.get(arm, "unknown"),
                "active": True,
                "quarantined": arm in quarantined,
                "obs": oa + ob,
                "real_obs": oa + ob,
                "bench_obs": bench.get((shape, tier, arm), 0),
                "success_rate": round(oa / (oa + ob), 4) if (oa + ob) else None,
                "prior": f"Beta({prior_a:g},{prior_b:g})",
                "posterior": distribution,
            })
    # An unresolved model has no counters. Count its decisions from the log
    # even if provider settings have since changed.
    skipped = Counter(
        (row["shape"], row["tier"], row["chosen"])
        for row in Stats(router.storage.path.parent).decisions()
        if row.get("model") == "unknown" and row.get("chosen") and row.get("shape") and row.get("tier")
    )
    for (shape, tier, arm), count in sorted(skipped.items()):
        rows.append({
            "cell": f"{shape}:{tier}", "arm": arm, "model": "unknown",
            "active": router.models.get(arm) == "unknown", "obs": 0, "real_obs": 0, "bench_obs": 0,
            "success_rate": None, "posterior": None, "decisions": count,
            "learning_skipped": "Unknown model at dispatch. Set the model in pools.toml or provider settings.",
        })
    return rows


def report_arm(router: Router, arm: str) -> list[dict]:
    """How one pool is doing, by shape."""
    return [r for r in report_cells(router) if r["arm"] == arm]


def report_throughput(stats: Stats) -> list[dict]:
    """Local model performance table."""
    keys = ("model", "quant", "context_length", "hardware", "tok_s", "items_s", "load_s", "peak_gb")
    return [{k: row.get(k) for k in keys} for row in stats.throughput()]


def report_quota(stats: Stats) -> list[dict]:
    """Per arm: what dispatches cost in quota, and what came back.

    Only decisions that actually dispatched (an outcome event or a quota
    record) count; a plan-only run or a `stay` is not a dispatch.
    """
    per_arm: dict[str, dict] = {}
    for row in stats.decisions():
        events = set(row.get("outcome_events") or [])
        quota = row.get("quota")
        if not events and not quota:
            continue
        arm = row.get("chosen", "?")
        agg = per_arm.setdefault(arm, {
            "arm": arm, "dispatches": 0, "completed": 0, "accepted": 0, "failed": 0,
            "decided": 0, "quota_costed": 0, "costed_accepts": 0, "quota_delta_total": {}, "wall_clock_s_total": 0.0, "wall_clock_n": 0,
        })
        agg["dispatches"] += 1
        failed = row.get("status") == "failed" or row.get("abandoned", False)
        if "status" not in row:
            failed = "failed" in events and "accepted" not in events
        accepted = "accepted" in events and not failed and row.get("status") not in ("capped", "infrastructure")
        agg["completed"] += "completed" in events
        agg["accepted"] += accepted
        agg["failed"] += bool(failed)
        agg["decided"] += bool(accepted or failed)
        if quota and isinstance(quota.get("delta"), dict):
            agg["quota_costed"] += 1
            agg["costed_accepts"] += accepted
            for label, pct in quota["delta"].items():
                agg["quota_delta_total"][label] = agg["quota_delta_total"].get(label, 0.0) + float(pct)
        if isinstance(row.get("wall_clock_s"), (int, float)):
            agg["wall_clock_s_total"] += float(row["wall_clock_s"])
            agg["wall_clock_n"] += 1
    rows = []
    for agg in sorted(per_arm.values(), key=lambda a: a["arm"]):
        n = agg["quota_costed"]
        rows.append({
            "arm": agg["arm"],
            "dispatches": agg["dispatches"],
            "completed": agg["completed"],
            "accepted": agg["accepted"],
            "failed": agg["failed"],
            "accept_rate": round(agg["accepted"] / agg["decided"], 2) if agg["decided"] else None,
            "quota_costed": n,
            "quota_pct_total": {k: round(v, 1) for k, v in agg["quota_delta_total"].items()},
            "quota_pct_per_dispatch": {k: round(v / n, 2) for k, v in agg["quota_delta_total"].items()} if n else {},
            "quota_pct_per_accept": {
                k: round(v / agg["costed_accepts"], 2) for k, v in agg["quota_delta_total"].items()
            } if agg["costed_accepts"] else {},
            "wall_clock_s_mean": round(agg["wall_clock_s_total"] / agg["wall_clock_n"], 1) if agg["wall_clock_n"] else None,
        })
    return rows
