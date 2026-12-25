"""``route ultra`` end to end, with shell scripts standing in for every model.

The fake arm reads its role off the prompt it is given: a planner prompt gets
the manifest from a file, a review prompt gets findings from a file (a numbered
file for a unit's nth review, when there is one, with any new test files that
review writes), and worker and fixer prompts
carry ``ultra-fake: write PATH CONTENT`` instructions. Nothing
here reaches a network or a real model; quota is monkeypatched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace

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
  n=$(cat "$FAKE_DIR/reviews-$unit.count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$FAKE_DIR/reviews-$unit.count"
  findings="$FAKE_DIR/findings-$unit-$n.json"; [ -f "$findings" ] || findings="$FAKE_DIR/findings-$unit.json"
  [ -d "$FAKE_DIR/review-tests-$unit-$n" ] && cp -R "$FAKE_DIR/review-tests-$unit-$n/." tests/
  echo "ULTRA-FINDINGS-BEGIN"; if [ -f "$findings" ]; then cat "$findings"; else echo "[]"; fi; echo "ULTRA-FINDINGS-END"; exit 0
fi
verb=write; [ "$role" = fixer ] && verb=fix; [ "$role" = merger ] && verb=merge
printf '%s\n' "$prompt" | grep -o "ultra-fake: $verb [^ ]* [^ ]*" | sort -u | while read -r _ _ path content; do
  mkdir -p "$(dirname "$path")"; printf '%s\n' "$content" > "$path"
done
# A model that reaches its usage cap part of the way through: what it wrote stays in the tree.
if [ -f "$FAKE_DIR/cap-after-$role" ]; then cat "$FAKE_DIR/cap-after-$role"; exit 1; fi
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


def fixable(*numbers, severity="medium"):
    """Findings a fixer can repair: each names the file whose absence its repro reports."""
    return [{"title": f"defect {n}", "severity": severity, "detail": f"ultra-fake: fix fix-{n}.txt done",
             "repro": f"bash tests/repro_{n}.sh"} for n in numbers]


def add_repros(repo, count):
    """Commit ``count`` repro scripts to the base; each fails until its own file exists."""
    for n in range(1, count + 1):
        (repo / "tests" / f"repro_{n}.sh").write_text(f"#!/bin/sh\ntest -s fix-{n}.txt\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "repro scripts")


SUITE = "for t in tests/new_*.sh; do [ -e \"$t\" ] || continue; sh \"$t\" || exit 1; done"


def add_suite(repo):
    """A check that runs every tests/new_*.sh, as `pytest tests/` runs every test file."""
    (repo / "tests" / "suite.sh").write_text(f"#!/bin/sh\n{SUITE}\n")
    (repo / "tests" / "suite_goal.sh").write_text(f"#!/bin/sh\n{SUITE}\ntest -s alpha.txt && test -s beta.txt\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "suite checks")


def review_writes(fake, unit_id, nth, name, body, findings):
    """The unit's nth review adds tests/NAME and reports ``findings``."""
    folder = fake / f"review-tests-{unit_id}-{nth}"
    folder.mkdir()
    (folder / name).write_text(f"#!/bin/sh\n{body}\n")
    (fake / f"findings-{unit_id}-{nth}.json").write_text(json.dumps(findings))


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
    # Assert: two passes, author then the other family; nothing improved, so no third, and it is not merged.
    summary, run_dir = latest_run()
    assert rc == 1
    alpha = next(row for row in summary["units"] if row["id"] == "alpha")
    assert alpha["state"] == "open" and alpha["fix_passes"] == 2 and "confirmed finding" in alpha["reason"]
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
    assert alpha["state"] == "open" and "confirmed finding" in alpha["reason"]
    assert cli.Stats().decisions()[0]["final_score"] == 0


# -- what is kept when findings are left ---------------------------------------

def test_a_unit_whose_reviews_keep_finding_fewer_bugs_earns_more_passes_and_merges(repo, fake, monkeypatch):
    # Arrange: alpha's four reviews find 5, 3, 1 and 0 bugs; every fix repairs what it was shown.
    add_repros(repo, 9)
    write_plan(fake, plan(two_units()))
    for nth, numbers in enumerate([(1, 2, 3, 4, 5), (6, 7, 8), (9,), ()], 1):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(*numbers)))
    settles = settle_recorder(monkeypatch)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: a third pass was earned, the last review was clean, and the unit is in the result.
    summary, run_dir = latest_run()
    alpha = summary["units"][0]
    assert rc == 0, (run_dir / "summary.md").read_text()
    assert summary["integration"]["merged"] == ["alpha", "beta"]
    assert alpha["state"] == "merged" and alpha["fix_passes"] == 3 and alpha["confirmed_findings"] == 9
    assert alpha["open_findings"] == [] and summary["open"] is None
    assert [role for _, role, who, _ in calls(fake) if who == "alpha"] == [
        "worker", "reviewer", "fixer", "reviewer", "fixer", "reviewer", "fixer", "reviewer"]
    assert all("--merged" in argv for argv in settles)
    assert cli.Stats().decisions()[0]["final_score"] == 0.1


def test_a_unit_that_stops_improving_gets_no_extra_pass(repo, fake):
    # Arrange: three bugs, then three different ones, then three more: never fewer.
    add_repros(repo, 9)
    write_plan(fake, plan(two_units()))
    for nth, numbers in enumerate([(1, 2, 3), (4, 5, 6), (7, 8, 9)], 1):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(*numbers)))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and alpha["fix_passes"] == 2 and alpha["state"] == "open"
    assert summary["integration"]["merged"] == ["beta"]


def test_extra_passes_stop_at_four_even_while_improving(repo, fake):
    # Arrange: 5, 4, 3, 2, then 1 bug: better every time, and still not clean after four passes.
    add_repros(repo, 15)
    write_plan(fake, plan(two_units()))
    for nth, numbers in enumerate([(1, 2, 3, 4, 5), (6, 7, 8, 9), (10, 11, 12), (13, 14), (15,)], 1):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(*numbers)))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert
    summary, run_dir = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and alpha["fix_passes"] == 4 and alpha["state"] == "open"
    assert [finding["title"] for finding in alpha["open_findings"]] == ["defect 15"]
    assert not (run_dir / "logs" / "fix-alpha-5.log").exists()


def test_only_low_findings_left_merges_the_unit_and_lists_them_as_a_partial(repo, fake, monkeypatch):
    # Arrange: a low finding no fixer can repair; the unit's check passes throughout.
    write_plan(fake, plan(two_units()))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}]))
    settles = settle_recorder(monkeypatch)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: merged and listed, but the run is not clean and the model gets no win for it.
    summary, run_dir = latest_run()
    alpha, beta = summary["units"]
    assert rc == 1 and summary["exit_code"] == 1
    assert summary["integration"]["merged"] == ["alpha", "beta"] and summary["integration"]["goal_check_passed"]
    assert alpha["state"] == "merged" and alpha["fix_passes"] == 2
    assert alpha["open_findings"] == [{"title": "alpha wording", "severity": "low", "detail": "unfixable",
                                       "repro": "bash tests/repro_alpha.sh"}]
    assert beta["open_findings"] == [] and summary["open"] is None
    assert git(repo, "show", f"ultra/{summary['run_id']}:alpha.txt") == "alpha\n"
    text = (run_dir / "summary.md").read_text()
    assert "1 low finding left open" in text
    assert "- alpha (merged) [low] alpha wording: `bash tests/repro_alpha.sh`" in text
    assert summary["merge_command"] == f"git merge --no-ff ultra/{summary['run_id']}"
    by_decision = {argv[argv.index("--decision") + 1]: argv for argv in settles}
    assert "--merged" not in by_decision[alpha["decision_id"]] and "--abandoned" not in by_decision[alpha["decision_id"]]
    assert "--merged" in by_decision[beta["decision_id"]]
    decision = cli.Stats().decision(alpha["decision_id"])
    assert decision["status"] == "graded" and decision["final_score"] == 0.2 and decision["fix_passes"] == 2
    assert not {"accepted", "merged"} & set(decision["outcome_events"])


def test_a_partial_after_three_passes_records_three_and_still_scores_above_abandoned(repo, fake):
    # Arrange: low findings going 3, 2, 1, 1: a third pass is earned, and one finding is left.
    add_repros(repo, 7)
    write_plan(fake, plan(two_units()))
    for nth, numbers in enumerate([(1, 2, 3), (4, 5), (6,), (7,)], 1):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(*numbers, severity="low")))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert
    summary, _ = latest_run()
    alpha = summary["units"][0]
    decision = cli.Stats().decision(alpha["decision_id"])
    assert rc == 1 and alpha["state"] == "merged" and alpha["fix_passes"] == 3
    assert decision["fix_passes"] == 3 and decision["final_score"] == 0.05 and decision["status"] == "graded"


def test_low_findings_do_not_merge_a_fix_that_no_reviewer_has_seen(repo, fake):
    # Arrange: the fixer changes alpha without repairing the low finding, and the reviewer
    # crashes when it is asked to look at what the fixer left.
    alpha = unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", fix="alpha.txt changed")
    write_plan(fake, plan([alpha, two_units()[1]]))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}]))
    for name in ("fake-anthropic", "fake-openai"):
        script = fake / name
        script.write_text(script.read_text().replace('  findings=', '  grep -qs changed alpha.txt && exit 1\n  findings=', 1))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: a reviewer that did not answer has not cleared the fix.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and summary["integration"]["merged"] == ["beta"]
    assert alpha["state"] == "review failed" and summary["open"] is None


def test_a_high_finding_from_the_last_review_is_not_lost_behind_a_low_one_with_the_same_repro(repo, fake):
    # Arrange: the fixer changes alpha without repairing it, so it is reviewed once more; that
    # review confirms the low finding again and a high one that the same command shows.
    alpha = unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", fix="alpha.txt changed")
    write_plan(fake, plan([alpha, two_units()[1]]))
    low = {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}
    high = {"title": "data loss", "severity": "high", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}
    (fake / "findings-alpha-1.json").write_text(json.dumps([low]))
    (fake / "findings-alpha-2.json").write_text(json.dumps([{**low, "severity": "medium"}, high]))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the worse grading of the repeated finding and the new one both count.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and summary["integration"]["merged"] == ["beta"]
    assert alpha["state"] == "open" and "1 high, 1 medium" in alpha["reason"]
    assert alpha["open_findings"] == [{**low, "severity": "medium"}, high]
    assert summary["open"]["merged"] == ["alpha"]


def test_the_reviewers_tests_stay_out_of_a_result_that_has_a_low_finding_left(repo, fake, monkeypatch):
    # Arrange: alpha's check and the goal check run every tests/new_*.sh. Each of three reviews
    # adds one failing test with a low finding; each fix repairs the one it was shown.
    add_suite(repo)
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/suite.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/suite_goal.sh"))
    for nth in (1, 2, 3):
        review_writes(fake, "alpha", nth, f"new_{nth}.sh", f"test -s fix-{nth}.txt", [
            {"title": f"defect {nth}", "severity": "low", "detail": f"ultra-fake: fix fix-{nth}.txt done",
             "repro": f"bash tests/new_{nth}.sh"}])
    settles = settle_recorder(monkeypatch)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: alpha merges without the tests reviewers added, so the goal check passes and beta keeps its credit.
    summary, run_dir = latest_run()
    alpha, beta = summary["units"]
    result = f"ultra/{summary['run_id']}"
    assert rc == 1 and summary["integration"]["merged"] == ["alpha", "beta"]
    assert summary["integration"]["goal_check_passed"] and summary["integration"]["fix"] is None
    assert [finding["title"] for finding in alpha["open_findings"]] == ["defect 3"]
    on_result = git(repo, "ls-tree", "-r", "--name-only", result).split()
    assert not [path for path in on_result if path.startswith("tests/new_")]
    aside = alpha["tests_left_out"]
    assert aside["paths"] == ["tests/new_1.sh", "tests/new_2.sh", "tests/new_3.sh"]
    assert "test -s fix-3.txt" in git(repo, "show", f"{aside['from']}:tests/new_3.sh")
    assert alpha["result_sha"] == git(repo, "rev-parse", alpha["branch"]).strip()
    assert git(repo, "diff", "--name-only", aside["from"], alpha["result_sha"]).split() == aside["paths"]
    text = (run_dir / "summary.md").read_text()
    assert f"`git checkout {aside['from'][:12]} -- tests/new_1.sh tests/new_2.sh tests/new_3.sh`" in text
    by_decision = {argv[argv.index("--decision") + 1]: argv for argv in settles}
    assert "--merged" in by_decision[beta["decision_id"]]
    assert cli.Stats().decision(beta["decision_id"])["final_score"] == 1.0
    assert cli.Stats().decision(alpha["decision_id"])["final_score"] > 0


def test_a_failing_test_the_last_review_added_without_naming_it_stays_out_of_the_result(repo, fake):
    # Arrange: two fixes each clear what they were shown. The review of the second adds a failing
    # test next to a low finding whose repro is another command; no pass is left to run the check again.
    add_suite(repo)
    add_repros(repo, 3)
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/suite.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/suite_goal.sh"))
    for nth in (1, 2):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(nth, severity="low")))
    review_writes(fake, "alpha", 3, "new_stray.sh", "false", fixable(3, severity="low"))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the check is run again on the commit that would merge, and the test goes no further.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and summary["integration"]["merged"] == ["alpha", "beta"]
    assert summary["integration"]["goal_check_passed"]
    assert alpha["state"] == "merged" and [finding["title"] for finding in alpha["open_findings"]] == ["defect 3"]
    assert alpha["tests_left_out"]["paths"] == ["tests/new_stray.sh"]
    assert "tests/new_stray.sh" not in git(repo, "ls-tree", "-r", "--name-only", f"ultra/{summary['run_id']}").split()


@pytest.mark.parametrize("reviewer_adds_a_test", [False, True])
def test_a_check_that_moves_the_branch_does_not_get_the_unit_reported_as_merged(repo, fake, reviewer_adds_a_test):
    # Arrange: from the last review on, alpha's check resets the branch it runs on and still passes.
    (repo / "tests" / "check_resets.sh").write_text(
        f'#!/bin/sh\n[ "$(cat {fake}/reviews-alpha.count 2>/dev/null || echo 0)" -ge 3 ] && git reset -q --hard main\nexit 0\n')
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that resets the branch")
    add_repros(repo, 3)
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/check_resets.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    for nth in (1, 2):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(nth, severity="low")))
    if reviewer_adds_a_test:
        review_writes(fake, "alpha", 3, "new_stray.sh", "false", fixable(3, severity="low"))
    else:
        (fake / "findings-alpha-3.json").write_text(json.dumps(fixable(3, severity="low")))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: alpha is not called merged, and its work still stands on its own branch.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and summary["integration"]["merged"] == ["beta"] and alpha["state"] == "failed"
    assert alpha["reason"] == "the unit could not be kept: its check moved the branch it ran on"
    assert git(repo, "show", f"{alpha['branch']}:alpha.txt") == "alpha\n"


def test_a_unit_whose_check_fails_after_its_last_review_is_not_kept(repo, fake):
    # Arrange: as above, but the last finding is a high one, so alpha would be kept with the
    # reviewer's test, and from that review on its check fails with or without that test (the
    # test leaves a marker that the check also looks for).
    add_suite(repo)
    add_repros(repo, 3)
    marker = fake / "broken"
    (repo / "tests" / "suite_marker.sh").write_text(f"#!/bin/sh\n{SUITE}\ntest ! -e {marker}\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that a marker breaks")
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/suite_marker.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    for nth in (1, 2):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(nth, severity="low")))
    review_writes(fake, "alpha", 3, "new_stray.sh", f"touch {marker}; false", fixable(3, severity="high"))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: its check does not pass on the commit it would be kept at, so it is neither merged nor open.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and summary["integration"]["merged"] == ["beta"] and summary["open"] is None
    assert alpha["state"] == "failed" and alpha["fix_passes"] == 2
    assert alpha["reason"] == "check exit 1 after the last review; 1 confirmed finding(s) remain"
    assert git(repo, "status", "--porcelain") == ""
    assert "tests/new_stray.sh" in git(repo, "ls-tree", "-r", "--name-only", alpha["branch"]).split()


WEEKLY_LIMIT = "You've hit your weekly limit · resets Nov 24 at 9am (Europe/London).\n"


def test_a_failing_review_test_that_only_the_goal_check_runs_stays_out_of_the_result(repo, fake, monkeypatch):
    # Arrange: alpha's own check does not run the test the review adds, the goal check does, and
    # the finding's command runs the whole suite instead of naming the file.
    add_suite(repo)
    write_plan(fake, plan(two_units(), goal_check="bash tests/suite_goal.sh"))
    review_writes(fake, "alpha", 1, "new_edge case.sh", "false", [
        {"title": "edge case", "severity": "low", "detail": "unfixable", "repro": "bash tests/suite.sh"}])
    settle_recorder(monkeypatch)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the failing test is not in the result, so the goal check passes and beta keeps its credit.
    summary, run_dir = latest_run()
    alpha, beta = summary["units"]
    assert rc == 1 and summary["integration"]["merged"] == ["alpha", "beta"]
    assert summary["integration"]["goal_check_passed"] and summary["integration"]["fix"] is None
    aside = alpha["tests_left_out"]
    assert aside["paths"] == ["tests/new_edge case.sh"]
    assert "new_edge" not in git(repo, "ls-tree", "-r", "--name-only", f"ultra/{summary['run_id']}")
    assert f"`git checkout {aside['from'][:12]} -- 'tests/new_edge case.sh'`" in (run_dir / "summary.md").read_text()
    assert cli.Stats().decision(beta["decision_id"])["final_score"] == 1.0
    assert cli.Stats().decision(alpha["decision_id"])["final_score"] > 0


def test_what_a_fixer_wrote_before_its_usage_cap_never_reaches_the_result(repo, fake):
    # Arrange: every fixer rewrites alpha.txt, adds a file, and then answers with a usage cap.
    add_suite(repo)
    alpha = unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", fix="alpha.txt half-done-unreviewed")
    write_plan(fake, plan([alpha, two_units()[1]], goal_check="bash tests/suite_goal.sh"))
    review_writes(fake, "alpha", 1, "new_1.sh", "grep -q fixed alpha.txt", [
        {"title": "alpha wording", "severity": "low", "detail": "ultra-fake: fix scratch.txt half-done",
         "repro": "bash tests/new_1.sh"}])
    (fake / "cap-after-fixer").write_text(WEEKLY_LIMIT)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: alpha is kept as it was reviewed. Nothing the capped fixers left is committed or checked.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    result = f"ultra/{summary['run_id']}"
    assert [call[1] for call in calls(fake)].count("fixer") >= 1
    assert rc == 1 and summary["integration"]["merged"] == ["alpha", "beta"] and alpha["fix_passes"] == 0
    assert git(repo, "show", f"{result}:alpha.txt") == "alpha\n"
    assert "scratch.txt" not in git(repo, "ls-tree", "-r", "--name-only", result).split()
    aside = alpha["tests_left_out"]
    assert git(repo, "diff", "--name-only", aside["from"], alpha["result_sha"]).split() == ["tests/new_1.sh"]


@pytest.mark.parametrize("wrote", ["undone", ""])
def test_a_commit_a_fixer_made_before_its_usage_cap_never_reaches_the_result(repo, fake, wrote):
    # Arrange: the first pass repairs a high finding and leaves a low one. In the second pass the
    # only fixer undoes that repair (or empties the file alpha's check needs), commits it itself
    # and then answers with a usage cap. The reviewer has nothing more to say.
    write_plan(fake, plan(two_units()))
    low = {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/fails_goal.sh"}
    (fake / "findings-alpha-1.json").write_text(json.dumps([
        {"title": "data loss", "severity": "high", "detail": "ultra-fake: fix alpha.txt fixed",
         "repro": "bash tests/repro_alpha.sh"}, low]))
    (fake / "cap").write_text(WEEKLY_LIMIT)
    script = fake / "fake-anthropic"
    script.write_text(script.read_text().replace("verb=write;", f"""case "$prompt" in *"Fix pass 2"*)
  printf '{wrote}' > alpha.txt; git commit -q -a -m "half a fix"; cat "$FAKE_DIR/cap"; exit 1 ;; esac
verb=write;""", 1))

    # Act
    rc = run_ultra("Create two files", repo=repo, pin=["claude-work"])

    # Assert: alpha is kept as the first pass left it, with the repair, and only the low finding is open.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert [call[1] for call in calls(fake)].count("fixer") == 2
    assert rc == 1 and alpha["state"] == "merged" and alpha["fix_passes"] == 1, alpha["reason"]
    assert alpha["open_findings"] == [low]
    assert git(repo, "show", f"ultra/{summary['run_id']}:alpha.txt") == "fixed\n"
    assert "half a fix" not in git(repo, "log", "--format=%s", alpha["branch"])


def test_a_check_that_switches_branch_never_costs_that_branch_a_commit(repo, fake):
    # Arrange: once the reviewers' test is gone, alpha's check moves its worktree to a branch of
    # somebody else's and fails there.
    git(repo, "checkout", "-q", "-b", "precious")
    (repo / "precious.txt").write_text("work\n")
    git(repo, "add", "precious.txt")
    git(repo, "commit", "-q", "-m", "precious work")
    precious = git(repo, "rev-parse", "precious").strip()
    git(repo, "checkout", "-q", "main")
    (repo / "tests" / "check_switches.sh").write_text(
        "#!/bin/sh\n[ -e tests/new_1.sh ] || [ ! -e ../../../reviewed ] || { git checkout -q precious; exit 1; }\n"
        "test -s alpha.txt\n".replace("../../../reviewed", str(fake / "reviews-alpha.count")))
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that switches branch")
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/check_switches.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    review_writes(fake, "alpha", 1, "new_1.sh", "false", [
        {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/new_1.sh"}])

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: alpha is not kept, and the other branch still has its work.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert git(repo, "rev-parse", "precious").strip() == precious
    assert rc == 1 and alpha["state"] == "failed" and "refs/heads/precious" in alpha["reason"]
    assert summary["integration"]["merged"] == ["beta"]


def test_what_a_check_rewrites_before_the_last_review_stays_out_of_the_result(repo, fake):
    # Arrange: alpha's check appends to the tracked shared.txt on every run. The fix leaves a low
    # finding, so the check runs once more and then a last review adds a test.
    (repo / "tests" / "check_appends.sh").write_text("#!/bin/sh\necho run >> shared.txt\ntest -s alpha.txt\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that rewrites a tracked file")
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", fix="alpha.txt changed",
                  check="bash tests/check_appends.sh"), two_units()[1]]
    write_plan(fake, plan(units))
    low = {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}
    (fake / "findings-alpha-1.json").write_text(json.dumps([low]))
    review_writes(fake, "alpha", 2, "new_1.sh", "false", [low])

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the commit that carries the reviewer's test holds that test and nothing else.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    [carried] = git(repo, "log", "--format=%H", "--grep=review tests", alpha["branch"]).split()
    assert git(repo, "diff", "--name-only", f"{carried}^", carried).split() == ["tests/new_1.sh"]
    assert rc == 1 and alpha["state"] == "merged" and alpha["open_findings"] == [low], alpha["reason"]
    assert (git(repo, "show", f"ultra/{summary['run_id']}:shared.txt") == git(repo, "show", f"{carried}^:shared.txt"))


def test_the_last_review_is_confirmed_on_the_commit_and_not_on_what_a_check_left(repo, fake):
    # Arrange: alpha's check appends a line to the tracked shared.txt on every run. Building and two
    # fix passes commit four lines; the check before the last review leaves a fifth in the tree
    # only. The high finding of that review shows on the commit and is hidden by the fifth line.
    (repo / "tests" / "check_appends.sh").write_text("#!/bin/sh\necho run >> shared.txt\ntest -s alpha.txt\n")
    (repo / "tests" / "repro_lines.sh").write_text("#!/bin/sh\ntest $(wc -l < shared.txt) -ge 5\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that rewrites a tracked file")
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", fix="alpha.txt changed",
                  check="bash tests/check_appends.sh"), two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    low = {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}
    high = {"title": "data loss", "severity": "high", "detail": "unfixable", "repro": "bash tests/repro_lines.sh"}
    (fake / "findings-alpha-1.json").write_text(json.dumps([low]))
    (fake / "findings-alpha-2.json").write_text(json.dumps([high]))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert git(repo, "show", f"{alpha['branch']}:shared.txt").count("\n") == 4
    assert rc == 1 and alpha["state"] == "open" and alpha["open_findings"] == [low, high], alpha["reason"]
    assert summary["integration"]["merged"] == ["beta"]


def test_a_replacement_fixer_answers_for_what_the_capped_one_committed(repo, fake):
    # Arrange: the first pass repairs a high finding and leaves a low one. In the second pass the
    # first fixer undoes that repair, commits it and reaches its cap; the next one changes nothing.
    write_plan(fake, plan(two_units(), goal_check="bash tests/check_beta.sh"))
    low = {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/fails_goal.sh"}
    high = {"title": "data loss", "severity": "high", "detail": "ultra-fake: fix alpha.txt fixed",
            "repro": "bash tests/repro_alpha.sh"}
    (fake / "findings-alpha-1.json").write_text(json.dumps([high, low]))
    (fake / "cap").write_text(WEEKLY_LIMIT)
    for name in ("fake-anthropic", "fake-openai"):
        script = fake / name
        script.write_text(script.read_text().replace("verb=write;", """case "$prompt" in *"Fix pass 2"*)
  [ ! -e "$FAKE_DIR/capped" ] || exit 0
  touch "$FAKE_DIR/capped"; printf undone > alpha.txt; git commit -q -a -m "half a fix"; cat "$FAKE_DIR/cap"; exit 1 ;; esac
verb=write;""", 1))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: every finding ever confirmed is run again after the pass, so the undone repair shows.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert [call[1] for call in calls(fake)].count("fixer") == 3
    assert rc == 1 and "alpha" not in summary["integration"]["merged"]
    assert high in alpha["open_findings"], alpha


def test_the_summary_lists_every_open_finding(repo, fake):
    # Arrange: more low findings than fit a short list; the skill has sessions read summary.md only.
    write_plan(fake, plan(two_units()))
    findings = [{"title": f"wording {n}", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}
                for n in range(1, 26)]
    (fake / "findings-alpha.json").write_text(json.dumps(findings))

    # Act
    run_ultra("Create two files", repo=repo)

    # Assert
    summary, run_dir = latest_run()
    text = (run_dir / "summary.md").read_text()
    assert len(summary["units"][0]["open_findings"]) == 25
    assert [n for n in range(1, 26) if f"[low] wording {n}: `" not in text] == []


def test_a_unit_that_needs_a_reviewers_test_to_pass_is_not_merged_without_it(repo, fake):
    # Arrange: the fixer adds uses.txt, and from then on alpha's check needs the reviewer's test file.
    add_suite(repo)
    (repo / "tests" / "check_needs.sh").write_text(
        "#!/bin/sh\ntest -s alpha.txt && { [ ! -e uses.txt ] || [ -e tests/new_1.sh ]; }\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that can come to need a test file")
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/check_needs.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    review_writes(fake, "alpha", 1, "new_1.sh", "false", [
        {"title": "alpha wording", "severity": "low", "detail": "ultra-fake: fix uses.txt yes",
         "repro": "bash tests/new_1.sh"}])

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the commit that would merge is the one that is checked, and it fails. The branch is as it was.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and summary["integration"]["merged"] == ["beta"] and summary["open"] is None
    assert alpha["state"] == "failed" and alpha["tests_left_out"] is None
    assert alpha["reason"] == "check exit 1 after the last review; 1 confirmed finding(s) remain"
    on_branch = git(repo, "ls-tree", "-r", "--name-only", alpha["branch"]).split()
    assert "tests/new_1.sh" in on_branch and "uses.txt" in on_branch
    assert alpha["result_sha"] == git(repo, "rev-parse", alpha["branch"]).strip()


def test_open_findings_name_the_commit_that_has_the_last_reviews_test(repo, fake):
    # Arrange: two fixes clear what they were shown; the review of the second adds a test with a high finding.
    add_repros(repo, 2)
    write_plan(fake, plan(two_units()))
    for nth in (1, 2):
        (fake / f"findings-alpha-{nth}.json").write_text(json.dumps(fixable(nth, severity="low")))
    finding = {"title": "data loss", "severity": "high", "detail": "unfixable", "repro": "bash tests/new_9.sh"}
    review_writes(fake, "alpha", 3, "new_9.sh", "false", [finding])

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the commit given for alpha is its branch's tip, where the finding's command can be run.
    summary, run_dir = latest_run()
    [entry] = json.loads((run_dir / "open-findings.json").read_text())["units"]
    assert rc == 1 and entry["id"] == "alpha" and entry["findings"] == [finding]
    assert entry["result_sha"] == git(repo, "rev-parse", entry["branch"]).strip()
    assert "tests/new_9.sh" in git(repo, "ls-tree", "-r", "--name-only", entry["result_sha"]).split()


@pytest.mark.parametrize("committed", [False, True])
def test_a_test_path_that_now_leads_outside_the_worktree_is_left_alone(repo, tmp_path, committed):
    # Arrange: a review added tests/new.sh; since then tests/ has become a link to another folder
    # that has a file of the same name. The fixer that did it may or may not have been committed.
    (repo / "tests" / "new.sh").write_text("#!/bin/sh\nfalse\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "review tests")
    git(repo, "checkout", "-q", "-b", "ultra/r-a")
    elsewhere = tmp_path / "elsewhere"
    shutil.copytree(repo / "tests", elsewhere)
    shutil.rmtree(repo / "tests")
    (repo / "tests").symlink_to(elsewhere)
    if committed:
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "fix pass 1")
    run = SimpleNamespace(lock=threading.Lock(),
                          progress={"units": {"a": {"review": {"carried_tests": ["tests/new.sh"]}}}})
    row = {"worktree": str(repo), "branch": "ultra/r-a"}

    check = {"id": "a", "check": "bash tests/passes.sh"}

    # Act
    found = ultra._review_tests(run, "a", repo)
    if committed:
        with pytest.raises(ultra.CommitError):
            ultra._check_without(check, row, ["tests/new.sh"], "", keep=False)
    else:
        # What was not committed is not the unit's: the folder is put back before anything is removed.
        assert ultra._check_without(check, row, ["tests/new.sh"], "", keep=False) == 0
        assert not (repo / "tests").is_symlink() and (repo / "tests" / "new.sh").is_file()

    # Assert: the other folder's file is neither counted as the unit's nor touched.
    assert found == [] and (elsewhere / "new.sh").read_text() == "#!/bin/sh\nfalse\n"
    assert sorted(path.name for path in elsewhere.iterdir()) == sorted(
        line.rsplit("/", 1)[1] for line in git(repo, "ls-tree", "-r", "--name-only", "main", "tests/").split())


def test_the_worktree_of_another_branch_is_never_reset(repo):
    # Arrange: the row names a branch the folder is not on, and the folder has work in progress.
    (repo / "shared.txt").write_text("work in progress\n")
    row = {"worktree": str(repo), "branch": "ultra/r-a"}

    # Act / Assert
    with pytest.raises(ultra.CommitError):
        ultra._back_to_commit(row, "")
    with pytest.raises(ultra.CommitError):
        ultra._back_to_commit({"worktree": str(repo)}, "")
    assert (repo / "shared.txt").read_text() == "work in progress\n"


def test_an_open_unit_keeps_the_failing_tests_of_its_findings(repo, fake):
    # Arrange: a high finding whose test the unit's own check runs.
    add_suite(repo)
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/suite.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    finding = {"title": "data loss", "severity": "high", "detail": "unfixable", "repro": "bash tests/new_1.sh"}
    review_writes(fake, "alpha", 1, "new_1.sh", "false", [finding])
    (fake / "findings-alpha.json").write_text("[]")

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: only the finding's own test fails, so the work is kept, with that test, off the result.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and alpha["state"] == "open" and alpha["open_findings"] == [finding]
    assert alpha["tests_left_out"] is None and summary["open"]["merged"] == ["alpha"]
    assert "tests/new_1.sh" in git(repo, "ls-tree", "-r", "--name-only", summary["open"]["branch"]).split()
    assert "tests/new_1.sh" not in git(repo, "ls-tree", "-r", "--name-only", f"ultra/{summary['run_id']}").split()
    assert git(repo, "status", "--porcelain") == ""


def leave_build_output(fake, unit_id, nth, name):
    """The unit's nth review also leaves the bytecode of running its new test, as pytest does."""
    cache = fake / f"review-tests-{unit_id}-{nth}" / "__pycache__"
    cache.mkdir()
    (cache / name).write_bytes(b"bytecode")
    return f"tests/__pycache__/{name}"


@pytest.mark.parametrize("severity", ["low", "high"])
def test_build_output_a_reviewer_left_beside_its_test_does_not_cost_the_unit(repo, fake, severity):
    # Arrange: the repo ignores nothing. The review adds a failing test that alpha's check runs and
    # leaves the bytecode of running it. Both fixers change alpha.txt without repairing the finding.
    add_suite(repo)
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", fix="alpha.txt changed",
                  check="bash tests/suite.sh"), two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/suite_goal.sh"))
    finding = {"title": "edge case", "severity": severity, "detail": "unfixable", "repro": "bash tests/new_edge.sh"}
    review_writes(fake, "alpha", 1, "new_edge.sh", "false", [finding])
    left_behind = leave_build_output(fake, "alpha", 1, "new_edge.cpython-314.pyc")

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the bytecode is not one of the reviewers' tests, and alpha is kept as its findings say.
    summary, run_dir = latest_run()
    alpha = summary["units"][0]
    result = tracked(repo, f"ultra/{summary['run_id']}")
    state = json.loads((run_dir / "progress.json").read_text())["units"]["alpha"]
    recorded = [path for review in (*state.get("prior_reviews", []), state["review"])
                for path in review.get("carried_tests", [])]
    assert recorded == ["tests/new_edge.sh"]
    assert rc == 1 and alpha["open_findings"] == [finding], alpha["reason"]
    assert left_behind not in tracked(repo, alpha["branch"]) and "tests/new_edge.sh" not in result
    if severity == "low":
        assert alpha["state"] == "merged" and summary["integration"]["merged"] == ["alpha", "beta"]
        assert summary["integration"]["goal_check_passed"] and alpha["tests_left_out"]["paths"] == ["tests/new_edge.sh"]
    else:
        assert alpha["state"] == "open" and summary["integration"]["merged"] == ["beta"]
        assert summary["open"]["merged"] == ["alpha"]
        assert "tests/new_edge.sh" in tracked(repo, summary["open"]["branch"])


def test_a_fix_pass_that_changes_nothing_but_build_output_does_not_cost_the_unit(repo, fake):
    # Arrange: alpha's check leaves bytecode behind in a repo that ignores nothing, and no fixer
    # changes anything for the low finding.
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/check_pyc_alpha.sh"),
             two_units()[1]]
    write_plan(fake, plan(units))
    finding = {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}
    (fake / "findings-alpha.json").write_text(json.dumps([finding]))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: a pass with nothing to commit is not a failed commit; alpha merges with the finding listed.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and alpha["state"] == "merged" and alpha["fix_passes"] == 2, alpha["reason"]
    assert alpha["open_findings"] == [finding] and summary["integration"]["merged"] == ["alpha", "beta"]
    assert artefacts_in(tracked(repo, f"ultra/{summary['run_id']}")) == []


def test_a_check_that_rewrites_the_tests_it_runs_does_not_cost_the_unit(repo, fake):
    # Arrange: alpha's check appends to every tests/new_*.sh before running it, as a formatter
    # would. The review adds a failing one with a high finding that no fixer repairs.
    add_suite(repo)
    (repo / "tests" / "suite_rewrites.sh").write_text(
        '#!/bin/sh\nfor t in tests/new_*.sh; do [ -e "$t" ] && echo "# formatted" >> "$t"; done\n' + SUITE + "\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that rewrites the tests it runs")
    units = [unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha", check="bash tests/suite_rewrites.sh"),
             two_units()[1]]
    write_plan(fake, plan(units, goal_check="bash tests/check_beta.sh"))
    finding = {"title": "data loss", "severity": "high", "detail": "unfixable", "repro": "bash tests/new_1.sh"}
    review_writes(fake, "alpha", 1, "new_1.sh", "false", [finding])
    (fake / "findings-alpha.json").write_text("[]")

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the check fails only because of the reviewer's test, so alpha is kept off the result.
    summary, _ = latest_run()
    alpha = summary["units"][0]
    assert rc == 1 and alpha["state"] == "open" and alpha["open_findings"] == [finding], alpha["reason"]
    assert summary["open"]["merged"] == ["alpha"] and summary["integration"]["merged"] == ["beta"]


def test_a_recorded_test_that_git_does_not_track_is_not_one_of_the_units_tests(repo):
    # Arrange: two paths were recorded at a review; only one of them is on the branch.
    (repo / "tests" / "new.sh").write_text("#!/bin/sh\nfalse\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "review tests")
    (repo / "tests" / "__pycache__").mkdir()
    (repo / "tests" / "__pycache__" / "new.pyc").write_bytes(b"bytecode")
    (repo / "tests" / "never_committed.sh").write_text("#!/bin/sh\nfalse\n")
    recorded = ["tests/__pycache__/new.pyc", "tests/never_committed.sh", "tests/new.sh"]
    run = SimpleNamespace(lock=threading.Lock(), progress={"units": {"a": {"review": {"carried_tests": recorded}}}})

    # Act
    found = ultra._review_tests(run, "a", repo)

    # Assert: git is asked to take out only what it holds.
    assert found == ["tests/new.sh"]


def test_a_high_finding_left_puts_the_unit_on_the_open_branch_not_in_the_result(repo, fake, monkeypatch):
    # Arrange: alpha passes its check, but a high finding survives both fix passes.
    write_plan(fake, plan(two_units(), goal_check="bash tests/check_beta.sh"))
    finding = {"title": "alpha never fixed", "severity": "high", "detail": "unfixable",
               "repro": "bash tests/repro_alpha.sh"}
    (fake / "findings-alpha.json").write_text(json.dumps([finding]))
    settles = settle_recorder(monkeypatch)

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: the result has beta only; alpha waits on its own branch with what is wrong with it.
    summary, run_dir = latest_run()
    alpha = summary["units"][0]
    result, held = f"ultra/{summary['run_id']}", f"ultra/{summary['run_id']}-open"
    assert rc == 1 and summary["integration"]["goal_check_passed"]
    assert summary["integration"]["merged"] == ["beta"] and summary["integration"]["unmerged"] == ["alpha"]
    assert alpha["state"] == "open" and alpha["open_findings"] == [finding]
    assert "alpha.txt" not in git(repo, "ls-tree", "--name-only", result).split()
    assert {"alpha.txt", "beta.txt"} <= set(git(repo, "ls-tree", "--name-only", held).split())
    assert git(repo, "merge-base", "--is-ancestor", result, held) == ""
    assert summary["open"] == {**summary["open"], "branch": held, "merged": ["alpha"], "unmerged": [],
                               "goal_check_passed": True, "findings_file": str(run_dir / "open-findings.json")}
    listed = json.loads((run_dir / "open-findings.json").read_text())
    assert listed["branch"] == held
    assert listed["units"] == [{"id": "alpha", "branch": alpha["branch"], "result_sha": alpha["result_sha"],
                                "on_open_branch": True, "findings": [finding]}]
    text = (run_dir / "summary.md").read_text()
    assert f"Open branch: {held}" in text and "INCOMPLETE" in text
    assert "- alpha (open) [high] alpha never fixed: `bash tests/repro_alpha.sh`" in text
    assert summary["merge_command"] == f"git merge --no-ff {result}"
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main" and git(repo, "status", "--porcelain") == ""
    by_decision = {argv[argv.index("--decision") + 1]: argv for argv in settles}
    assert "--abandoned" in by_decision[alpha["decision_id"]]
    assert cli.Stats().decision(alpha["decision_id"])["final_score"] == 0


def test_an_open_unit_that_conflicts_with_the_result_stays_on_its_own_branch(repo, fake):
    # Arrange: both units write shared.txt; alpha is left with a high finding, so beta is the result.
    units = [unit("alpha", touches=["alpha.txt"], write="shared.txt from-alpha", check="bash tests/passes.sh"),
             unit("beta", touches=["beta.txt"], write="shared.txt from-beta", check="bash tests/passes.sh")]
    write_plan(fake, plan(units, goal_check="bash tests/passes.sh"))
    (fake / "findings-alpha.json").write_text(json.dumps([
        {"title": "alpha never fixed", "severity": "high", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}]))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert: no model is asked to resolve a conflict on a branch that is not the result.
    summary, run_dir = latest_run()
    assert rc == 1 and summary["open"]["merged"] == [] and summary["open"]["unmerged"] == ["alpha"]
    assert [role for _, role, *_ in calls(fake)].count("merger") == 0
    assert git(repo, "show", f"{summary['open']['branch']}:shared.txt") == "from-beta\n"
    [listed] = json.loads((run_dir / "open-findings.json").read_text())["units"]
    assert listed["on_open_branch"] is False and listed["branch"] == summary["units"][0]["branch"]
    assert "Not on it, because they did not merge there: alpha." in (run_dir / "summary.md").read_text()


def test_a_low_finding_cannot_displace_a_clean_unit_on_conflict(repo, fake):
    # Arrange: alpha comes first in the plan, but only beta is clear of findings.
    units = [unit("alpha", touches=["alpha.txt"], write="shared.txt from-alpha", check="bash tests/passes.sh"),
             unit("beta", touches=["beta.txt"], write="shared.txt from-beta", check="bash tests/passes.sh")]
    write_plan(fake, plan(units, goal_check="bash tests/passes.sh"))
    finding = {"title": "alpha wording", "severity": "low", "detail": "unfixable", "repro": "bash tests/repro_alpha.sh"}
    (fake / "findings-alpha.json").write_text(json.dumps([finding]))

    # Act
    rc = run_ultra("Create two files", repo=repo)

    # Assert
    summary, run_dir = latest_run()
    result = summary["integration"]
    assert rc == 1 and result["goal_check_passed"]
    assert result["merged"] == ["beta"] and result["unmerged"] == ["alpha"]
    assert git(repo, "show", f"{result['branch']}:shared.txt") == "from-beta\n"
    report = (run_dir / "summary.md").read_text()
    assert "conflict: merge conflict" in report and "alpha (conflict) [low] alpha wording" in report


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


def test_run_records_the_claude_code_session_that_started_it(repo, fake):
    # Arrange
    write_plan(fake, plan(two_units()))
    # Act
    rc = run_ultra("Create two files", repo=str(repo), host="claude", plan_only=True, session="sess-a")
    # Assert: ultra-watch shows a run only in the window whose session this is
    [run_dir] = list((state_dir() / "ultra").glob("*"))
    assert rc == 0 and json.loads((run_dir / "progress.json").read_text())["session"] == "sess-a"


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


def test_a_commit_of_nothing_but_build_output_is_no_commit_and_no_error(repo, tmp_path):
    # Arrange: a worktree where a check left bytecode and a cache behind, and the repo ignores nothing.
    worktree = tmp_path / "unit"
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "worktree", "add", "-b", "ultra/x", str(worktree), base)
    (worktree / "tests" / "__pycache__").mkdir()
    (worktree / "tests" / "__pycache__" / "x.pyc").write_bytes(b"bytecode")
    (worktree / ".pytest_cache").mkdir()
    (worktree / ".pytest_cache" / "v").write_text("cache\n")
    # Act
    committed = ultra._commit_if_changed(worktree, "fix pass", branch="ultra/x", base_sha=base)
    # Assert: nothing was there to keep, so nothing was committed and nothing failed.
    assert committed is False and git(worktree, "rev-parse", "HEAD").strip() == base
    (worktree / "new.txt").write_text("kept\n")
    assert ultra._commit_if_changed(worktree, "fix pass", branch="ultra/x", base_sha=base) is True
    assert tracked(worktree, "HEAD").count("new.txt") == 1 and artefacts_in(tracked(worktree, "HEAD")) == []
    # A real change that git refuses to commit is still an error, never "nothing to keep".
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    (worktree / "new.txt").write_text("refused\n")
    with pytest.raises(ultra.CommitError, match="git commit failed"):
        ultra._commit_if_changed(worktree, "fix pass", branch="ultra/x", base_sha=base)


@pytest.mark.parametrize("with_test", [True, False])
def test_carried_review_tests_leave_build_output_behind(repo, tmp_path, with_test):
    # Arrange: the reviewer ran the tests, so bytecode sits beside them; sometimes it wrote a test too.
    base = git(repo, "rev-parse", "HEAD").strip()
    review_wt, unit_wt = tmp_path / "review", tmp_path / "unit"
    git(repo, "worktree", "add", "--detach", str(review_wt), base)
    git(repo, "worktree", "add", "-b", "unit-x", str(unit_wt), base)
    (review_wt / "tests" / "__pycache__").mkdir()
    (review_wt / "tests" / "__pycache__" / "test_real.cpython-314.pyc").write_bytes(b"bytecode")
    if with_test:
        (review_wt / "tests" / "test_real.sh").write_text("true\n")
    # Act
    carried = ultra._carry_review_tests(review_wt, unit_wt, "x", branch="unit-x")
    # Assert: only the test travelled, and the branch holds exactly what is recorded.
    assert carried == (["tests/test_real.sh"] if with_test else [])
    assert not (unit_wt / "tests" / "__pycache__").exists()
    added = git(unit_wt, "diff", "--name-only", base, "unit-x").split()
    assert added == carried and git(unit_wt, "status", "--porcelain") == ""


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


@pytest.mark.parametrize("builds", [True, False])
def test_build_output_left_after_a_workers_own_commit_is_not_a_failed_commit(repo, fake, builds):
    # Arrange: alpha's worker commits alpha.txt by name, or finds that nothing needs changing.
    # Either way alpha's check then leaves bytecode behind in a repo that ignores nothing.
    (repo / "tests" / "check_leaves_pyc.sh").write_text(
        "#!/bin/sh\nmkdir -p tests/__pycache__ && printf x > tests/__pycache__/x.pyc\n")
    git(repo, "add", "tests")
    git(repo, "commit", "-q", "-m", "a check that leaves bytecode")
    alpha = unit("alpha", touches=["alpha.txt"], write="alpha.txt alpha" if builds else None,
                 check="bash tests/check_leaves_pyc.sh")
    if builds:
        alpha["task"] += " ultra-fake: selfcommit tests/passes.sh"
    write_plan(fake, plan([alpha, two_units()[1]], goal_check="bash tests/check_beta.sh"))
    for name in ("fake-anthropic", "fake-openai"):
        script = fake / name
        script.write_text(script.read_text().replace("git add -A && git commit", "git add alpha.txt && git commit"))
    # Act
    rc = run_ultra("Two files", repo=str(repo), host="claude")
    # Assert: what the worker committed is the result, and build output alone is no change at all.
    summary, run_dir = latest_run()
    alpha = summary["units"][0]
    assert rc == 0 and (alpha["state"], alpha["reason"]) == ("merged" if builds else "no-change", None), \
        (run_dir / "summary.md").read_text()
    assert summary["integration"]["merged"] == (["alpha", "beta"] if builds else ["beta"])
    assert artefacts_in(tracked(repo, f"ultra/{summary['run_id']}")) == []
    assert ("alpha.txt" in tracked(repo, f"ultra/{summary['run_id']}")) is builds


@pytest.mark.parametrize("self_commit", [False, True])
def test_a_tracked_file_that_is_never_staged_fails_the_unit(repo, fake, self_commit):
    # Arrange: the worker leaves a tracked fixture unstaged, optionally committing another file.
    fixture = repo / "vendor" / "node_modules" / "fixture.js"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("old\n")
    (repo / "tests" / "check_fixture.sh").write_text("#!/bin/sh\ngrep -q changed vendor/node_modules/fixture.js\n")
    git(repo, "add", "-f", "vendor", "tests")
    git(repo, "commit", "-q", "-m", "a fixture that is tracked")
    alpha = unit("alpha", touches=["vendor/node_modules/fixture.js"], write="vendor/node_modules/fixture.js changed",
                 check="bash tests/check_fixture.sh")
    if self_commit:
        alpha["task"] += " ultra-fake: write alpha.txt alpha ultra-fake: selfcommit tests/passes.sh"
        for name in ("fake-anthropic", "fake-openai"):
            script = fake / name
            script.write_text(script.read_text().replace("git add -A && git commit", "git add alpha.txt && git commit"))
    write_plan(fake, plan([alpha, two_units()[1]], goal_check="bash tests/check_beta.sh"))
    # Act
    rc = run_ultra("Two files", repo=str(repo), host="claude")
    # Assert: the change is not in the result, and the run says so.
    summary, run_dir = latest_run()
    alpha = summary["units"][0]
    if self_commit:
        assert git(repo, "show", f"{alpha['branch']}:alpha.txt") == "alpha\n"
    assert rc == 1 and alpha["state"] == "failed", (run_dir / "summary.md").read_text()
    assert "vendor/node_modules/fixture.js" in alpha["reason"]
    assert summary["integration"]["merged"] == ["beta"]


def test_a_check_that_rewrites_a_tracked_build_file_does_not_fail_the_work_beside_it(repo, fake):
    # Arrange: the repo tracks a file its own check writes again on every run.
    built = repo / "app.egg-info" / "SOURCES.txt"
    built.parent.mkdir()
    built.write_text("old\n")
    (repo / "tests" / "check_built.sh").write_text("#!/bin/sh\ndate +%s%N > app.egg-info/SOURCES.txt\ngrep -q done alpha.txt\n")
    git(repo, "add", "-f", "app.egg-info", "tests")
    git(repo, "commit", "-q", "-m", "a build file that is tracked")
    alpha = unit("alpha", touches=["alpha.txt"], write="alpha.txt done", check="bash tests/check_built.sh")
    write_plan(fake, plan([alpha, two_units()[1]], goal_check="bash tests/check_beta.sh"))
    # Act
    rc = run_ultra("Two files", repo=str(repo), host="claude")
    # Assert: the unit's own work is merged; the build file stays as the repo has it.
    summary, run_dir = latest_run()
    assert rc == 0 and summary["integration"]["merged"] == ["alpha", "beta"], (run_dir / "summary.md").read_text()
    assert git(repo, "show", f"{summary['integration']['branch']}:app.egg-info/SOURCES.txt") == "old\n"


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
