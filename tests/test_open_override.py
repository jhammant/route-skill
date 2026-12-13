"""Tasks are open by default. Only a credential match needs an --open override.

Explicit privacy signals still win. All dispatch and Jev calls are stubbed.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from route.cli import main_auto
from route.storage import config_dir

ARGS = ["--no-llm", "--no-quota", "--shape", "coding:implement", "--tier", "hard"]
FALSE_POSITIVE = 'Document the example password = "fake-example-1234"'


def _stub_dispatch(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("route.cli.subprocess.run", fake_run)
    monkeypatch.setattr("route.cli.fetch_quota", lambda *a, **k: {})
    return calls


def _plan(out: str) -> dict:
    start = out.index("{")
    return json.loads(out[start:out.index("\n}\n", start) + 2])


@pytest.mark.parametrize("topic", [
    "customer data", "medical records", ".env", "private data", "personal data", "PII", "financial records",
])
def test_topic_alone_allows_remote_routing_jev_and_network(topic, router, monkeypatch, capsys):
    # Arrange: deterministic selection, no pool pin or --open override.
    task = f"Implement a parser for {topic}"
    monkeypatch.setattr("route.cli._build_router", lambda: router)
    monkeypatch.setenv("ROUTE_JEV", "1")
    sent = []
    monkeypatch.setattr("route.cli.jevclass.classify", sent.append)

    # Act
    code = main_auto(["--host", "claude", "--no-quota", "--tier", "hard", "--plan-only", "--allow-network", task])
    out, err = capsys.readouterr()

    # Assert
    assert code == 0 and not err
    plan = _plan(out)
    assert plan["chosen"] == "codex" and "veto" not in plan
    assert plan["data_class"] == "open" and "removed_by_sensitivity" not in plan
    assert plan["cues"] == ["private-topic"]
    assert plan["allow_network"] and sent == [task]


@pytest.mark.parametrize("credential", ["sk-fake-example-key-1234", 'password = "fake-example-1234"'])
def test_pasted_credential_removes_remote_arms_and_skips_jev(credential, monkeypatch, capsys):
    # Arrange
    task = f"Implement a parser for .env containing {credential}"
    monkeypatch.setenv("ROUTE_JEV", "1")
    monkeypatch.setattr("route.cli.jevclass.classify", lambda *_: pytest.fail("sent a credential to Jev"))

    # Act
    code = main_auto(["--host", "claude", "--no-quota", "--tier", "hard", "--plan-only", task])
    plan = _plan(capsys.readouterr().out)

    # Assert
    assert code == 0 and plan["data_class"] == "sensitive"
    assert plan["chosen"] == "local-agent"
    assert set(plan["eligible"]) == {"claude", "local-agent"}


def test_private_flag_keeps_topic_on_host(capsys):
    # Arrange
    task = "Implement a parser for customer data"

    # Act
    code = main_auto([*ARGS, "--host", "codex", "--plan-only", "--private", task])
    plan = _plan(capsys.readouterr().out)

    # Assert
    assert code == 0 and plan["veto"]["name"] == "private-data"
    assert plan["chosen"] == "codex" and plan["eligible"] == ["codex"]


def test_safety_net_still_blocks_network_without_open(monkeypatch, capsys):
    # Arrange
    calls = _stub_dispatch(monkeypatch)

    # Act
    code = main_auto([*ARGS, "--pool", "codex", "--allow-network", FALSE_POSITIVE])

    # Assert
    assert code == 2
    assert calls == []
    assert "cannot be combined with a sensitive task" in capsys.readouterr().err


def test_open_overrides_the_safety_net_and_records_it(monkeypatch, capsys):
    # Arrange
    calls = _stub_dispatch(monkeypatch)

    # Act
    code = main_auto([*ARGS, "--pool", "codex", "--allow-network", "--open", FALSE_POSITIVE])
    plan = _plan(capsys.readouterr().out)

    # Assert
    assert code == 0
    assert calls and calls[0][:4] == ["codex", "exec", "-c", "sandbox_workspace_write.network_access=true"]
    assert plan["data_class"] == "open"
    assert plan["data_class_override"] == {"flag": "--open", "content_safety_net_matched": True}


def test_open_clears_the_private_data_veto_when_not_pinned(monkeypatch, capsys):
    _stub_dispatch(monkeypatch)
    assert main_auto([*ARGS, "--plan-only", "--open", FALSE_POSITIVE]) == 0
    plan = _plan(capsys.readouterr().out)
    assert (plan.get("veto") or {}).get("name") != "private-data"


def test_open_on_a_clean_task_is_recorded_without_a_match(monkeypatch, capsys):
    _stub_dispatch(monkeypatch)
    assert main_auto([*ARGS, "--pool", "codex", "--plan-only", "--open", "use no customer data"]) == 0
    override = _plan(capsys.readouterr().out)["data_class_override"]
    assert override == {"flag": "--open", "content_safety_net_matched": False}


def test_open_contradicting_an_explicit_flag_fails_loudly(monkeypatch, capsys):
    calls = _stub_dispatch(monkeypatch)
    assert main_auto([*ARGS, "--open", "--sensitive", "anything"]) == 2
    assert main_auto([*ARGS, "--open", "--private", "anything"]) == 2
    assert calls == []
    assert "contradicts --sensitive/--private" in capsys.readouterr().err


def test_open_never_overrides_a_sensitive_toml_path(monkeypatch, capsys, tmp_path):
    # Arrange: the user's own config marks a path sensitive
    secret = tmp_path / "clients"
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "sensitive.toml").write_text(f'paths = ["{secret}"]\n')
    calls = _stub_dispatch(monkeypatch)

    # Act
    code = main_auto([*ARGS, "--pool", "codex", "--open", f"refactor {secret}/acme/report.py"])

    # Assert
    assert code == 2
    assert calls == []
    assert "cannot override a path listed in sensitive.toml" in capsys.readouterr().err
