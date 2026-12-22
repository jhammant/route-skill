"""Isolated evidence, approvals and the actual consumers of the active order."""

import fcntl
import json
import shutil
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from route import cli, roster
from route.eligibility import QuotaSnapshot
from route.outcomes import escalate
from route.pools import Model, load_pools
from route.public_scores import LONG, ROLES, SINGLE, Score, read_scores, scores_path
from route.router import Router
from route.stats import Stats
from route.storage import config_dir, state_dir
from route.ultra_select import ULTRA_MIN_RANK, candidates, model_rank, pick
from tests.conftest import MeanRNG

GPT = "gpt-6-astra"
OPUS = "claude-opus-5-5"
KIMI = "kimi-k2"
AS_OF = date(2026, 12, 13)


@pytest.fixture(autouse=True)
def fixed_score_date(monkeypatch):
    """Keep the synthetic role exports fresh regardless of the machine's date."""
    monkeypatch.setattr(roster, "read_scores", lambda: read_scores(today=AS_OF))


def board(**scores):
    return [dict(model=model, score=score, evidence=evidence, newest="2026-12-13")
            for model, (score, evidence) in scores.items()]


def write_scores(**roles):
    scores_path().parent.mkdir(exist_ok=True)
    scores_path().write_text(json.dumps({"roles": roles}))


def run_json(capsys, *args):
    assert cli.main(["roster", *args, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def entry(roles, role, arm):
    return next(row for row in roles[role] if row["arm"] == arm)


def test_cache_matches_modelcheck_review_export_and_decays():
    # Arrange the actual review board, including an unmatched result.
    scores_path().parent.mkdir()
    shutil.copyfile(Path(__file__).parent / "fixtures/modelcheck-review.json", scores_path())

    # Act
    fresh = read_scores(today=date(2026, 12, 13))["review"]
    aged = read_scores(today=date(2027, 12, 13))["review"]

    # Assert
    assert len(fresh) == 15
    assert fresh["gpt-6.3-astra"] == Score(83.33, 1, "2026-12-12")
    assert fresh[OPUS] == Score(50.55, 1, "2026-11-09")
    assert aged["gpt-6.3-astra"] == Score(66.67, 0.25, "2026-12-12")


@pytest.mark.parametrize("shape,tier,horizon,expected", [
    ("orchestration", "simple", "short", "planning"),
    ("coding:implement", "hard", "short", LONG),
    ("coding:debug", "simple", "long", LONG),
    ("coding:refactor", "moderate", "short", SINGLE),
    ("coding:implement", "open-ended", "short", LONG),
    ("coding:refactor", "open-ended", "short", LONG),
    ("coding:debug", "open-ended", "short", LONG),
    ("coding:test", "moderate", "short", SINGLE),
    ("coding:test", "simple", "long", LONG),
    ("coding:test", "hard", "short", LONG),
    ("coding:test", "open-ended", "short", LONG),
    ("coding:review", "hard", "long", "review"),
    ("writing", "moderate", "short", "writing"),
    ("research", "trivial", "short", "research"),
    ("batch:extract", "hard", "long", None),
])
def test_shape_maps_to_role(shape, tier, horizon, expected):
    assert roster.role_for(shape, tier, horizon) == expected


def test_preview_blends_only_current_real_outcomes_by_role(capsys):
    # Arrange 20 trials at 75%, including fractional shares, and unrelated evidence.
    write_scores(**{SINGLE: board(**{OPUS: (80, 0.5)})})
    router = Router()
    router.adjust("coding:implement", "moderate", "claude", 12.5, 10)
    router.adjust("coding:test", "moderate", "claude", 7.5, 5)
    router.adjust("coding:implement", "hard", "claude", 20, 0)
    router.adjust("batch:extract", "simple", "claude", 50, 0)
    Router(models={"claude": "old"}).adjust("coding:test", "moderate", "claude", 100, 0)
    router.storage.incr("bench:coding:test:hard:impression", router.key("claude"), 100)

    # Act
    roles = run_json(capsys)["roles"]
    short = entry(roles, SINGLE, "claude")
    long = entry(roles, LONG, "claude")

    # Assert: 50 + (80 - 50) * .5 = 65, averaged with 75.
    assert tuple(roles) == ROLES
    assert short["catalogue"] == OPUS and short["model"] == "opus"
    assert short["strength"] == 70 and short["success_rate"] == 0.75 and short["n"] == 20
    assert short["public"] == 80 and short["evidence"] == 0.5 and short["newest"] == "2026-12-13"
    # Long coding borrows the public 65 (never the local 70), with evidence .25.
    assert long["inferred"] == 65 and long["evidence"] == 0.25
    assert long["strength"] == 26.875 and long["n"] == 20 and long["public"] is None
    assert not (state_dir() / "roster.json").exists()


@pytest.mark.parametrize("shape", ["coding:debug", "coding:test"])
def test_explicit_tier_keeps_long_horizon_after_a_corrected_grade(capsys, shape):
    # Arrange
    args = ["--shape", shape, "--tier", "simple", "--host", "codex", "--pool", "codex",
            "--no-llm", "--no-quota", "--plan-only", "fix the parser across the entire repository"]
    assert cli.main(args) == 0
    decision = Stats().decisions()[0]
    for score in ("0", "0.7"):
        assert cli.main(["outcome", "--decision", decision["decision_id"], "--score", score]) == 0
    capsys.readouterr()

    # Act
    roles = run_json(capsys)["roles"]

    # Assert
    assert entry(roles, LONG, "codex")["n"] == 1
    assert entry(roles, LONG, "codex")["success_rate"] == pytest.approx(0.7)
    assert entry(roles, SINGLE, "codex")["n"] == 0


def test_missing_sources_preserve_fallback_and_batch_order(pools, capsys):
    # Arrange
    preview = run_json(capsys)["roles"]
    assert cli.main(["roster", "refresh"]) == 0

    # Act
    retry = escalate(Router(), "coding:debug", "simple", "kimi", ["codex"], pools, recorded=True)
    batch = escalate(Router(), "batch:extract", "simple", "free", list(pools), pools, recorded=True)

    # Assert
    assert entry(preview, "review", "codex")["why"] == "fallback"
    assert model_rank(pools["codex"], "review") == 2.1
    assert model_rank(pools["kimi"], "review") < ULTRA_MIN_RANK
    assert retry == "codex" and batch == "local-batch"


def test_manual_rank_overrides_both_sources_and_live_order(capsys):
    # Arrange
    config_dir().mkdir()
    config = config_dir() / "pools.toml"
    config.write_text(f'[pools.codex]\nmodel = {{name="{GPT}"}}\nrank = 0\n')
    Router().adjust("coding:review", "simple", "codex", 40, 40)
    write_scores(review=board(**{GPT: (100, 1), OPUS: (65, 1)}))

    # Act
    roles = run_json(capsys, "refresh")["roles"]
    pools = load_pools()

    # Assert
    assert roles["review"][0]["arm"] == "claude"
    row = entry(roles, "review", "codex")
    assert row["strength"] == 100 and row["rank"] == 0 and "manual" in row["why"]
    assert model_rank(pools["codex"], "review") == 0
    assert model_rank(replace(pools["codex"], rank=3), "review") == 3
    assert escalate(Router(), "coding:review", "simple", "codex", ["claude"], pools, recorded=True) == "claude"


@pytest.fixture
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(roster.time, "time", lambda: now[0])
    return now


def test_first_refresh_then_auto_on_use_exactly_48_hours_from_first_proposal(clock, capsys, pools):
    # Arrange independent scores elsewhere, so only planning changes.
    other = {role: board(**{OPUS: (80, 1), GPT: (60, 1)}) for role in ROLES if role != "planning"}
    write_scores(planning=board(**{OPUS: (80, 1), GPT: (60, 1)}), **other)
    first = run_json(capsys, "refresh")
    assert first["proposal"] is None and first["roles"]["planning"][0]["arm"] == "claude"
    assert (state_dir() / "roster.json").stat().st_mode & 0o777 == 0o600
    write_scores(planning=board(**{OPUS: (60, 0.5), GPT: (80, 0.5)}), **other)
    proposed = run_json(capsys, "refresh")
    assert proposed["proposal"]["solid"] == {"planning": True} and "codex rises to #1" in proposed["summary"]
    assert proposed["proposal"]["moves"] == {"planning": ["claude", "codex"]}

    # Act: refresh with another score, same order, just before the deadline.
    clock[0] += 48 * 3600 - 1
    write_scores(planning=board(**{OPUS: (60, 0.5), GPT: (81, 0.5)}), **other)
    later = run_json(capsys, "refresh")
    before = pick("planner", pools, {})
    clock[0] += 1
    after = pick("planner", pools, {})

    # Assert
    assert later["proposal"]["proposed_at"] == proposed["proposal"]["proposed_at"]
    assert before == "claude" and after == "codex"
    assert run_json(capsys)["proposal"] is None


@pytest.mark.parametrize("hold", [True, False])
def test_held_or_one_thin_arm_needs_apply(hold, clock, capsys, pools):
    # Arrange
    write_scores(planning=board(**{OPUS: (80, 1), GPT: (60, 1)}))
    run_json(capsys, "refresh")
    write_scores(planning=board(**{OPUS: (60, 1 if hold else 0.49), GPT: (80, 1)}))
    pending = run_json(capsys, "refresh")
    if hold:
        run_json(capsys, "hold")

    # Act
    clock[0] += 7 * 86400
    waiting = run_json(capsys, "refresh")
    before = pick("planner", pools, {})
    applied = run_json(capsys, "apply")

    # Assert
    assert pending["proposal"]["solid"]["planning"] == hold
    assert waiting["held"] == hold and waiting["proposal"] and before == "claude"
    assert not applied["held"] and applied["proposal"] is None
    assert pick("planner", pools, {}) == "codex"


@pytest.mark.parametrize("codex_wins,passed", [(9, False), (0, True)])
def test_new_bandit_results_activate_without_a_manual_refresh(clock, capsys, codex_wins, passed):
    # Arrange: 9 wins swaps the two measured arms. Zero also moves every unmeasured
    # fallback up one place. That used to block the change. The fallbacks have no
    # new results of their own, so being passed is no longer a reason to wait.
    write_scores(review=board(**{GPT: (75, 0.1), OPUS: (65, 0.1)}))
    run_json(capsys, "refresh")
    router = Router()
    router.adjust("coding:review", "simple", "codex", 20, codex_wins)
    router.adjust("coding:review", "hard", "claude", 20, 20)

    # Act
    pending = run_json(capsys)
    clock[0] += roster.AUTO_AFTER
    after_window = run_json(capsys)

    # Assert
    assert pending["proposal"]["solid"] == {"review": True}
    assert pending["roles"]["review"][0]["arm"] == "codex"
    assert ("kimi" in pending["proposal"]["moves"]["review"]) is passed
    assert after_window["roles"]["review"][0]["arm"] == "claude" and after_window["proposal"] is None


def test_new_order_gets_new_timer_and_reversion_cancels(clock, capsys):
    # Arrange
    initial = board(**{OPUS: (90, 1), GPT: (80, 1), KIMI: (70, 1)})
    write_scores(review=initial)
    run_json(capsys, "refresh")
    write_scores(review=board(**{OPUS: (80, 1), GPT: (90, 1), KIMI: (70, 1)}))
    run_json(capsys, "refresh")

    # Act
    clock[0] += roster.AUTO_AFTER - 1
    write_scores(review=board(**{OPUS: (80, 1), GPT: (70, 1), KIMI: (90, 1)}))
    changed = run_json(capsys, "refresh")
    clock[0] += 2
    write_scores(review=initial)
    reverted = run_json(capsys, "refresh")

    # Assert
    assert changed["proposal"]["proposed_at"]["review"] == clock[0] - 2
    assert reverted["proposal"] is None


def test_newer_stronger_release_by_numeric_version_only_suggests_pin(capsys):
    # Arrange
    config_dir().mkdir()
    config = config_dir() / "pools.toml"
    pin = '[pools.codex]\nmodel = {name="gpt-6.3-astra"}\nrank = 3\n'
    config.write_text(pin)
    write_scores(review=board(**{"gpt-6.3-astra": (80, 1), "gpt-6.10-astra": (95, 1),
                                 "gpt-6.2-astra": (90, 1), "gpt-6.5-sol": (90, 1),
                                 "gpt-6.4-astra": (70, 1), "claude-sonnet-6-0": (90, 1)}))

    # Act
    assert cli.main(["roster", "refresh"]) == 0
    output = capsys.readouterr().out
    result = run_json(capsys, "refresh")

    # Assert
    assert "gpt-6.10-astra would rank #1 for review" in output and "codex arm" in output
    assert [r["model"] for r in result["candidates"]] == ["gpt-6.10-astra"]
    assert result["proposal"] is None and config.read_text() == pin


def test_ultra_and_escalation_share_roles_and_pace_only_breaks_ties(pools, capsys):
    # Arrange
    write_scores(**{LONG: board(**{OPUS: (70, 1), GPT: (95, 1)}),
                    SINGLE: board(**{OPUS: (85, 1), GPT: (65, 1)}),
                    "planning": board(**{KIMI: (90, 1), OPUS: (85, 1)}),
                    "review": board(**{OPUS: (90, 1), KIMI: (95, 1)}),
                    "writing": board(**{OPUS: (80, 1), GPT: (80, 1)})})
    run_json(capsys, "refresh")
    quota = QuotaSnapshot({}, {}, pace={"claude": {"posture": "burn", "deltaPts": -20},
                                        "codex": {"posture": "hold", "deltaPts": 15}})

    # Act
    short = pick("worker", pools, quota, tier="moderate", shape="coding:test")
    long = pick("worker", pools, quota, tier="moderate", horizon="long")
    retry = escalate(Router(), "coding:debug", "hard", "claude", ["claude", "codex"], pools, recorded=True)
    reviewer = pick("reviewer", pools, quota, author_arm="codex")

    # Assert
    assert short == "claude" and long == retry == "codex"
    assert reviewer == pick("planner", pools, quota) == "kimi"
    assert candidates(pools, quota, role="writing")[0] == "claude"
    assert pick("planner", pools, {"kimi": "critical"}) == "claude"
    assert model_rank(replace(pools["kimi"], model=Model("unknown")), "planning") < ULTRA_MIN_RANK


def test_cli_uses_strength_before_pace_and_rechecks_original_horizon(monkeypatch, capsys):
    # Arrange
    write_scores(**{LONG: board(**{OPUS: (60, 1), GPT: (90, 1)}),
                    SINGLE: board(**{OPUS: (85, 1), GPT: (60, 1)})})
    run_json(capsys, "refresh")
    monkeypatch.setattr(cli, "_build_router", lambda: Router(rng=MeanRNG()))
    monkeypatch.setattr(cli, "fetch_quota", lambda: QuotaSnapshot(
        {}, {}, pace={"claude": {"posture": "burn", "deltaPts": -20},
                      "codex": {"posture": "hold", "deltaPts": 15}}))
    args = ["--shape", "coding:implement", "--tier", "moderate", "--host", "claude", "--no-llm",
            "--plan-only", "update every module overnight"]

    # Act
    assert cli.main(args) == 0
    row = Stats().decisions()[0]
    retry = cli._stronger({**row, "chosen": "claude"}, "update every module")

    # Assert
    assert row["chosen"] == "codex"
    assert retry.decision.chosen == "codex"


def test_provider_aliases_only_join_public_scores(capsys):
    # Arrange
    (Path.home() / ".kimi-code/config.toml").write_text('default_model = "kimi-code/k3.1-pro"')
    write_scores(review=board(**{"k3.1-pro": (89, 1), "deepseek-v4-pro": (65, 1), OPUS: (75, 1)}))
    Router().adjust("coding:review", "hard", "kimi", 1, 1)

    # Act
    roles = run_json(capsys, "refresh")["roles"]
    kimi = entry(roles, "review", "kimi")
    deepseek = entry(roles, "review", "deepseek")

    # Assert
    assert kimi["public"] == 89 and kimi["n"] == 1
    assert kimi["model"] == Model("kimi-code/k3.1-pro").ident() and kimi["catalogue"] == "k3.1-pro"
    assert deepseek["public"] == 65 and deepseek["model"] == "deepseek@v4-pro+flash"


def test_tie_split_needs_approval_and_explains_the_change(capsys):
    # Arrange
    write_scores(writing=board(**{OPUS: (90, 1), GPT: (90, 1)}))
    run_json(capsys, "refresh")
    write_scores(writing=board(**{OPUS: (90, 1), GPT: (80, 1)}))

    # Act
    assert cli.main(["roster", "refresh"]) == 0
    summary = capsys.readouterr().out
    assert cli.main(["roster"]) == 0
    current = capsys.readouterr().out

    # Assert
    assert "codex drops to #2 for writing" in summary
    assert "claude, codex" in current and "90.00 (1.00, 2026-12-13)" in current


def test_corrupt_public_cache_preserves_active_ranks(capsys, pools):
    # Arrange
    write_scores(planning=board(**{OPUS: (90, 1), GPT: (70, 1)}))
    run_json(capsys, "refresh")
    previous = (state_dir() / "roster.json").read_bytes()
    write_scores(planning=board(**{GPT: (200, 1)}))

    # Act
    assert cli.main(["roster", "refresh"]) == 2
    chosen = pick("planner", pools, {})

    # Assert
    assert "cannot read Modelcheck scores" in capsys.readouterr().err
    assert chosen == "claude" and (state_dir() / "roster.json").read_bytes() == previous


def test_high_public_score_never_skips_precheck_or_cost_gate(pools, capsys, monkeypatch):
    # Arrange
    write_scores(planning=board(**{OPUS: (60, 1), GPT: (95, 1), "deepseek-v4-pro": (98, 1)}))
    run_json(capsys, "refresh")
    pools["codex"] = replace(pools["codex"], precheck="project check")
    monkeypatch.setattr("route.eligibility.precheck_passes", lambda command: False)

    # Act
    chosen = pick("planner", pools, {})

    # Assert
    assert chosen == "claude"


def test_swarm_does_not_reuse_short_arm_for_explicit_long_task(monkeypatch, capsys):
    # Arrange
    from route.swarm_dispatch import assign_units

    write_scores(**{LONG: board(**{OPUS: (90, 1), GPT: (60, 1)}),
                    SINGLE: board(**{OPUS: (60, 1), GPT: (90, 1)})})
    run_json(capsys, "refresh")
    monkeypatch.setattr(cli, "_build_router", lambda: Router(rng=MeanRNG()))
    args = cli._parser("auto").parse_args(["swarm", "unused.json", "--host", "codex", "--no-quota"])
    manifest = {"shared": "", "units": [
        dict(id="one", shape="coding:implement", tier="moderate", task="add a button"),
        dict(id="all", shape="coding:implement", tier="moderate", task="update the entire repository"),
    ]}

    # Act
    assignments, held = assign_units(manifest, args, {})

    # Assert
    assert not held and [unit.arm for unit in assignments] == ["codex", "claude"]


def test_inference_weights_public_role_strengths_then_halves_mean_evidence(capsys):
    # Arrange: measured strengths of 80 and 70. Empty coverage adds no weight.
    write_scores(planning=board(**{GPT: (80, 1)}), research=board(**{GPT: (90, 0.5)}),
                 writing=board(**{GPT: (99, 0)}))
    Router().adjust("research", "simple", "codex", 20, 0)

    # Act
    roles = run_json(capsys)["roles"]
    inferred = entry(roles, "review", "codex")
    empty = entry(roles, "writing", "codex")

    # Assert: 76.666... at .375 evidence gives 60. No research trials leak in.
    assert inferred["why"] == empty["why"] == "inferred from other roles"
    assert inferred["public"] is None and inferred["n"] == 0
    assert inferred["inferred"] == pytest.approx((80 + 70 * 0.5) / 1.5)
    assert inferred["evidence"] == 0.375
    assert inferred["strength"] == empty["strength"] == pytest.approx(60)
    assert entry(roles, "research", "codex")["strength"] == 35


@pytest.mark.parametrize("name,expected", [("fable", 60), ("opus", 55), ("sonnet", 45), ("haiku", 40)])
def test_no_public_data_uses_conservative_prior_and_blends_local_results(name, expected, capsys):
    # Arrange
    (Path.home() / ".claude/settings.json").write_text(json.dumps({"model": name}))
    Router().adjust("writing", "simple", "claude", 20, 20)

    # Act
    roles = run_json(capsys, "refresh")["roles"]
    fallback = entry(roles, "review", "claude")
    local = entry(roles, "writing", "claude")

    # Assert
    assert fallback["strength"] == expected and fallback["why"] == "fallback"
    assert fallback["evidence"] == 0 and fallback["inferred"] is None and fallback["public"] is None
    assert local["strength"] == (expected + 100) / 2 and local["n"] == 20


def test_equal_strength_prefers_measured_then_inferred_then_fallback_before_pace(pools, capsys):
    # Arrange: the alphabetical order and the pace signal both favour the fallback.
    write_scores(review=board(**{KIMI: (55, 1)}), planning=board(**{GPT: (60, 1)}))
    quota = QuotaSnapshot({}, {}, pace={"claude": {"posture": "burn", "deltaPts": -20},
                                        "kimi": {"posture": "hold", "deltaPts": 15}})

    # Act
    rows = run_json(capsys, "refresh")["roles"]["review"]
    ordered = candidates(pools, quota, role="review")
    retry = escalate(Router(), "coding:review", "moderate", "claude", list(pools), pools, recorded=True)
    assert cli.main(["roster"]) == 0
    table = capsys.readouterr().out

    # Assert: displayed positions, Ultra and escalation share the same tie break.
    assert [r["strength"] for r in rows[:3]] == [55, 55, 55]
    assert [r["arm"] for r in rows[:3]] == ordered[:3] == ["kimi", "codex", "claude"]
    assert [r["why"] for r in rows[:3]] == ["public", "inferred from other roles", "fallback"]
    assert roster._positions(rows)["codex"] == (1, 1) and retry == "codex"
    assert "inferred from other roles" in table and "fallback rank" not in table


@pytest.mark.parametrize("weak_score", [0, 53])
def test_numeric_strength_beats_evidence_source_in_all_consumers(capsys, weak_score):
    # Arrange
    (Path.home() / ".claude/settings.json").write_text('{"model":"fable"}')
    write_scores(**{SINGLE: board(**{GPT: (weak_score, 1)})})
    pools = load_pools()
    router = Router(rng=MeanRNG())
    eligible = ["codex", "claude"]

    # Act
    rows = run_json(capsys, "refresh")["roles"][SINGLE]
    worker = pick("worker", pools, {})
    chosen = router.select("coding:implement", "moderate", eligible, prefer_strength=True,
                           model_ranks=roster.active_ranks(SINGLE, pools))
    retry = escalate(router, "coding:implement", "moderate", "codex", eligible, pools, recorded=True)

    # Assert
    assert rows[0]["strength"] == 60 and rows[0]["why"] == "fallback"
    assert rows[0]["arm"] == worker == chosen == retry == "claude"


def test_manual_rank_wins_over_inference_and_is_explicit_in_both_views(capsys):
    # Arrange
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text(f'[pools.codex]\nmodel = {{name="{GPT}"}}\nrank = 3\n')
    write_scores(review=board(**{OPUS: (85, 1)}), writing=board(**{GPT: (60, 1)}))

    # Act
    row = run_json(capsys, "refresh")["roles"]["review"][0]
    assert cli.main(["roster"]) == 0
    table = capsys.readouterr().out

    # Assert
    assert row["arm"] == "codex" and row["strength"] == 55
    assert row["manual"] == row["rank"] == 3 and "manual" in row["why"]
    assert "manual rank 3 (inferred from other roles)" in table


def test_thin_inferred_moves_do_not_hold_back_the_measured_role(clock, capsys):
    # Arrange a measured change with .5 evidence that propagates to the other roles at .25.
    # The thin roles used to keep planning pending too. Each role now waits on its own evidence.
    write_scores(planning=board(**{OPUS: (80, 1), GPT: (60, 1)}))
    run_json(capsys, "refresh")
    write_scores(planning=board(**{OPUS: (60, 0.5), GPT: (80, 0.5)}))

    # Act
    pending = run_json(capsys, "refresh")["proposal"]
    clock[0] += roster.AUTO_AFTER
    current = run_json(capsys)

    # Assert
    assert pending["solid"] == {role: role == "planning" for role in ROLES}
    assert pending["roles"]["review"][0]["evidence"] == 0.25
    assert current["roles"]["planning"][0]["arm"] == "codex"
    assert current["roles"]["review"][0]["arm"] == "claude"
    assert set(current["proposal"]["moves"]) == set(ROLES) - {"planning"}
    assert "Evidence is thin for long-horizon agentic coding" in current["summary"]


@pytest.mark.parametrize("replacement", [
    Model("gpt-6.3-sol"), Model(GPT, quant="4bit"), Model(GPT, version="2"),
])
def test_repin_does_not_display_or_reuse_retired_trials_while_pending(replacement, capsys):
    # Arrange: the old model has won repeatedly, including a delayed grade.
    config_dir().mkdir()
    config = config_dir() / "pools.toml"
    config.write_text(f'[pools.codex.model]\nname="{GPT}"\n')
    Router().adjust("coding:review", "moderate", "codex", 30, 30)
    assert cli.main(["--plan-only", "--no-quota", "--no-llm", "--host", "codex", "--pool", "codex",
                     "--shape", "coding:review", "--tier", "moderate", "review parser"]) == 0
    pending = Stats().decisions()[-1]["decision_id"]
    capsys.readouterr()
    first = run_json(capsys, "refresh")
    assert entry(first["roles"], "review", "codex")["n"] == 30

    # Act: change the pin, then settle the original decision after the switch.
    config.write_text(f'[pools.codex.model]\nname="{replacement.name}"\n'
                      f'quant="{replacement.quant}"\nversion="{replacement.version}"\n')
    assert cli.main(["outcome", "--decision", pending, "--score", "1"]) == 0
    capsys.readouterr()
    changed = run_json(capsys, "refresh")
    Router().adjust("coding:review", "moderate", "codex", 1, 0)
    refreshed = run_json(capsys, "refresh")
    applied = run_json(capsys, "apply")
    config.write_text(f'[pools.codex.model]\nname="{GPT}"\n')
    restored = run_json(capsys, "refresh")

    # Assert: neither the displayed order nor the proposal attributes the old wins to the new pin.
    for view in (changed, changed["proposal"]):
        row = entry(view["roles"], "review", "codex")
        assert row["model"] == replacement.ident() and row["n"] == 0 and row["success_rate"] is None
    for view in (refreshed["proposal"], applied):
        row = entry(view["roles"], "review", "codex")
        assert row["model"] == replacement.ident() and row["n"] == 1 and row["success_rate"] == 0
    old = entry(restored["proposal"]["roles"], "review", "codex")
    assert old["model"] == GPT and old["n"] == 31 and old["success_rate"] == 1


def test_thin_becoming_solid_restarts_the_full_approval_window(clock, capsys):
    # Arrange: the same new order is pending for a week on thin evidence.
    write_scores(**{r: board(**{OPUS: (90, 1), GPT: (75, 1)}) for r in ROLES})
    run_json(capsys, "refresh")
    write_scores(**{r: board(**{OPUS: (75, 0.4), GPT: (90, 0.4)}) for r in ROLES})
    thin = run_json(capsys, "refresh")["proposal"]
    assert not any(thin["solid"].values())
    clock[0] += 7 * 86400

    # Act
    write_scores(**{r: board(**{OPUS: (75, 0.5), GPT: (90, 0.5)}) for r in ROLES})
    solid = run_json(capsys, "refresh")
    clock[0] += roster.AUTO_AFTER - 1
    waiting = run_json(capsys, "refresh")
    clock[0] += 1
    due = run_json(capsys)

    # Assert
    assert solid["proposal"]["solid"] == dict.fromkeys(ROLES, True)
    assert solid["proposal"]["proposed_at"] == {r: thin["proposed_at"][r] + 7 * 86400 for r in ROLES}
    assert waiting["roles"]["review"][0]["arm"] == "claude"
    assert due["proposal"] is None and due["roles"]["review"][0]["arm"] == "codex"


@pytest.mark.parametrize("shape,tier,horizon", [
    ("coding:implement", "open-ended", "short"),
    ("coding:test", "open-ended", "short"),
    ("coding:test", "hard", "short"),
    ("coding:test", "simple", "long"),
])
def test_long_coding_roles_reach_workers_fixers_and_retries(shape, tier, horizon, pools, capsys):
    # Arrange: the two boards give opposite advice.
    write_scores(**{LONG: board(**{GPT: (95, 1), OPUS: (65, 1)}),
                    SINGLE: board(**{GPT: (65, 1), OPUS: (95, 1)})})
    run_json(capsys, "refresh")

    # Act
    worker = pick("worker", pools, {}, shape=shape, tier=tier, horizon=horizon)
    fixer = pick("fixer", pools, {}, tier=tier, horizon=horizon)
    retry = escalate(Router(), shape, tier, "claude", ["codex"], pools, recorded=True, horizon=horizon)

    # Assert
    assert worker == fixer == retry == "codex"


def test_hard_tests_and_open_ended_coding_count_toward_long_role(capsys):
    # Arrange
    router = Router()
    router.adjust("coding:test", "hard", "codex", 2, 1)
    router.adjust("coding:test", "open-ended", "codex", 3, 2)
    router.adjust("coding:implement", "open-ended", "codex", 4, 3)
    router.adjust("coding:test", "simple", "codex", 1, 0)

    # Act
    roles = run_json(capsys)["roles"]

    # Assert
    assert entry(roles, LONG, "codex")["n"] == 9
    assert entry(roles, LONG, "codex")["success_rate"] == pytest.approx(6 / 9)
    assert entry(roles, SINGLE, "codex")["n"] == 1


@pytest.mark.parametrize("days,factor", [(60, 1), (150, 0.625), (240, 0.25), (365, 0.25)])
def test_role_export_ages_from_newest_without_compounding(days, factor):
    # Arrange
    write_scores(review=board(**{GPT: (85, 0.8)}))
    as_of = AS_OF + timedelta(days=days)

    # Act
    first = read_scores(today=as_of)["review"][GPT]
    again = read_scores(today=as_of)["review"][GPT]

    # Assert
    assert first == again
    assert first.evidence == pytest.approx(0.8 * factor)
    assert first.score == 85 and first.newest == AS_OF.isoformat()


def test_old_export_cannot_auto_approve_a_move(clock, capsys):
    # Arrange
    write_scores(**{r: board(**{OPUS: (90, 1), GPT: (80, 1)}) for r in ROLES})
    run_json(capsys, "refresh")
    old = [dict(r, newest="2025-12-13") for r in board(**{OPUS: (80, 1), GPT: (90, 1)})]
    write_scores(**{r: old for r in ROLES})

    # Act
    pending = run_json(capsys, "refresh")["proposal"]
    clock[0] += roster.AUTO_AFTER
    result = run_json(capsys)

    # Assert
    assert not any(pending["solid"].values()) and pending["roles"]["review"][0]["evidence"] == 0.25
    assert result["proposal"] and result["roles"]["review"][0]["arm"] == "claude"


@pytest.mark.parametrize("role", ["planner", "worker", "reviewer"])
def test_empty_boards_keep_lower_models_behind_ultra_opt_in(role, capsys):
    # Arrange: only Sonnet and Kimi have quota, with no public or local results.
    (Path.home() / ".claude/settings.json").write_text('{"model":"sonnet"}')
    pools = load_pools()
    quota = {arm: "critical" for arm in pools if arm not in {"claude", "kimi"}}
    write_scores()
    run_json(capsys, "refresh")

    # Act
    ordinary = pick(role, pools, quota)
    opted_in = pick(role, pools, quota, allow_lower=True)

    # Assert
    assert ordinary is None and opted_in in {"claude", "kimi"}
    assert all(model_rank(pools[arm], "review") < ULTRA_MIN_RANK for arm in ("claude", "kimi"))


def test_explicit_zero_stays_below_a_measured_zero(capsys):
    # Arrange: the manual arm would win an alphabetical tie.
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text('[pools.claude]\nrank = 0\n')
    write_scores(review=board(**{GPT: (0, 1), OPUS: (99, 1)}))

    # Act
    rows = run_json(capsys, "refresh")["roles"]["review"]
    retry = escalate(Router(), "coding:review", "simple", "claude", ["codex"], load_pools(), recorded=True)

    # Assert
    assert [row["arm"] for row in rows[-2:]] == ["codex", "claude"]
    assert retry == "codex"


def test_strong_role_activates_on_time_while_another_keeps_changing(clock, capsys):
    # Arrange
    steady = board(**{OPUS: (90, 1), GPT: (80, 1), KIMI: (70, 1)})
    write_scores(**dict.fromkeys(ROLES, steady))
    run_json(capsys, "refresh")
    review = board(**{OPUS: (80, 1), GPT: (90, 1), KIMI: (70, 1)})

    # Act: writing has a new leader or runner-up every day.
    for step, scores in enumerate([(80, 90, 70), (70, 80, 90), (80, 70, 90)]):
        clock[0] += 86400 if step else 0
        writing = board(**{model: (score, 1) for model, score in zip((OPUS, GPT, KIMI), scores)})
        write_scores(**{**dict.fromkeys(ROLES, steady), "review": review, "writing": writing})
        result = run_json(capsys, "refresh")

    # Assert
    assert result["roles"]["review"][0]["arm"] == "codex"
    assert result["roles"]["writing"][0]["arm"] == "claude"
    assert result["proposal"]["proposed_at"] == {"writing": clock[0]}


@pytest.mark.parametrize("kimi_score,solid", [(66, True), (100, False)])
def test_thin_arm_holds_its_role_only_when_its_own_score_makes_the_move(kimi_score, solid, clock, capsys):
    # Arrange: thin Kimi leads Codex. Its score then changes as Codex, with full evidence, moves up.
    write_scores(review=board(**{OPUS: (90, 1), KIMI: (65, 0.4), GPT: (52, 1)}))
    run_json(capsys, "refresh")
    codex = 80 if solid else 52
    opus = 90 if solid else 65

    # Act: 66 is ordinary drift that Codex passes. At 100 Kimi itself passes Opus.
    write_scores(review=board(**{OPUS: (opus, 1), KIMI: (kimi_score, 0.4), GPT: (codex, 1)}))
    pending = run_json(capsys, "refresh")["proposal"]

    # Assert
    assert "kimi" in pending["moves"]["review"]
    assert pending["solid"]["review"] is solid


@pytest.mark.parametrize("headroom", ["critical", "ok"])
def test_arm_that_cannot_be_chosen_does_not_hold_a_role(headroom, clock, capsys, monkeypatch):
    # Arrange: DeepSeek overtakes Opus on thin evidence, with or without a balance.
    probes = []

    def quota():
        # A slow probe must not keep other sessions from recording results.
        with (state_dir() / ".evidence.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probes.append(1)
        return {"deepseek": headroom}

    monkeypatch.setattr(roster, "fetch_quota", quota)
    write_scores(review=board(**{OPUS: (60, 1), GPT: (70, 1)}))
    run_json(capsys, "refresh")
    assert not probes
    write_scores(review=board(**{OPUS: (65, 1), GPT: (60, 1), "deepseek-v4-pro": (100, 0.4)}))

    # Act
    pending = run_json(capsys, "refresh")["proposal"]
    clock[0] += roster.AUTO_AFTER
    result = run_json(capsys)

    # Assert
    spent = headroom == "critical"
    assert probes and pending["solid"]["review"] is spent
    assert entry(result["roles"], "review", "deepseek")["evidence"] == (0.4 if spent else 0)


def pin_worker(model, quant=""):
    config_dir().mkdir(exist_ok=True)
    (config_dir() / "pools.toml").write_text(
        f'[pools.worker]\nshapes = ["coding:implement", "coding:review"]\ndispatch = "worker {{task}}"\n'
        f'model = {{name="{model}", quant="{quant}"}}\n')


def test_new_release_starts_from_the_previous_one_at_half_weight(capsys):
    # Arrange: 40 trials at 75% on the old release, and nothing at all on the new one.
    write_scores(review=board(**{OPUS: (90, 0.8), "claude-opus-4-8": (10, 1), "claude-sonnet-5-5": (20, 1)}))
    pin_worker(OPUS)
    Router(models={"worker": OPUS}).adjust("coding:review", "simple", "worker", 40, 30)
    old = entry(run_json(capsys, "refresh")["roles"], "review", "worker")

    # Act: the first command after the pin changes, then the settled roster.
    pin_worker("claude-opus-5-6")
    live = entry(run_json(capsys)["roles"], "review", "worker")
    ranks = roster.active_ranks("review", load_pools())
    planning = entry(run_json(capsys, "apply")["roles"], "planning", "worker")

    # Assert: 50 + 40 * .4 = 66 blended equally with 20 trials at 75%.
    assert old["strength"] == pytest.approx((20 * 82 + 3000) / 60) and old["inherited"] is None
    assert live["why"] == "inherited from claude-opus-5-5" and live["model"] == "claude-opus-5-6"
    assert live["strength"] == pytest.approx(70.5) and ranks["worker"].rank == live["rank"]
    assert live["evidence"] == 0.4 and live["n"] == 20 and live["success_rate"] == 0.75
    assert live["public"] is None and not ranks["worker"].direct
    # A role the old release was only estimated in is halved again: 82 at .4 becomes .2.
    assert planning["why"] == live["why"] and planning["evidence"] == pytest.approx(0.2)


def test_new_release_keeps_its_start_after_a_first_grade_and_yields_to_its_own_scores(capsys):
    # Arrange
    write_scores(review=board(**{OPUS: (90, 1)}))
    pin_worker("claude-opus-5-6")
    Router(models={"worker": OPUS}).adjust("coding:review", "simple", "worker", 40, 40)
    router = Router(models={"worker": "claude-opus-5-6"})

    def review():
        return entry(run_json(capsys)["roles"], "review", "worker")

    # Act
    router.adjust("coding:review", "simple", "worker", 1, 0)
    first = review()
    router.adjust("coding:review", "simple", "worker", 29, 0)
    own = review()
    write_scores(review=board(**{OPUS: (90, 1), "claude-opus-5-6": (95, 1)}))
    scored = review()

    # Assert: one failure replaces one inherited trial. Thirty replace them all.
    assert first["n"] == 20 and first["success_rate"] == pytest.approx(0.95)
    assert own["n"] == 30 and own["success_rate"] == 0
    assert scored["public"] == 95 and scored["why"] == "public + outcomes" and scored["n"] == 30


@pytest.mark.parametrize("new", ["claude-opus-6", "claude-opus-5-6"])
def test_only_an_earlier_release_with_results_is_inherited(new, capsys):
    # Arrange: a later release, another line and an empty score are not a starting point.
    write_scores(review=board(**{"claude-opus-7": (99, 1), "claude-sonnet-5-5": (99, 1), OPUS: (99, 0)}))
    pin_worker(new)

    # Act
    row = entry(run_json(capsys)["roles"], "review", "worker")

    # Assert
    assert row["why"] == "fallback" and row["strength"] == 55 and row["inherited"] is None


def test_provider_prefix_keeps_inherited_trials(capsys):
    # Arrange
    settings = Path.home() / ".kimi-code/config.toml"
    settings.write_text('default_model = "kimi-code/k3.2-pro"')
    write_scores(review=board(**{"k3.1-pro": (90, 1)}))
    old = Model("kimi-code/k3.1-pro").ident()
    Router(models={"kimi": old}).adjust("coding:review", "simple", "kimi", 10, 10)

    # Act
    row = entry(run_json(capsys)["roles"], "review", "kimi")

    # Assert
    assert row["why"] == "inherited from k3.1-pro" and row["n"] == 5 and row["evidence"] == 0.5


def test_bare_tier_follows_the_newest_known_release(capsys):
    # Arrange: the boards know two releases, and a pin names a third before it has scores.
    write_scores(review=board(**{"claude-opus-4-8": (10, 1), OPUS: (90, 1), "claude-opus-5-5-fast": (20, 1)}))
    Router().adjust("coding:review", "simple", "claude", 10, 10)

    # Act
    before = entry(run_json(capsys)["roles"], "review", "claude")
    pin_worker("claude-opus-5-6")
    after = entry(run_json(capsys)["roles"], "review", "claude")

    # Assert: results filed under the bare name stay whole and are not counted twice.
    assert before["catalogue"] == OPUS and before["public"] == 90
    assert after["catalogue"] == "claude-opus-5-6" and after["why"] == "inherited from claude-opus-5-5 + outcomes"
    assert before["n"] == after["n"] == 10


@pytest.mark.parametrize("grades,solid", [(0, True), (3, False)])
def test_new_release_of_a_bare_tier_does_not_hold_its_role(grades, solid, capsys):
    # Arrange: Opus leads Codex until its new release starts at half the evidence.
    write_scores(review=board(**{OPUS: (80, 0.8), GPT: (65, 1)}))
    pin_worker(OPUS)
    run_json(capsys, "refresh")
    pin_worker("claude-opus-5-6")
    Router().adjust("coding:review", "simple", "claude", grades, 0)

    # Act
    proposal = run_json(capsys)["proposal"]

    # Assert: the discount alone can be approved. A few grades of its own still need more evidence.
    assert proposal["roles"]["review"][0]["arm"] == "codex"
    assert entry(proposal["roles"], "review", "claude")["inherited"] == OPUS
    assert proposal["solid"]["review"] is solid


@pytest.mark.parametrize("held", [False, True])
def test_live_row_does_not_inherit_once_the_new_release_has_scores(held, capsys):
    # Arrange: the old release leads and the new one has scored badly.
    write_scores(review=board(**{OPUS: (100, 1), GPT: (65, 1), "claude-opus-5-6": (20, 1)}))
    pin_worker(OPUS)
    run_json(capsys, "refresh")
    if held:
        run_json(capsys, "hold")

    # Act
    pin_worker("claude-opus-5-6")
    result = run_json(capsys)
    ranks = roster.active_ranks("review", load_pools())

    # Assert: neutral until its own low score is approved, and never ahead of Codex.
    live, proposed = (entry(view["roles"], "review", "worker") for view in (result, result["proposal"]))
    assert live["strength"] == 55 and live["why"] == "fallback" and live["inherited"] is None
    assert proposed["strength"] == 20 and proposed["why"] == "public"
    assert ranks["codex"] > ranks["worker"]


def test_live_row_inherits_from_the_nearest_release(capsys):
    # Arrange: the worker skips a release that has its own scores.
    write_scores(review=board(**{"claude-opus-4-8": (100, 1), OPUS: (30, 1)}))
    pin_worker("claude-opus-4-8")
    run_json(capsys, "refresh")

    # Act
    pin_worker("claude-opus-5-6")
    result = run_json(capsys)

    # Assert
    live, proposed = (entry(view["roles"], "review", "worker") for view in (result, result["proposal"]))
    assert live == proposed
    assert live["why"] == "inherited from claude-opus-5-5" and live["strength"] == 40


@pytest.mark.parametrize("scores", [True, False])
def test_changed_quantisation_carries_no_trials_live_or_proposed(scores, capsys):
    # Arrange
    write_scores(review=board(**({OPUS: (90, 1)} if scores else {})))
    pin_worker(OPUS, quant="8bit")
    Router(models={"worker": f"{OPUS}@8bit@"}).adjust("coding:review", "simple", "worker", 40, 40)
    assert entry(run_json(capsys, "refresh")["roles"], "review", "worker")["n"] == 40

    # Act
    pin_worker("claude-opus-5-6", quant="4bit")
    result = run_json(capsys)

    # Assert: public scores describe the release at any quantisation. Trials do not.
    for view in (result, result["proposal"]):
        row = entry(view["roles"], "review", "worker")
        assert row["n"] == 0 and row["success_rate"] is None
        assert row["why"] == ("inherited from claude-opus-5-5" if scores else "fallback")
        assert row["strength"] == (70 if scores else 55)


def test_new_release_inherits_nothing_in_a_role_the_old_one_never_proved(clock, capsys):
    # Arrange: review results only, then a new release and strong planning results for Codex.
    write_scores()
    pin_worker(OPUS)
    Router(models={"worker": OPUS}).adjust("coding:review", "simple", "worker", 40, 40)
    run_json(capsys, "refresh")
    pin_worker("claude-opus-5-6")
    Router().adjust("orchestration", "simple", "codex", 30, 30)

    # Act
    pending = run_json(capsys)
    clock[0] += roster.AUTO_AFTER
    planning = run_json(capsys)["roles"]["planning"]

    # Assert
    row = entry(pending["roles"], "planning", "worker")
    assert row["why"] == "fallback" and row["inherited"] is None
    assert entry(pending["roles"], "review", "worker")["why"] == "inherited from claude-opus-5-5"
    assert pending["proposal"]["solid"]["planning"]
    assert planning[0]["arm"] == "codex" and planning[0]["n"] == 30


def test_own_results_count_as_direct_evidence_beside_inherited_ones(capsys):
    # Arrange: 40 old trials leave 20 inherited.
    write_scores(review=board(**{OPUS: (90, 1)}))
    pin_worker("claude-opus-5-6")
    Router(models={"worker": OPUS}).adjust("coding:review", "simple", "worker", 40, 40)
    router = Router(models={"worker": "claude-opus-5-6"})

    def review():
        return entry(run_json(capsys)["roles"], "review", "worker")

    # Act
    before = review()
    router.adjust("coding:review", "simple", "worker", 5, 5)
    some = review()
    router.adjust("coding:review", "simple", "worker", 25, 25)
    write_scores()
    replaced = review()

    # Assert
    assert before["n"] == 20 and before["own"] == [0, 0] and not roster.priority(before).direct
    assert some["n"] == 20 and some["own"] == [5, 5] and roster.priority(some).direct
    assert some["why"] == "inherited from claude-opus-5-5 + outcomes"
    # With every trial replaced and no scores left to borrow, nothing is inherited.
    assert replaced["n"] == 30 and replaced["why"] == "fallback + outcomes" and roster.priority(replaced).direct


def test_bare_tier_resolves_to_a_release_known_only_from_a_pin(capsys):
    # Arrange
    write_scores()
    pin_worker("claude-opus-5-6")

    # Act
    rows = [entry(run_json(capsys, *args)["roles"], "review", "claude") for args in ([], ["refresh"], [])]

    # Assert: the same in the preview and in the saved roster.
    assert all(row["model"] == "opus" and row["catalogue"] == "claude-opus-5-6" for row in rows)


def test_no_quota_leaves_a_refresh_that_needs_quota_for_later(clock, capsys, monkeypatch):
    # Arrange: thin DeepSeek overtakes, so judging review needs its balance.
    write_scores(review=board(**{OPUS: (60, 1), GPT: (70, 1)}))
    run_json(capsys, "refresh")
    write_scores(review=board(**{OPUS: (65, 1), GPT: (60, 1), "deepseek-v4-pro": (100, 0.4)}))
    probes = []
    monkeypatch.setattr(roster, "fetch_quota", lambda: probes.append(1) or {"deepseek": "critical"})
    path = state_dir() / "roster.json"
    saved = path.read_bytes()
    args = ["--shape", "coding:review", "--tier", "simple", "--host", "claude", "--no-llm", "--plan-only"]

    # Act: a plan, its retry and a swarm all skip quota.
    assert cli.main([*args, "--no-quota", "review the parser"]) == 0
    cli._stronger({**Stats().decisions()[0], "chosen": "kimi"}, "review the parser")
    from route.swarm_dispatch import assign_units
    swarm = cli._parser("auto").parse_args(["swarm", "unused.json", "--no-quota"])
    assign_units({"shared": "", "units": []}, swarm, {})
    skipped = list(probes), path.read_bytes()
    assert roster.current()["proposal"]["solid"]["review"]

    # Assert: nothing was judged on a guess, and the next ordinary use reads quota once.
    assert skipped == ([], saved)
    assert probes == [1]


@pytest.mark.parametrize("score,evidence", [(20, 0.4), (80, 0.45)])
def test_thin_scores_of_its_own_end_an_active_inheritance(score, evidence, clock, capsys):
    # Arrange: the new release is active on what it inherited and 5 wins of its own.
    old = {OPUS: (100, 1), GPT: (65, 1)}
    write_scores(review=board(**old))
    pin_worker("claude-opus-5-6")
    Router(models={"worker": "claude-opus-5-6"}).adjust("coding:review", "simple", "worker", 5, 5)
    assert entry(run_json(capsys, "refresh")["roles"], "review", "worker")["strength"] == 80

    # Act: its own scores arrive but stay thin, while Codex does well.
    write_scores(review=board(**old, **{"claude-opus-5-6": (score, evidence)}))
    unsaved = roster.live_rows("review", load_pools(), roster.current(preview=True))["worker"]
    Router().adjust("coding:review", "simple", "codex", 60, 60)
    live = entry(run_json(capsys)["roles"], "review", "worker")
    clock[0] += roster.AUTO_AFTER
    codex = entry(run_json(capsys)["roles"], "review", "codex")

    # Assert: 55 with its own 5 wins out of 5, which is behind Codex even before approval.
    assert live["strength"] == unsaved["strength"] == 64 and live["inherited"] is None
    assert live["why"] == "fallback + outcomes" and live["n"] == 5
    # A good thin score passes nobody new. The bad one drops Opus below other arms, so it needs proof.
    assert (codex["strength"], codex["n"]) == ((91.25, 60) if score == 80 else (65, 0))


@pytest.mark.parametrize("grades", [0, 4])
def test_live_and_proposed_rows_agree_across_two_new_releases(grades, capsys):
    # Arrange: 5.6 inherits from 5.5, with or without a few results of its own.
    write_scores(review=board(**{OPUS: (90, 0.8)}))
    pin_worker(OPUS)
    Router(models={"worker": OPUS}).adjust("coding:review", "simple", "worker", 40, 30)
    run_json(capsys, "refresh")
    pin_worker("claude-opus-5-6")
    Router(models={"worker": "claude-opus-5-6"}).adjust("coding:review", "simple", "worker", grades, grades)
    run_json(capsys, "refresh")
    run_json(capsys, "apply")

    # Act
    pin_worker("claude-opus-5-7")
    live = entry(run_json(capsys)["roles"], "review", "worker")
    applied = entry(run_json(capsys, "apply")["roles"], "review", "worker")

    # Assert: an untried release is passed over. A tried one keeps what it had borrowed.
    assert live == applied
    assert live["inherited"] == ("claude-opus-5-6" if grades else OPUS)
    assert live["evidence"] == (0.2 if grades else 0.4) and live["n"] == (10 if grades else 20)


def test_hashed_identity_keeps_inherited_trials_without_public_scores(capsys):
    # Arrange
    settings = Path.home() / ".kimi-code/config.toml"
    settings.write_text('default_model = "kimi-code/k3.1-pro"')
    write_scores()
    Router(models={"kimi": Model("kimi-code/k3.1-pro").ident()}).adjust("coding:review", "simple", "kimi", 40, 40)
    run_json(capsys, "refresh")

    # Act: the refresh after approval no longer has a row for the old release.
    settings.write_text('default_model = "kimi-code/k3.2-pro"')
    views = [run_json(capsys), run_json(capsys, "apply"), run_json(capsys, "refresh")]

    # Assert
    for view in views:
        row = entry(view["roles"], "review", "kimi")
        assert row["why"] == "inherited from k3.1-pro" and row["n"] == 20 and row["strength"] == 72.5
    assert views[-1]["proposal"] is None


def test_bare_tier_drops_the_old_release_as_soon_as_a_pin_names_a_new_one(capsys):
    # Arrange: the bare name has 10 results of its own.
    write_scores(review=board(**{OPUS: (100, 1), GPT: (90, 1)}))
    pin_worker(OPUS)
    Router().adjust("coding:review", "simple", "claude", 10, 10)
    run_json(capsys, "refresh")

    # Act
    pin_worker("claude-opus-5-6")
    result = run_json(capsys)

    # Assert: half the old evidence, and all of its own results.
    live = entry(result["roles"], "review", "claude")
    assert live == entry(result["proposal"]["roles"], "review", "claude")
    assert live["inherited"] == OPUS and live["n"] == 10 and live["strength"] == pytest.approx(250 / 3)
    assert result["roles"]["review"][0]["arm"] == "codex"
    # One arm on its own still knows the release named by another arm's pin.
    assert model_rank(load_pools()["claude"], "review") == live["rank"]


def test_a_changed_score_on_the_old_release_does_not_hold_the_new_one(capsys):
    # Arrange: thin inherited evidence leads Codex, then the old release is scored lower.
    write_scores(review=board(**{OPUS: (100, 0.8), GPT: (65, 1)}))
    pin_worker("claude-opus-5-6")
    run_json(capsys, "refresh")
    write_scores(review=board(**{OPUS: (80, 0.8), GPT: (65, 1)}))

    # Act
    result = run_json(capsys)

    # Assert: the approved order stays for its 48 hours, but nothing blocks it.
    assert entry(result["roles"], "review", "worker")["strength"] == 70
    assert "worker" in result["proposal"]["moves"]["review"]
    assert result["proposal"]["solid"]["review"]


@pytest.mark.parametrize("solid", [True, False])
def test_version_3_file_loads_and_moves_to_a_clock_per_role(solid, clock, capsys):
    # Arrange: a saved file with one verdict, one clock and rows without the inherited field.
    write_scores(**{r: board(**{OPUS: (90, 1), GPT: (80, 1)}) for r in ROLES})
    run_json(capsys, "refresh")
    write_scores(**{r: board(**{OPUS: (80, 1), GPT: (90, 1)}) for r in ROLES})
    run_json(capsys, "refresh")
    path = state_dir() / "roster.json"
    state = json.loads(path.read_text())
    started = clock[0]
    state["proposal"].update(solid=solid, proposed_at=started)
    state["inputs"][0] = 3
    for rows in [*state["active"].values(), *state["proposal"]["roles"].values()]:
        for row in rows:
            del row["inherited"], row["own"]
    del state["starts"]
    path.write_text(json.dumps(state))

    # Act
    clock[0] += 3600
    migrated = run_json(capsys)
    clock[0] = started + roster.AUTO_AFTER
    result = run_json(capsys)

    # Assert: an approved window carries on. A blocked one starts when the evidence qualifies.
    assert json.loads(path.read_text())["inputs"][0] == roster.ROSTER_VERSION == 4
    assert migrated["proposal"]["solid"] == dict.fromkeys(ROLES, True)
    assert migrated["proposal"]["proposed_at"] == dict.fromkeys(ROLES, started if solid else started + 3600)
    assert result["roles"]["review"][0]["arm"] == ("codex" if solid else "claude")


def test_table_shows_pending_outcomes_beside_the_active_ones(clock, capsys):
    # Arrange
    write_scores(review=board(**{OPUS: (70, 1), GPT: (60, 1)}))
    Router().adjust("coding:review", "simple", "claude", 4, 3)
    run_json(capsys, "refresh")
    Router().adjust("coding:review", "simple", "codex", 30, 30)

    # Act
    assert cli.main(["roster"]) == 0
    review = capsys.readouterr().out.split("\nreview\n")[1].split("\n\n")[0].splitlines()

    # Assert
    assert "75.0% (4)" in review[0] and "→" not in review[0]
    assert "— (0) → 100.0% (30)" in review[1]
