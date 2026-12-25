"""scripts/switch-install.sh, run against a throwaway home folder with a stand-in pipx."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "switch-install.sh"
TARGETS = {"skills/route": "skill", "skills/auto": "skill-auto", "skills/ultra": "skill-ultra",
           "skills/ultra-progress": "skill-ultra-progress"}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A home whose route command and skills come from an older checkout; /auto was never linked."""
    home = Path(os.environ["HOME"])
    old = tmp_path / "old-checkout"
    for folder in TARGETS.values():
        (old / folder).mkdir(parents=True)
    (old / "skill-ultra-progress" / "ultra_progress.py").write_text("print('old')\n")
    skills = home / ".claude" / "skills"
    skills.mkdir(parents=True, exist_ok=True)
    for name in ("route", "ultra", "ultra-progress"):
        (skills / name).symlink_to(old / TARGETS[f"skills/{name}"])
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "ultra-progress").symlink_to(old / "skill-ultra-progress" / "ultra_progress.py")
    venv = tmp_path / "venv"
    recorded = venv / "lib" / "python3.12" / "site-packages" / "route_skill-0.1.0.dist-info" / "direct_url.json"
    recorded.parent.mkdir(parents=True)
    recorded.write_text(json.dumps({"dir_info": {}, "url": old.as_uri()}))
    (venv / "bin").mkdir()
    (venv / "bin" / "route").write_text("#!/bin/sh\n")
    (local_bin / "route").symlink_to(venv / "bin" / "route")
    # pipx writes down what it was asked to do, and records the new source as pip would.
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "pipx").write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/pipx.log"\n'
                                f'[ -e "{tmp_path}/pipx.broken" ] && exit 1\n'
                                f'printf \'{{"dir_info": {{}}, "url": "file://%s"}}\' "$3" > "{recorded}"\n')
    (tools / "pipx").chmod(0o700)
    # ln is the real one, except that the third link fails while ln.broken is there.
    (tools / "ln").write_text(f'#!/bin/sh\nif [ -e "{tmp_path}/ln.broken" ]; then\n'
                              f'  n=$(($(cat "{tmp_path}/ln.count" 2>/dev/null || echo 0) + 1))\n'
                              f'  echo "$n" > "{tmp_path}/ln.count"\n  [ "$n" -ne 3 ] || exit 1\nfi\n'
                              'exec /bin/ln "$@"\n')
    (tools / "ln").chmod(0o700)
    monkeypatch.setenv("PATH", str(tools), prepend=os.pathsep)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return {"home": home, "old": old, "skills": skills, "bin": local_bin, "pipx_log": tmp_path / "pipx.log",
            "pipx_broken": tmp_path / "pipx.broken", "ln_broken": tmp_path / "ln.broken",
            "recorded": recorded}


def switch(*args):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def links(machine):
    paths = [*(machine["skills"] / name for name in ("route", "auto", "ultra", "ultra-progress")),
             machine["bin"] / "ultra-progress"]
    return {str(path.relative_to(machine["home"])): os.readlink(path) if path.is_symlink() else None for path in paths}


def pipx_calls(machine):
    return machine["pipx_log"].read_text().splitlines() if machine["pipx_log"].exists() else []


def test_dry_run_lists_every_link_it_would_change_and_changes_nothing(machine):
    # Arrange
    before = links(machine)

    # Act
    done = switch("--dry-run")

    # Assert
    assert done.returncode == 0, done.stderr
    for name, folder in TARGETS.items():
        was = before[f".claude/{name}"] or "nothing"
        assert f"link: {machine['home']}/.claude/{name} -> {REPO}/{folder} (now: {was})" in done.stdout
    assert (f"link: {machine['bin']}/ultra-progress -> {REPO}/skill-ultra-progress/ultra_progress.py "
            f"(now: {machine['old']}/skill-ultra-progress/ultra_progress.py)") in done.stdout
    assert f"would run: pipx install --force {REPO}" in done.stdout
    assert f"(now: {machine['old']})" in done.stdout and "nothing was changed" in done.stdout
    assert links(machine) == before and pipx_calls(machine) == []
    assert not (Path(os.environ["ROUTE_STATE_DIR"]) / "switch-install.undo").exists()


def test_switch_points_everything_here_and_undo_puts_it_back(machine):
    # Arrange
    before = links(machine)

    # Act
    done = switch()
    after = links(machine)
    undone = switch("--undo")

    # Assert: five links and the route command moved, then all of it went back.
    assert done.returncode == 0, done.stderr
    assert after == {**{f".claude/{name}": f"{REPO}/{folder}" for name, folder in TARGETS.items()},
                     ".local/bin/ultra-progress": f"{REPO}/skill-ultra-progress/ultra_progress.py"}
    assert undone.returncode == 0, undone.stderr
    assert links(machine) == before and before[".claude/skills/auto"] is None
    assert pipx_calls(machine) == [f"install --force {REPO}", f"install --force {machine['old']}"]
    assert switch("--undo").returncode == 1


def test_running_it_twice_keeps_the_first_record_to_undo(machine):
    # Arrange
    before = links(machine)
    switch()

    # Act
    again = switch()
    switch("--undo")

    # Assert
    assert again.returncode == 0 and "unchanged:" in again.stdout
    assert links(machine) == before


def test_refuses_while_an_ultra_run_is_going_unless_forced(machine):
    # Arrange: an unfinished run whose route process (this test) is alive, and a finished one.
    runs = Path(os.environ["ROUTE_STATE_DIR"]) / "ultra"
    for name, state in (("build-it-20260101000000", "fixing"), ("older-20250101000000", "done")):
        (runs / name).mkdir(parents=True)
        (runs / name / "progress.json").write_text(json.dumps({"state": state, "pid": os.getpid()}))
    before = links(machine)

    # Act
    refused = switch()
    forced = switch("--force")

    # Assert
    assert refused.returncode == 1 and "build-it-20260101000000" in refused.stderr
    assert "older-20250101000000" not in refused.stderr
    assert forced.returncode == 0 and links(machine) != before
    assert pipx_calls(machine) == [f"install --force {REPO}"]


def test_a_skill_that_is_a_real_folder_stops_the_switch_before_anything_changes(machine):
    # Arrange
    (machine["skills"] / "auto").mkdir()
    (machine["skills"] / "auto" / "SKILL.md").write_text("Hand-written.\n")
    before = links(machine)

    # Act
    done = switch()

    # Assert
    assert done.returncode == 1 and "not a link" in done.stderr
    assert links(machine) == before and pipx_calls(machine) == []
    assert (machine["skills"] / "auto" / "SKILL.md").read_text() == "Hand-written.\n"


def test_a_failed_pipx_install_puts_the_links_back_and_leaves_nothing_to_undo(machine):
    # Arrange
    before = links(machine)
    machine["pipx_broken"].write_text("")

    # Act: two attempts fail, then an undo is asked for.
    first, second = switch(), switch()
    after_failures = links(machine)
    undone = switch("--undo")

    # Assert: the skills still match the route command that is installed, and no record claims otherwise.
    assert first.returncode == 1 and second.returncode == 1 and "putting the links back" in first.stderr
    assert f"pipx install --force {machine['old']}" in first.stderr
    assert after_failures == before
    assert undone.returncode == 1 and "nothing to undo" in undone.stderr and links(machine) == before


def test_a_failed_second_switch_keeps_the_record_of_the_first(machine):
    # Arrange: one switch that worked, then the same switch from a machine whose pipx is broken,
    # with one link changed by hand in between.
    before = links(machine)
    assert switch().returncode == 0
    (machine["skills"] / "auto").unlink()
    machine["pipx_broken"].write_text("")

    # Act
    failed = switch()
    machine["pipx_broken"].unlink()
    undone = switch("--undo")

    # Assert: undo still goes back to what was there before the first switch.
    assert failed.returncode == 1 and undone.returncode == 0, undone.stderr
    assert links(machine) == before


def test_undo_also_refuses_while_an_ultra_run_is_going(machine):
    # Arrange
    before = links(machine)
    assert switch().returncode == 0
    switched = links(machine)
    run = Path(os.environ["ROUTE_STATE_DIR"]) / "ultra" / "build-it-20260101000000"
    run.mkdir(parents=True)
    (run / "progress.json").write_text(json.dumps({"state": "fixing", "pid": os.getpid()}))

    # Act
    refused = switch("--undo")
    still = links(machine)
    forced = switch("--undo", "--force")

    # Assert
    assert refused.returncode == 1 and "build-it-20260101000000" in refused.stderr and still == switched
    assert forced.returncode == 0 and links(machine) == before


def test_a_link_that_cannot_be_made_puts_the_earlier_ones_back(machine):
    # Arrange: the third link fails once.
    before = links(machine)
    machine["ln_broken"].write_text("")

    # Act: a switch that fails part of the way, one that works, then an undo.
    failed = switch()
    after_failure, pipx_after_failure = links(machine), pipx_calls(machine)
    machine["ln_broken"].unlink()
    retried = switch()
    undone = switch("--undo")

    # Assert: nothing is left half switched, so the undo still goes back to the very start.
    assert failed.returncode == 1 and "putting the links back" in failed.stderr
    assert after_failure == before and pipx_after_failure == []
    assert retried.returncode == 0 and undone.returncode == 0, undone.stderr
    assert links(machine) == before


def test_undo_moves_no_link_when_pipx_fails(machine):
    # Arrange
    before = links(machine)
    assert switch().returncode == 0
    switched = links(machine)
    machine["pipx_broken"].write_text("")

    # Act
    failed = switch("--undo")
    after_failure = links(machine)
    machine["pipx_broken"].unlink()
    undone = switch("--undo")

    # Assert: the skills still match the command that is installed, and a second undo finishes the job.
    assert failed.returncode == 1 and "links were left as they are" in failed.stderr
    assert after_failure == switched
    assert undone.returncode == 0 and links(machine) == before


def test_undo_that_cannot_restore_a_link_says_so_and_can_be_run_again(machine):
    # Arrange: after the switch, somebody put a real folder where a skill link was.
    before = links(machine)
    assert switch().returncode == 0
    link = machine["skills"] / "route"
    link.unlink()
    link.mkdir()

    # Act: the first undo cannot restore that one; the second runs once the folder is moved away.
    partial = switch("--undo")
    folder_kept = link.is_dir() and not link.is_symlink()
    link.rename(machine["home"] / "moved-away")
    finished = switch("--undo")

    # Assert
    assert partial.returncode == 1 and "no longer a link" in partial.stderr and "--undo again" in partial.stderr
    assert folder_kept
    assert finished.returncode == 0 and links(machine) == before
    assert switch("--undo").returncode == 1


def test_undo_does_not_claim_a_route_command_it_cannot_put_back(machine):
    # Arrange: route was installed from an index before the switch, so there is no folder to go back to.
    machine["recorded"].unlink()
    before = links(machine)
    assert switch().returncode == 0
    switched = links(machine)

    # Act: undo, then undo again once the owner has reinstalled route from where it came.
    refused = switch("--undo")
    after_refusal = links(machine)
    machine["recorded"].unlink()
    finished = switch("--undo")

    # Assert: no link moves while the command is still the new one, so the two keep matching.
    assert refused.returncode == 1 and "route command: unchanged" not in refused.stdout
    assert str(REPO) in refused.stderr and after_refusal == switched
    assert finished.returncode == 0 and links(machine) == before
