"""``route ultra`` end to end, with shell scripts standing in for every model.

The fake arm reads its role off the prompt it is given: a planner prompt gets
the manifest from a file, a review prompt gets findings from a file, and worker
and fixer prompts carry ``ultra-fake: write PATH CONTENT`` instructions. Nothing
here reaches a network or a real model; quota is monkeypatched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from route import cli, swarm_dispatch, ultra
from route.storage import state_dir
from route.swarm_dispatch import swarm_dir
from route.ultra import run_ultra, ultra_cancel, ultra_dir, ultra_status

FAKE_ARM = r'''#!/bin/bash
# A model stand-in: the last argument is the prompt; the role is read off it.
FAKE_DIR="__FAKE_DIR__"
prompt="${@: -1}"
test "$ROUTE_WORKER" = "1" || { echo "ROUTE_WORKER not set" >&2; exit 97; }
role=worker
case "$prompt" in
  *ULTRA-MANIFEST-BEGIN*) role=planner ;;
  *ULTRA-FINDINGS-BEGIN*) role=reviewer ;;
  *"Fix pass "*) role=fixer ;;
  *"Resolve the merge conflict"*) role=merger ;;
esac
unit=$(printf '%s\n' "$prompt" | sed -n -e 's/^Unit id: //p' -e 's/^## Your unit: //p' \
  -e 's/^Resolve the merge conflict for unit \([^:]*\):.*/\1/p' | head -1)
echo "$(basename "$0") $role ${unit:-plan} $PWD" >> "$FAKE_DIR/calls.log"
if [ "$role" = planner ]; then
  n=$(cat "$FAKE_DIR/plans.count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$FAKE_DIR/plans.count"
  plan="$FAKE_DIR/plan-$n.json"; [ -f "$plan" ] || plan="$FAKE_DIR/plan.json"
  echo "Thinking about the repo..."; echo "ULTRA-MANIFEST-BEGIN"; cat "$plan"; echo "ULTRA-MANIFEST-END"; exit 0
fi
if [ "$role" = reviewer ]; then
  findings="$FAKE_DIR/findings-$unit.json"
  echo "ULTRA-FINDINGS-BEGIN"; if [ -f "$findings" ]; then cat "$findings"; else echo "[]"; fi; echo "ULTRA-FINDINGS-END"; exit 0
fi
verb=write; [ "$role" = fixer ] && verb=fix; [ "$role" = merger ] && verb=merge
printf '%s\n' "$prompt" | grep -o "ultra-fake: $verb [^ ]* [^ ]*" | sort -u | while read -r _ _ path content; do
  mkdir -p "$(dirname "$path")"; printf '%s\n' "$content" > "$path"
done
# A worker that commits for itself, artefacts and all, like a real model running `git add -A`.
check=$(printf '%s\n' "$prompt" | grep -o "ultra-fake: selfcommit [^ ]*" | head -1 | cut -d' ' -f3)
if [ "$role" = worker ] && [ -n "$check" ]; then
  bash "$check" >/dev/null 2>&1; git add -A && git commit -q -m "worker: $unit"
fi
exit 0
'''

CODING = '["coding:implement", "coding:refactor", "coding:test", "coding:debug", "coding:review"]'
QUOTA = {"claude": "critical", "claude-work": "ok", "codex": "ok"}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo whose checks are committed test scripts; units add the files they test."""
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    directory = tmp_path / "repo"
    (directory / "tests").mkdir(parents=True)
    for args in (("init", "-b", "main"), ("config", "user.name", "Ultra Test"),
                 ("config", "user.email", "ultra@example.test"), ("config", "commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True)
    (directory / "README.md").write_text("An isolated test repo.\n")
    (directory / "shared.txt").write_text("original\n")
    scripts = {
        "check_alpha.sh": 'test -s alpha.txt',
        "check_beta.sh": 'test -s beta.txt',
        "check_goal.sh": 'test -s alpha.txt && test -s beta.txt',
        "repro_alpha.sh": 'grep -q fixed alpha.txt',
        "passes.sh": 'true',
        "fails_goal.sh": 'false',
        "check_goal3.sh": 'test -s alpha.txt && test -s beta.txt && test -s gamma.txt',
    }
    # Checks that leave build artefacts behind, each with different bytes at the same paths.
    for name in ("alpha", "beta", "gamma"):
        scripts[f"check_pyc_{name}.sh"] = (
            f"mkdir -p __pycache__ tests/__pycache__ .pytest_cache && printf '{name}' > __pycache__/x.pyc && "
            f"printf '{name}' > tests/__pycache__/__init__.cpython-314.pyc && printf '{name}' > .pytest_cache/v && "
            f"printf '{name}' > .coverage && test -s {name}.txt")
    for name, body in scripts.items():
        (directory / "tests" / name).write_text(f"#!/bin/sh\n{body}\n")
    subprocess.run(["git", "-C", str(directory), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(directory), "commit", "-q", "-m", "initial"], check=True, capture_output=True)
    return directory


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Two fake arms in pools.toml (one per family), patched quota, no a-mail, no real models."""
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    for name in ("fake-anthropic", "fake-openai"):
        script = fake_dir / name
        script.write_text(FAKE_ARM.replace("__FAKE_DIR__", str(fake_dir)))
        script.chmod(0o700)
    config = Path(os.environ["ROUTE_CONFIG_DIR"])
    config.mkdir(parents=True, exist_ok=True)
    (config / "pools.toml").write_text(textwrap.dedent(f"""
        [pools.claude-work]
        shapes = {CODING}
        remote = true
        dispatch = "{fake_dir}/fake-anthropic --print {{task}}"
        model = {{ name = "claude-opus-5-5" }}
        parallel_limit = 4
        quota_provider = "claude-work"

        [pools.codex]
        shapes = {CODING}
        remote = true
        needs_repo = true
        dispatch = "{fake_dir}/fake-openai exec {{task}}"
        model = {{ name = "gpt-6-astra" }}
        parallel_limit = 4
    """))
    monkeypatch.setattr(cli, "fetch_quota", lambda *a, **k: dict(QUOTA))
    monkeypatch.setattr(cli, "fetch_usage", lambda *a, **k: {"codex": {"5h": 10.0, "weekly": 20.0}})
    monkeypatch.setattr(swarm_dispatch, "amail_binary", lambda: None)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("ultra must never prompt"))
    return fake_dir


def unit(identity, *, touches, write=None, fix=None, tier="moderate", check=None):
    task = f"Create the {identity} component."
    if write:
        task += f" ultra-fake: write {write}"
    if fix:
        task += f" (if fixing) ultra-fake: fix {fix}"
    return {"id": identity, "task": task, "check": check or f"bash tests/check_{identity}.sh",
            "touches": touches, "tier": tier}


def plan(units, *, goal_check="bash tests/check_goal.sh", name="Two files"):
    return {"name": name, "shared": "Keep files small.", "goal_check": goal_check, "units": units}


def two_units():
    return [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha"),
            unit("beta", touches=["beta.txt"], write="beta.txt beta")]


def write_plan(fake_dir, payload, attempt=None):
    (fake_dir / ("plan.json" if attempt is None else f"plan-{attempt}.json")).write_text(json.dumps(payload))


def calls(fake_dir):
    return [line.split(" ", 3) for line in (fake_dir / "calls.log").read_text().splitlines()]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def latest_run():
    [path] = list((state_dir() / "ultra").glob("*/summary.json"))
    return json.loads(path.read_text()), path.parent


def settle_recorder(monkeypatch):
    recorded = []
    original = cli.main

    def main(argv=None):
        if argv and argv[0] == "settle":
            recorded.append(list(argv))
        return original(argv)

    monkeypatch.setattr(ultra.cli, "main", main)
    return recorded


# -- the whole run -------------------------------------------------------------

@pytest.mark.parametrize("flag", ["--sensitive", "--private", "--needs-context"])
def test_unsafe_build_pin_refused_before_planner(repo, fake, capsys, flag):
    # Arrange
    write_plan(fake, plan(two_units()))
    # Act
    code = cli.main_ultra(["--repo", str(repo), "--host", "claude", flag, "--pool", "claude",
                           "--pool", "codex", "Create two files"])
    # Assert
    err = capsys.readouterr().err
    assert code == 2 and flag in err and "codex" in err
    assert not (fake / "calls.log").exists() and not state_dir().exists()


@pytest.mark.parametrize("plan_only", [False, True])
def test_ultra_generated_pin_refuses_sensitive_unit_before_any_worker(repo, fake, capsys, plan_only):
    # Arrange: only the planner's second unit names a protected path.
    (Path(os.environ["ROUTE_CONFIG_DIR"]) / "sensitive.toml").write_text('paths = ["/client/*"]\n')
    workers = two_units()
    workers[1]["task"] += " Read /client/file.txt"
    write_plan(fake, plan(workers))

    # Act
    code = run_ultra("Create two files", repo=repo, plan_only=plan_only)

    # Assert
    assert code == 2 and "--sensitive" in capsys.readouterr().err
    assert [role for _, role, *_ in calls(fake)] == ["planner"]
    assert not (state_dir() / "swarms").exists()
    [progress] = (state_dir() / "ultra").glob("*/progress.json")
    assert json.loads(progress.read_text())["state"] == "failed"


def test_ultra_keeps_protection_when_units_merge(repo, fake, capsys):
    # Arrange
    workers = two_units()
    workers[1].update(touches=workers[0]["touches"], sensitive=True)
    write_plan(fake, plan(workers))

    # Act
    code = run_ultra("Create two files", repo=repo)

    # Assert
    assert code == 2 and "--sensitive" in capsys.readouterr().err
    assert [role for _, role, *_ in calls(fake)] == ["planner"]


def test_sensitive_goal_stays_local_through_review_even_if_planner_omits_path(repo, fake, monkeypatch):
    # Arrange: make the fake build arm local, with a remote reviewer available.
    config = Path(os.environ["ROUTE_CONFIG_DIR"])
    (config / "sensitive.toml").write_text('paths = ["/client/*"]\n')
    pools = config / "pools.toml"
    pools.write_text(pools.read_text().replace("remote = true", "remote = false", 1))
    write_plan(fake, plan(two_units()))
    monkeypatch.setenv("ROUTE_JEV", "1")
    monkeypatch.setattr(cli.jevclass, "classify", lambda *_: pytest.fail("sent protected unit to Jev"))

    # Act
    code = run_ultra("Create two files for /client/acme", repo=repo)

    # Assert
    assert code == 1
    assert {binary for binary, *_ in calls(fake)} == {"fake-anthropic"}
    summary, run_dir = latest_run()
    assert summary["integration"]["merged"] == []
    assert all(row["state"] == "review failed" and "no reviewer with quota" in row["reason"]
               for row in summary["units"])
    assert all(row["final_score"] == 0 and "accepted" not in row["outcome_events"]
               for row in cli.Stats().decisions())
    assert json.loads((run_dir / "manifest.json").read_text())["sensitive"] is True


def test_full_run_builds_reviews_fixes_integrates_and_settles(repo, fake, monkeypatch, capsys):
    # Arrange: two units; a cross-family review of alpha finds a real bug that the author fixes in one pass.
    write_plan(fake, plan(two_units()))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "alpha is not fixed", "severity": "high", "detail": "ultra-fake: fix alpha.txt fixed",
         "repro": "bash tests/repro_alpha.sh"},
        {"title": "style nit", "severity": "low", "detail": "no repro", "repro": None},
        {"title": "already fine", "severity": "medium", "detail": "passes", "repro": "bash tests/passes.sh"},
    ]))
    settles = settle_recorder(monkeypatch)
    head_before = git(repo, "rev-parse", "HEAD").strip()
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude")
    # Assert: exit, summary, branch, base untouched, roles and families.
    summary, run_dir = latest_run()
    assert rc == 0, (run_dir / "summary.md").read_text()
    run_id = summary["run_id"]
    assert run_id.startswith("create-two-files-20") and run_dir == ultra_dir(run_id)
    assert summary["integration"]["goal_check_passed"] and summary["integration"]["merged"] == ["alpha", "beta"]
    assert summary["merge_command"] == f"git merge --no-ff ultra/{run_id}"
    assert summary["base_ref"] == "refs/heads/main" and summary["integration"]["result_sha"]
    assert git(repo, "rev-parse", "HEAD").strip() == head_before
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert git(repo, "status", "--porcelain") == ""
    branch_files = git(repo, "ls-tree", "--name-only", f"ultra/{run_id}").split()
    assert {"alpha.txt", "beta.txt"} <= set(branch_files)
    assert git(repo, "show", f"ultra/{run_id}:alpha.txt") == "fixed\n"
    by_id = {row["id"]: row for row in summary["units"]}
    assert all(row["result_sha"] == git(repo, "rev-parse", row["branch"]).strip() for row in summary["units"])
    assert by_id["alpha"] == {**by_id["alpha"], "arm": "claude-work", "reviewer": "codex",
                              "independence": "cross-family", "confirmed_findings": 1,
                              "advisory_findings": 2, "fix_passes": 1, "state": "merged", "settled": True}
    assert by_id["beta"]["state"] == "merged" and by_id["beta"]["fix_passes"] == 0
    roles = [(binary, role, who) for binary, role, who, _ in calls(fake)]
    assert ("fake-anthropic", "planner", "plan") in roles
    assert [role for _, role, who in roles if who == "alpha"] == ["worker", "reviewer", "fixer", "reviewer"]
    assert roles.count(("fake-openai", "reviewer", "alpha")) == 2
    assert (run_dir / "logs" / "review-alpha-1.log").is_file()
    assert (run_dir / "logs" / "review-alpha-fix-1-1.log").is_file()
    assert [row["final_score"] for row in cli.Stats().decisions()] == [0.7, 1.0]
    assert [row["score"] for row in cli.TaskMemory().rows()] == [0.7, 1.0]
    assert all("accepted" in row["outcome_events"] for row in cli.Stats().decisions())
    assert [c for c in calls(fake) if c[1] == "planner"][0][3] == str(run_dir / "plan-1")
    assert not (run_dir / "plan-1").exists() and not (run_dir / "review" / "alpha").exists()
    # Settled exactly once per unit, graded, within this swarm.
    assert sorted(a[a.index("--decision") + 1] for a in settles) == sorted(
        row["decision_id"] for row in json.loads((swarm_dir(run_id) / "summary.json").read_text())["units"])
    assert len(settles) == 2 and all("--merged" in a and "--within-swarm" in a for a in settles)
    text = (run_dir / "summary.md").read_text()
    assert text.count("\n") <= 60 and f"ultra/{run_id}" in text and "codex (cross-family)" in text
    assert "codex: 5h 10.0 -> 10.0" in text
    assert capsys.readouterr().out.rstrip().endswith("Exit: 0")
    for name in ("plan.json", "manifest.json", "progress.json", "summary.json"):
        assert (run_dir / name).is_file()
    assert json.loads((run_dir / "progress.json").read_text())["state"] == "done"


def test_no_change_skips_review_and_merge_and_leaves_full_credit_for_its_peer(repo, fake, monkeypatch):
    # Arrange
    noop = unit("alpha", touches=["alpha.txt"], check="bash tests/passes.sh")
    units = [dict(row, shape="coding:implement") for row in (noop, two_units()[1])]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    settles = settle_recorder(monkeypatch)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert
    summary, run_dir = latest_run()
    progress = json.loads((run_dir / "progress.json").read_text())
    alpha, beta = summary["units"]
    assert rc == 0 and summary["integration"]["goal_check_passed"]
    assert alpha["state"] == progress["units"]["alpha"]["state"] == "no-change"
    assert alpha["settled"] is False and alpha["reason"] is None
    assert [role for _, role, uid, _ in calls(fake) if uid == "alpha"] == ["worker"]
    assert summary["integration"]["merged"] == ["beta"] and beta["settled"]
    assert summary["integration"]["no_change"] == ["alpha"] and summary["integration"]["unmerged"] == []
    assert "1 merged, 1 no-change" in (run_dir / "summary.md").read_text()
    decision = cli.Stats().decision(progress["units"]["alpha"]["decision_id"])
    assert decision["outcome_events"] == ["no-change"] and decision["final_score"] is None
    assert not decision["impression_recorded"]
    [settle] = settles
    peer = cli.Stats().decision(settle[settle.index("--decision") + 1])
    assert peer["swarm_share"] == peer["trial_weight"] == 1.0
    counts = cli._build_router().observed_counts("coding:implement", "moderate")
    assert counts["claude-work"] == pytest.approx((1, 0))


def test_swarm_leaves_credit_pending_until_ultra_grades_the_build(repo, fake, monkeypatch):
    # Arrange: interrupt before integration can produce a grade.
    write_plan(fake, plan([dict(row, shape="coding:implement") for row in two_units()]))

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(ultra, "_integrate", interrupt)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: even an interrupted run leaves no positive or negative evidence.
    assert rc == 130
    decisions = cli.Stats().decisions()
    assert len(decisions) == 2
    assert all(d["final_score"] is None and d["outcome_events"] == ["completed"] for d in decisions)
    assert all(d["status"] == "pending" and d["swarm_share"] == 0.5 for d in decisions)
    assert all(not d["impression_recorded"] and d["trial_weight"] == 0 for d in decisions)
    assert [row["score"] for row in cli.TaskMemory().rows()] == [None, None]
    assert cli._build_router().observed_counts("coding:implement", "moderate") == {}


def test_fix_loop_stops_after_two_passes_and_escalates_the_fixer(repo, fake):
    # Arrange: a confirmed finding nobody can fix (no fix instruction anywhere).
    write_plan(fake, plan(two_units()))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "alpha never fixed", "severity": "high", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}]))
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude")
    # Assert: two passes, author then the other family, then the unit fails and is not merged.
    summary, run_dir = latest_run()
    assert rc == 1
    alpha = next(row for row in summary["units"] if row["id"] == "alpha")
    assert alpha["state"] == "failed" and alpha["fix_passes"] == 2 and "confirmed finding" in alpha["reason"]
    fixers = [binary for binary, role, who, _ in calls(fake) if role == "fixer" and who == "alpha"]
    assert fixers == ["fake-anthropic", "fake-openai"]
    assert (run_dir / "logs" / "fix-alpha-2.log").is_file() and not (run_dir / "logs" / "fix-alpha-3.log").exists()
    assert summary["integration"]["merged"] == ["beta"]
    progress = json.loads((run_dir / "progress.json").read_text())
    assert progress["units"]["alpha"]["fixers"] == ["claude-work", "codex"]


@pytest.mark.parametrize("tier", ["trivial", "hard"])
def test_failed_check_gets_fixed_from_the_task_brief_and_reviewed(repo, fake, tier):
    # Arrange: beta's worker writes nothing, so its check fails; its brief says what a fix writes.
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha"),
             unit("beta", touches=["beta.txt"], fix="beta.txt beta", tier=tier)]
    write_plan(fake, plan(units))
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude")
    # Assert
    summary, _ = latest_run()
    beta = next(row for row in summary["units"] if row["id"] == "beta")
    assert rc == 0 and beta["state"] == "merged" and beta["fix_passes"] == 1
    assert beta["reviewer"] == "codex"
    assert [role for _, role, who, _ in calls(fake) if who == "beta"] == ["worker", "fixer", "reviewer"]


def test_failed_re_review_blocks_integration_and_credit(repo, fake):
    # Arrange: the reviewer crashes only when it sees the repaired branch tip.
    write_plan(fake, plan(two_units(), goal_check="bash tests/passes.sh"))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "bug", "severity": "high", "detail": "ultra-fake: fix alpha.txt fixed",
         "repro": "bash tests/repro_alpha.sh"}]))
    script = fake / "fake-openai"
    script.write_text(script.read_text().replace('  findings=', '  grep -qs fixed alpha.txt && exit 1\n  findings='))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: a passing goal check on the other unit cannot clear alpha.
    summary, run_dir = latest_run()
    alpha = json.loads((run_dir / "progress.json").read_text())["units"]["alpha"]
    assert rc == 1 and summary["integration"]["merged"] == ["beta"]
    assert alpha["state"] == "review failed" and "reviewer exited 1" in alpha["reason"]
    assert alpha["prior_reviews"][0]["confirmed"][0]["title"] == "bug"
    decision = cli.Stats().decision(alpha["decision_id"])
    assert decision["final_score"] == 0 and "accepted" not in decision["outcome_events"]


def test_fresh_review_can_use_only_the_remaining_fix_budget(repo, fake):
    # Arrange: the first fix passes the check but exposes a defect to the reviewer.
    alpha = unit("alpha", touches=["alpha.txt"], fix="alpha.txt broken")
    write_plan(fake, plan([alpha, two_units()[1]]))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "wrong content", "severity": "high", "detail": "ultra-fake: fix alpha.txt fixed",
         "repro": "bash tests/repro_alpha.sh"}]))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the second fixer is Codex, so its repair must go to another reviewer.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 0 and alpha["fix_passes"] == 2 and alpha["reviewer"] == "claude-work"
    assert [role for _, role, who, _ in calls(fake) if who == "alpha"] == [
        "worker", "fixer", "reviewer", "fixer", "reviewer"]
    assert cli.Stats().decisions()[0]["final_score"] == 0.4


def test_new_confirmed_bug_at_final_review_blocks_merge(repo, fake):
    # Arrange: the first repair makes the check pass, the second resolves a confirmed bug.
    alpha = unit("alpha", touches=["alpha.txt"], fix="alpha.txt broken")
    write_plan(fake, plan([alpha, two_units()[1]], goal_check="bash tests/passes.sh"))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "wrong content", "severity": "high", "detail": "ultra-fake: fix alpha.txt fixed",
         "repro": "bash tests/repro_alpha.sh"}]))
    (fake / "last-review.json").write_text(json.dumps([
        {"title": "new defect", "severity": "high", "detail": "still broken",
         "repro": "bash tests/fails_goal.sh"}]))
    script = fake / "fake-anthropic"
    script.write_text(script.read_text().replace('findings-$unit.json', 'last-review.json'))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and summary["integration"]["merged"] == ["beta"]
    assert alpha["fix_passes"] == 2 and alpha["confirmed_findings"] == 2
    assert alpha["state"] == "failed" and "confirmed finding" in alpha["reason"]
    assert cli.Stats().decisions()[0]["final_score"] == 0


def test_conflicting_units_are_marked_conflict(repo, fake):
    # Arrange: both units claim disjoint touches but edit shared.txt differently.
    units = [unit("alpha", touches=["alpha.txt"], write="shared.txt alpha", check="bash tests/passes.sh"),
             unit("beta", touches=["beta.txt"], write="shared.txt beta", check="bash tests/passes.sh")]
    write_plan(fake, plan(units, goal_check="bash tests/passes.sh"))
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude")
    # Assert: the first merges, the second conflicts and is abandoned; exit 1 despite a passing goal check.
    summary, _ = latest_run()
    by_id = {row["id"]: row for row in summary["units"]}
    assert by_id["alpha"]["state"] == "merged" and by_id["beta"]["state"] == "conflict"
    assert by_id["beta"]["reason"].startswith("merge conflict")
    assert summary["integration"]["goal_check_passed"] and rc == 1
    integration = Path(summary["integration"]["worktree"])
    assert git(integration, "status", "--porcelain") == ""
    assert (integration / "shared.txt").read_text() == "alpha\n"


def test_failing_goal_check_gets_one_integration_fix_pass_then_exit_1(repo, fake):
    # Arrange
    workers = [dict(row, shape="coding:implement") for row in two_units()]
    write_plan(fake, plan(workers, goal_check="bash tests/fails_goal.sh"))
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude")
    # Assert
    summary, run_dir = latest_run()
    assert rc == 1 and not summary["integration"]["goal_check_passed"]
    assert summary["integration"]["fix"]["arm"] == "claude-work"
    assert (run_dir / "logs" / "integration-fix.log").is_file()
    assert [who for _, role, who, _ in calls(fake) if role == "fixer"] == ["integration"]
    assert "FAILED (exit 1)" in (run_dir / "summary.md").read_text()
    assert all(row["state"] == "merged" for row in summary["units"])
    decisions = cli.Stats().decisions()
    assert len(decisions) == 2 and all(row["abandoned"] and row["final_score"] == 0 for row in decisions)
    assert all(row["trial_weight"] == row["swarm_share"] == 0.5 for row in decisions)
    assert all("accepted" not in row["outcome_events"] for row in decisions)
    assert [row["score"] for row in cli.TaskMemory().rows()] == [0, 0]
    counts = cli._build_router().observed_counts("coding:implement", "moderate")
    assert counts["claude-work"] == pytest.approx((0, 1))


def test_plan_only_writes_nothing_to_the_repo(repo, fake, capsys):
    # Arrange
    write_plan(fake, plan(two_units()))
    branches_before = git(repo, "branch", "--list")
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude", plan_only=True)
    # Assert: table printed, plan.json written, nothing dispatched, repo and branches untouched.
    out = capsys.readouterr().out
    assert rc == 0 and "alpha\tmoderate\tclaude-work\tbash tests/check_alpha.sh\talpha.txt" in out
    [run_dir] = list((state_dir() / "ultra").glob("*"))
    assert json.loads((run_dir / "plan.json").read_text())["arms"] == {"alpha": "claude-work", "beta": "claude-work"}
    assert not (run_dir / "manifest.json").exists() and not (state_dir() / "swarms").exists()
    assert [role for _, role, _, _ in calls(fake)] == ["planner"]
    assert git(repo, "branch", "--list") == branches_before and git(repo, "status", "--porcelain") == ""
    assert git(repo, "worktree", "list").count("\n") == 1
    assert json.loads((run_dir / "progress.json").read_text())["state"] == "planned"


def test_plan_only_json_prints_the_plan(repo, fake, capsys):
    write_plan(fake, plan(two_units()))
    rc = run_ultra("Create two files", repo=str(repo), host="claude", plan_only=True, json_out=True)
    payload = json.loads(capsys.readouterr().out.split("\n", 1)[1])
    assert rc == 0 and [u["id"] for u in payload["plan"]["units"]] == ["alpha", "beta"]
    assert payload["planner"] == "claude-work"


def test_bad_plan_is_replanned_once_with_the_problems(repo, fake, capsys):
    # Arrange: the first plan has a trivial check and a bad id; the second is sound.
    bad = plan([{"id": "Alpha", "task": "x", "check": "echo ok", "touches": ["alpha.txt"]}])
    write_plan(fake, bad, attempt=1)
    write_plan(fake, plan(two_units()), attempt=2)
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude", plan_only=True)
    # Assert
    [run_dir] = list((state_dir() / "ultra").glob("*"))
    assert rc == 0 and [role for _, role, _, _ in calls(fake)] == ["planner", "planner"]
    second_prompt = (run_dir / "logs" / "plan-2.log").read_text()
    assert "Problems with your previous plan" not in second_prompt  # the log holds output, not the prompt
    progress = json.loads((run_dir / "progress.json").read_text())
    assert any("not an allowed check" in p for p in progress["plan_problems"])
    assert any("id must match" in p for p in progress["plan_problems"])
    assert "re-planning once" in capsys.readouterr().out


def test_two_bad_plans_exit_2_without_touching_the_repo(repo, fake):
    write_plan(fake, plan([{"id": "alpha", "task": "x", "check": "curl http://x", "touches": ["/etc"]}]))
    rc = run_ultra("Create two files", repo=str(repo), host="claude")
    summary, _ = latest_run()
    assert rc == 2 and summary["state"] == "failed" and summary["units"] == []
    assert any("could not plan" in note for note in summary["notes"])
    assert git(repo, "worktree", "list").count("\n") == 1 and not (state_dir() / "swarms").exists()


def test_nothing_usable_exits_2(repo, fake, monkeypatch):
    monkeypatch.setattr(cli, "fetch_quota", lambda *a, **k: {"claude": "critical", "claude-work": "critical",
                                                            "codex": "critical"})
    rc = run_ultra("Create two files", repo=str(repo), host="claude")
    summary, _ = latest_run()
    assert rc == 2 and "no usable model" in summary["notes"][0] and not (fake / "calls.log").exists()


@pytest.mark.parametrize("args,reason", [
    (dict(repo="nowhere"), "not a git work tree"),
    (dict(base="no-such-rev"), "not a git work tree"),
    (dict(context="fork"), "brief or digest"),
])
def test_bad_inputs_exit_2_before_any_run_dir(repo, fake, tmp_path, capsys, args, reason):
    repo_arg = str(repo) if "repo" not in args else str(tmp_path / args.pop("repo"))
    rc = run_ultra("Create two files", repo=repo_arg, host="claude", **args)
    assert rc == 2 and reason in capsys.readouterr().err
    assert not (state_dir() / "ultra").exists()


# -- context ------------------------------------------------------------------

def transcript(home: Path, session: str, text: str) -> None:
    project = home / "projects" / "p"
    project.mkdir(parents=True)
    (project / f"{session}.jsonl").write_text(json.dumps(
        {"type": "user", "message": {"role": "user", "content": text}}) + "\n")


def test_digest_that_looks_private_falls_back_to_brief(repo, fake, tmp_path, monkeypatch):
    # Arrange: the transcript carries a credential.
    session = "abcdef12-3456-7890-abcd-ef1234567890"
    home = tmp_path / "claude-home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    transcript(home, session, "Use api_key=sk-live-1234567890abcdefXYZ for the deploy")
    write_plan(fake, plan(two_units()))
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude", context="digest", session=session,
                   plan_only=True)
    # Assert: brief, reason recorded, the digest file deleted, workers never told about it.
    [run_dir] = list((state_dir() / "ultra").glob("*"))
    context = json.loads((run_dir / "progress.json").read_text())["context"]
    assert rc == 0 and context["requested"] == "digest" and context["level"] == "brief"
    assert "refused" in context["note"]
    assert list((state_dir() / "digests").glob("*.md")) == []


def test_clean_digest_reaches_the_workers(repo, fake, tmp_path, monkeypatch):
    session = "abcdef12-3456-7890-abcd-ef1234567891"
    home = tmp_path / "claude-home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    transcript(home, session, "We decided alpha goes first and beta second.")
    write_plan(fake, plan(two_units()))
    rc = run_ultra("Create two files", repo=str(repo), host="claude", context="digest", session=session)
    summary, run_dir = latest_run()
    assert rc == 0 and summary["context"]["level"] == "digest"
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["shared"].startswith("Before you start, read the handoff digest at")
    [digest] = list((state_dir() / "digests").glob("*.md"))
    assert str(digest) in manifest["shared"]


# -- status and cancel --------------------------------------------------------

def test_status_shows_the_latest_run_and_a_named_one(repo, fake, capsys):
    write_plan(fake, plan(two_units()))
    run_ultra("Create two files", repo=str(repo), host="claude", plan_only=True)
    [run_dir] = list((state_dir() / "ultra").glob("*"))
    capsys.readouterr()
    assert ultra_status() == 0
    out = capsys.readouterr().out
    assert out.startswith(f"run {run_dir.name}: planned") and "alpha\tclaude-work\tplanned\t0" in out
    assert ultra_status(run_dir.name) == 0
    assert ultra_status("no-such-run") == 1 and ultra_status("Bad/ID") == 1


def test_status_without_runs_says_so(capsys):
    assert ultra_status() == 1
    assert "no ultra runs yet" in capsys.readouterr().err


def test_cancel_stops_recorded_processes_and_marks_the_run(tmp_path, capsys):
    # Arrange: a progress file for a "running" run whose only process is a sleeping child.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    run_id = "sleepy-20261105120000"
    directory = ultra_dir(run_id)
    directory.mkdir(parents=True)
    progress = {"schema": ultra.SCHEMA, "run_id": run_id, "goal": "g", "state": "running", "step": "fixing",
                "pid": os.getpid(), "pids": [child.pid], "units": {}, "started_at": "x", "updated_at": "x"}
    (directory / "progress.json").write_text(json.dumps(progress))
    try:
        # Act
        rc = ultra_cancel(run_id)
        # Assert: the child is gone, the run is cancelled, the caller itself was not signalled.
        assert rc == 0 and child.wait(timeout=10) != 0
        after = json.loads((directory / "progress.json").read_text())
        assert after["state"] == "cancelled" and after["pids"] == [] and after["exit_code"] == 130
        assert "stopped 1 process" in capsys.readouterr().out
        assert ultra_cancel(run_id) == 0 and "already finished" in capsys.readouterr().out
        assert ultra_cancel("missing-run") == 1
    finally:
        if child.poll() is None:
            child.kill()


# -- CLI ----------------------------------------------------------------------

def test_cli_ultra_subcommand_and_console_script(repo, fake, capsys):
    write_plan(fake, plan(two_units()))
    assert cli.main(["ultra", "Create two files", "--repo", str(repo), "--plan-only", "--max-units", "3"]) == 0
    assert cli.main_ultra(["status"]) == 0
    assert "planned" in capsys.readouterr().out
    assert cli.main_ultra(["cancel"]) == 2 and "usage: route ultra cancel RUN_ID" in capsys.readouterr().err
    assert cli.main_ultra([]) == 2 and "needs a goal" in capsys.readouterr().err
    assert cli.main_ultra(["status", "a", "b"]) == 2


def test_settle_outside_the_swarm_is_still_refused(repo, fake, monkeypatch):
    # Arrange: a finished run whose units the swarm settled.
    write_plan(fake, plan(two_units()))
    assert run_ultra("Create two files", repo=str(repo), host="claude") == 0
    summary, _ = latest_run()
    [decision_id] = {row["decision_id"] for row in json.loads(
        (swarm_dir(summary["run_id"]) / "summary.json").read_text())["units"] if row["id"] == "alpha"}
    # Act / Assert: a user cannot grade it again by hand; the orchestrator (naming its swarm) could.
    assert cli.main(["settle", "--decision", decision_id, "--fix-passes", "0", "--merged"]) == 2
    assert cli.main(["settle", "--decision", decision_id, "--fix-passes", "0", "--merged",
                     "--within-swarm", summary["run_id"]]) == 0


# -- guards --------------------------------------------------------------------

def test_throwaway_worktrees_change_git_metadata_one_at_a_time(repo, fake, monkeypatch):
    # Arrange: observe the locks supplied by the run, without serializing anything ourselves.
    write_plan(fake, plan(two_units()))
    reviewers = threading.Barrier(2, timeout=60)  # only a failure waits this long; a loaded machine needs the room
    review_locks, phases = {}, {}
    throwaway, run_git, dispatch = ultra._throwaway, ultra._git, cli._dispatch

    def observe_worktree(repo, path, rev, *, lock):
        if path.parent.name == "review":
            review_locks[path] = lock
            phases[path] = []
        return throwaway(repo, path, rev, lock=lock)

    def checked_git(cwd, *args):
        if args[:2] in (("worktree", "add"), ("worktree", "remove")):
            path = Path(args[3])  # worktree add --detach PATH or worktree remove --force PATH
            if path in review_locks:
                assert review_locks[path].locked(), f"unlocked worktree {args[1]} for {path}"
                phases[path].append(args[1])
        return run_git(cwd, *args)

    def parallel_dispatch(template, task, *, cwd, **kwargs):
        if cwd in review_locks:
            reviewers.wait()
            phases[cwd].append("review")
        return dispatch(template, task, cwd=cwd, **kwargs)

    monkeypatch.setattr(ultra, "_throwaway", observe_worktree)
    monkeypatch.setattr(ultra, "_git", checked_git)
    monkeypatch.setattr(cli, "_dispatch", parallel_dispatch)

    # Act
    rc = run_ultra("Create two files", repo=repo, max_parallel=2)

    # Assert: reviews overlapped, shared one lock for Git operations and left no worktrees.
    _, run_dir = latest_run()
    alpha, beta = (run_dir / "review" / uid for uid in ("alpha", "beta"))
    assert not reviewers.broken, "the two reviewers did not reach dispatch together"
    assert rc == 0
    assert review_locks[alpha] is review_locks[beta]
    registered = git(repo, "worktree", "list", "--porcelain")
    for path in (alpha, beta):
        assert phases[path] == ["add", "review", "remove"]
        assert not path.exists() and str(path) not in registered


def test_commits_refuse_any_branch_but_the_runs_own(repo, tmp_path):
    # Arrange: a worktree on ultra/x; a model then checks out another branch in it.
    worktree = tmp_path / "integration"
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "worktree", "add", "-b", "ultra/x", str(worktree), base)
    (worktree / "new.txt").write_text("kept\n")
    # Act / Assert: on the right branch the commit lands.
    assert ultra._commit_if_changed(worktree, "ok", branch="ultra/x", base_sha=base) is True
    assert ultra._commit_if_changed(worktree, "clean", branch="ultra/x", base_sha=base) is False
    git(worktree, "checkout", "-q", "-b", "other")
    (worktree / "new.txt").write_text("moved\n")
    with pytest.raises(ultra.CommitError, match="refs/heads/other, not refs/heads/ultra/x"):
        ultra._commit_if_changed(worktree, "nope", branch="ultra/x", base_sha=base)
    assert git(worktree, "status", "--porcelain").startswith(" M")
    git(worktree, "checkout", "-q", "--detach")
    assert "detached HEAD" in ultra._on_branch(worktree, "ultra/x")
    assert git(repo, "rev-parse", "HEAD").strip() == base


def test_carried_review_tests_skip_links_and_only_land_on_the_unit_branch(repo, tmp_path):
    # Arrange: a review worktree with a real new test, a link to a secret, and a test in a linked dir.
    base = git(repo, "rev-parse", "HEAD").strip()
    review_wt, unit_wt = tmp_path / "review", tmp_path / "unit"
    git(repo, "worktree", "add", "--detach", str(review_wt), base)
    git(repo, "worktree", "add", "-b", "unit-x", str(unit_wt), base)
    secret = tmp_path / "secret.txt"
    secret.write_text("SYNTHETIC\n")
    (review_wt / "tests" / "test_real.sh").write_text("true\n")
    (review_wt / "tests" / "leak.py").symlink_to(secret)
    (review_wt / "tests" / "linked").symlink_to(tmp_path)
    (unit_wt / "tests" / "test_taken.sh").symlink_to(secret)  # the unit side may not be a link either
    (review_wt / "tests" / "test_taken.sh").write_text("true\n")
    # Act
    carried = ultra._carry_review_tests(review_wt, unit_wt, "x", branch="unit-x")
    # Assert: only the regular file travelled, committed on the unit branch; the base is untouched.
    assert carried == ["tests/test_real.sh"]
    assert git(unit_wt, "show", "unit-x:tests/test_real.sh") == "true\n"
    assert not (unit_wt / "tests" / "leak.py").exists() and not (unit_wt / "tests" / "secret.txt").exists()
    assert git(repo, "rev-parse", "HEAD").strip() == base
    assert git(repo, "status", "--porcelain") == ""


def test_settle_weight_must_be_a_share():
    assert cli._weight_arg("0.5") == 0.5 and cli._weight_arg("1") == 1.0
    for bad in ("0", "1.5", "-1", "x"):
        with pytest.raises(Exception):
            cli._weight_arg(bad)


# -- artefacts, scope and conflicts (the dogfooding failure) -------------------

def tracked(repo, ref):
    return git(repo, "ls-tree", "-r", "--name-only", ref).split()


def artefacts_in(paths):
    return [p for p in paths if "__pycache__" in p or p.endswith((".pyc", ".coverage")) or ".pytest_cache" in p]


def test_three_units_whose_checks_write_pyc_files_all_merge(repo, fake):
    # Arrange: the live failure: disjoint sources, but every check writes __pycache__ with different bytes.
    units = [unit(name, touches=[f"{name}.txt"], write=f"{name}.txt {name}", check=f"bash tests/check_pyc_{name}.sh")
             for name in ("alpha", "beta", "gamma")]
    write_plan(fake, plan(units, goal_check="bash tests/check_goal3.sh"))
    # Act
    rc = run_ultra("Three files", repo=str(repo), host="claude")
    # Assert: all three merged, the goal check passed on 3 of 3, and no artefact is tracked anywhere.
    summary, run_dir = latest_run()
    assert rc == 0, (run_dir / "summary.md").read_text()
    assert summary["integration"]["merged"] == ["alpha", "beta", "gamma"] and summary["integration"]["unmerged"] == []
    assert all(row["state"] == "merged" for row in summary["units"])
    run_id = summary["run_id"]
    assert artefacts_in(tracked(repo, f"ultra/{run_id}")) == []
    for name in ("alpha", "beta", "gamma"):
        assert artefacts_in(tracked(repo, f"swarm/{run_id}/{name}")) == []
        assert (Path(swarm_dir(run_id)) / "wt" / name / "__pycache__" / "x.pyc").read_text() == name
    text = (run_dir / "summary.md").read_text()
    assert "Goal check `bash tests/check_goal3.sh`: passed on 3 of 3 units" in text
    assert "Result: complete: all 3 units merged and the goal check passed" in text


def test_artefacts_a_worker_committed_itself_do_not_block_the_merge(repo, fake):
    # Arrange: both workers run their check and commit with `git add -A`, pyc files included.
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/check_pyc_alpha.sh"),
             unit("beta", touches=["beta.txt"], write="beta.txt beta", check="bash tests/check_pyc_beta.sh")]
    for row in units:
        row["task"] += f" ultra-fake: selfcommit tests/check_pyc_{row['id']}.sh"
    write_plan(fake, plan(units))
    # Act
    rc = run_ultra("Two files", repo=str(repo), host="claude")
    # Assert: the add/add conflict on the .pyc files is settled without a model; both units merge.
    summary, run_dir = latest_run()
    run_id = summary["run_id"]
    assert "__pycache__/x.pyc" in tracked(repo, f"swarm/{run_id}/beta")  # the worker really did commit it
    assert rc == 0 and summary["integration"]["merged"] == ["alpha", "beta"]
    assert any("artefact conflict(s) dropped" in note for note in summary["notes"])
    assert "merger" not in [role for _, role, _, _ in calls(fake)]
    assert git(repo, "status", "--porcelain") == ""


def test_real_conflict_gets_one_integrator_pass(repo, fake):
    # Arrange: both units edit shared.txt; beta's brief tells the merger what the resolution is.
    units = [unit("alpha", touches=["alpha.txt"], write="shared.txt alpha", check="bash tests/passes.sh"),
             unit("beta", touches=["beta.txt"], write="shared.txt beta", check="bash tests/passes.sh")]
    units[1]["task"] += " ultra-fake: merge shared.txt merged"
    write_plan(fake, plan(units, goal_check="bash tests/passes.sh"))
    head_before = git(repo, "rev-parse", "HEAD").strip()
    # Act
    rc = run_ultra("Two files", repo=str(repo), host="claude")
    # Assert: one merger pass on beta, the merge committed with both parents, base untouched.
    summary, run_dir = latest_run()
    run_id = summary["run_id"]
    assert rc == 0, (run_dir / "summary.md").read_text()
    assert summary["integration"]["merged"] == ["alpha", "beta"]
    assert git(repo, "show", f"ultra/{run_id}:shared.txt") == "merged\n"
    mergers = [(binary, who) for binary, role, who, _ in calls(fake) if role == "merger"]
    assert mergers == [("fake-anthropic", "beta")]
    assert (run_dir / "logs" / "merge-beta.log").is_file()
    parents = git(repo, "log", "-1", "--format=%P", f"ultra/{run_id}").split()
    assert len(parents) == 2 and git(repo, "rev-parse", f"swarm/{run_id}/beta").strip() in parents
    progress = json.loads((run_dir / "progress.json").read_text())
    assert progress["units"]["beta"]["resolver"] == "claude-work"
    assert git(repo, "rev-parse", "HEAD").strip() == head_before
    assert "passed on 2 of 2 units" in (run_dir / "summary.md").read_text()


def test_failed_integrator_pass_restores_the_branch_and_reports_the_partial_merge(repo, fake):
    # Arrange: a real conflict the merger leaves full of markers (no merge instruction anywhere).
    units = [unit("alpha", touches=["alpha.txt"], write="shared.txt alpha", check="bash tests/passes.sh"),
             unit("beta", touches=["beta.txt"], write="shared.txt beta", check="bash tests/passes.sh")]
    write_plan(fake, plan(units, goal_check="bash tests/passes.sh"))
    # Act
    rc = run_ultra("Two files", repo=str(repo), host="claude")
    # Assert: beta is a conflict, the worktree is back on alpha's merge, and the goal check is not oversold.
    summary, run_dir = latest_run()
    run_id = summary["run_id"]
    beta = next(row for row in summary["units"] if row["id"] == "beta")
    assert rc == 1 and beta["state"] == "conflict" and "left conflict markers" in beta["reason"]
    assert [who for _, role, who, _ in calls(fake) if role == "merger"] == ["beta"]
    integration = Path(summary["integration"]["worktree"])
    assert git(integration, "status", "--porcelain") == ""
    assert not (integration / ".git" / "MERGE_HEAD").exists()
    assert git(repo, "show", f"ultra/{run_id}:shared.txt") == "alpha\n"
    assert git(repo, "log", "--format=%s", f"ultra/{run_id}").split("\n")[0] == f"ultra({run_id}): merge alpha"
    assert summary["integration"]["goal_check_passed"] and summary["integration"]["unmerged"] == ["beta"]
    text = (run_dir / "summary.md").read_text()
    assert "Goal check `bash tests/passes.sh`: passed on 1 of 2 units (1 not merged: beta)" in text
    assert "Result: INCOMPLETE: 1 of 2 units not merged" in text and "Result: complete" not in text


def test_out_of_scope_paths_are_recorded_after_the_worker_and_after_a_fix(repo, fake):
    # Arrange: alpha strays outside its touches; beta's fix adds a stray file; gamma stays inside its directory.
    alpha = unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha")
    alpha["task"] += " ultra-fake: write extra/notes.txt stray"
    beta = unit("beta", touches=["beta.txt"], fix="beta.txt beta")
    beta["task"] += " ultra-fake: fix stray.txt x"
    gamma = unit("gamma", touches=["gamma/"], write="gamma/gamma.txt g", check="bash tests/passes.sh")
    write_plan(fake, plan([alpha, beta, gamma]))
    # Act
    rc = run_ultra("Three files", repo=str(repo), host="claude")
    # Assert: recorded and shown, but no unit fails for it.
    summary, run_dir = latest_run()
    by_id = {row["id"]: row for row in summary["units"]}
    assert rc == 0 and all(row["state"] == "merged" for row in by_id.values())
    assert by_id["alpha"]["out_of_scope"] == ["extra/notes.txt"]
    assert by_id["beta"]["out_of_scope"] == ["stray.txt"] and by_id["beta"]["fix_passes"] == 1
    assert by_id["gamma"]["out_of_scope"] == []
    text = (run_dir / "summary.md").read_text()
    assert "| alpha | claude-work | codex (cross-family) | 0 | 0 | extra/notes.txt | merged |" in text
    assert "| gamma | claude-work | codex (cross-family) | 0 | 0 | - | merged |" in text


def test_out_of_scope_rules():
    changed = ["pkg/a.py", "pkg/sub/b.py", "tests/test_a.py", "tests/test_review.py", "README.md", "pkg2/x.py"]
    assert ultra.out_of_scope(changed, ["pkg/", "tests/test_a.py"], ["tests/test_review.py"]) == ["README.md", "pkg2/x.py"]
    assert ultra.out_of_scope(changed, ["pkg", "tests"]) == ["README.md", "pkg2/x.py"]
    assert ultra.out_of_scope([], ["pkg"]) == []


def test_is_artefact_matches_build_output_only():
    for path in ("__pycache__/x.pyc", "tests/__pycache__/__init__.cpython-314.pyc", "a/b.pyo", ".pytest_cache/v",
                 "node_modules/x/y.js", ".DS_Store", "src/.DS_Store", ".coverage", ".coverage.123",
                 "pkg.egg-info/PKG-INFO", "src/.mypy_cache/3.12/a.json", ".ruff_cache/x"):
        assert swarm_dispatch.is_artefact(path), path
    for path in ("src/pkg/cache.py", "tests/test_pycache.py", "node_modules.md", "coverage.xml", "pyc/real.py"):
        assert not swarm_dispatch.is_artefact(path), path


def test_checks_run_without_writing_bytecode(monkeypatch):
    from route.ultra_safety import safe_env
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "")
    assert safe_env()["PYTHONDONTWRITEBYTECODE"] == "1" and safe_env({})["PYTHONDONTWRITEBYTECODE"] == "1"


def test_status_counts_the_units_the_goal_check_covered(repo, fake, capsys):
    write_plan(fake, plan(two_units()))
    run_ultra("Create two files", repo=str(repo), host="claude")
    capsys.readouterr()
    assert ultra_status() == 0
    assert "goal check passed on 2 of 2 units" in capsys.readouterr().out
