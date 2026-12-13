"""Real CLI dispatch against local stand-ins, never provider commands."""

import json
import shlex
import sys
from dataclasses import replace

import pytest

from route import caps, cli
from route.memory import TaskMemory
from route.pools import load_pools
from route.router import Router
from route.stats import Stats
from route.storage import config_dir

TASK = "build parser"
SHAPE, TIER = "coding:implement", "moderate"
FLAGS = ["--host", "claude", "--shape", SHAPE, "--tier", TIER, "--no-llm", "--no-quota"]


@pytest.fixture
def delegates(monkeypatch):
    pools = load_pools()
    models = {arm: replace(pools[arm], requires_subcommand="", health_url="")
              for arm in ("claude", "local-agent", "kimi", "codex")}
    monkeypatch.setattr(cli, "load_pools", lambda: models)
    monkeypatch.setattr(Router, "select", lambda *args, **kwargs: "local-agent")
    return models


@pytest.mark.parametrize("second_rc", [0, 1])
def test_actual_delegates_retry_once_and_keep_each_grade(tmp_path, delegates, second_rc):
    # Arrange a weaker local job and a custom strength ranking.
    runs = tmp_path / "runs"
    helper = tmp_path / "fake.py"
    helper.write_text("import sys\nfrom pathlib import Path\n"
                      f"assert sys.argv[3] == {TASK!r}\n"
                      f"with Path({str(runs)!r}).open('a') as log: print(sys.argv[1], file=log)\n"
                      "sys.exit(int(sys.argv[2]))\n")
    for arm, strength, rc in (("local-agent", 1, 1), ("kimi", 4, 0), ("codex", 3, second_rc)):
        template = f'"{sys.executable}" "{helper}" {arm} {rc} {{task}}'
        delegates[arm] = replace(delegates[arm], strength=strength, dispatch=template)

    # Act
    code = cli.main_auto([*FLAGS, TASK])

    # Assert
    assert code == second_rc
    assert runs.read_text().splitlines() == ["local-agent", "codex"]
    parent, child = Stats().decisions()
    assert parent["retry_id"] == child["decision_id"] and child["parent_id"] == parent["decision_id"]
    assert parent["final_score"] == 0 and child["exit_code"] == second_rc
    assert child["model"] == delegates["codex"].model.ident() and child["effort"] == "default"
    assert parent["escalations"] == child["escalations"] == 1
    assert TASK not in json.dumps(Stats().decisions() + TaskMemory().rows())
    counts = cli._build_router().observed_counts(SHAPE, TIER)
    assert counts["local-agent"] == (0, 1)
    assert counts.get("codex") == ((0, 1) if second_rc else None)


def test_delayed_abandonment_requires_original_brief_and_reserves_only_one_retry(monkeypatch, delegates):
    # Arrange
    calls = []
    monkeypatch.setattr(cli, "_dispatch", lambda cmd, text, **kw: calls.append((kw["target"], text)) or 0)
    cli.main_auto([*FLAGS, TASK])
    decision = Stats().decisions()[0]["decision_id"]
    grade = ["settle", "--decision", decision, "--abandoned"]

    # Act
    assert cli.main([*grade, "--retry-task", "unrelated"]) == 2
    assert Stats().decision(decision)["final_score"] is None
    assert cli.main(grade) == 0
    for _ in range(2):
        assert cli.main([*grade, "--retry-task", TASK]) == 0

    # Assert
    assert calls == [("local-agent", TASK), ("kimi", TASK)]
    assert Stats().decision(decision)["final_score"] == 0
    assert len(Stats().decisions()) == 2
    assert Router().observed_counts(SHAPE, TIER) == {"local-agent": (0, 1)}


@pytest.mark.parametrize("restriction", ["--sensitive", "--private", "pin", "quota", "new-path"])
def test_retry_never_widens_privacy_pin_or_quota(monkeypatch, delegates, restriction):
    # Arrange
    calls = []

    def fail(cmd, text, **kw):
        calls.append(kw["target"])
        if restriction == "new-path":
            config_dir().mkdir()
            (config_dir() / "sensitive.toml").write_text('paths = ["/protected/*"]\n')
        return 1

    monkeypatch.setattr(cli, "_dispatch", fail)
    flags = FLAGS.copy()
    if restriction == "pin":
        flags.extend(["--pool", "local-agent"])
    elif restriction == "quota":
        flags.remove("--no-quota")
        monkeypatch.setattr(cli, "fetch_usage", lambda: {})
        monkeypatch.setattr(cli, "fetch_quota", lambda: {"kimi": "critical"} if calls else {})
    elif restriction.startswith("--"):
        flags.append(restriction)

    # Act
    cli.main_auto([*flags, TASK + " /protected/work"])

    # Assert
    if restriction == "--private":
        assert calls == []
    elif restriction == "quota":
        assert calls == ["local-agent", "codex"]
    else:
        assert calls == ["local-agent"]
        if restriction == "pin":
            assert len(Stats().decisions()) == 1
        else:
            assert Stats().decisions()[-1]["chosen"] == "claude"


@pytest.mark.parametrize("rc", [124, 126, 127, 130, -9])
def test_infrastructure_errors_have_no_quality_evidence(monkeypatch, delegates, rc):
    # Arrange
    monkeypatch.setattr(cli, "_dispatch", lambda *a, **kw: rc)

    # Act
    cli.main_auto([*FLAGS, "--pool", "kimi", TASK])

    # Assert
    assert Stats().decisions()[0]["status"] == "infrastructure"
    assert Router().observed_counts(SHAPE, TIER) == {}
    assert TaskMemory().neighbours(TASK, SHAPE, ["kimi"]) == []


@pytest.mark.parametrize("logged,tracked", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("exit_code,diagnostics", [(0, False), (1, False), (1, True)])
def test_quota_refusal_is_neutral_on_every_dispatch_path(
        delegates, tmp_path, monkeypatch, capsys, logged, tracked, exit_code, diagnostics):
    # Arrange a refusal followed by more than 64 KiB on the same channel, still
    # within the detector's last 12 nonblank lines.
    message = "Rate limit reached for gpt-6-astra. Please try again in 20s."
    script = ("import sys\n"
              f"if {exit_code}: print('x' * 100000, flush=True)\n"
              f"print({message!r}, file=sys.stderr)\n"
              f"if {diagnostics}: print('diagnostic ' + 'x' * 100000 + '\\n' * 500, file=sys.stderr)\n"
              f"sys.exit({exit_code})")
    command = shlex.join([sys.executable, "-c", script])
    delegates["codex"] = replace(delegates["codex"], dispatch=command)
    dispatch = cli._dispatch
    pids = []
    log = tmp_path / "dispatch.log" if logged else None
    monkeypatch.setattr(cli, "_dispatch", lambda *args, **kwargs: dispatch(
        *args, **kwargs, log=log, on_start=pids.append if tracked else None))

    # Act
    rc = cli.main_auto([*FLAGS, "--pool", "codex", TASK])

    # Assert
    assert rc == 75 and len(pids) == int(tracked)
    [decision] = Stats().decisions()
    assert decision["status"] == "capped" and decision["outcome_events"] == ["capped"]
    assert decision["exit_code"] == 75 and decision["trial_weight"] == 0 and decision["final_score"] is None
    [record] = caps.active_caps()
    assert record["arm"] == "codex" and record["source"] == "dispatch"
    assert message in (log.read_text() if logged else capsys.readouterr().err)
    assert Router().observed_counts(SHAPE, TIER) == {}
    assert TaskMemory().neighbours(TASK, SHAPE, ["codex"]) == []


def test_abandoned_during_dispatch_automatically_retries_original_brief(monkeypatch, delegates):
    # Arrange
    calls = []

    def dispatch(cmd, text, **kw):
        calls.append(kw["target"])
        if len(calls) == 1:
            decision = Stats().decisions()[0]["decision_id"]
            cli.main(["settle", "--decision", decision, "--abandoned"])
        return 0

    monkeypatch.setattr(cli, "_dispatch", dispatch)

    # Act
    assert cli.main_auto([*FLAGS, TASK]) == 0

    # Assert
    assert calls == ["local-agent", "kimi"]
    assert Router().observed_counts(SHAPE, TIER) == {"local-agent": (0, 1)}


def test_retry_skips_newly_quarantined_next_arm(monkeypatch, delegates):
    # Arrange
    calls = []

    def dispatch(cmd, text, **kw):
        calls.append(kw["target"])
        if len(calls) == 1:
            router = Router()
            router.storage.incr(f"route:{SHAPE}:{TIER}:accepted", router.key("kimi"), 100)
            return 1
        return 0

    monkeypatch.setattr(cli, "_dispatch", dispatch)

    # Act
    rc = cli.main_auto([*FLAGS, TASK])

    # Assert
    assert rc == 0
    assert calls == ["local-agent", "codex"]
    assert "kimi" not in Stats().decisions()[-1]["eligible"]


def test_late_exit_cannot_add_a_failure_to_a_supervisor_acceptance(monkeypatch, delegates, capsys):
    # Arrange
    def dispatch(cmd, text, **kw):
        decision = Stats().decisions()[0]["decision_id"]
        cli.main(["outcome", "--decision", decision, "--outcome", "accepted"])
        return 1

    monkeypatch.setattr(cli, "_dispatch", dispatch)

    # Act
    cli.main_auto([*FLAGS, TASK])

    # Assert
    row, = Stats().decisions()
    assert row["status"] == "accepted" and row["exit_code"] == 1
    assert row["outcome_events"] == ["accepted", "completed"]
    assert Router().observed_counts(SHAPE, TIER) == {"local-agent": (0.5, 0)}
    output = capsys.readouterr().out
    assert "outcome: completed (exit 1, recorded)" in output and "outcome: failed" not in output


def test_interactive_retry_is_confirmed_separately(monkeypatch, delegates):
    # Arrange
    answers = iter(["yes", "no"])
    calls = []
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(cli, "_dispatch", lambda cmd, text, **kw: calls.append(kw["target"]) or 1)

    # Act
    assert cli.main([*FLAGS, TASK]) == 1

    # Assert
    assert calls == ["local-agent"]
    assert Stats().decisions()[1]["impression_recorded"] is False
    assert Router().observed_counts(SHAPE, TIER) == {"local-agent": (0, 1)}
