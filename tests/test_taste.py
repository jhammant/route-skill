"""Taste verdicts come from real git history and settle exactly once."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from route import cli, swarm_dispatch, taste
from route.outcomes import settle
from route.router import Router
from route.stats import Decision, Stats
from route.storage import state_dir

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc).timestamp()
SHAPE, TIER, ARM = "coding:implement", "moderate", "codex"


def git(repo: Path, *args: str, at: float | None = None) -> str:
    env = os.environ.copy()
    if at is not None:
        stamp = f"@{int(at)} +0000"
        env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    result = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    directory = tmp_path / "repo"
    directory.mkdir()
    git(directory, "init", "-b", "main")
    git(directory, "config", "user.name", "Owner")
    git(directory, "config", "user.email", "owner@example.test")
    git(directory, "config", "commit.gpgsign", "false")
    (directory / "README.md").write_text("initial\n")
    git(directory, "add", "README.md")
    git(directory, "commit", "-m", "initial", at=NOW - 40 * 86400)
    return directory


def decision(identity: str, *, events=None, status="pending") -> None:
    Stats().record_decision(Decision(
        cell=f"route:{SHAPE}:{TIER}", shape=SHAPE, tier=TIER, eligible=[ARM], chosen=ARM,
        why="posterior", decision_id=identity, model="gpt-6-astra", outcome_events=events or [],
        status=status, impression_recorded=True, ts=NOW - 20 * 86400,
    ))


def write_ultra(identity: str, repo: Path, base_sha: str, units: list[dict], started: float,
                integration_sha: str | None = None) -> None:
    directory = state_dir() / "ultra" / identity
    directory.mkdir(parents=True)
    progress = {
        "started_at": datetime.fromtimestamp(started, timezone.utc).isoformat(),
        "units": {unit["id"]: unit for unit in units},
    }
    (directory / "progress.json").write_text(json.dumps(progress))
    (directory / "summary.json").write_text(json.dumps({
        "run_id": identity, "repo": str(repo), "base": "main", "base_sha": base_sha,
        "units": units, "integration": {"merged": [unit["id"] for unit in units],
                                        "branch": f"ultra/{identity}", "result_sha": integration_sha},
    }))


def unit(repo: Path, identity="unit") -> tuple[dict, str]:
    base = git(repo, "rev-parse", "main")
    decision_id = f"decision-{identity}"
    decision(decision_id)
    row = {"id": identity, "decision_id": decision_id, "arm": ARM,
           "branch": f"swarm/test/{identity}", "state": "merged"}
    return row, base


def add_commit(repo: Path, row: dict, lines: list[str], *, at: float, new=True, author="Codex",
               path="result.txt") -> None:
    if new:
        git(repo, "switch", "-c", row["branch"], "main")
    else:
        git(repo, "switch", row["branch"])
    (repo / path).write_text("\n".join(lines) + "\n")
    git(repo, "add", path)
    if author != "Owner":
        git(repo, "config", "user.name", author)
        git(repo, "config", "user.email", f"{author.lower()}@example.test")
    git(repo, "commit", "-m", "delegated work", at=at)
    git(repo, "config", "user.name", "Owner")
    git(repo, "config", "user.email", "owner@example.test")
    git(repo, "switch", "main")


def finish_scan(repo: Path, row: dict, base: str, started=NOW - 20 * 86400):
    write_ultra("run", repo, base, [row], started)
    report = taste.scan(since="60d", now=NOW)
    assert not report["errors"]
    return report


@pytest.mark.parametrize("method", ["merge", "squash", "rebase"])
def test_landed_work_is_kept_for_merge_squash_and_rebase(repo, method, monkeypatch):
    # Arrange: a pending decision and two commits landed by the requested strategy.
    row, base = unit(repo, identity=method)
    add_commit(repo, row, ["one"], at=NOW - 10 * 86400)
    add_commit(repo, row, ["one", "two"], at=NOW - 9 * 86400, new=False)
    if method == "merge":
        git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 8 * 86400)
    elif method == "squash":
        git(repo, "merge", "--squash", row["branch"])
        git(repo, "commit", "-m", "squash work", at=NOW - 8 * 86400)
    else:
        git(repo, "rebase", "main", row["branch"], at=NOW - 8 * 86400)
        git(repo, "switch", "main")
        git(repo, "merge", "--ff-only", row["branch"], at=NOW - 8 * 86400)
        monkeypatch.setattr(taste.BaseHistory, "_fast_forward_landing",
                            lambda self, tip: {"commit": tip, "at": NOW - 8 * 86400})

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    [result] = report["results"]
    assert result["verdict"] == "kept" and result["action"] == "recorded"
    settled = Stats().decision(row["decision_id"])
    assert settled["trial_weight"] == 0.5 and settled["final_score"] == 1.0
    assert "kept" in settled["outcome_events"] and "verified" not in settled["outcome_events"]
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0.5, 0)


def test_work_landing_through_an_intermediate_merge_is_kept(repo):
    # Arrange: the unit is merged into a feature branch, main moves on, then feature is merged with --no-ff.
    # The unit's commits reach main only through second parents, which first-parent ancestry-path can't see.
    row, base = unit(repo, identity="nested")
    add_commit(repo, row, ["one"], at=NOW - 10 * 86400)
    git(repo, "switch", "-c", "feature", "main")
    git(repo, "merge", "--no-ff", "-m", "unit into feature", row["branch"], at=NOW - 9 * 86400)
    git(repo, "switch", "main")
    (repo / "other.txt").write_text("unrelated\n")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-m", "unrelated main work", at=NOW - 9 * 86400)
    git(repo, "merge", "--no-ff", "-m", "feature into main", "feature", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    [result] = report["results"]
    assert result["verdict"] == "kept" and result["action"] == "recorded"


def test_old_unlanded_work_is_abandoned(repo):
    # Arrange: no commit on main for at least fourteen days.
    row, base = unit(repo)
    add_commit(repo, row, ["unused"], at=NOW - 20 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    [result] = report["results"]
    assert result["verdict"] == "abandoned" and result["weight"] == 0.5
    assert Stats().decision(row["decision_id"])["trial_weight"] == 0.5
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0, 0.5)


def test_young_unlanded_work_stays_pending(repo):
    # Arrange
    row, base = unit(repo)
    add_commit(repo, row, ["unfinished"], at=NOW - 2 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 2 * 86400)

    # Assert
    [result] = report["results"]
    assert result["verdict"] == "pending" and result["action"] == "observe-only"
    assert Stats().decision(row["decision_id"])["outcome_events"] == []
    assert not (state_dir() / "bandits.json").exists()


def test_majority_owner_edits_within_two_days_lower_the_kept_weight(repo):
    # Arrange: three of four added lines are replaced by the owner after merging.
    row, base = unit(repo, identity="edited")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    (repo / "result.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", "owner polish", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    [result] = report["results"]
    assert result["verdict"] == "kept-edited" and result["weight"] == 0.25
    assert Stats().decision(row["decision_id"])["trial_weight"] == 0.25
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0.25, 0)


def test_delegated_edits_do_not_count_as_owner_edits(repo):
    # Arrange: a delegated arm, not the owner, rewrites most lines after landing.
    row, base = unit(repo, identity="delegated-edit")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    (repo / "result.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "add", "result.txt")
    git(repo, "config", "user.name", "Kimi")
    git(repo, "config", "user.email", "kimi@example.test")
    git(repo, "commit", "-m", "delegated polish", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_missing_and_orbital_repositories_are_skipped(repo, tmp_path):
    # Arrange: one disappeared repository and one inside the walled-off Orbital tree.
    missing = tmp_path / "missing"
    orbital = Path.home() / "dev" / "orbital" / "project"
    orbital.mkdir(parents=True)
    for identity, path in (("missing", missing), ("orbital", orbital)):
        decision_id = f"decision-{identity}"
        decision(decision_id)
        write_ultra(identity, path, "0" * 40,
                    [{"id": identity, "decision_id": decision_id, "arm": ARM,
                      "branch": f"swarm/{identity}", "state": "merged"}], NOW - 86400)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert report["results"] == []
    assert {(row["run_id"], row["reason"]) for row in report["skipped"]} == {
        ("missing", "missing-repo"), ("orbital", "orbital"),
    }
    assert all(row["outcome_events"] == [] for row in Stats().decisions())


def test_rescan_and_machine_checked_decisions_are_not_settled_again(repo):
    # Arrange one ordinary kept decision and one already verified by tests.
    row, base = unit(repo, identity="idempotent")
    add_commit(repo, row, ["kept"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    checked = {"id": "checked", "decision_id": "decision-checked", "arm": ARM,
               "branch": "swarm/test/checked", "state": "merged"}
    decision("decision-checked", events=["completed", "verified", "tests-passed"], status="verified")
    write_ultra("run", repo, base, [row, checked], NOW - 20 * 86400)

    # Act: scan twice; the checked decision has no branch and must not be re-settled either way.
    first = taste.scan(since="60d", now=NOW)
    second = taste.scan(since="60d", now=NOW)

    # Assert
    assert first["recorded"] == 1 and second["recorded"] == 0
    actions = {row["decision_id"]: row["action"] for row in second["results"]}
    assert actions == {row["decision_id"]: "already-settled", "decision-checked": "observe-only"}
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0.5, 0)


def test_swarm_manifest_is_scanned_and_dry_run_writes_nothing(repo, capsys, monkeypatch):
    # Arrange a standalone swarm, whose base ref survives manifest normalization.
    row, base = unit(repo, identity="swarm")
    add_commit(repo, row, ["kept"], at=NOW - 5 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep swarm", row["branch"], at=NOW - 4 * 86400)
    directory = state_dir() / "swarms" / "standalone"
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps({
        "repo": str(repo), "base": base, "base_ref": "main", "units": [row],
    }))
    (directory / "summary.json").write_text(json.dumps({"units": [row]}))
    (directory / "status.json").write_text(json.dumps({
        "started_at": datetime.fromtimestamp(NOW - 5 * 86400, timezone.utc).isoformat(),
    }))

    # Act
    monkeypatch.setattr(taste.time, "time", lambda: NOW)
    assert cli.main(["taste", "scan", "--since", "60d", "--dry-run", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)

    # Assert
    [result] = report["results"]
    assert result["verdict"] == "kept" and result["action"] == "would-record"
    assert Stats().decision(row["decision_id"])["outcome_events"] == []
    assert not (state_dir() / "bandits.json").exists()


def test_dispatch_base_ref_is_stable_and_pinned_ultra_ref_is_preserved(repo):
    # Arrange: a HEAD-based manifest and an Ultra-style pinned SHA with a symbolic base.
    row, base = unit(repo, identity="stable-base")
    add_commit(repo, row, ["kept"], at=NOW - 5 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 4 * 86400)
    raw = {"name": "Stable base", "repo": str(repo), "base": "HEAD",
           "units": [{"id": "unit", "task": "work", "check": "true"}]}
    head_manifest = swarm_dispatch.load_manifest(raw)
    ultra_manifest = swarm_dispatch.load_manifest({**raw, "base": base, "base_ref": head_manifest["base_ref"]})
    git(repo, "switch", "-c", "unrelated")
    (repo / "unrelated.txt").write_text("elsewhere\n")
    git(repo, "add", "unrelated.txt")
    git(repo, "commit", "-m", "unrelated work", at=NOW - 3 * 86400)
    directory = state_dir() / "swarms" / "stable-base"
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps({
        "repo": str(repo), "base": base, "base_ref": head_manifest["base_ref"],
    }))
    (directory / "summary.json").write_text(json.dumps({"units": [row]}))
    (directory / "status.json").write_text(json.dumps({
        "started_at": datetime.fromtimestamp(NOW - 5 * 86400, timezone.utc).isoformat(),
    }))

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert head_manifest["base_ref"] == ultra_manifest["base_ref"] == "refs/heads/main"
    assert report["results"][0]["verdict"] == "kept"
    assert report["results"][0]["landed_commit"] != git(repo, "rev-parse", "HEAD")


def test_interrupted_ultra_recovers_live_base_from_progress(repo):
    # Arrange: an old interrupted manifest has only the pinned SHA, but progress names main.
    row, base = unit(repo, identity="interrupted")
    add_commit(repo, row, ["kept"], at=NOW - 5 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 4 * 86400)
    ultra = state_dir() / "ultra" / "interrupted"
    swarm = state_dir() / "swarms" / "interrupted"
    swarm.mkdir(parents=True)
    ultra.mkdir(parents=True)
    (ultra / "progress.json").write_text(json.dumps({
        "repo": str(repo), "base": "main", "base_sha": base,
        "started_at": datetime.fromtimestamp(NOW - 5 * 86400, timezone.utc).isoformat(),
    }))
    (swarm / "manifest.json").write_text(json.dumps({"repo": str(repo), "base": base, "base_ref": base}))
    (swarm / "summary.json").write_text(json.dumps({"units": [row]}))
    (swarm / "status.json").write_text(json.dumps({
        "started_at": datetime.fromtimestamp(NOW - 5 * 86400, timezone.utc).isoformat(),
    }))

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert report["skipped"] == []
    assert report["results"][0]["verdict"] == "kept"


def test_kept_waits_for_the_full_owner_edit_window(repo):
    # Arrange: work landed one day ago, then the owner edits it on day two.
    row, base = unit(repo, identity="edit-window")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 3 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 86400)
    write_ultra("run", repo, base, [row], NOW - 3 * 86400)

    # Act: first scan inside the window, then another after it closes.
    early = taste.scan(since="60d", now=NOW)
    (repo / "result.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", "owner polish", at=NOW)
    late = taste.scan(since="60d", now=NOW + 86400)

    # Assert
    assert early["results"][0]["verdict"] == "pending"
    assert early["results"][0]["observation"] == "edit-window"
    assert late["results"][0]["verdict"] == "kept-edited"
    assert Stats().decision(row["decision_id"])["trial_weight"] == 0.25


def test_taste_preserves_one_shared_swarm_trial(repo):
    # Arrange four pending units whose execution outcomes share one trial equally.
    rows = []
    base = git(repo, "rev-parse", "main")
    for index in range(4):
        row, _ = unit(repo, identity=f"shared-{index}")
        Stats().annotate(row["decision_id"], swarm="run", swarm_share=0.25)
        add_commit(repo, row, [f"unit {index}"], at=NOW - 6 * 86400, path=f"unit-{index}.txt")
        git(repo, "merge", "--no-ff", "-m", f"keep {index}", row["branch"], at=NOW - 5 * 86400)
        rows.append(row)
    write_ultra("run", repo, base, rows, NOW - 6 * 86400)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert: four quarter-shares at half confidence contribute only half a trial.
    assert [result["weight"] for result in report["results"]] == [0.125] * 4
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0.5, 0)


def test_deleted_legacy_branch_without_result_sha_stays_pending(repo):
    # Arrange: old metadata cannot distinguish an abandoned deletion from a merged cleanup.
    row, base = unit(repo, identity="legacy-deleted")
    add_commit(repo, row, ["unknown"], at=NOW - 20 * 86400)
    git(repo, "branch", "-D", row["branch"])

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "pending"
    assert Stats().decision(row["decision_id"])["outcome_events"] == []


def test_result_sha_recognizes_merged_deleted_branch(repo):
    # Arrange: retain the result commit, then delete the merged branch.
    row, base = unit(repo, identity="result-sha")
    add_commit(repo, row, ["kept"], at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 19 * 86400)
    git(repo, "branch", "-D", row["branch"])

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_multi_unit_integration_squash_keeps_each_merged_unit(repo):
    # Arrange: neither unit patch matches main, but their integration's aggregate patch does.
    rows = []
    for index in range(2):
        row, base = unit(repo, identity=f"integration-{index}")
        add_commit(repo, row, [f"unit {index}"], at=NOW - 10 * 86400, path=f"integration-{index}.txt")
        rows.append(row)
    integration = "ultra/run"
    git(repo, "switch", "-c", integration, "main")
    for row in rows:
        git(repo, "merge", "--no-ff", "-m", f"integrate {row['id']}", row["branch"], at=NOW - 9 * 86400)
    integration_sha = git(repo, "rev-parse", integration)
    git(repo, "switch", "main")
    git(repo, "merge", "--squash", integration)
    git(repo, "commit", "-m", "squash integration", at=NOW - 8 * 86400)
    write_ultra("run", repo, base, rows, NOW - 10 * 86400, integration_sha=integration_sha)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert [result["verdict"] for result in report["results"]] == ["kept", "kept"]


def test_explicit_acceptance_is_not_replaced_by_taste(repo):
    # Arrange a kept unit whose host already supplied an accepted outcome.
    row, base = unit(repo, identity="accepted")
    settle(Router(), Stats(), row["decision_id"], "accepted")
    add_commit(repo, row, ["kept"], at=NOW - 5 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 4 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 5 * 86400)

    # Assert
    assert report["results"][0]["action"] == "already-settled"
    assert "kept" not in Stats().decision(row["decision_id"])["outcome_events"]
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0.5, 0)


def test_eligibility_is_rechecked_against_a_concurrent_verification(repo, monkeypatch):
    # Arrange: verification wins the lock just before the fresh decision read.
    row, base = unit(repo, identity="race")
    add_commit(repo, row, ["kept"], at=NOW - 5 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 4 * 86400)
    write_ultra("run", repo, base, [row], NOW - 5 * 86400)
    original_decision = Stats.decision
    injected = False

    def verify_before_read(self, identity):
        nonlocal injected
        if identity == row["decision_id"] and not injected:
            injected = True
            settle(Router(), Stats(), identity, "tests-passed")
        return original_decision(self, identity)

    monkeypatch.setattr(Stats, "decision", verify_before_read)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert report["results"][0]["action"] == "already-settled"
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (1, 0)


@pytest.mark.parametrize("prior", ["verified", "failed"])
@pytest.mark.parametrize("outcome", ["kept", "kept-edited"])
def test_taste_outcomes_cannot_replace_stronger_explicit_feedback(prior, outcome):
    # Arrange a full verified or failed trial.
    identity = f"{prior}-{outcome}"
    decision(identity)
    score = 0.0 if prior == "failed" else 1.0
    router = Router()
    settle(router, Stats(), identity, "failed" if prior == "failed" else "tests-passed")

    # Act
    settle(router, Stats(), identity, outcome)

    # Assert
    settled = Stats().decision(identity)
    assert settled["status"] == prior and settled["final_score"] == score
    assert settled["trial_weight"] == 1.0
    assert Router().observed_counts(SHAPE, TIER)[ARM] == ((0, 1) if prior == "failed" else (1, 0))


def test_removing_identical_older_lines_is_not_an_edit_to_added_lines(repo):
    # Arrange: the unit repeats an existing block, and the owner removes only the old block.
    (repo / "result.txt").write_text("same\nsame\ntail\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", "old boilerplate", at=NOW - 30 * 86400)
    row, base = unit(repo, identity="provenance")
    add_commit(repo, row, ["same", "same", "tail", "same", "same"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    (repo / "result.txt").write_text("tail\nsame\nsame\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", "remove old boilerplate", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_owner_rewrite_arriving_in_merge_commit_uses_first_parent_diff(repo):
    # Arrange: the rewrite reaches main through a clean non-fast-forward owner merge.
    row, base = unit(repo, identity="owner-merge")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    git(repo, "switch", "-c", "owner-polish")
    (repo / "result.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", "owner rewrite", at=NOW - 8 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "merge owner rewrite", "owner-polish", at=NOW - 7 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept-edited"


def test_git_inspection_failure_never_becomes_abandonment(repo, monkeypatch, capsys):
    # Arrange an old unlanded unit whose patch inspection fails.
    row, base = unit(repo, identity="git-error")
    add_commit(repo, row, ["unmatched"], at=NOW - 20 * 86400)
    (repo / "upstream.txt").write_text("upstream\n")
    git(repo, "add", "upstream.txt")
    git(repo, "commit", "-m", "upstream", at=NOW - 19 * 86400)
    original_git = taste._git

    def fail_patch(repo, *args, **kwargs):
        if args and args[0] == "diff":
            return subprocess.CompletedProcess(["git", *args], 1, "", "missing blob")
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(taste, "_git", fail_patch)

    # Act
    write_ultra("run", repo, base, [row], NOW - 20 * 86400)
    report = taste.scan(since="60d", now=NOW)
    monkeypatch.setattr(taste.time, "time", lambda: NOW)
    command_rc = taste.command("60d", False, True)
    capsys.readouterr()

    # Assert: the verdict is non-grading, but the scan exits nonzero so the daily job notifies.
    assert report["results"][0]["verdict"] == "unknown"
    assert report["results"][0]["observation"] == "git-inspection"
    assert report["errors"][0]["decision_id"] == row["decision_id"]
    assert command_rc == 1
    assert Stats().decision(row["decision_id"])["outcome_events"] == []


def test_upstream_history_and_patch_index_are_cached_across_units(repo, monkeypatch):
    # Arrange several units and upstream commits, forcing patch matching for each unit.
    rows = []
    for index in range(3):
        row, base = unit(repo, identity=f"cached-{index}")
        add_commit(repo, row, [f"unmatched {index}"], at=NOW - 20 * 86400,
                   path=f"cached-{index}.txt")
        rows.append(row)
    for index in range(3):
        (repo / f"upstream-{index}.txt").write_text(f"{index}\n")
        git(repo, "add", f"upstream-{index}.txt")
        git(repo, "commit", "-m", f"upstream {index}", at=NOW - 19 * 86400 + index * 60)
    write_ultra("run", repo, base, rows, NOW - 20 * 86400)
    original_git = taste._git
    calls = []

    def record_git(repo, *args, **kwargs):
        calls.append(args)
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(taste, "_git", record_git)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert: upstream log and patch index are built once, with one direct ancestry probe per unit.
    assert [result["verdict"] for result in report["results"]] == ["abandoned"] * 3
    assert sum(args[:1] == ("log",) and "--patch" in args for args in calls) == 1
    assert sum(args[:1] == ("merge-base",) for args in calls) == 3


def test_abandoned_swarm_units_share_one_discounted_failed_trial(repo):
    # Arrange four abandoned decisions, each owning a quarter of the original swarm trial.
    rows = []
    base = git(repo, "rev-parse", "main")
    for index in range(4):
        row, _ = unit(repo, identity=f"abandoned-shared-{index}")
        Stats().annotate(row["decision_id"], swarm="run", swarm_share=0.25)
        add_commit(repo, row, [f"unused {index}"], at=NOW - 20 * 86400,
                   path=f"abandoned-shared-{index}.txt")
        rows.append(row)
    write_ultra("run", repo, base, rows, NOW - 20 * 86400)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert both reported and persisted evidence total half a failed trial, not one.
    assert [result["weight"] for result in report["results"]] == [0.125] * 4
    assert Router().observed_counts(SHAPE, TIER)[ARM] == (0, 0.5)
    assert [Stats().decision(row["decision_id"])["trial_weight"] for row in rows] == [0.125] * 4


@pytest.mark.parametrize("reflog_available", [True, False])
def test_fast_forward_uses_landing_time_or_defers(repo, reflog_available, monkeypatch):
    # Arrange a five-day-old worker commit that reaches main by fast-forward today.
    row, base = unit(repo, identity=f"ff-time-{reflog_available}")
    add_commit(repo, row, ["kept"], at=NOW - 5 * 86400)
    git(repo, "update-ref", "refs/heads/main", row["branch"], base, at=NOW)
    if reflog_available:
        monkeypatch.setattr(taste.BaseHistory, "_fast_forward_landing",
                            lambda self, tip: {"commit": tip, "at": NOW})
    write_ultra("run", repo, base, [row], NOW - 5 * 86400)

    # Act: scan one day after landing and again after the full two-day window.
    early = taste.scan(since="60d", now=NOW + 86400)
    late = taste.scan(since="60d", now=NOW + 3 * 86400)

    # Assert: worker age cannot close the window early; missing landing time never finalizes kept.
    assert early["results"][0]["verdict"] == "pending"
    expected_observation = "edit-window" if reflog_available else "landing-time-unknown"
    assert early["results"][0]["observation"] == expected_observation
    assert late["results"][0]["verdict"] == ("kept" if reflog_available else "pending")


def test_subdirectory_dispatch_tracks_root_relative_added_lines(repo):
    # Arrange a unit adding src/result.txt, followed by a majority owner rewrite.
    (repo / "src").mkdir()
    row, base = unit(repo, identity="subdirectory")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400,
               path="src/result.txt")
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    (repo / "src" / "result.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "add", "src/result.txt")
    git(repo, "commit", "-m", "owner rewrite", at=NOW - 8 * 86400)
    write_ultra("run", repo / "src", base, [row], NOW - 10 * 86400)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert: pathspecs run at the worktree root, not relative to the dispatch subdirectory.
    assert report["results"][0]["verdict"] == "kept-edited"
    assert Stats().decision(row["decision_id"])["trial_weight"] == 0.25


def test_linked_worktree_of_orbital_repository_is_skipped(repo, tmp_path):
    # Arrange a real external worktree whose common Git directory lives under fake Orbital.
    origin = Path.home() / "dev" / "orbital" / "linked-origin"
    origin.mkdir(parents=True)
    git(origin, "init", "-b", "main")
    git(origin, "config", "user.name", "Owner")
    git(origin, "config", "user.email", "owner@example.test")
    (origin / "README.md").write_text("initial\n")
    git(origin, "add", "README.md")
    git(origin, "commit", "-m", "initial", at=NOW - 30 * 86400)
    base = git(origin, "rev-parse", "main")
    external = tmp_path / "external-worktree"
    git(origin, "worktree", "add", "-b", "linked", str(external))
    row, _ = unit(origin, identity="orbital-linked")
    write_ultra("orbital-linked", external, base, [row], NOW - 20 * 86400)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert: the common object store is inside Orbital even though the worktree path is not.
    assert report["results"] == []
    assert [(skip["run_id"], skip["reason"]) for skip in report["skipped"]] == [
        ("orbital-linked", "orbital"),
    ]
    assert Stats().decision(row["decision_id"])["outcome_events"] == []
