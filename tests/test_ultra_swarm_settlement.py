from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

from route import swarm_dispatch, ultra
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


def test_deferred_grades_keep_original_model_and_retry_shares():
    # Arrange a failed attempt, its replacement, a peer on the first model,
    # and an attempt on another version of that model under the same arm.
    stats, router = Stats(), Router()
    shape, tier = "coding:test", "hard"
    model = router.models["kimi"]
    assignments, attempts = [], {}
    for name, arm, version, rc in [
        ("first", "kimi", model, 1), ("peer", "kimi", model, 0),
        ("old", "kimi", "retired-model", 0), ("timeout", "kimi", model, 124),
        ("retry", "codex", router.models["codex"], 0),
    ]:
        decision = Decision(cell_name(shape, tier), shape, tier, [arm], arm, "swarm",
                            model=version, swarm="run", decision_id=name,
                            parent_id="first" if name == "retry" else None)
        stats.record_decision(decision)
        assignments.append(SimpleNamespace(ctx=SimpleNamespace(decision=decision)))
        attempts[name] = dict(decision_id=name, agent_rc=rc, check_rc=0, accepted=rc == 0, wall_clock_s=1)
    swarm_dispatch._settle(assignments, list(attempts.values()), "run", defer_acceptance=True)
    assert router.observed_counts(shape, tier) == {"kimi": (0.0, 0.5)}
    assert stats.decision("peer")["trial_weight"] == 0
    attempts["retry"]["previous_attempt"] = attempts.pop("first")
    units = {k: {"state": "failed" if k == "timeout" else "merged"} for k in attempts}
    run = SimpleNamespace(id="run", lock=RLock(), save=Mock(),
                          progress={"units": units, "integration": {"goal_check_passed": True}})

    # Act
    ultra._settle(run, attempts)

    # Assert
    assert router.history(shape, tier) == {
        ("kimi", model): (0.5, 0.5),
        ("kimi", "retired-model"): (1.0, 0.0),
        ("codex", router.models["codex"]): (1.0, 0.0),
    }
    timeout = stats.decision("timeout")
    assert timeout["status"] == "infrastructure" and timeout["outcome_events"] == ["infrastructure"]
    assert not timeout["impression_recorded"] and timeout["final_score"] is None
    assert units["timeout"]["settled"] is False
