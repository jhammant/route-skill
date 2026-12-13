"""The daily roster job scans taste without making refresh depend on it."""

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
