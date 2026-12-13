"""Conductor lookups use temporary rosters and offline quota probes."""

import json
import shlex
from pathlib import Path

import pytest

from route import caps, cli, eligibility, roster
from route.pools import load_pools
from route.public_scores import LONG, ROLES, SINGLE, Score
from route.storage import config_dir, state_dir


@pytest.fixture(autouse=True)
def quota(monkeypatch):
    agent = {"ok": True, "headroom": "comfortable", "backstop": {"available": True}}
    providers = {"pools": {"codex": "ok", "kimi": "ok", "claude-work": "ok"}}
    monkeypatch.delenv("ROUTE_HOST", raising=False)
    monkeypatch.setattr(eligibility, "_run_json", lambda cmd, timeout: agent if cmd[1] == "agent" else providers)
    monkeypatch.setattr(eligibility, "probe_health", lambda url: False)
    return agent, providers["pools"]


def activate(monkeypatch, role, **scores):
    pools = load_pools()
    boards = {name: {} for name in ROLES}
    for arm, score in scores.items():
        boards[role][roster.catalogue_id(pools[arm])] = Score(score, 1, "2026-12-13")
    monkeypatch.setattr(roster, "read_scores", lambda: boards)
    roster.update("refresh")


def run_json(capsys, *args, expected=0):
    assert cli.main(["best", *args, "--json"]) == expected
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("alias, role", [
    ("plan", "planning"), ("long", LONG), ("code", SINGLE),
    ("review", "review"), ("write", "writing"), ("research", "research"),
])
def test_aliases_and_canonical_roles_use_the_same_board(monkeypatch, capsys, alias, role):
    activate(monkeypatch, role, codex=85, claude=65)

    short = run_json(capsys, alias)
    full = run_json(capsys, role)

    assert short == full
    assert short["role"] == role and short["arm"] == "codex" and short["blend"] == 85
    assert short["model"] == "gpt-6-astra" and short["family"] == "openai"
    assert short["runner_up"]["arm"] == "claude" and "public" in short["why"]


def test_planning_command_round_trips_through_auto_without_dispatch(monkeypatch, capsys):
    activate(monkeypatch, "planning", codex=88, claude=55)
    result = run_json(capsys, "plan")
    command = shlex.split(result["dispatch"])
    assert command[:3] == ["auto", "--pool", "codex"]

    rc = cli.main_auto([*command[1:-1], "--plan-only", "Plan the parser redesign"])

    assert rc == 0
    plan = json.JSONDecoder().raw_decode(capsys.readouterr().out)[0]
    assert (plan["host"], plan["chosen"], plan["shape"]) == ("claude", "codex", "orchestration")


def test_exclusion_removes_the_entire_family_even_on_the_host(monkeypatch, capsys):
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text(
        '[pools.other]\nfamily="openai"\nrank=3\ndispatch="other {task}"\n')
    monkeypatch.setenv("ROUTE_HOST", "codex")
    activate(monkeypatch, "review", codex=95, claude=76, kimi=62)

    result = run_json(capsys, "review", "--exclude-family", "openai")

    assert result["arm"] == "claude" and result["runner_up"]["arm"] == "kimi"
    assert {"codex", "other"} <= result["excluded"].keys()
    assert result["dispatch"].startswith("auto --pool claude --host codex ")
    assert result["handover"] is None


def test_account_scope_cap_precheck_and_paid_backstop(monkeypatch, quota, capsys):
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text(
        '[pools.claude-work-fable]\nquota_provider="claude-work"\nquota_scope="Fable"\n'
        'rank=3\ndispatch="work {task}"\n')
    activate(monkeypatch, "planning", codex=95, claude=90, deepseek=99, kimi=64)
    caps.record_cap("codex", load_pools(), caps.Cap())
    agent, providers = quota
    agent["headroom"] = "critical"
    providers["claude-work:Fable"] = "critical"

    result = run_json(capsys, "plan")

    assert result["arm"] == "kimi" and result["runner_up"]["arm"] == "local-agent"
    assert "critical" in result["excluded"]["claude"]
    assert "cap" in result["excluded"]["codex"]
    assert "claude-work:Fable" in result["excluded"]["claude-work-fable"]
    assert "prerequisite" in result["excluded"]["free"]
    assert result["excluded"]["deepseek"] == "paid backstop"


@pytest.mark.parametrize("host_score, expected", [(70, "codex"), (70.01, "claude")])
def test_pace_only_breaks_roster_ties(monkeypatch, quota, capsys, host_score, expected):
    activate(monkeypatch, "review", claude=host_score, codex=70)
    quota[0]["pace"] = [{"pool": "claude", "posture": "hold", "deltaPts": 20},
                        {"pool": "codex", "posture": "spend", "deltaPts": -10}]

    result = run_json(capsys, "review")

    assert result["arm"] == expected
    assert ("pace" in result["why"]) == (expected == "codex")
    assert (result["dispatch"] == "stay here") == (expected == "claude")


def test_no_eligible_arm_explains_gates_in_text_and_json(quota, capsys, monkeypatch):
    quota[0]["headroom"] = "critical"
    monkeypatch.setattr(eligibility, "subcommand_available", lambda spec: False)

    rc = cli.main(["best", "review", "--sensitive"])
    output = capsys.readouterr().out
    result = run_json(capsys, "review", "--sensitive", expected=3)

    assert rc == 3 and result["arm"] is None and result["runner_up"] is None
    assert output.strip() == result["why"]
    assert "No eligible" in output and "critical" in output and "sensitive" in output
    assert "stay here" not in output


def test_directory_privacy_and_pool_pin_do_not_override_each_other(capsys, tmp_path, monkeypatch):
    project = tmp_path / "private project"
    project.mkdir()
    monkeypatch.chdir(project)
    config_dir().mkdir()
    (config_dir() / "sensitive.toml").write_text(f'paths = ["{Path.cwd()}"]\n')

    rejected = run_json(capsys, "plan", "--pool", "codex", expected=3)
    local = run_json(capsys, "plan", "--pool", "local-agent")

    assert "sensitive" in rejected["excluded"]["codex"]
    assert local["arm"] == "local-agent" and "--sensitive" in local["dispatch"]
    assert local["runner_up"] is None


def test_model_pin_change_discards_old_scores_without_writing(monkeypatch, capsys):
    activate(monkeypatch, "planning", codex=95, claude=65)
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text(
        '[pools.codex]\nmodel={name="gpt-new"}\ndispatch="codex {task}"\n')
    before = {p: p.read_bytes() for p in state_dir().iterdir()}

    result = run_json(capsys, "plan")

    assert result["arm"] == "claude" and result["runner_up"]["model"] == "gpt-new"
    assert before == {p: p.read_bytes() for p in state_dir().iterdir()}


@pytest.mark.parametrize("role, gap, suggest", [
    ("planning", 4.99, False), ("planning", 5, True), ("review", 5, True),
    ("review", 4.99, False), (SINGLE, 20, True), ("writing", 10, True), ("writing", 4.99, False),
])
def test_handover_uses_host_blend_even_if_excluded(monkeypatch, capsys, role, gap, suggest):
    activate(monkeypatch, role, claude=65, kimi=69, codex=65 + gap)

    result = run_json(capsys, role, "--exclude-family", "anthropic")

    assert result["arm"] == "codex" and result["runner_up"]["arm"] == "kimi"
    assert bool(result["handover"]) == suggest
    if suggest:
        assert f"{gap:.2f} blend points ahead of claude" in result["handover"]


@pytest.mark.parametrize("host, winner, session", [
    ("claude", "codex", "codex"), ("codex", "claude-work", "/cs"), ("claude", "claude-work", None),
])
def test_long_handover_names_the_session_only_across_families(monkeypatch, capsys, host, winner, session):
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text(
        '[pools.claude-work]\nmodel={name="fable"}\ndispatch="work {task}"\n')
    activate(monkeypatch, LONG, **{host: 65, winner: 75})

    rc = cli.main(["best", "long", "--host", host])
    output = capsys.readouterr().out

    assert rc == 0 and f"auto --pool {winner}" in output
    assert ("whole job" in output) == bool(session)
    if session:
        assert f"{session} session" in output


@pytest.mark.parametrize("flag", ["--private", "--needs-context"])
def test_host_only_flags_cannot_resurrect_excluded_host(capsys, flag):
    blocked = run_json(capsys, "review", flag, "--exclude-family", "anthropic", expected=3)
    allowed = run_json(capsys, "review", flag)

    assert "excluded family" in blocked["excluded"]["claude"]
    assert allowed["arm"] == "claude" and allowed["dispatch"] == "stay here"
    assert allowed["runner_up"] is None
    assert not state_dir().exists()


def test_pinned_arm_still_needs_quota(quota, capsys):
    quota[1]["codex"] = "critical"

    blocked = run_json(capsys, "plan", "--pool", "codex", expected=3)

    assert "critical" in blocked["excluded"]["codex"]


def test_manual_rank_changes_order_but_does_not_inflate_handover_gap(monkeypatch, capsys):
    activate(monkeypatch, "review", claude=85, codex=60)
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text(
        '[pools.codex]\nrank=3\nmodel={name="gpt-6-astra"}\ndispatch="codex {task}"\n')

    result = run_json(capsys, "review")

    assert result["arm"] == "codex" and "manual" in result["why"]
    assert result["blend"] == 60 and result["handover"] is None
