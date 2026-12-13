"""A pin beats inference, but cannot send protected work to another provider."""

import pytest

from route import cli
from route.eligibility import gate
from route.stats import Stats
from route.storage import config_dir, state_dir


@pytest.mark.parametrize("flag", ["--private", "--sensitive", "--needs-context"])
def test_unsafe_pin_stops_before_classification_dispatch_or_recording(flag, monkeypatch, capsys):
    # Arrange
    monkeypatch.setenv("ROUTE_JEV", "1")
    monkeypatch.setattr(cli.jevclass, "classify", lambda *_: pytest.fail("sent task to Jev"))
    monkeypatch.setattr(cli, "_dispatch", lambda *a, **kw: pytest.fail("dispatched a refused task"))

    # Act
    code = cli.main_auto(["--host", "claude", "--no-quota", flag, "--pool", "codex", "implement a parser"])

    # Assert
    out, err = capsys.readouterr()
    assert code == 2 and not out
    assert len(err.splitlines()) == 1
    assert all(word in err for word in ("codex", flag, "host", "local", "drop"))
    assert not state_dir().exists()


def test_configured_path_beats_a_pin_even_when_the_regex_also_matches(capsys):
    # Arrange
    config_dir().mkdir()
    (config_dir() / "sensitive.toml").write_text('paths = ["/client/*"]\n')

    # Act
    code = cli.main(["--host", "codex", "--no-quota", "--plan-only", "--pool", "claude",
                     "Review /client/acme/.env containing API_KEY=fake-example-1234"])

    # Assert
    err = capsys.readouterr().err
    assert code == 2 and "claude" in err and "--sensitive" in err
    assert "/client" not in err and not state_dir().exists()


def test_gate_refuses_sensitive_pin_with_planning_error(pools):
    # Arrange
    task = "Implement a parser"
    # Act
    with pytest.raises(cli.PlanningError) as error:
        gate(task, "coding:implement", pools, pool_pin="kimi", sensitive=True)
    # Assert
    assert error.value.exit_code == 2


@pytest.mark.parametrize("task,quota,marker,warning", [
    ("Implement a parser for sk-fake-example-key-1234", {}, "pin-over-private-cue", "private"),
    ("Implement a parser", {"codex": "critical"}, "pin-at-critical", "critical"),
    ("Implement a parser", {"arm:codex": "critical"}, "pin-at-critical", "critical"),
])
def test_warned_pin_dispatches_and_records_why(task, quota, marker, warning, monkeypatch, capsys):
    # Arrange
    calls = []
    monkeypatch.setattr(cli, "fetch_quota", lambda: quota)
    monkeypatch.setattr(cli, "fetch_usage", lambda: {})
    monkeypatch.setattr(cli, "_dispatch", lambda *a, **kw: calls.append(kw["target"]) or 0)
    monkeypatch.setenv("ROUTE_JEV", "1")
    monkeypatch.setattr(cli.jevclass, "classify", lambda *_: pytest.fail("sent private cue to Jev"))
    flags = ["--shape", "coding:implement", "--tier", "hard"] if quota else []

    # Act
    code = cli.main_auto(["--host", "claude", "--pool", "codex", *flags, task])

    # Assert
    assert code == 0 and calls == ["codex"]
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "warning" in err and "codex" in err and warning in err
    [decision] = Stats().decisions()
    assert decision["why"] == f"veto:user-pin+{marker}"
    assert decision["impression_recorded"]


@pytest.mark.parametrize("pin", ["codex", "local-agent"])
def test_host_and_local_pins_are_unchanged(pin, capsys):
    # Arrange
    flags = ["--host", "codex", "--pool", pin, "--private", "--sensitive", "--needs-context"]
    # Act
    code = cli.main(["--no-quota", "--plan-only", *flags, "Review customer data"])
    # Assert
    assert code == 0 and not capsys.readouterr().err
    [decision] = Stats().decisions()
    assert (decision["chosen"], decision["why"]) == (pin, "veto:user-pin")


@pytest.mark.parametrize("flags,task", [
    ([], "Implement a parser without customer data"),
    (["--open"], "As discussed in this chat, use sk-fake-example-key-1234"),
])
def test_remote_pin_is_quiet_for_topics_and_overridden_credentials(flags, task, capsys):
    # Arrange
    args = ["--host", "claude", "--pool", "codex", "--no-quota", "--plan-only"]
    # Act
    code = cli.main([*args, *flags, task])
    # Assert
    assert code == 0 and not capsys.readouterr().err
    [decision] = Stats().decisions()
    assert decision["why"] == "veto:user-pin"
