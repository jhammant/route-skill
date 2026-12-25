"""The daily roster job scans taste without making refresh depend on it,
and says when the installed skills stop matching the installed tool."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace


def load_job():
    path = Path(__file__).parents[1] / "scripts" / "roster-job.py"
    spec = importlib.util.spec_from_file_location("route_roster_job", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refresh_result():
    return SimpleNamespace(returncode=0, stdout=json.dumps({"proposal": None, "candidates": []}), stderr="")


def prepare_job(tmp_path, monkeypatch):
    job = load_job()
    monkeypatch.setattr(job, "ROUTE", "/test/route")
    monkeypatch.setattr(job, "STATE", tmp_path / "state")
    monkeypatch.setattr(job, "SEEN", tmp_path / "state" / "seen.json")
    scores = tmp_path / "scores.json"
    scores.write_text("{}")
    monkeypatch.setattr(job, "SCORES", scores)
    return job


def test_taste_scan_runs_before_roster_refresh(tmp_path, monkeypatch):
    # Arrange
    job = prepare_job(tmp_path, monkeypatch)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return refresh_result()

    monkeypatch.setattr(job.subprocess, "run", run)
    monkeypatch.setattr(job, "notify", lambda text: None)

    # Act
    result = job.main()

    # Assert
    assert result == 0
    assert calls == [["/test/route", "taste", "scan", "--json"],
                     ["/test/route", "roster", "refresh", "--json"]]


def test_scan_failure_notifies_but_does_not_stop_refresh(tmp_path, monkeypatch):
    # Arrange
    job = prepare_job(tmp_path, monkeypatch)
    calls, notices = [], []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "taste":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return refresh_result()

    monkeypatch.setattr(job.subprocess, "run", run)
    monkeypatch.setattr(job, "notify", notices.append)

    # Act
    result = job.main()

    # Assert
    assert result == 0
    assert calls[-1][1:3] == ["roster", "refresh"]
    assert notices == ["route roster: taste scan failed (exit 1) - run route taste scan"]


def test_unavailable_scan_notification_does_not_stop_refresh(tmp_path, monkeypatch):
    # Arrange: the scan fails and the notification executable is unavailable.
    job = prepare_job(tmp_path, monkeypatch)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "taste":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return refresh_result()

    monkeypatch.setattr(job.subprocess, "run", run)
    monkeypatch.setattr(job, "notify", lambda text: (_ for _ in ()).throw(FileNotFoundError("notify")))

    # Act
    result = job.main()

    # Assert
    assert result == 0
    assert calls[-1] == ["/test/route", "roster", "refresh", "--json"]


# -- installed skills that no longer match the installed tool -------------------

SKILL_FOLDERS = {"route": "skill", "auto": "skill-auto", "ultra": "skill-ultra", "ultra-progress": "skill-ultra-progress"}


def delivered(notices):
    """A notify that records the line and reports it as delivered."""
    return lambda text: notices.append(text) or True


def install(tmp_path, monkeypatch, job, url=None):
    """A checkout, a route command installed from it, and skills that are copies of the checkout's."""
    checkout = tmp_path / "checkout"
    skills = tmp_path / "claude" / "skills"
    for name, folder in SKILL_FOLDERS.items():
        for root in (checkout / folder, skills / name):
            root.mkdir(parents=True)
            (root / "SKILL.md").write_text(f"How to use /{name}.\n")
    for root in (checkout / "skill-ultra-progress", skills / "ultra-progress"):
        (root / "ultra_progress.py").write_text("print('progress')\n")
    venv = tmp_path / "venv"
    record = venv / "lib" / "python3.12" / "site-packages" / "route_skill-0.1.0.dist-info" / "direct_url.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"dir_info": {}, "url": url or checkout.as_uri()}))
    (venv / "bin").mkdir()
    (venv / "bin" / "route").write_text("#!/bin/sh\n")
    link = tmp_path / "bin" / "route"
    link.parent.mkdir()
    link.symlink_to(venv / "bin" / "route")
    monkeypatch.setattr(job, "ROUTE", str(link))
    monkeypatch.setattr(job, "SKILLS", skills)
    monkeypatch.setattr(job, "SKILLS_SEEN", tmp_path / "state" / "skills-notified.json")
    return checkout, skills


def test_matching_skills_say_nothing(tmp_path, monkeypatch):
    # Arrange
    job = prepare_job(tmp_path, monkeypatch)
    install(tmp_path, monkeypatch, job)
    notices = []
    monkeypatch.setattr(job, "notify", delivered(notices))

    # Act
    job.check_skills()

    # Assert
    assert notices == []


def test_a_changed_skill_is_reported_once_and_again_only_when_the_set_changes(tmp_path, monkeypatch):
    # Arrange: the checkout's /ultra instructions have moved on from the installed copy.
    job = prepare_job(tmp_path, monkeypatch)
    checkout, skills = install(tmp_path, monkeypatch, job)
    (checkout / "skill-ultra" / "SKILL.md").write_text("How to use /ultra, with --team.\n")
    notices = []
    monkeypatch.setattr(job, "notify", delivered(notices))

    # Act: two daily runs, then the progress script drifts too, then everything is put right.
    job.check_skills()
    job.check_skills()
    (skills / "ultra-progress" / "ultra_progress.py").write_text("print('old progress')\n")
    job.check_skills()
    for name, folder in SKILL_FOLDERS.items():
        for file in (checkout / folder).iterdir():
            (skills / name / file.name).write_bytes(file.read_bytes())
    job.check_skills()
    job.check_skills()

    # Assert
    assert notices == [
        f"route skills: /ultra no longer matches the route command (installed from {checkout}) "
        "- run scripts/switch-install.sh there",
        f"route skills: /ultra, /ultra-progress no longer match the route command (installed from {checkout}) "
        "- run scripts/switch-install.sh there"]


def test_a_skill_linked_to_the_checkout_or_not_installed_is_not_stale(tmp_path, monkeypatch):
    # Arrange: /ultra is a link into the checkout, /auto is not installed at all.
    job = prepare_job(tmp_path, monkeypatch)
    checkout, skills = install(tmp_path, monkeypatch, job)
    for file in (skills / "ultra").iterdir():
        file.unlink()
    (skills / "ultra").rmdir()
    (skills / "ultra").symlink_to(checkout / "skill-ultra")
    (skills / "auto" / "SKILL.md").unlink()
    (skills / "auto").rmdir()
    (checkout / "skill-ultra" / "SKILL.md").write_text("How to use /ultra, with --team.\n")

    # Act / Assert
    assert job.stale_skills(checkout, skills) == []


def test_an_install_with_no_checkout_is_not_compared(tmp_path, monkeypatch):
    # Arrange: installed from a git URL, with skills that would differ from any checkout.
    job = prepare_job(tmp_path, monkeypatch)
    _, skills = install(tmp_path, monkeypatch, job, url="https://example.test/route-skill.git")
    (skills / "ultra" / "SKILL.md").write_text("Something else.\n")
    notices = []
    monkeypatch.setattr(job, "notify", delivered(notices))

    # Act
    job.check_skills()

    # Assert
    assert job.installed_from(job.ROUTE) is None and notices == []


def test_the_daily_job_checks_the_skills_and_still_refreshes(tmp_path, monkeypatch):
    # Arrange
    job = prepare_job(tmp_path, monkeypatch)
    checkout, _ = install(tmp_path, monkeypatch, job)
    (checkout / "skill" / "SKILL.md").write_text("How to use /route, and route best.\n")
    calls, notices = [], []

    def run(argv, **kwargs):
        calls.append(argv[1:3])
        return refresh_result()

    monkeypatch.setattr(job.subprocess, "run", run)
    monkeypatch.setattr(job, "notify", delivered(notices))

    # Act
    result = job.main()

    # Assert
    assert result == 0 and calls == [["taste", "scan"], ["roster", "refresh"]]
    assert len(notices) == 1 and notices[0].startswith("route skills: /route no longer matches the route command")


def test_a_skill_link_that_points_nowhere_is_stale(tmp_path, monkeypatch):
    # Arrange: /ultra links to a checkout that has since been deleted.
    job = prepare_job(tmp_path, monkeypatch)
    checkout, skills = install(tmp_path, monkeypatch, job)
    for file in (skills / "ultra").iterdir():
        file.unlink()
    (skills / "ultra").rmdir()
    (skills / "ultra").symlink_to(tmp_path / "deleted-checkout" / "skill-ultra")

    # Act / Assert
    assert job.stale_skills(checkout, skills) == ["ultra"]


def test_drift_is_reported_again_until_a_notice_is_really_delivered(tmp_path, monkeypatch):
    # Arrange: the notify command fails on the first day, the second day is a dry run.
    job = prepare_job(tmp_path, monkeypatch)
    checkout, _ = install(tmp_path, monkeypatch, job)
    (checkout / "skill-ultra" / "SKILL.md").write_text("How to use /ultra, with --team.\n")
    monkeypatch.setattr(job, "NOTIFY", "/test/notify")
    sent, exits = [], [1, 0, 0]
    monkeypatch.setattr(job.subprocess, "run", lambda argv, **kw: sent.append(argv[1]) or SimpleNamespace(
        returncode=exits.pop(0)))

    # Act
    job.check_skills()
    monkeypatch.setenv("ROSTER_JOB_DRY_RUN", "1")
    job.check_skills()
    monkeypatch.delenv("ROSTER_JOB_DRY_RUN")
    job.check_skills()
    job.check_skills()

    # Assert: a failed send and a dry run leave it unreported; one delivered notice settles it.
    assert len(sent) == 2 and sent[0] == sent[1] and sent[0].startswith("route skills: /ultra no longer matches")
