"""The quotamax probe is cached so a slow rescan can't strip quota awareness."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from route import eligibility
from route.cli import main
from route.router import Router
from route.swarm import arm_capacity
from route.ultra_select import candidates, surplus_adjustment
from tests.conftest import MeanRNG


@pytest.mark.parametrize("headroom,advised,expected", [
    ("abundant", 8, 8), ("comfortable", 4, 4), ("constrained", 2, 2), ("critical", 1, 0),
    ("comfortable", 3, 3), ("comfortable", True, 8), ("constrained", -1, 1),
])
def test_cached_parallelism_is_scoped_to_the_advising_account(monkeypatch, pools, headroom, advised, expected):
    # Arrange
    agent = {"ok": True, "headroom": headroom, "advice": {"parallelism": advised},
             "backstop": {"available": False}}
    pools["claude"] = replace(pools["claude"], parallel_limit=12)
    monkeypatch.setattr(eligibility, "_run_json", lambda cmd, timeout: agent if cmd[1] == "agent" else [])
    eligibility.fetch_quota()
    monkeypatch.setattr(eligibility, "_run_json", lambda *args: pytest.fail("missed cache"))

    # Act
    quota = eligibility.fetch_quota()

    # Assert
    assert arm_capacity(12, "claude", pools, quota) == expected
    assert arm_capacity(1, "claude", pools, quota) == min(1, expected)
    assert arm_capacity(12, "kimi", pools, quota) == 8
    pools["claude"] = replace(pools["claude"], parallel_limit=2)
    assert arm_capacity(12, "claude", pools, quota) == min(2, expected)


def test_work_account_advice_and_its_scoped_pace_follow_the_live_account(monkeypatch, pools):
    # Arrange
    agent = {"ok": True, "headroom": "comfortable", "advice": {"parallelism": 4},
             "pace": [{"pool": "claude", "posture": "spend", "deltaPts": -17},
                      {"pool": "claude:Fable", "posture": "hold", "deltaPts": 12},
                      {"pool": "codex", "posture": "steady", "deltaPts": 1}],
             "backstop": {"available": False}}
    monkeypatch.setenv("CLAUDE_WORK_ACCOUNT", "1")
    monkeypatch.setattr(eligibility, "_run_json", lambda cmd, timeout: agent if cmd[1] == "agent" else [])
    pools["fable"] = replace(pools["claude"], quota_provider="claude-work", quota_scope="Fable")

    # Act
    quota = eligibility.fetch_quota()

    # Assert
    assert quota.parallelism == {"claude-work": 4}
    assert set(quota.pace) == {"claude-work", "claude-work:Fable", "codex"}
    assert surplus_adjustment("fable", pools, quota) < 0 < surplus_adjustment("claude", pools, quota)


@pytest.mark.parametrize("claude,codex,expected", [
    (("hold", 12), ("burn", -1), "codex"),
    (("spend", -8), ("hold", 20), "claude"),
    (("steady", 0), ("spend", -5), "codex"),
    (("spend", -10.1), ("spend", -10), "claude"),
    (("hold", 20), ("steady", 1), "codex"),
    (("priority", -20), ("steady", 0), "codex"),
])
def test_route_and_ultra_follow_the_same_pace_over_conflicting_projections(
        monkeypatch, pools, capsys, claude, codex, expected):
    # Arrange a weekly projection favouring the other arm.
    agent = {"ok": True, "headroom": "comfortable", "backstop": {"available": False},
             "weekly": {"percentUsed": 75 if expected == "claude" else 0, "resetsInMinutes": 4320},
             "pace": [{"pool": key, "posture": posture, "deltaPts": delta}
                      for key, (posture, delta) in (("claude", claude), ("codex", codex))]}
    providers = [{"id": "codex", "ok": True, "limits": [
        {"label": "weekly", "percent": 81 if expected == "codex" else 0, "resetsInMinutes": 4320}]}]
    monkeypatch.setattr(eligibility, "_run_json", lambda cmd, timeout: agent if cmd[1] == "agent" else providers)
    monkeypatch.setattr("route.cli._build_router", lambda: Router(rng=MeanRNG()))

    # Act
    assert main(["--host", "claude", "--plan-only", "--no-llm", "--shape", "coding:implement",
                 "--tier", "moderate", "build a parser"]) == 0
    plan = json.JSONDecoder().raw_decode(capsys.readouterr().out)[0]
    cached = eligibility.fetch_quota()

    # Assert
    assert plan["chosen"] == candidates(pools, cached)[0] == expected
    for arm in ("claude", "codex"):
        assert plan["quota_adjustment"][arm] == surplus_adjustment(arm, pools, cached)


def test_invalid_and_expired_pace_fall_back_per_pool_and_credit_is_neutral(monkeypatch, pools):
    # Arrange
    agent = {"ok": True, "headroom": "comfortable", "backstop": {"available": True},
             "weekly": {"percentUsed": 0, "resetsInMinutes": 4320},
             "pace": [None, {"pool": "claude", "posture": "hold", "deltaPts": 20,
                             "resetsAt": "2000-01-01T00:00:00Z"},
                      {"pool": "claude", "posture": "hold", "deltaPts": "20"},
                      {"pool": "codex", "posture": "burn", "deltaPts": -2},
                      {"pool": "deepseek", "posture": "credit"}]}
    monkeypatch.setattr(eligibility, "_run_json", lambda cmd, timeout: agent if cmd[1] == "agent" else [])

    # Act
    quota = eligibility.fetch_quota()

    # Assert
    assert set(quota.pace) == {"codex", "deepseek"}
    assert surplus_adjustment("claude", pools, quota) == 0.15
    assert surplus_adjustment("codex", pools, quota) > 0
    assert surplus_adjustment("deepseek", pools, quota) == 0


def test_successful_quota_probe_is_cached(monkeypatch):
    # Arrange
    calls = []

    def fake_run_json(cmd, timeout):
        calls.append(cmd)
        return {"headroom": "constrained"} if cmd[1] == "agent" else {}

    monkeypatch.setattr(eligibility, "_run_json", fake_run_json)

    # Act
    eligibility.fetch_quota()
    eligibility.fetch_quota()

    # Assert: one probe pair, then served from the cache.
    assert len(calls) == 2


def test_failed_probe_is_not_cached(monkeypatch):
    # Arrange
    calls = []

    def fake_run_json(cmd, timeout):
        calls.append(cmd)
        return None

    monkeypatch.setattr(eligibility, "_run_json", fake_run_json)

    # Act
    eligibility.fetch_quota()
    eligibility.fetch_quota()

    # Assert: a timeout is retried next time rather than cached as "no data".
    assert len(calls) == 4


def test_cached_codex_host_plan_preserves_pressure_and_refreshes_quota_gates(monkeypatch, capsys):
    # Arrange: a fresh snapshot favours idle Codex; at cache expiry it is critical.
    clock = [1000.0]
    calls = []

    def fake_run_json(cmd, timeout):
        calls.append((cmd, timeout))
        if cmd[1] == "agent":
            return {"ok": True, "headroom": "constrained",
                    "weekly": {"percentUsed": 28, "resetsInMinutes": 6.3 * 1440},
                    "backstop": {"available": True, "low": False}}
        return [{"id": "codex", "ok": True, "limits": [
            {"label": "weekly", "percent": 7 if clock[0] < 1300 else 96,
             "resetsInMinutes": 6.2 * 1440}]}]

    monkeypatch.setattr(eligibility.time, "time", lambda: clock[0])
    monkeypatch.setattr(eligibility, "_run_json", fake_run_json)
    monkeypatch.setattr("route.cli._build_router", lambda: Router(rng=MeanRNG()))
    monkeypatch.setattr("route.complexity._estimate_taskgauge", lambda text: "trivial")
    args = ["--host", "codex", "--plan-only", "--no-llm",
            "build the trial SMS notices feature with a signed redirect route"]

    # Act: reuse the payloads just before five minutes, then refresh at expiry.
    plans = []
    for now in (1000.0, 1299.0, 1300.0):
        clock[0] = now
        assert main(args) == 0
        plans.append(json.JSONDecoder().raw_decode(capsys.readouterr().out)[0])
        assert len(calls) == (2 if now < 1300 else 4)

    # Assert: cached weekly data drives signed adjustments without reviving paid arms.
    assert all(timeout == 15.0 for _, timeout in calls)
    for plan in plans:
        assert plan["host"] == "codex"
        assert plan["shape"] == "coding:implement" and plan["tier"] == "moderate"
        assert plan["shape_confidence"] == "high"
        assert plan["removed_by_cost"] == ["deepseek"]
        assert plan["quota_adjustment"] == plan["surplus_bonus"]
        assert plan["quota_adjustment"]["claude"] == pytest.approx(-0.075)
    for plan in plans[:2]:
        assert plan["chosen"] == "codex" and plan["why"] == "prior+surplus:codex"
        assert plan["quota_adjustment"]["codex"] == pytest.approx(0.0290625)
    assert plans[2]["removed_by_quota"] == ["codex"]
    assert "codex" not in plans[2]["quota_adjustment"]
    assert plans[2]["chosen"] == "claude" and plans[2]["why"] == "prior-pressure:claude"
