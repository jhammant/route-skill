from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

from route import ultra
from route.outcomes import settle
from route.router import Router, cell_name
from route.stats import Decision, Stats


def test_regrading_preserves_aggregate_weight():
    # Arrange two successful units sharing one real trial.
    stats, router = Stats(), Router()
    shape, tier, arm = "coding:test", "hard", "codex"
    rows = {}
    for key in ("a", "b"):
        unit = Decision(cell_name(shape, tier), shape, tier, [arm], arm, "swarm",
                        model=router.models[arm], swarm="run")
        stats.record_decision(unit)
        settle(router, stats, unit.decision_id, "verified", score=1.0, share=0.5, within_swarm="run")
        rows[key] = {"decision_id": unit.decision_id}
    run = SimpleNamespace(id="run", progress={"units": {k: {"state": "conflict"} for k in rows}},
                          lock=RLock(), save=Mock())
    assert router.observed_counts(shape, tier)[arm] == (1.0, 0.0)

    # Act
    ultra._settle(run, rows)

    # Assert
    assert router.observed_counts(shape, tier)[arm] == (0.0, 1.0)
    assert all(row["trial_weight"] == 0.5 for row in stats.decisions())
