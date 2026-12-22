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


def isolate_git(monkeypatch) -> None:
    """Drop inherited Git settings and identities: these tests depend on real authors and reflogs."""
    for name in [name for name in os.environ if name.startswith("GIT_") or name == "XDG_CONFIG_HOME"]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
    isolate_git(monkeypatch)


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
def test_landed_work_is_kept_for_merge_squash_and_rebase(repo, method):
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


@pytest.mark.parametrize("record_integration", [True, False])
def test_multi_unit_integration_squash_keeps_each_merged_unit(repo, record_integration):
    # Arrange: neither unit patch matches main, but their integration's aggregate patch does.
    rows = []
    for index in range(2):
        row, base = unit(repo, identity=f"integration-{index}")
        add_commit(repo, row, [f"unit {index}"], at=NOW - 10 * 86400, path=f"integration-{index}.txt")
        if not record_integration:
            row["result_sha"] = git(repo, "rev-parse", row["branch"])
        rows.append(row)
    integration = "ultra/run"
    git(repo, "switch", "-c", integration, "main")
    for row in rows:
        git(repo, "merge", "--no-ff", "-m", f"integrate {row['id']}", row["branch"], at=NOW - 9 * 86400)
    integration_sha = git(repo, "rev-parse", integration) if record_integration else None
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
    assert sum(args[:2] == ("merge-base", "--is-ancestor") for args in calls) == 3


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
def test_fast_forward_uses_landing_time_or_defers(repo, reflog_available):
    # Arrange a five-day-old worker commit that reaches main by fast-forward today.
    row, base = unit(repo, identity=f"ff-time-{reflog_available}")
    add_commit(repo, row, ["kept"], at=NOW - 5 * 86400)
    git(repo, "update-ref", "refs/heads/main", row["branch"], base, at=NOW)
    if not reflog_available:
        git(repo, "reflog", "expire", "--expire=all", "refs/heads/main")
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


def test_recorded_result_sha_still_counts_after_unit_branch_moves(repo):
    # Arrange: the recorded result landed, but a later unmerged commit moved the unit branch.
    row, base = unit(repo, identity="moved-unit")
    add_commit(repo, row, ["kept"], at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "keep recorded result", row["branch"], at=NOW - 19 * 86400)
    add_commit(repo, row, ["kept", "unmerged follow-up"], at=NOW - 18 * 86400, new=False)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"
    assert report["results"][0]["landed_commit"] == git(repo, "rev-parse", "main")


def test_recent_follow_up_keeps_an_old_unlanded_result_pending(repo):
    # Arrange
    row, base = unit(repo, identity="active")
    add_commit(repo, row, ["original"], at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    add_commit(repo, row, ["original", "in progress"], at=NOW - 86400, new=False)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "pending"
    assert Stats().decision(row["decision_id"])["outcome_events"] == []


@pytest.mark.parametrize("reused", ["unit", "missing-object", "integration", "legacy-integration"])
def test_reused_branch_name_cannot_earn_credit_for_unrelated_work(repo, reused):
    # Arrange: only the replacement branch reaches main.
    row, base = unit(repo, identity="reused")
    add_commit(repo, row, ["original"], at=NOW - 10 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    if reused in ("unit", "missing-object"):
        git(repo, "branch", "-m", row["branch"], "old-unit")
        if reused == "missing-object":
            row["result_sha"] = "0" * 40
        replacement = row["branch"]
        integration_sha = None
    else:
        replacement = "ultra/run"
        integration_sha = row["result_sha"] if reused == "integration" else None
    add_commit(repo, {"branch": replacement}, ["unrelated"], at=NOW - 5 * 86400, path="other.txt")
    git(repo, "merge", "--no-ff", "-m", "keep replacement", replacement, at=NOW - 4 * 86400)
    write_ultra("run", repo, base, [row], NOW - 10 * 86400, integration_sha=integration_sha)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert report["results"][0]["verdict"] == "pending"
    assert Stats().decision(row["decision_id"])["outcome_events"] == []


@pytest.mark.parametrize("replayed", [False, True])
def test_squashed_follow_up_can_still_land_the_recorded_work(repo, replayed):
    # Arrange: the combined squash matches neither the original nor the follow-up alone.
    row, base = unit(repo, identity="follow-up")
    add_commit(repo, row, ["original"], at=NOW - 10 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    if replayed:
        git(repo, "branch", "-m", row["branch"], "old-unit")
        git(repo, "switch", "-c", row["branch"])
        git(repo, "cherry-pick", "old-unit", at=NOW - 9 * 86400)
    add_commit(repo, row, ["original", "extra"], at=NOW - 8 * 86400, new=False)
    git(repo, "merge", "--squash", row["branch"])
    git(repo, "commit", "-m", "keep both", at=NOW - 7 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"
    assert report["results"][0]["landed_commit"] == git(repo, "rev-parse", "main")


def test_recorded_integration_sha_still_counts_after_integration_branch_moves(repo):
    # Arrange: the aggregate landed by squash before an unmerged integration follow-up.
    rows = []
    for index in range(2):
        row, base = unit(repo, identity=f"moved-integration-{index}")
        add_commit(repo, row, [f"unit {index}"], at=NOW - 10 * 86400,
                   path=f"moved-integration-{index}.txt")
        rows.append(row)
    integration = "ultra/run"
    git(repo, "switch", "-c", integration, "main")
    for row in rows:
        git(repo, "merge", "--no-ff", "-m", f"integrate {row['id']}", row["branch"], at=NOW - 9 * 86400)
    integration_sha = git(repo, "rev-parse", integration)
    git(repo, "switch", "main")
    git(repo, "merge", "--squash", integration)
    git(repo, "commit", "-m", "squash recorded integration", at=NOW - 8 * 86400)
    git(repo, "switch", integration)
    (repo / "unmerged-integration.txt").write_text("follow-up\n")
    git(repo, "add", "unmerged-integration.txt")
    git(repo, "commit", "-m", "unmerged integration follow-up", at=NOW - 7 * 86400)
    git(repo, "switch", "main")
    write_ultra("run", repo, base, rows, NOW - 10 * 86400, integration_sha=integration_sha)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert [result["verdict"] for result in report["results"]] == ["kept", "kept"]


def test_rebased_owner_edits_are_measured_from_the_last_matching_patch(repo):
    # Arrange: two original commits are rebased over unrelated upstream work.
    row, base = unit(repo, identity="rebase-anchor")
    add_commit(repo, row, ["one"], at=NOW - 10 * 86400)
    add_commit(repo, row, ["one", "two", "three", "four", "five"], at=NOW - 9 * 86400, new=False)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    (repo / "upstream.txt").write_text("upstream\n")
    git(repo, "add", "upstream.txt")
    git(repo, "commit", "-m", "upstream", at=NOW - 8 * 86400)
    git(repo, "switch", "--detach", row["branch"])
    git(repo, "rebase", "main", at=NOW - 7 * 86400)
    rebased = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "main")
    git(repo, "merge", "--ff-only", rebased, at=NOW - 7 * 86400)
    (repo / "result.txt").write_text("one\nTWO\nTHREE\nFOUR\nfive\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", "owner polish", at=NOW - 6 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept-edited"
    assert report["results"][0]["landed_commit"] == rebased


@pytest.mark.parametrize("first_landing", ["cherry-pick", "merge"])
def test_repeated_patch_uses_the_latest_upstream_landing(repo, first_landing):
    # Arrange: the same unit patch lands, is reverted, then lands again.
    row, base = unit(repo, identity="repeated-patch")
    add_commit(repo, row, ["kept"], at=NOW - 10 * 86400)
    if first_landing == "merge":
        git(repo, "merge", "--no-ff", "-m", "first landing", row["branch"], at=NOW - 9 * 86400)
        git(repo, "revert", "--no-edit", "-m", "1", "HEAD", at=NOW - 8 * 86400)
    else:
        git(repo, "cherry-pick", row["branch"], at=NOW - 9 * 86400)
        git(repo, "revert", "--no-edit", "HEAD", at=NOW - 8 * 86400)
    git(repo, "cherry-pick", row["branch"], at=NOW - 7 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept"
    assert report["results"][0]["landed_commit"] == git(repo, "rev-parse", "main")


@pytest.mark.parametrize("message", ["swarm(run): codex result", "ultra(unit): fix pass 1"])
def test_route_commit_subjects_do_not_count_as_owner_edits(repo, message):
    # Arrange: route commits with the owner's identity after the unit lands.
    row, base = unit(repo, identity=message.split("(", 1)[0])
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    (repo / "result.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", message, at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_aggregate_patch_matching_uses_the_same_rename_mode_as_upstream(repo):
    # Arrange: a rename plus an edit lands as one squash while Git rename detection is enabled.
    original = "initial\nretained section\nmore retained content\n"
    (repo / "README.md").write_text(original)
    git(repo, "commit", "-am", "extend original", at=NOW - 12 * 86400)
    row, base = unit(repo, identity="aggregate-rename")
    git(repo, "switch", "-c", row["branch"], "main")
    git(repo, "mv", "README.md", "result.txt")
    git(repo, "config", "user.name", "Codex")
    git(repo, "config", "user.email", "codex@example.test")
    git(repo, "commit", "-m", "delegated rename", at=NOW - 10 * 86400)
    (repo / "result.txt").write_text(original + "unit work\n")
    git(repo, "add", "result.txt")
    git(repo, "commit", "-m", "delegated edit", at=NOW - 9 * 86400)
    git(repo, "config", "user.name", "Owner")
    git(repo, "config", "user.email", "owner@example.test")
    git(repo, "switch", "main")
    git(repo, "config", "diff.renames", "true")
    git(repo, "merge", "--squash", row["branch"])
    git(repo, "commit", "-m", "squash rename and edit", at=NOW - 8 * 86400)
    status = git(repo, "diff", "--name-status", base, row["branch"])
    assert status.startswith("R") and status.split("\t")[1:] == ["README.md", "result.txt"]

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_owner_rename_is_not_an_owner_rewrite(repo):
    # Arrange: every added line survives a pure rename after landing.
    row, base = unit(repo, identity="owner-rename")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    git(repo, "mv", "result.txt", "renamed.txt")
    git(repo, "commit", "-m", "owner rename", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_owner_rename_into_a_deleted_path_keeps_the_surviving_lines(repo):
    # Arrange: only one of five added lines is deleted before its path is reused.
    row, base = unit(repo, identity="reused-path")
    add_commit(repo, row, ["one", "two", "three", "four"], path="a.txt", at=NOW - 10 * 86400)
    add_commit(repo, row, ["gone"], path="z.txt", at=NOW - 10 * 86400, new=False)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    git(repo, "rm", "z.txt")
    git(repo, "commit", "-m", "delete one line", at=NOW - 8 * 86400)
    git(repo, "mv", "a.txt", "z.txt")
    git(repo, "commit", "-m", "reuse path", at=NOW - 7 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


@pytest.mark.parametrize("rename_days_ago", [8, 9, 6], ids=["normal", "same-second", "clock-ahead"])
def test_owner_edits_after_a_delegated_rename_are_tracked(repo, rename_days_ago):
    # Arrange: a delegate renames the file, then the owner rewrites most of its new path.
    row, base = unit(repo, identity="renamed-edits")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    git(repo, "config", "user.name", "Kimi")
    git(repo, "config", "user.email", "kimi@example.test")
    git(repo, "mv", "result.txt", "renamed.txt")
    git(repo, "commit", "-m", "delegated rename", at=NOW - rename_days_ago * 86400)
    git(repo, "config", "user.name", "Owner")
    git(repo, "config", "user.email", "owner@example.test")
    (repo / "renamed.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "add", "renamed.txt")
    git(repo, "commit", "-m", "owner polish", at=NOW - 7 * 86400)

    # Act
    report = finish_scan(repo, row, base, started=NOW - 10 * 86400)

    # Assert
    assert report["results"][0]["verdict"] == "kept-edited"


def test_scanning_units_shares_first_parent_metadata_and_rename_checks(repo, monkeypatch):
    # Arrange: three units share the same ten subsequent, unrelated commits.
    rows = []
    base = git(repo, "rev-parse", "main")
    for index in range(3):
        row, _ = unit(repo, identity=f"landed-{index}")
        add_commit(repo, row, ["kept"], path=f"unit-{index}.txt", at=NOW - 10 * 86400)
        rows.append(row)
    for row in rows:
        git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    for index in range(10):
        (repo / "README.md").write_text(f"unrelated {index}\n")
        git(repo, "commit", "-am", "unrelated", at=NOW - 8 * 86400 + index)
    write_ultra("run", repo, base, rows, NOW - 10 * 86400)
    original_git = taste._git
    calls = []

    def record_git(repo, *args, **kwargs):
        calls.append(args)
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(taste, "_git", record_git)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert: each first-parent step is inspected at most once across the run.
    assert [result["verdict"] for result in report["results"]] == ["kept"] * 3
    renames = [args for args in calls if "--raw" in args]
    assert renames and len(renames) == len(set(renames))
    assert not any(args[0] == "show" and "-s" in args for args in calls)
    assert not any(args[0] == "rev-parse" and "^1" in args[-1] for args in calls)


@pytest.mark.parametrize("upstream", ["mode-only", "empty-file", "record-separator"])
def test_upstream_commits_without_a_plain_patch_do_not_hide_other_work(repo, upstream):
    # Arrange: git patch-id gives no ID to some commits, and patches can contain any control character.
    row, base = unit(repo, identity=upstream)
    add_commit(repo, row, ["kept"], at=NOW - 10 * 86400)
    git(repo, "merge", "--squash", row["branch"])
    git(repo, "commit", "-m", "squash work", at=NOW - 9 * 86400)
    if upstream == "mode-only":
        (repo / "README.md").chmod(0o755)
    elif upstream == "empty-file":
        (repo / "empty.txt").write_text("")
    else:
        (repo / "control.txt").write_text("before\x1eafter\nmore\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "unusual upstream commit", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


@pytest.mark.parametrize("separator", ["\u2028", "\x0c", "\x85"])
def test_unusual_commit_subjects_do_not_break_the_history(repo, separator):
    # Arrange: Python treats these characters as line breaks, but Git does not.
    row, base = unit(repo, identity="subject")
    add_commit(repo, row, ["kept"], at=NOW - 10 * 86400)
    git(repo, "merge", "--no-ff", "-m", f"keep{separator}work", row["branch"], at=NOW - 9 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_submodule_update_after_landing_does_not_break_line_tracking(repo):
    # Arrange: the unit adds a submodule pointer and a file, then the owner moves only the pointer.
    row, base = unit(repo, identity="submodule")
    add_commit(repo, row, ["one", "two", "three"], at=NOW - 10 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor")
    git(repo, "commit", "-m", "add submodule", at=NOW - 10 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "keep work", row["branch"], at=NOW - 9 * 86400)
    git(repo, "update-index", "--cacheinfo", f"160000,{'2' * 40},vendor")
    git(repo, "commit", "-m", "bump submodule", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


def test_recent_integration_activity_keeps_a_merged_unit_pending(repo):
    # Arrange: the unit is old, but its run's unlanded integration branch was worked on yesterday.
    row, base = unit(repo, identity="integrating")
    add_commit(repo, row, ["one"], at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    git(repo, "switch", "-c", "ultra/run", "main")
    git(repo, "merge", "--no-ff", "-m", "integrate", row["branch"], at=NOW - 20 * 86400)
    integration_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--allow-empty", "-m", "review fix", at=NOW - 86400)
    git(repo, "switch", "main")
    write_ultra("run", repo, base, [row], NOW - 20 * 86400, integration_sha=integration_sha)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert report["results"][0]["verdict"] == "pending"


def test_squash_after_merging_the_base_into_the_branch_is_kept(repo):
    # Arrange: the branch catches up with main before its combined work is squashed.
    row, base = unit(repo, identity="caught-up")
    add_commit(repo, row, ["original"], at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    (repo / "upstream.txt").write_text("upstream\n")
    git(repo, "add", "upstream.txt")
    git(repo, "commit", "-m", "upstream", at=NOW - 19 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "catch up", "main", at=NOW - 18 * 86400)
    git(repo, "switch", "main")
    add_commit(repo, row, ["original", "extra"], at=NOW - 18 * 86400, new=False)
    git(repo, "merge", "--squash", row["branch"])
    git(repo, "commit", "-m", "squash work", at=NOW - 17 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["verdict"] == "kept"


@pytest.mark.parametrize("later_commit", [False, True])
def test_fast_forward_landing_time_comes_from_the_reflog(repo, later_commit):
    # Arrange: main fast-forwards, perhaps past the unit's own commit, two days after the work was done.
    git(repo, "config", "core.logAllRefUpdates", "true")
    row, base = unit(repo, identity="reflog")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    if later_commit:
        git(repo, "switch", row["branch"])
        git(repo, "commit", "--allow-empty", "-m", "another unit", at=NOW - 9 * 86400)
        git(repo, "switch", "main")
    git(repo, "merge", "--ff-only", row["branch"], at=NOW - 7 * 86400)
    (repo / "result.txt").write_text("ONE\nTWO\nTHREE\nfour\n")
    git(repo, "commit", "-am", "owner polish", at=NOW - 6 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["landed_at"] == NOW - 7 * 86400
    assert report["results"][0]["verdict"] == "kept-edited"


def test_fast_forward_already_present_when_the_reflog_starts_has_no_landing_time(repo):
    # Arrange: a clone's first reflog entry says when it was cloned, not when the work landed.
    row, base = unit(repo, identity="cloned")
    add_commit(repo, row, ["one"], at=NOW - 10 * 86400)
    git(repo, "merge", "--ff-only", row["branch"], at=NOW - 9 * 86400)
    git(repo, "reflog", "expire", "--expire=all", "refs/heads/main")
    git(repo, "commit", "--allow-empty", "-m", "later", at=NOW - 8 * 86400)

    # Act
    report = finish_scan(repo, row, base)

    # Assert
    assert report["results"][0]["observation"] == "landing-time-unknown"


def commit_file(repo: Path, path: str, text: str, message: str, *, at: float) -> str:
    (repo / path).write_text(text)
    git(repo, "add", path)
    git(repo, "commit", "-m", message, at=at)
    return git(repo, "rev-parse", "HEAD")


def recorded_unit(repo: Path, identity: str, lines=("one", "two", "three", "four"), *, days: float,
                  path="result.txt") -> tuple[dict, str]:
    row, base = unit(repo, identity=identity)
    add_commit(repo, row, list(lines), at=NOW - days * 86400, path=path)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    return row, base


def test_inherited_git_settings_do_not_reach_the_fixtures(tmp_path, monkeypatch):
    # Arrange: a shell with its own identity, reflogs turned off and a global configuration.
    (tmp_path / "xdg" / "git").mkdir(parents=True)
    (tmp_path / "xdg" / "git" / "config").write_text("[core]\n\tlogAllRefUpdates = false\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Codex")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Codex")
    directory = tmp_path / "isolated"
    directory.mkdir()

    # Act
    isolate_git(monkeypatch)
    git(directory, "init", "-b", "main")
    git(directory, "config", "user.name", "Owner")
    git(directory, "config", "user.email", "owner@example.test")
    commit_file(directory, "file.txt", "text\n", "initial", at=NOW)

    # Assert
    assert git(directory, "log", "-1", "--format=%an") == "Owner"
    assert git(directory, "reflog", "show", "refs/heads/main")


@pytest.mark.parametrize("change", ["amended", "rebased"])
@pytest.mark.parametrize("landing", ["merge", "fast-forward", "squash"])
def test_work_rewritten_before_it_landed_is_kept(repo, change, landing):
    # Arrange: the recorded commit is neither an ancestor of main nor a patch match for what landed.
    commit_file(repo, "result.txt", "a\nb\nc\nd\ne\nf\n", "file", at=NOW - 30 * 86400)
    row, base = recorded_unit(repo, "rewritten", [*"abcdef", "new1", "new2"], days=20)
    if change == "amended":
        git(repo, "switch", row["branch"])
        (repo / "result.txt").write_text("a\nb\nc\nd\ne\nf\nnew1\nnew2\nnew3\n")
        git(repo, "commit", "-a", "--amend", "--no-edit", at=NOW - 19 * 86400)
    else:
        commit_file(repo, "result.txt", "a\nb\nc\nD\ne\nf\n", "nearby", at=NOW - 19 * 86400)
        git(repo, "rebase", "main", row["branch"], at=NOW - 19 * 86400)
    git(repo, "switch", "main")
    if landing == "merge":
        git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 18 * 86400)
    elif landing == "fast-forward":
        git(repo, "merge", "--ff-only", row["branch"], at=NOW - 18 * 86400)
    else:
        git(repo, "merge", "--squash", row["branch"])
        git(repo, "commit", "-m", "squash", at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept"
    assert result["landed_at"] == NOW - 18 * 86400


@pytest.mark.parametrize("case", ["no-reflog", "lines-replaced", "branch-deleted"])
def test_unproven_rewrites_stay_pending(repo, case):
    # Arrange: the live branch landed, but nothing shows that it still carried the recorded work.
    row, base = recorded_unit(repo, "unproven", days=20)
    git(repo, "switch", row["branch"])
    text = "other\nwork\nentirely\n" if case == "lines-replaced" else "one\ntwo\nthree\nfour\nfive\n"
    (repo / "result.txt").write_text(text)
    git(repo, "commit", "-a", "--amend", "--no-edit", at=NOW - 19 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 18 * 86400)
    if case == "no-reflog":
        git(repo, "reflog", "expire", "--expire=all", f"refs/heads/{row['branch']}")
    elif case == "branch-deleted":
        git(repo, "branch", "-D", row["branch"])

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("pending", "landing-unmatched")


def test_units_of_an_amended_integration_are_kept(repo):
    # Arrange: the recorded integration commit is amended before it is squashed onto main.
    rows = []
    for name in ("x", "y"):
        row, base = recorded_unit(repo, name, [name], days=20, path=f"{name}.txt")
        rows.append(row)
    git(repo, "switch", "-c", "ultra/run", "main")
    for row in rows:
        git(repo, "merge", "--no-ff", "-m", "integrate", row["branch"], at=NOW - 19 * 86400)
    integration_sha = commit_file(repo, "fix.txt", "fix\n", "fix", at=NOW - 19 * 86400)
    (repo / "fix.txt").write_text("better fix\n")
    git(repo, "commit", "-a", "--amend", "--no-edit", at=NOW - 19 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--squash", "ultra/run")
    git(repo, "commit", "-m", "squash", at=NOW - 18 * 86400)
    write_ultra("run", repo, base, rows, NOW - 20 * 86400, integration_sha=integration_sha)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    assert [result["verdict"] for result in report["results"]] == ["kept", "kept"]


@pytest.mark.parametrize("route", ["rebase", "squash", "integration"])
@pytest.mark.parametrize("edited", [False, True])
def test_the_edit_window_starts_when_main_is_fast_forwarded(repo, route, edited):
    # Arrange: the work reaches another branch on day ten, but main only moves to it later.
    row, base = recorded_unit(repo, "late", days=11)
    commit_file(repo, "upstream.txt", "upstream\n", "upstream", at=NOW - 11 * 86400)
    branch = row["branch"]
    if route == "rebase":
        git(repo, "rebase", "main", branch, at=NOW - 10 * 86400)
    else:
        branch = "ultra/run"
        git(repo, "switch", "-c", branch, "main")
        if route == "squash":
            git(repo, "merge", "--squash", row["branch"])
            git(repo, "commit", "-m", "squash", at=NOW - 10 * 86400)
        else:
            git(repo, "merge", "--no-ff", "-m", "integrate", row["branch"], at=NOW - 10 * 86400)
    git(repo, "switch", "main")
    landed_at = NOW - (6 if edited else 1) * 86400
    git(repo, "merge", "--ff-only", branch, at=landed_at)
    if edited:
        commit_file(repo, "result.txt", "ONE\nTWO\nTHREE\nfour\n", "owner rewrite", at=NOW - 5 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["landed_at"] == landed_at
    assert result["verdict"] == ("kept-edited" if edited else "pending")


def land(repo: Path, branch: str, how: str, *, at: float) -> None:
    git(repo, "switch", "main")
    if how == "squash":
        git(repo, "merge", "--squash", branch)
        git(repo, "commit", "-m", "squash", at=at)
    elif how == "merge":
        git(repo, "merge", "--no-ff", "-m", "keep", branch, at=at)
    else:
        git(repo, "merge", "--ff-only", branch, at=at)


REWRITTEN = "ONE\nTWO\nTHREE\nfour\n"


@pytest.mark.parametrize("landing", ["merge", "squash", "fast-forward"])
@pytest.mark.parametrize("author", ["owner", "agent"])
def test_a_rewrite_that_reaches_main_with_the_work_is_judged_by_its_author(repo, landing, author):
    # Arrange: most of the unit is rewritten on the integration branch before main gets it.
    row, base = recorded_unit(repo, "same-move", days=20)
    git(repo, "switch", "-c", "ultra/run", "main")
    git(repo, "merge", "--no-ff", "-m", "ultra(run): merge same-move", row["branch"], at=NOW - 19 * 86400)
    integration_sha = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "result.txt", REWRITTEN, "polish" if author == "owner" else "ultra(run): fix",
                at=NOW - 15 * 86400)
    land(repo, "ultra/run", landing, at=NOW - 6 * 86400)
    write_ultra("run", repo, base, [row], NOW - 20 * 86400, integration_sha=integration_sha)

    # Act
    [result] = taste.scan(since="60d", now=NOW)["results"]

    # Assert
    if author == "owner":
        assert result["verdict"] == "kept-edited" and result["weight"] == 0.25
    else:
        assert (result["verdict"], result["observation"]) == ("pending", "few-lines-landed")


@pytest.mark.parametrize("landing", ["merge", "squash", "fast-forward"])
def test_owner_changes_taken_back_before_the_landing_are_not_edits(repo, landing):
    # Arrange: the owner reverts the unit on its integration branch, then restores it.
    row, base = recorded_unit(repo, "restored", days=20)
    git(repo, "switch", "-c", "ultra/run", "main")
    git(repo, "merge", "--no-ff", "-m", "integrate", row["branch"], at=NOW - 19 * 86400)
    git(repo, "revert", "--no-edit", "-m", "1", "HEAD", at=NOW - 18 * 86400)
    git(repo, "revert", "--no-edit", "HEAD", at=NOW - 17 * 86400)
    commit_file(repo, "result.txt", "ONE\ntwo\nthree\nfour\n", "small edit", at=NOW - 16 * 86400)
    land(repo, "ultra/run", landing, at=NOW - 15 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept"


def test_owner_rewrite_between_two_picks_of_one_unit_counts_as_an_edit(repo):
    # Arrange: the owner rewrites the first commit before picking the second.
    row, base = unit(repo, identity="between-picks")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 12 * 86400)
    add_commit(repo, row, ["more"], at=NOW - 12 * 86400, new=False, path="more.txt")
    git(repo, "cherry-pick", f"{row['branch']}~1", at=NOW - 10 * 86400)
    commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=NOW - 9 * 86400)
    git(repo, "cherry-pick", row["branch"], at=NOW - 8 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"


@pytest.mark.parametrize("later", ["amend", "fast-forward"])
@pytest.mark.parametrize("days_after", [1, 8])
def test_only_early_rewrites_count_when_main_leaves_its_old_line(repo, later, days_after):
    # Arrange: main loses its first-parent line to the merge, and its new line already holds the rewrite.
    row, base = recorded_unit(repo, "left-line", days=20)
    git(repo, "switch", "-c", "feature")
    commit_file(repo, "feature.txt", "feature\n", "feature", at=NOW - 19 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 18 * 86400)
    rewritten_at = NOW - (18 - days_after) * 86400
    if later == "amend":
        (repo / "result.txt").write_text(REWRITTEN)
        git(repo, "commit", "-a", "--amend", "--no-edit", at=rewritten_at)
    else:
        commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=rewritten_at)
        git(repo, "switch", "feature")
        git(repo, "merge", "--no-ff", "-m", "catch up", "main", at=rewritten_at)
        land(repo, "feature", "fast-forward", at=rewritten_at)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["landed_at"] == NOW - 18 * 86400
    assert result["verdict"] == ("kept-edited" if days_after == 1 else "kept")


def test_a_merge_after_the_squash_does_not_restart_the_window(repo):
    # Arrange: the squash is rewritten long after its window, then the old branch is merged to tidy up.
    row, base = recorded_unit(repo, "tidied", days=20)
    land(repo, row["branch"], "squash", at=NOW - 19 * 86400)
    commit_file(repo, "result.txt", REWRITTEN, "late rewrite", at=NOW - 11 * 86400)
    git(repo, "merge", "-s", "ours", "--no-ff", "-m", "tidy up", row["branch"], at=NOW - 10 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["landed_at"]) == ("kept", NOW - 19 * 86400)


def moved_unit(repo: Path, identity: str, extra=()) -> tuple[dict, str]:
    """A unit that moves a forty-line file and may add lines to it."""
    body = [f"line {index}" for index in range(40)]
    commit_file(repo, "old.py", "\n".join(body) + "\n", "file", at=NOW - 30 * 86400)
    row, base = unit(repo, identity=identity)
    git(repo, "switch", "-c", row["branch"])
    git(repo, "mv", "old.py", "new.py")
    row["result_sha"] = commit_file(repo, "new.py", "\n".join([*body, *extra]) + "\n", "move", at=NOW - 20 * 86400)
    git(repo, "switch", "main")
    return row, base


@pytest.mark.parametrize("extra", [(), ("new 1", "new 2", "new 3")])
@pytest.mark.parametrize("deleted", [False, True])
def test_a_discarded_move_is_abandoned(repo, extra, deleted):
    # Arrange: the moved lines are still on main, in the file they came from.
    row, base = moved_unit(repo, "discarded-move", extra)
    if deleted:
        git(repo, "branch", "-D", row["branch"])

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "abandoned"


@pytest.mark.parametrize("extra", [(), ("new 1", "new 2", "new 3")])
@pytest.mark.parametrize("landing", ["merge", "squash", "fast-forward"])
def test_a_move_undone_before_landing_is_abandoned(repo, extra, landing):
    # Arrange: the branch moves the file back, and only something unrelated lands.
    row, base = moved_unit(repo, "undone-move", extra)
    git(repo, "switch", row["branch"])
    git(repo, "revert", "--no-edit", "HEAD", at=NOW - 19 * 86400)
    commit_file(repo, "other.txt", "unrelated\n", "unrelated", at=NOW - 19 * 86400)
    land(repo, row["branch"], landing, at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("abandoned", "undone-before-landing")


@pytest.mark.parametrize("landing", ["merge", "squash", "fast-forward"])
def test_only_the_new_lines_of_a_moved_file_are_the_units_own(repo, landing):
    # Arrange: the owner rewrites two of the three new lines, and none of the forty that moved.
    row, base = moved_unit(repo, "edited-move", ("new 1", "new 2", "new 3"))
    land(repo, row["branch"], landing, at=NOW - 18 * 86400)
    text = (repo / "new.py").read_text().replace("new 1", "NEW 1").replace("new 2", "NEW 2")
    commit_file(repo, "new.py", text, "owner rewrite", at=NOW - 17 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"


@pytest.mark.parametrize("deleted", [False, True])
def test_a_move_amended_before_landing_is_not_abandoned(repo, deleted):
    # Arrange: a pure move has no lines of its own, but main has the file at its new path.
    row, base = moved_unit(repo, "amended-move")
    git(repo, "switch", row["branch"])
    commit_file(repo, "other.txt", "extra\n", "extra", at=NOW - 19 * 86400)
    git(repo, "reset", "--soft", base)
    git(repo, "commit", "-m", "both", at=NOW - 19 * 86400)
    land(repo, row["branch"], "merge", at=NOW - 18 * 86400)
    if deleted:
        git(repo, "branch", "-D", row["branch"])

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == ("pending" if deleted else "kept")


@pytest.mark.parametrize("landing", ["merge", "squash"])
def test_work_mostly_thrown_away_by_agents_before_landing_is_not_credited(repo, landing):
    # Arrange: a later agent commit leaves one of a hundred lines.
    row, base = recorded_unit(repo, "thrown-away", [f"line {index}" for index in range(100)], days=20)
    add_commit(repo, row, ["line 0"], at=NOW - 19 * 86400, new=False)
    land(repo, row["branch"], landing, at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("pending", "few-lines-landed")


def test_replaying_one_commit_does_not_land_the_whole_unit_again(repo):
    # Arrange: the owner rewrites one of two picked commits, then reverts and repeats the other.
    row, base = unit(repo, identity="one-replayed")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 12 * 86400)
    add_commit(repo, row, ["more"], at=NOW - 12 * 86400, new=False, path="more.txt")
    git(repo, "cherry-pick", f"{base}..{row['branch']}", at=NOW - 10 * 86400)
    second = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=NOW - 9 * 86400)
    git(repo, "revert", "--no-edit", second, at=NOW - 8 * 86400)
    git(repo, "cherry-pick", second, at=NOW - 7 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["landed_commit"]) == ("kept-edited", second)


def test_a_complete_replay_with_a_repeated_patch_uses_its_last_commit(repo):
    # Arrange: the unit adds, reverts and re-adds one file, and all three commits are picked.
    row, base = recorded_unit(repo, "same-patch", days=12)
    git(repo, "switch", row["branch"])
    git(repo, "revert", "--no-edit", "HEAD", at=NOW - 12 * 86400)
    git(repo, "cherry-pick", "HEAD~1", at=NOW - 12 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "main")
    commit_file(repo, "upstream.txt", "upstream\n", "upstream", at=NOW - 11 * 86400)
    git(repo, "cherry-pick", f"{base}..{row['branch']}", at=NOW - 10 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["landed_commit"]) == ("kept", git(repo, "rev-parse", "main"))


def test_an_upstream_change_the_branch_caught_up_with_is_not_its_landing(repo):
    # Arrange: the unit merges main, then reverts its own work, so only main's change is left on it.
    row, base = recorded_unit(repo, "upstream-only", days=20)
    work = row["result_sha"]
    commit_file(repo, "upstream.txt", "upstream\n", "upstream", at=NOW - 19 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "catch up", "main", at=NOW - 19 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    git(repo, "revert", "--no-edit", work, at=NOW - 18 * 86400)
    git(repo, "switch", "main")

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "abandoned"


def test_a_branch_synced_with_main_after_its_squash_is_kept(repo):
    # Arrange: an older run without a result commit, whose branch then merged main.
    row, base = unit(repo, identity="synced")
    add_commit(repo, row, ["one", "two"], at=NOW - 20 * 86400)
    land(repo, row["branch"], "squash", at=NOW - 19 * 86400)
    commit_file(repo, "upstream.txt", "upstream\n", "upstream", at=NOW - 18 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "sync", "main", at=NOW - 17 * 86400)
    git(repo, "switch", "main")

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["landed_at"]) == ("kept", NOW - 19 * 86400)


@pytest.mark.parametrize("change", ["amended", "followed"])
@pytest.mark.parametrize("landing", ["merge", "squash"])
@pytest.mark.parametrize("edited", [False, True])
def test_a_landing_hidden_by_a_later_follow_up_is_found(repo, change, landing, edited):
    # Arrange: neither the recorded commit nor the branch's tip is what landed.
    row, base = recorded_unit(repo, "hidden", days=20)
    git(repo, "switch", row["branch"])
    commit_file(repo, "extra.txt", "extra\n", "extra", at=NOW - 19 * 86400)
    if change == "amended":
        git(repo, "reset", "--soft", base)
        git(repo, "commit", "-m", "both", at=NOW - 19 * 86400)
    land(repo, row["branch"], landing, at=NOW - 18 * 86400)
    if edited:
        commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=NOW - 17.5 * 86400)
    git(repo, "switch", row["branch"])
    commit_file(repo, "later.txt", "later\n", "unmerged follow-up", at=NOW - 17 * 86400)
    git(repo, "switch", "main")

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["landed_at"] == NOW - 18 * 86400
    assert result["verdict"] == ("kept-edited" if edited else "kept")


@pytest.mark.parametrize("days_ago", [1, 8])
@pytest.mark.parametrize("rewritten", [False, True])
def test_reverted_work_restored_without_its_branch_starts_a_new_window(repo, days_ago, rewritten):
    # Arrange: merge, revert, restore together with a follow-up, then delete the branch.
    row, base = recorded_unit(repo, "restored-later", days=12)
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 11 * 86400)
    git(repo, "revert", "--no-edit", "-m", "1", "HEAD", at=NOW - 10 * 86400)
    git(repo, "cherry-pick", "-n", row["branch"])
    restored = commit_file(repo, "more.txt", "more\n", "both", at=NOW - days_ago * 86400)
    if rewritten:
        commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=NOW - (days_ago - 0.5) * 86400)
    git(repo, "branch", "-D", row["branch"])

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    settled = "kept-edited" if rewritten else "kept"
    assert result["verdict"] == ("pending" if days_ago == 1 else settled)
    assert (result["landed_commit"], result["landed_at"]) == (restored, NOW - days_ago * 86400)


@pytest.mark.parametrize("moved", ["unit", "integration"])
def test_a_recent_fast_forward_to_old_commits_is_activity(repo, moved):
    # Arrange: every commit is old, but the branch only reached the newest one yesterday.
    row, base = recorded_unit(repo, "fast-forwarded", days=20)
    if moved == "unit":
        git(repo, "switch", "-c", "wip", row["branch"])
        commit_file(repo, "more.txt", "more\n", "follow-up", at=NOW - 19 * 86400)
        git(repo, "switch", row["branch"])
        git(repo, "merge", "--ff-only", "wip", at=NOW - 86400)
    else:
        git(repo, "switch", "-c", "ultra/run", base)
        git(repo, "merge", "--ff-only", row["branch"], at=NOW - 86400)
    git(repo, "switch", "main")

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "pending"


def test_a_missing_result_commit_earns_no_credit_from_its_integration(repo):
    # Arrange: nothing can show that the integration still held the recorded work.
    row, base = recorded_unit(repo, "pruned", days=20)
    git(repo, "switch", "-c", "ultra/run", "main")
    git(repo, "merge", "--no-ff", "-m", "integrate", row["branch"], at=NOW - 19 * 86400)
    integration_sha = git(repo, "rev-parse", "HEAD")
    land(repo, "ultra/run", "merge", at=NOW - 18 * 86400)
    git(repo, "branch", "-D", row["branch"])
    row["result_sha"] = "1" * 40
    write_ultra("run", repo, base, [row], NOW - 20 * 86400, integration_sha=integration_sha)

    # Act
    [result] = taste.scan(since="60d", now=NOW)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("pending", "result-sha-missing")


def test_a_repeated_fast_forward_uses_the_latest_arrival(repo):
    # Arrange: main is fast-forwarded, moved back, then fast-forwarded to the same commit again.
    row, base = recorded_unit(repo, "again", days=12)
    git(repo, "merge", "--ff-only", row["branch"], at=NOW - 9 * 86400)
    git(repo, "reset", "--hard", base, at=NOW - 9 * 86400)
    git(repo, "merge", "--ff-only", row["branch"], at=NOW - 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "pending"
    assert result["landed_at"] == NOW - 86400


@pytest.mark.parametrize("later", ["amend", "fast-forward"])
def test_moving_main_off_its_old_line_does_not_restart_the_window(repo, later):
    # Arrange: main still holds the merged work, but its old tip leaves the first-parent line.
    row, base = recorded_unit(repo, "still-there", days=12)
    git(repo, "switch", "-c", "feature")
    commit_file(repo, "feature.txt", "feature\n", "feature", at=NOW - 11 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 10 * 86400)
    if later == "amend":
        git(repo, "commit", "--amend", "-m", "keep, reworded", at=NOW - 86400)
    else:
        git(repo, "switch", "feature")
        git(repo, "merge", "--no-ff", "-m", "catch up", "main", at=NOW - 86400)
        git(repo, "switch", "main")
        git(repo, "merge", "--ff-only", "feature", at=NOW - 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["landed_at"] == NOW - 10 * 86400
    assert result["verdict"] == "kept"


def test_a_merge_older_than_the_reflog_has_no_landing_time(repo):
    # Arrange: without a reflog the merge commit could have been made on another branch long before.
    row, base = recorded_unit(repo, "no-reflog", days=10)
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 9 * 86400)
    git(repo, "reflog", "expire", "--expire=all", "refs/heads/main")

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("pending", "landing-time-unknown")


@pytest.mark.parametrize("caught_up", [False, True])
@pytest.mark.parametrize("landing", ["squash", "merge", "fast-forward"])
def test_work_undone_before_landing_is_abandoned(repo, caught_up, landing):
    # Arrange: the branch throws its recorded work away, and only something unrelated lands.
    row, base = recorded_unit(repo, "undone", days=20)
    if caught_up:
        commit_file(repo, "upstream.txt", "upstream\n", "upstream", at=NOW - 19 * 86400)
    git(repo, "switch", row["branch"])
    if caught_up:
        git(repo, "merge", "--no-ff", "-m", "catch up", "main", at=NOW - 19 * 86400)
    git(repo, "revert", "--no-edit", row["result_sha"], at=NOW - 18 * 86400)
    commit_file(repo, "other.txt", "unrelated\n", "unrelated", at=NOW - 18 * 86400)
    git(repo, "switch", "main")
    if landing == "squash":
        git(repo, "merge", "--squash", row["branch"])
        git(repo, "commit", "-m", "squash", at=NOW - 17 * 86400)
    else:
        git(repo, "merge", "--no-ff" if landing == "merge" else "--ff-only", row["branch"], at=NOW - 17 * 86400)
    assert not (repo / "result.txt").exists()

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("abandoned", "undone-before-landing")


@pytest.mark.parametrize("landing", ["squash", "merge"])
def test_work_fully_rewritten_before_landing_is_not_credited(repo, landing):
    # Arrange: none of the unit's lines are left when its branch lands.
    row, base = recorded_unit(repo, "replaced", days=20)
    git(repo, "switch", row["branch"])
    commit_file(repo, "result.txt", "A\nB\nC\nD\n", "redo", at=NOW - 19 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--squash" if landing == "squash" else "--no-ff", row["branch"], at=NOW - 18 * 86400)
    if landing == "squash":
        git(repo, "commit", "-m", "squash", at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("pending", "no-lines-landed")


def test_work_that_only_deletes_lines_is_still_kept(repo):
    # Arrange: a deletion has no added lines to look for on main.
    base_text = "a\nb\nc\n"
    commit_file(repo, "old.txt", base_text, "old", at=NOW - 30 * 86400)
    row, base = unit(repo, identity="deletion")
    git(repo, "switch", "-c", row["branch"])
    git(repo, "rm", "old.txt")
    git(repo, "commit", "-m", "delete", at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept"


def test_lines_a_branch_caught_up_with_are_not_its_own(repo):
    # Arrange: the result was recorded after merging fifty upstream lines, then most of its own were replaced.
    row, base = unit(repo, identity="diluted")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 10 * 86400)
    commit_file(repo, "upstream.txt", "upstream\n" * 50, "upstream", at=NOW - 9 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "catch up", "main", at=NOW - 9 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 8 * 86400)
    commit_file(repo, "result.txt", "ONE\nTWO\nTHREE\nfour\n", "owner rewrite", at=NOW - 7 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"


def test_unlanded_work_that_caught_up_with_main_is_abandoned(repo):
    # Arrange: main holds every upstream line in the branch, but none of the unit's own.
    row, base = unit(repo, identity="caught-up-unlanded")
    add_commit(repo, row, ["unused"], at=NOW - 20 * 86400)
    commit_file(repo, "upstream.txt", "upstream\n" * 50, "upstream", at=NOW - 19 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "catch up", "main", at=NOW - 19 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "main")

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "abandoned"


def test_reverted_work_that_returns_with_a_follow_up_uses_the_later_landing(repo):
    # Arrange: merge, revert, then land the work and a follow-up as one commit.
    row, base = recorded_unit(repo, "returned", days=12)
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 11 * 86400)
    git(repo, "revert", "--no-edit", "-m", "1", "HEAD", at=NOW - 10 * 86400)
    git(repo, "switch", row["branch"])
    commit_file(repo, "more.txt", "more\n", "follow-up", at=NOW - 9 * 86400)
    git(repo, "switch", "main")
    git(repo, "cherry-pick", "-n", f"{base}..{row['branch']}")
    git(repo, "commit", "-m", "both", at=NOW - 8 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept"
    assert result["landed_commit"] == git(repo, "rev-parse", "main")


def test_a_later_follow_up_does_not_move_the_first_landing(repo):
    # Arrange: the owner edits the landed unit inside its window, and a follow-up lands after it.
    row, base = recorded_unit(repo, "followed", days=20)
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 19 * 86400)
    first = git(repo, "rev-parse", "main")
    commit_file(repo, "result.txt", "ONE\nTWO\nTHREE\nfour\n", "owner rewrite", at=NOW - 18 * 86400)
    git(repo, "switch", row["branch"])
    commit_file(repo, "more.txt", "more\n", "follow-up", at=NOW - 10 * 86400)
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "keep follow-up", row["branch"], at=NOW - 9 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept-edited" and result["landed_commit"] == first


@pytest.mark.parametrize("live", ["landed", "unlanded", "deleted"])
def test_missing_integration_commit_never_abandons_its_units(repo, live):
    # Arrange: the recorded integration commit does not resolve.
    rows = []
    for name in ("x", "y"):
        row, base = recorded_unit(repo, name, [name], days=20, path=f"{name}.txt")
        rows.append(row)
    git(repo, "switch", "-c", "ultra/run", "main")
    for row in rows:
        git(repo, "merge", "--no-ff", "-m", "integrate", row["branch"], at=NOW - 19 * 86400)
    git(repo, "switch", "main")
    if live == "landed":
        git(repo, "merge", "--squash", "ultra/run")
        git(repo, "commit", "-m", "squash", at=NOW - 18 * 86400)
    elif live == "deleted":
        git(repo, "branch", "-D", "ultra/run")
    write_ultra("run", repo, base, rows, NOW - 20 * 86400, integration_sha="1" * 40)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert
    expected = "kept" if live == "landed" else "pending"
    assert [result["verdict"] for result in report["results"]] == [expected] * 2


def test_main_moving_during_a_scan_does_not_stop_it(repo, monkeypatch):
    # Arrange: another session lands the second unit between reading the history and its patches.
    first, base = recorded_unit(repo, "first", ["one"], days=10, path="first.txt")
    second, _ = recorded_unit(repo, "second", ["two"], days=10, path="second.txt")
    git(repo, "merge", "--no-ff", "-m", "keep", first["branch"], at=NOW - 9 * 86400)
    commit_file(repo, "later.txt", "later\n", "later", at=NOW - 8 * 86400)
    write_ultra("run", repo, base, [first, second], NOW - 10 * 86400)
    original_git, moved = taste._git, []

    def move_main(directory, *args, **kwargs):
        if args[0] == "log" and "--patch" in args and not moved:
            moved.append(git(repo, "cherry-pick", second["branch"], at=NOW - 7 * 86400))
        return original_git(directory, *args, **kwargs)

    monkeypatch.setattr(taste, "_git", move_main)

    # Act
    report = taste.scan(since="60d", now=NOW)

    # Assert: this run judges main as it was when the scan began.
    assert moved and not report["errors"]
    assert [result["verdict"] for result in report["results"]] == ["kept", "pending"]


def staged_unit(repo: Path, identity: str, *, recorded=True) -> tuple[dict, str, str]:
    """A unit of two commits: ten lines in one file, then one line in another. Also returns the first commit."""
    row, base = unit(repo, identity=identity)
    add_commit(repo, row, [f"line {index}" for index in range(10)], at=NOW - 12 * 86400)
    first = git(repo, "rev-parse", row["branch"])
    add_commit(repo, row, ["more"], at=NOW - 12 * 86400, new=False, path="more.txt")
    if recorded:
        row["result_sha"] = git(repo, "rev-parse", row["branch"])
    return row, base, first


@pytest.mark.parametrize("landing", ["merge", "fast-forward"])
@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize(("path", "verdict"), [("result.txt", "kept-edited"), ("more.txt", "kept")])
def test_work_that_lands_in_stages_is_judged_as_a_whole(repo, landing, recorded, path, verdict):
    # Arrange: main takes the first commit, then the rest, and the owner rewrites one of the files.
    row, base, first = staged_unit(repo, "staged", recorded=recorded)
    land(repo, first, landing, at=NOW - 11 * 86400)
    land(repo, row["branch"], landing, at=NOW - 10 * 86400)
    commit_file(repo, path, "rewritten\n", "owner rewrite", at=NOW - 9 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["landed_at"]) == (verdict, NOW - 10 * 86400)


def test_an_integration_merged_again_after_a_fix_pass_keeps_its_first_lines(repo):
    # Arrange: the run lands, a fix pass adds a line, and the run lands again.
    row, base, first = staged_unit(repo, "merged-again")
    git(repo, "switch", "-c", "ultra/run", base)
    git(repo, "merge", "--no-ff", "-m", "ultra(run): merge unit", first, at=NOW - 11 * 86400)
    land(repo, "ultra/run", "merge", at=NOW - 11 * 86400)
    git(repo, "switch", "ultra/run")
    git(repo, "merge", "--no-ff", "-m", "ultra(run): merge unit", row["branch"], at=NOW - 10 * 86400)
    integration_sha = git(repo, "rev-parse", "HEAD")
    land(repo, "ultra/run", "merge", at=NOW - 10 * 86400)
    git(repo, "rm", "result.txt")
    git(repo, "commit", "-m", "owner removal", at=NOW - 9 * 86400)
    write_ultra("run", repo, base, [row], NOW - 12 * 86400, integration_sha=integration_sha)

    # Act
    [result] = taste.scan(since="60d", now=NOW)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"


def test_a_replayed_last_commit_does_not_hide_a_rewrite_of_the_first(repo):
    # Arrange: fast-forward the first commit, pick the second, rewrite the first, then replay the second.
    row, base, first = staged_unit(repo, "mixed-stages")
    land(repo, first, "fast-forward", at=NOW - 11 * 86400)
    commit_file(repo, "other.txt", "other\n", "unrelated", at=NOW - 11 * 86400)
    git(repo, "cherry-pick", row["branch"], at=NOW - 10 * 86400)
    second = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "result.txt", "rewritten\n", "owner rewrite", at=NOW - 9.5 * 86400)
    git(repo, "revert", "--no-edit", second, at=NOW - 9 * 86400)
    git(repo, "cherry-pick", second, at=NOW - 8.5 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["landed_commit"]) == ("kept-edited", second)


@pytest.mark.parametrize(("editor", "verdict"), [("Owner", "kept-edited"), ("Codex", "pending")])
def test_a_rewrite_between_two_stages_is_judged_by_its_author(repo, editor, verdict):
    # Arrange: the first ten lines are replaced before the last one arrives.
    row, base, first = staged_unit(repo, "between-stages")
    land(repo, first, "merge", at=NOW - 11 * 86400)
    git(repo, "config", "user.name", editor)
    commit_file(repo, "result.txt", "rewritten\n", "rewrite", at=NOW - 10.5 * 86400)
    git(repo, "config", "user.name", "Owner")
    land(repo, row["branch"], "merge", at=NOW - 10 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == verdict


@pytest.mark.parametrize("landing", ["merge", "fast-forward", "cherry-pick"])
def test_a_unit_whose_last_commit_never_landed_is_not_abandoned(repo, landing):
    # Arrange: ten of the unit's eleven lines are on main.
    row, base, first = staged_unit(repo, "last-left-out")
    if landing == "cherry-pick":
        commit_file(repo, "other.txt", "other\n", "unrelated", at=NOW - 11 * 86400)
        git(repo, "cherry-pick", first, at=NOW - 11 * 86400)
    else:
        land(repo, first, landing, at=NOW - 11 * 86400)
    write_ultra("run", repo, base, [row], NOW - 12 * 86400)

    # Act
    [result] = taste.scan(since="60d", now=NOW + 10 * 86400)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("pending", "landing-unmatched")


def test_the_rest_of_a_unit_can_land_as_a_squash(repo):
    # Arrange: main merges the first commit and squashes the two that follow it.
    row, base, first = staged_unit(repo, "squashed-rest")
    add_commit(repo, row, ["last"], at=NOW - 12 * 86400, new=False, path="last.txt")
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    land(repo, first, "merge", at=NOW - 11 * 86400)
    land(repo, row["branch"], "squash", at=NOW - 10 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["landed_at"]) == ("kept", NOW - 10 * 86400)


@pytest.mark.parametrize("sync", ["rebase", "merge"])
@pytest.mark.parametrize("path", ["upstream.txt", "result.txt"])
def test_only_the_units_own_lines_count_once_its_branch_caught_up(repo, sync, path):
    # Arrange: the branch takes ten lines from main before its result is recorded.
    row, base = recorded_unit(repo, "caught-up", days=12)
    commit_file(repo, "upstream.txt", "upstream\n" * 10, "upstream", at=NOW - 12 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, *(["rebase", "main"] if sync == "rebase" else ["merge", "-m", "sync", "main"]), at=NOW - 11 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    land(repo, row["branch"], "merge", at=NOW - 10 * 86400)
    commit_file(repo, path, "rewritten\n", "owner rewrite", at=NOW - 9 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == ("kept-edited" if path == "result.txt" else "kept")


def test_a_branch_fast_forwarded_to_its_own_merge_keeps_its_first_lines(repo):
    # Arrange: main merges the first commit, the branch moves up to that merge and adds a line.
    row, base = unit(repo, identity="own-merge")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 12 * 86400)
    git(repo, "merge", "--no-ff", "-m", "keep", row["branch"], at=NOW - 11 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "--ff-only", "main", at=NOW - 11 * 86400)
    add_commit(repo, row, ["more"], at=NOW - 11 * 86400, new=False, path="more.txt")
    land(repo, row["branch"], "merge", at=NOW - 10 * 86400)
    commit_file(repo, "result.txt", REWRITTEN.replace("four", "FOUR"), "owner rewrite", at=NOW - 9 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"


def test_upstream_lines_merged_after_a_squash_are_not_the_owners_edits(repo):
    # Arrange: an older run without a result commit, whose branch then took ten lines from main.
    row, base = unit(repo, identity="synced-later")
    add_commit(repo, row, ["one", "two", "three", "four"], at=NOW - 20 * 86400)
    land(repo, row["branch"], "squash", at=NOW - 19 * 86400)
    commit_file(repo, "upstream.txt", "upstream\n" * 10, "upstream", at=NOW - 18 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "--no-ff", "-m", "sync", "main", at=NOW - 17 * 86400)
    git(repo, "switch", "main")

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept"


@pytest.mark.parametrize("operation", ["move", "delete"])
@pytest.mark.parametrize("landing", ["merge", "squash", "fast-forward"])
def test_an_undone_move_or_deletion_earns_nothing_when_its_file_changes_again(repo, operation, landing):
    # Arrange: the branch takes its only change back, then adds a line to the same file.
    commit_file(repo, "old.txt", "one\ntwo\n", "file", at=NOW - 30 * 86400)
    row, base = unit(repo, identity=f"undone-{operation}")
    git(repo, "switch", "-c", row["branch"])
    git(repo, *(["mv", "old.txt", "new.txt"] if operation == "move" else ["rm", "old.txt"]))
    git(repo, "commit", "-m", operation, at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    git(repo, "revert", "--no-edit", "HEAD", at=NOW - 19 * 86400)
    commit_file(repo, "old.txt", "one\ntwo\nthree\n", "something else", at=NOW - 19 * 86400)
    land(repo, row["branch"], landing, at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("abandoned", "undone-before-landing")


def test_an_owner_rewrite_squashed_from_a_branch_that_moved_on_is_an_edit(repo):
    # Arrange: the squash holds one of the unit's four lines, and an unmerged commit follows it.
    row, base = recorded_unit(repo, "moved-on", days=20)
    git(repo, "switch", "-c", "ultra/run", base)
    git(repo, "merge", "--no-ff", "-m", "ultra(run): merge unit", row["branch"], at=NOW - 20 * 86400)
    integration_sha = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=NOW - 19 * 86400)
    land(repo, "ultra/run", "squash", at=NOW - 18 * 86400)
    git(repo, "switch", "ultra/run")
    commit_file(repo, "later.txt", "later\n", "unmerged follow-up", at=NOW - 17 * 86400)
    git(repo, "switch", "main")
    write_ultra("run", repo, base, [row], NOW - 20 * 86400, integration_sha=integration_sha)

    # Act
    [result] = taste.scan(since="60d", now=NOW)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"


@pytest.mark.parametrize("first", ["amended-merge", "integration-squash"])
def test_a_later_merge_does_not_replace_the_first_landing(repo, first):
    # Arrange: the work lands, more of its branch lands eleven days later, then the owner rewrites it.
    row, base = recorded_unit(repo, "first-landing", days=21)
    branch = row["branch"]
    if first == "amended-merge":
        git(repo, "switch", branch)
        commit_file(repo, "extra.txt", "extra\n", "extra", at=NOW - 21 * 86400)
        git(repo, "reset", "--soft", base)
        git(repo, "commit", "-m", "both", at=NOW - 21 * 86400)
        land(repo, branch, "merge", at=NOW - 20 * 86400)
        git(repo, "switch", branch)
        commit_file(repo, "later.txt", "later\n", "follow-up", at=NOW - 10 * 86400)
    else:
        branch = "ultra/run"
        git(repo, "switch", "-c", branch, base)
        commit_file(repo, "other.txt", "other\n", "another unit", at=NOW - 21 * 86400)
        git(repo, "merge", "--no-ff", "-m", "ultra(run): merge unit", row["branch"], at=NOW - 21 * 86400)
        land(repo, branch, "squash", at=NOW - 20 * 86400)
    integration_sha = git(repo, "rev-parse", branch) if branch == "ultra/run" else None
    land(repo, branch, "merge", at=NOW - 9 * 86400)
    commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=NOW - 8 * 86400)
    write_ultra("run", repo, base, [row], NOW - 21 * 86400, integration_sha=integration_sha)

    # Act
    [result] = taste.scan(since="60d", now=NOW)["results"]

    # Assert
    assert (result["verdict"], result["landed_at"]) == ("kept", NOW - 20 * 86400)


def test_a_deleted_branch_without_a_result_commit_earns_nothing_from_its_integration(repo):
    # Arrange: an older run whose integration dropped the unit's work before it landed.
    row, base = unit(repo, identity="legacy-undone")
    add_commit(repo, row, ["one", "two"], at=NOW - 20 * 86400)
    git(repo, "switch", "-c", "ultra/run", base)
    git(repo, "merge", "--no-ff", "-m", "integrate", row["branch"], at=NOW - 19 * 86400)
    git(repo, "revert", "--no-edit", "-m", "1", "HEAD", at=NOW - 19 * 86400)
    integration_sha = commit_file(repo, "other.txt", "other\n", "unrelated", at=NOW - 19 * 86400)
    git(repo, "branch", "-D", row["branch"])
    land(repo, "ultra/run", "merge", at=NOW - 18 * 86400)
    write_ultra("run", repo, base, [row], NOW - 20 * 86400, integration_sha=integration_sha)

    # Act
    [result] = taste.scan(since="60d", now=NOW)["results"]

    # Assert
    assert (result["verdict"], result["observation"]) == ("pending", "result-sha-missing")


@pytest.mark.parametrize("recorded", [True, False])
def test_a_branch_reset_to_main_is_abandoned_only_if_its_work_was_recorded(repo, recorded):
    # Arrange: main moves on without the unit, and the branch is pointed at it.
    row, base = recorded_unit(repo, "reset-to-main", days=20)
    if not recorded:
        del row["result_sha"]
    commit_file(repo, "other.txt", "other\n", "unrelated", at=NOW - 19 * 86400)
    git(repo, "branch", "-f", row["branch"], "main", at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == ("abandoned" if recorded else "pending")


@pytest.mark.parametrize(("recorded", "verdict"), [(True, "kept"), (False, "pending")])
def test_work_pulled_back_from_a_remote_is_not_abandoned(repo, tmp_path, recorded, verdict):
    # Arrange: the unit becomes main on a remote, and a pull brings it to the local main.
    row, base = recorded_unit(repo, "pulled", days=20)
    if not recorded:
        del row["result_sha"]
    git(repo, "init", "--bare", str(tmp_path / "remote.git"))
    git(repo, "push", str(tmp_path / "remote.git"), f"{row['branch']}:refs/heads/main")
    git(repo, "pull", "--ff-only", str(tmp_path / "remote.git"), "main", at=NOW - 19 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == verdict


@pytest.mark.parametrize("landing", ["fast-forward", "merge", "squash"])
@pytest.mark.parametrize("later_commit", [False, True])
@pytest.mark.parametrize(("change", "verdict"), [("own", "kept-edited"), ("upstream", "kept"), ("undone", "abandoned")])
def test_lines_merged_from_main_never_count_whatever_lands_the_branch(repo, landing, later_commit, change, verdict):
    # Arrange: the branch merges ten lines from main, which a fast-forward then takes off main's own line.
    row, base = recorded_unit(repo, "synced-first", days=21)
    work = row["result_sha"]
    commit_file(repo, "upstream.txt", "upstream\n" * 10, "upstream", at=NOW - 21 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, "merge", "-m", "sync", "main", at=NOW - 20 * 86400)
    if later_commit:
        commit_file(repo, "more.txt", "more\n", "more", at=NOW - 20 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    if change == "undone":
        git(repo, "revert", "--no-edit", work, at=NOW - 19 * 86400)
        if later_commit:
            git(repo, "rm", "more.txt")
        commit_file(repo, "other.txt", "other\n", "unrelated", at=NOW - 19 * 86400)
    land(repo, row["branch"], landing, at=NOW - 18 * 86400)
    if change != "undone":
        path = "result.txt" if change == "own" else "upstream.txt"
        commit_file(repo, path, "rewritten\n", "owner rewrite", at=NOW - 17 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == verdict


@pytest.mark.parametrize("sync", ["merge", "rebase"])
def test_upstream_lines_are_still_mains_after_another_branch_replaced_its_line(repo, sync):
    # Arrange: two branches take ten lines from main, then a fast-forward to the first moves main off its old line.
    row, base = recorded_unit(repo, "second", days=12)
    commit_file(repo, "upstream.txt", "upstream\n" * 10, "upstream", at=NOW - 12 * 86400)
    git(repo, "switch", "-c", "first", base)
    commit_file(repo, "first.txt", "first\n", "another unit", at=NOW - 12 * 86400)
    git(repo, "merge", "-m", "sync", "main", at=NOW - 11 * 86400)
    git(repo, "switch", row["branch"])
    git(repo, *(["rebase", "main"] if sync == "rebase" else ["merge", "-m", "sync", "main"]), at=NOW - 11 * 86400)
    row["result_sha"] = git(repo, "rev-parse", "HEAD")
    land(repo, "first", "fast-forward", at=NOW - 10.5 * 86400)
    land(repo, row["branch"], "merge", at=NOW - 10 * 86400)
    commit_file(repo, "result.txt", "rewritten\n", "owner rewrite", at=NOW - 9 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"


@pytest.mark.parametrize("deleted", [False, True])
def test_a_first_stage_landed_through_another_branch_is_never_dropped(repo, deleted):
    # Arrange: without the unit's branch, its first commit could be anybody's.
    row, base, first = staged_unit(repo, "through-another")
    git(repo, "branch", "other", first)
    land(repo, "other", "fast-forward", at=NOW - 11 * 86400)
    land(repo, row["branch"], "fast-forward", at=NOW - 10 * 86400)
    commit_file(repo, "result.txt", "rewritten\n", "owner rewrite", at=NOW - 9 * 86400)
    if deleted:
        git(repo, "branch", "-D", row["branch"])

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    if deleted:
        assert (result["verdict"], result["observation"]) == ("pending", "own-work-unclear")
    else:
        assert result["verdict"] == "kept-edited"


@pytest.mark.parametrize("landing", ["merge", "squash", "fast-forward"])
@pytest.mark.parametrize("operation", ["cut", "move"])
@pytest.mark.parametrize("undone", [True, False])
def test_an_undone_cut_or_move_earns_nothing_when_its_path_is_reused(repo, operation, landing, undone):
    # Arrange: the unit adds no lines, and something else later changes the path that it left behind.
    commit_file(repo, "old.txt", "one\ntwo\nthree\nfour\n", "file", at=NOW - 30 * 86400)
    row, base = unit(repo, identity=f"undone-{operation}")
    git(repo, "switch", "-c", row["branch"])
    if operation == "cut":
        row["result_sha"] = commit_file(repo, "old.txt", "one\ntwo\n", "cut", at=NOW - 20 * 86400)
    else:
        git(repo, "mv", "old.txt", "new.txt")
        git(repo, "commit", "-m", "move", at=NOW - 20 * 86400)
        row["result_sha"] = git(repo, "rev-parse", "HEAD")
    if undone:
        git(repo, "revert", "--no-edit", "HEAD", at=NOW - 19 * 86400)
    path = "old.txt" if operation == "cut" else "new.txt"
    text = (repo / path).read_text() if (repo / path).exists() else ""
    commit_file(repo, path, text + "something else\n", "something else", at=NOW - 19 * 86400)
    land(repo, row["branch"], landing, at=NOW - 18 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == ("abandoned" if undone else "kept")


@pytest.mark.parametrize(("restored_days_ago", "verdict"), [(1, "pending"), (6, "kept-edited"), (None, "kept")])
def test_work_an_agent_reverted_gets_a_new_window_when_it_returns(repo, restored_days_ago, verdict):
    # Arrange: the owner rewrites the work half a day after it came back with another file.
    row, base = recorded_unit(repo, "agent-revert", days=12)
    land(repo, row["branch"], "merge", at=NOW - 10 * 86400)
    git(repo, "config", "user.name", "Codex")
    git(repo, "revert", "--no-edit", "-m", "1", "HEAD", at=NOW - 9 * 86400)
    git(repo, "config", "user.name", "Owner")
    if restored_days_ago:
        git(repo, "cherry-pick", "-n", row["branch"])
        commit_file(repo, "more.txt", "more\n", "both", at=NOW - restored_days_ago * 86400)
        commit_file(repo, "result.txt", REWRITTEN, "owner rewrite", at=NOW - (restored_days_ago - 0.5) * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == verdict


@pytest.mark.parametrize("update", [("merge", "--ff-only"), ("reset", "--hard")])
def test_commits_main_took_from_its_remote_are_not_the_units(repo, update):
    # Arrange: main moves up to origin/main without a pull, and the branch is rebased onto it.
    row, base = recorded_unit(repo, "remote-main", days=12)
    git(repo, "switch", "-c", "elsewhere", base)
    upstream = commit_file(repo, "upstream.txt", "upstream\n" * 10, "upstream", at=NOW - 12 * 86400)
    git(repo, "update-ref", "refs/remotes/origin/main", upstream)
    git(repo, "switch", "main")
    git(repo, *update, "origin/main", at=NOW - 11.5 * 86400)
    git(repo, "rebase", "main", row["branch"], at=NOW - 11 * 86400)
    row["result_sha"] = git(repo, "rev-parse", row["branch"])
    land(repo, row["branch"], "merge", at=NOW - 10 * 86400)
    commit_file(repo, "result.txt", "rewritten\n", "owner rewrite", at=NOW - 9 * 86400)

    # Act
    [result] = finish_scan(repo, row, base)["results"]

    # Assert
    assert result["verdict"] == "kept-edited"
