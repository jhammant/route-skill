"""Shared fixtures. Deterministic: no network, no real dispatch, no money.

Every test runs with ROUTE_STATE_DIR / ROUTE_CONFIG_DIR pointed at a tmp
dir, so nothing here ever touches the developer's real counts or config.
"""

from __future__ import annotations

import os

import pytest

from route.pools import load_pools
from route.router import Router, load_priors
from route.storage import JsonStorage


class MeanRNG:
    """Deterministic Thompson sampling: sample = Beta mean.

    banditry only calls ``betavariate`` under algorithm="thompson"; returning
    the mean makes selection deterministic — the arm with the best posterior
    mean always wins, ties broken by pool order.
    """

    def betavariate(self, alpha: float, beta: float) -> float:
        return alpha / (alpha + beta)

    def random(self) -> float:  # epsilon-greedy paths only; unused
        return 1.0

    def choice(self, seq):
        return seq[0]


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ROUTE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ROUTE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("MODELCHECK_STATE", str(tmp_path / "modelcheck"))
    # The codex arm reads its model from $CODEX_HOME/config.toml; never the
    # developer's real one.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    home = tmp_path / "provider-home"
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude").mkdir(parents=True)
    (home / ".claude/settings.json").write_text('{"model":"opus"}')
    (home / ".kimi-code").mkdir()
    (home / ".kimi-code/config.toml").write_text('default_model = "kimi-k2"')
    # Even a subprocess without an explicit quota fixture must stay offline.
    binary_dir = home / "bin"
    binary_dir.mkdir()
    probe = binary_dir / "quotamax"
    probe.write_text("#!/bin/sh\nexit 1\n")
    probe.chmod(0o700)
    monkeypatch.setenv("PATH", str(binary_dir), prepend=os.pathsep)
    monkeypatch.setattr("route.eligibility.DEEPSEEK_SKILL", str(binary_dir / "deepseek"))
    # Usage caps are read from claude-swarm's own record too; never the developer's real one.
    monkeypatch.setenv("CLAUDE_SWARM_STATE", str(tmp_path / "claude-swarm-state"))
    monkeypatch.setenv("CLAUDE_SWARM_CONFIG", str(tmp_path / "claude-swarm-config" / "accounts.json"))
    # A claude-work session (or a route worker) running the suite must not change
    # how the host arm is gated; the tests that cover those modes set them explicitly.
    monkeypatch.delenv("CLAUDE_WORK_ACCOUNT", raising=False)
    monkeypatch.delenv("ROUTE_WORKER", raising=False)
    # The Jev classifier calls an outside service: off in every test unless the test turns it on
    # and hands in a stand-in.
    monkeypatch.delenv("ROUTE_JEV", raising=False)
    monkeypatch.delenv("ROUTE_JEV_CMD", raising=False)
    # Default: every subcommand an arm requires is present. Tests of the
    # missing-subcommand path override this.
    monkeypatch.setattr("route.eligibility.subcommand_available", lambda spec: True)
    return tmp_path


@pytest.fixture
def pools():
    return load_pools()  # defaults — config dir is empty under isolated_env


@pytest.fixture
def priors():
    return load_priors()


@pytest.fixture
def storage(tmp_path):
    return JsonStorage(tmp_path / "bandits.json")


@pytest.fixture
def router(storage, priors):
    return Router(storage=storage, priors=priors, rng=MeanRNG())
