"""Evidence invariants, including real concurrent processes sharing state."""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from route import cli
from route.benchmark import BenchResult, enable_seed, record_result
from route.federate import FederationState, export
from route.memory import TaskMemory
from route.outcomes import record_score
from route.pools import Model, load_pools
from route.router import Router, cell_name
from route.stats import PENDING_SECONDS, Decision, Stats, report_cells
from route.storage import JsonStorage, config_dir, state_dir

SHAPE, TIER, ARM = "coding:test", "hard", "codex"
CELL = cell_name(SHAPE, TIER)
DIRECT = ["outcome", "--arm", ARM, "--tier", TIER, "--shape", SHAPE]
PLAN = ["--plan-only", "--no-quota", "--shape", SHAPE, "--tier", TIER, "--pool", ARM, "parser tests"]


def _configure(name="test", version="1", quant="4bit", effort="high"):
    config_dir().mkdir(exist_ok=True)
    (config_dir() / "pools.toml").write_text(
        f'[pools.codex]\nshapes=["{SHAPE}"]\neffort="{effort}"\n'
        f'[pools.codex.model]\nname="{name}"\nversion="{version}"\nquant="{quant}"\n'
    )


def test_concurrent_direct_outcomes_and_repeat_grades_keep_exact_mass():
    # Arrange one shared decision and four independent CLI processes.
    cli.main(PLAN)
    decision_id = Stats().decisions()[0]["decision_id"]
    script = """
import sys
from route.cli import main
from route.stats import Stats
for i in range(5):
    assert main(["outcome", "--decision", sys.argv[1], "--score", "0.25"]) == 0
    assert main([*sys.argv[2:], "--score", "0.75"]) == 0
Stats().annotate(sys.argv[1], events=["worker-" + str(__import__("os").getpid())])
"""
    # Act
    children = [subprocess.Popen([sys.executable, "-c", script, decision_id, *DIRECT],
                                 stdout=subprocess.DEVNULL) for _ in range(4)]
    codes = [p.wait(timeout=45) for p in children]

    # Assert one seed, one share for the repeated ID and all distinct direct grades.
    assert codes == [0] * 4
    rows = Stats().decisions()
    assert len(rows) == len({r["decision_id"] for r in rows}) == 21
    assert len(rows[0]["outcome_events"]) == 5
    assert Router().observed_counts(SHAPE, TIER) == {ARM: (15.25, 5.75)}
    assert Router().posterior(SHAPE, TIER)[ARM] == (23.25, 7.75)


def test_stale_router_cannot_replace_later_counts_or_double_seed():
    # Arrange two long-lived instances with stale snapshots.
    first, second = Router(), Router()
    assert first.posterior(SHAPE, TIER) == second.posterior(SHAPE, TIER) == {}

    # Act
    record_score(second, SHAPE, TIER, ARM, 0)
    record_score(first, SHAPE, TIER, ARM, 1)

    # Assert
    assert second.posterior(SHAPE, TIER)[ARM] == (9, 3)
    assert first.observed_counts(SHAPE, TIER)[ARM] == (1, 1)


@pytest.mark.parametrize("n,w,sn,sw", [
    (16, 19.7, 8, 7), (10, 9.7, 8, 7), (8, 8, 8, 7),
    (-1, 0, 0, 0), (8, -1, 0, 0), (8, 7, -1, 0), (8, 7, 2, 3),
    (3, 2, 8, 7), (float("nan"), 0, 0, 0), (1, float("inf"), 0, 0),
    (1, "broken", 0, 0), (True, 0, 0, 0),
])
def test_quarantine_ignores_bad_counts_until_backed_up_repair(n, w, sn, sw, capsys):
    # Arrange a damaged active slot and an unrelated intact legacy entry.
    router = Router()
    key = router.key(ARM)
    path = router.storage.path
    path.parent.mkdir()
    original = json.dumps({f"{CELL}:impression": {key: n, "old": 5},
                           f"{CELL}:accepted": {key: w, "old": 4},
                           f"{CELL}:seed": {key: sn, f"{key}:rewards": sw}}).encode()
    path.write_bytes(original)

    # Act
    with pytest.raises(ValueError, match="route repair"):
        router.select(SHAPE, TIER, [ARM])
    report = report_cells(router)

    # Assert
    assert "quarantined" in capsys.readouterr().err
    assert report[0]["quarantined"] and report[0]["obs"] == 0
    assert ARM not in router.posterior(SHAPE, TIER)
    assert router.history(SHAPE, TIER) == {("old", ""): (4, 1)}
    assert not export(router, load_pools(), k=1)["records"]
    assert path.read_bytes() == original
    assert cli.main(["repair"]) == 0
    repaired = json.loads(capsys.readouterr().out)
    assert repaired["repaired"] == 1
    assert Path(repaired["backup"]).read_bytes() == original
    assert router.history(SHAPE, TIER)["old", ""] == (4, 1)
    assert JsonStorage().repair() == {"repaired": 0, "backup": None}


def test_migration_keeps_legacy_rows_separate_and_reports_impossible_legacy_counts(capsys):
    # Arrange old counts with no model, plus an old log and task memory.
    state_dir().mkdir()
    original = {f"{CELL}:impression": {ARM: 10, "kimi": 1}, f"{CELL}:accepted": {ARM: 8, "kimi": 2}}
    JsonStorage().path.write_text(json.dumps(original))
    old = {"decision_id": "old", "shape": SHAPE, "tier": TIER, "cell": CELL, "chosen": ARM}
    Stats().decisions_path.write_text(json.dumps(old) + "\n")
    memory = TaskMemory()
    memory.path.write_text(json.dumps([{**old, "tokens": memory.tokens("parser"), "arm": ARM, "score": 1}]))

    # Act
    assert cli.main(["outcome", "--decision", "old", "--score", "1"]) == 0
    assert cli.main([*DIRECT, "--score", "0"]) == 0
    assert "quarantined" in capsys.readouterr().err
    assert cli.main(["stats", "--history"]) == 0

    # Assert
    rows = json.loads(capsys.readouterr().out)
    assert {(r["model"], r["obs"]) for r in rows} == {("legacy", 10), ("gpt-6-astra", 1)}
    assert Stats().decision("old")["final_score"] == 1
    assert memory.neighbours("parser", SHAPE, [ARM]) == []
    assert Router().observed_counts(SHAPE, TIER) == {ARM: (0, 1)}
    assert JsonStorage().counts(f"{CELL}:impression")[ARM] == 10


@pytest.mark.parametrize("feedback", ["verified", "merged", "review-clean", "tests-passed"])
def test_checked_signal_strengthens_host_acceptance_once(feedback):
    # Arrange an accepted decision.
    cli.main([*DIRECT, "--outcome", "accepted"])
    row = Stats().decisions()[0]
    assert "verified" not in row["outcome_events"]
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0.5, 0)

    # Act
    for event in (feedback, feedback, "accepted", "completed"):
        cli.main(["outcome", "--decision", row["decision_id"], "--outcome", event])

    # Assert
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (1, 0)
    assert Stats().decision(row["decision_id"])["trial_weight"] == 1


def test_expiry_never_creates_a_loss_or_a_neighbour():
    # Arrange
    cli.main(PLAN)
    decision = Stats().decisions()[0]["decision_id"]
    cli.main(["outcome", "--decision", decision, "--outcome", "completed"])

    # Act
    Stats().annotate(decision, ts=time.time() - PENDING_SECONDS - 1)

    # Assert
    assert Stats().decision(decision)["status"] == "expired"
    assert Router().observed_counts(SHAPE, TIER) == {}
    assert TaskMemory().neighbours("parser tests", SHAPE, [ARM]) == []


@pytest.mark.parametrize("update", [{"name": "new"}, {"quant": "bf16"}, {"version": "2"}])
def test_new_identity_starts_from_priors_and_late_feedback_stays_with_old_model(update):
    # Arrange old evidence and a pending decision under that model.
    _configure()
    cli.main([*DIRECT, "--score", "0"])
    cli.main(PLAN)
    previous = Stats().decisions()[-1]
    assert previous["model"] == "test@4bit@1" and previous["effort"] == "high"

    # Act
    _configure(**update)
    cli.main(["settle", "--decision", previous["decision_id"], "--merged"])
    cli.main(PLAN)
    new = Router()
    new.select(SHAPE, TIER, [ARM])

    # Assert
    assert new.posterior(SHAPE, TIER)[ARM] == (8, 2)
    assert new.observed_counts(SHAPE, TIER) == {}
    assert TaskMemory().neighbours("parser tests", SHAPE, [ARM]) == []
    [exported] = export(new, load_pools(), k=1)["records"]
    assert exported["model"] == previous["model"]
    assert (exported["alpha"], exported["beta"]) == (1, 1)
    _configure()
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (1, 1)
    assert TaskMemory().neighbours("parser tests", SHAPE, [ARM])[0]["score"] == 1


def test_federation_and_benchmark_inputs_cannot_seed_another_version():
    # Arrange
    _configure()
    fed = FederationState()
    fed.merge_pulled([dict(arm=ARM, model=model, context=f"{SHAPE}:{TIER}", alpha=w, beta=0)
                      for model, w in [("test@4bit@1", 20), ("test@4bit@2", 5)]], {}, 0.4)
    fed.save()
    record_result(JsonStorage(), BenchResult("code", ARM, shape=SHAPE, tier=TIER, total=5, passed=5))
    enable_seed()

    # Act
    _configure(version="2")
    router = cli._build_router()
    router.select(SHAPE, TIER, [ARM])

    # Assert
    assert router.posterior(SHAPE, TIER)[ARM] == (10, 2)
    assert report_cells(router)[0]["bench_obs"] == 0
    assert Model("x", quant="v").ident() != Model("x", version="v").ident()


@pytest.mark.parametrize("arm,source", [("codex", "codex"), ("kimi", "kimi"), ("claude-work", "cs")])
def test_direct_reports_never_correct_an_existing_grade(arm, source):
    # Arrange
    config_dir().mkdir()
    (config_dir() / "pools.toml").write_text('[pools.claude-work.model]\nname="opus"\n')
    command = ["outcome", "--shape", SHAPE, "--tier", TIER, "--arm", arm]
    cli.main([*command, "--score", "0.4"])
    original = Stats().decisions()[0]

    # Act
    cli.main([*command, "--source", source, "--model", "actual", "--effort", "high", "--score", "1"])
    cli.main([*command, "--outcome", "failed"])

    # Assert
    before, direct, latest = Stats().decisions()
    assert before == original and before["final_score"] == 0.4
    assert len({r["decision_id"] for r in (before, direct, latest)}) == 3
    assert (direct["source"], direct["model"], direct["effort"]) == (source, "actual", "high")
    assert latest["source"] == source and latest["model"] == load_pools()[arm].model.ident()
    assert Router().observed_counts(SHAPE, TIER)[arm] == pytest.approx((0.4, 1.6))


def test_interrupted_settlement_replays_before_another_delta(monkeypatch):
    # Arrange a crash after replacing the counters but before the log.
    from route import storage

    cli.main(PLAN)
    identity = Stats().decisions()[0]["decision_id"]
    original = storage.atomic_write

    def interrupt(path, text):
        if path == Stats().decisions_path:
            raise OSError("interrupted")
        original(path, text)

    # Act
    with monkeypatch.context() as interrupted:
        interrupted.setattr(storage, "atomic_write", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            cli.main(["outcome", "--decision", identity, "--score", "1"])
    assert Stats().decision(identity)["final_score"] == 1
    cli.main(["outcome", "--decision", identity, "--score", "0.25"])

    # Assert
    assert Router().observed_counts(SHAPE, TIER) == {ARM: (0.25, 0.75)}
    assert TaskMemory().rows()[0]["score"] == 0.25
    assert not (state_dir() / ".evidence.pending").exists()


def test_quarantine_precedes_preference_even_for_seed_only_corruption(capsys):
    # Arrange
    router = Router()
    key = router.key(ARM)
    state_dir().mkdir()
    router.storage.path.write_text(json.dumps({f"{CELL}:seed": {key: 8}}))

    # Act
    selected = router.select(SHAPE, TIER, [ARM, "kimi"], prefer=[ARM])

    # Assert
    assert "quarantined" in capsys.readouterr().err
    assert selected == "kimi"
    assert ARM not in router.posterior(SHAPE, TIER)
    assert router.observed_counts(SHAPE, TIER) == {}


@pytest.mark.parametrize(("flags", "blocked"), [
    (["--pool", ARM], [ARM]), (["--private"], ["claude"]), ([], None),
])
def test_quarantined_pin_veto_or_empty_selection_fails_before_dispatch(flags, blocked, monkeypatch, capsys):
    # Arrange
    router = Router()
    for arm in blocked or router.models:
        router.storage.incr(f"{CELL}:accepted", router.key(arm))
    monkeypatch.setattr(cli, "_dispatch", lambda *a, **kw: pytest.fail("ran a quarantined arm"))

    # Act
    rc = cli.main_auto(["--host", "claude", "--shape", SHAPE, "--tier", TIER,
                        "--no-quota", "--no-llm", *flags, "build parser tests"])

    # Assert
    assert rc == 2
    assert "Run route repair" in capsys.readouterr().err
    assert Stats().decisions() == []


def test_quarantine_is_specific_to_a_model_and_cell():
    # Arrange
    router = Router()
    router.storage.incr(f"{CELL}:accepted", router.key(ARM))

    # Act
    other_cell = router.select(SHAPE, "moderate", [ARM])
    _configure(name="replacement")
    other_model = Router().select(SHAPE, TIER, [ARM])

    # Assert
    assert other_cell == other_model == ARM


@pytest.mark.parametrize(("arm", "file", "settings", "old", "new"), [
    ("claude", ".claude/settings.json", '{"model":"fable"}', "opus", "fable"),
    ("kimi", ".kimi-code/config.toml", 'default_model = "kimi-k3"', "kimi-k2", "kimi-k3"),
])
def test_provider_model_change_starts_fresh_and_pool_model_wins(arm, file, settings, old, new):
    # Arrange
    direct = ["outcome", "--arm", arm, "--tier", TIER, "--shape", SHAPE, "--outcome", "checked"]
    cli.main(direct)
    config_dir().mkdir(exist_ok=True)
    override = config_dir() / "pools.toml"
    override.write_text(f'[pools.{arm}]\nshapes=["{SHAPE}"]\n')

    # Act
    (Path.home() / file).write_text(settings)
    upgraded = Router()
    upgraded.select(SHAPE, TIER, [arm])
    cli.main(direct)
    override.write_text(f'[pools.{arm}.model]\nname="pinned"\nversion="2"\n')
    cli.main(direct)

    # Assert
    assert [row["model"] for row in Stats().decisions()] == [old, new, "pinned@2"]
    assert upgraded.observed_counts(SHAPE, TIER) == {arm: (1, 0)}
    assert Router().history(SHAPE, TIER) == {(arm, name): (1, 0) for name in [old, new, "pinned@2"]}


@pytest.mark.parametrize(("arm", "file", "contents"), [
    ("claude", ".claude/settings.json", None),
    ("claude", ".claude/settings.json", "[]"),
    ("claude", ".claude/settings.json", '{"model":"  "}'),
    ("kimi", ".kimi-code/config.toml", None),
    ("kimi", ".kimi-code/config.toml", "broken"),
    ("kimi", ".kimi-code/config.toml", "default_model = 3"),
])
def test_unknown_provider_model_records_grade_without_learning(arm, file, contents, capsys):
    # Arrange
    path = Path.home() / file
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents)
    router = Router()
    assert router.select(SHAPE, TIER, [arm]) == arm

    # Act
    cli.main(["outcome", "--arm", arm, "--tier", TIER, "--shape", SHAPE, "--outcome", "checked"])
    row, = Stats().decisions()
    path.write_text('{"model":"opus"}' if arm == "claude" else 'default_model = "kimi-k3"')
    cli.main(["outcome", "--decision", row["decision_id"], "--outcome", "merged"])
    capsys.readouterr()
    cli.main(["stats", "--arm", arm])

    # Assert
    assert row["model"] == "unknown" and row["status"] == "verified" and row["trial_weight"] == 0
    assert router.storage.keys() == []
    skipped, = json.loads(capsys.readouterr().out)
    assert skipped["model"] == "unknown" and skipped["obs"] == 0
    assert "unknown model" in skipped["learning_skipped"].lower()


def test_unidentified_model_cannot_learn_from_benchmarks_or_nearby_tasks():
    # Arrange a matching old task with no reliable identity.
    (Path.home() / ".kimi-code/config.toml").unlink()
    memory, router = TaskMemory(), Router()
    memory.remember("old", "parser tests", SHAPE, TIER, "kimi", model="unknown")
    memory.settle("old", 1)

    # Act
    record_result(router.storage, BenchResult("code", "kimi", shape=SHAPE, tier=TIER, total=5, passed=5))
    record_score(router, SHAPE, TIER, "kimi", 1)
    nearby = memory.neighbours("parser tests", SHAPE, ["kimi"])

    # Assert
    assert nearby == []
    assert router.storage.keys() == []


def test_append_publishes_a_complete_log_or_preserves_every_old_byte(monkeypatch):
    # Arrange a long log with an incomplete UTF-8 sequence at the end.
    stats = Stats()
    state_dir().mkdir()
    old = b'{"legacy":true}\r\n' * 1000 + b'{"torn":"\xe2'
    stats.decisions_path.write_bytes(old)
    decision = Decision(CELL, SHAPE, TIER, [ARM], ARM, "direct", model="test")

    def interrupt(source, target):
        assert Path(source).read_bytes().startswith(old + b"\n")
        raise OSError("interrupted before replacement")

    # Act
    with monkeypatch.context() as patch:
        patch.setattr("route.storage.os.replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            stats.record_decision(decision)
    interrupted = stats.decisions_path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", lambda *a, **kw: pytest.fail("append parsed the log"))
        stats.record_decision(decision)
    stats.annotate(decision.decision_id, status="accepted")

    # Assert
    assert interrupted == old
    assert stats.decisions_path.read_bytes().startswith(old + b"\n")
    assert len(stats.decisions()) == 1001
    assert stats.decision(decision.decision_id)["status"] == "accepted"


def test_log_preserves_legacy_lines_even_without_final_newline():
    # Arrange
    state_dir().mkdir()
    legacy = 'malformed\n{"legacy":true}'
    Stats().decisions_path.write_text(legacy)

    # Act
    cli.main([*DIRECT, "--outcome", "accepted"])

    # Assert
    assert Stats().decisions_path.read_text().startswith(legacy + "\n")
    assert len(Stats().decisions()) == 2


def test_shared_storage_threaded_increments_are_serialised():
    # Arrange
    from concurrent.futures import ThreadPoolExecutor
    storage = JsonStorage()

    # Act
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: storage.incr("counter", ARM), range(50)))

    # Assert
    assert JsonStorage().counts("counter") == {ARM: 50}


def test_late_merge_preserves_a_repair_penalty_and_infrastructure_can_void_it():
    # Arrange
    cli.main([*DIRECT, "--fix-passes", "2"])
    decision = Stats().decisions()[0]["decision_id"]

    # Act
    cli.main(["settle", "--decision", decision, "--merged"])
    merged = Stats().decision(decision)
    cli.main(["outcome", "--decision", decision, "--outcome", "infrastructure"])

    # Assert
    assert merged["merged"] and merged["final_score"] == 0.4
    assert Stats().decision(decision)["trial_weight"] == 0
    assert Router().observed_counts(SHAPE, TIER) == {}


def test_pending_and_uncosted_decisions_do_not_distort_quota_rates():
    # Arrange
    from route.stats import report_quota

    for outcome in ("accepted", "completed", "accepted"):
        cli.main([*DIRECT, "--outcome", outcome])
    stats = Stats()
    for row in stats.decisions()[:2]:
        stats.annotate(row["decision_id"], quota={"delta": {"weekly": 1.0}})

    # Act
    [report] = report_quota(stats)

    # Assert
    assert report["accept_rate"] == 1.0
    assert report["quota_pct_per_accept"] == {"weekly": 2.0}
