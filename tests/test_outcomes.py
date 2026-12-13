"""SPEC test 5: escalation — one hop only; the arm left behind goes negative."""

from __future__ import annotations

from route.outcomes import escalate, record_outcome
from route.router import cell_name


def test_escalate_picks_next_stronger_eligible_arm(router, pools):
    nxt = escalate(router, "coding:implement", "moderate", "codex",
                   ["claude", "codex", "kimi"], pools)
    assert nxt == "claude"  # strength 3 -> 4


def test_escalate_skips_ineligible_stronger_arms(router, pools):
    nxt = escalate(router, "coding:implement", "moderate", "local-agent",
                   ["local-agent", "kimi"], pools)
    assert nxt == "kimi"  # codex and claude are stronger but not eligible


def test_escalation_is_capped_at_one_hop(router, pools):
    first = escalate(router, "coding:implement", "moderate", "kimi",
                     ["claude", "codex", "kimi"], pools)
    assert first == "codex"
    second = escalate(router, "coding:implement", "moderate", "codex",
                      ["claude", "codex", "kimi"], pools, already_escalated=True)
    assert second is None


def test_no_stronger_arm_means_no_escalation(router, pools):
    assert escalate(router, "coding:implement", "moderate", "claude",
                    ["claude", "codex"], pools) is None


def test_escalated_from_arm_receives_a_negative_outcome(router, pools, storage):
    shape, tier = "coding:implement", "moderate"
    router.select(shape, tier, ["claude", "codex"], record_impression=False)
    key = f"{cell_name(shape, tier)}:impression"
    before = storage.counts(key)[router.key("codex")]
    accepted_before = storage.counts(f"{cell_name(shape, tier)}:accepted")[router.key("codex")]

    escalate(router, shape, tier, "codex", ["claude", "codex"], pools)

    after = storage.counts(key)[router.key("codex")]
    accepted_after = storage.counts(f"{cell_name(shape, tier)}:accepted")[router.key("codex")]
    assert after == before + 1          # one more impression...
    assert accepted_after == accepted_before  # ...with no reward = negative


def test_host_acceptance_does_not_invent_verification(router, storage):
    # Arrange
    shape, tier = "coding:debug", "simple"
    cell, key = cell_name(shape, tier), router.key("claude")

    # Act
    record_outcome(router, shape, tier, "claude", "accepted")

    # Assert
    assert router.observed_counts(shape, tier) == {"claude": (0.5, 0)}
    assert storage.counts(f"{cell}:verified") == {}
    assert storage.counts(f"{cell}:completed")[key] == 1

    record_outcome(router, shape, tier, "claude", "verified")
    record_outcome(router, shape, tier, "claude", "failed")
    assert storage.counts(f"{cell}:verified")[key] == 1
    assert storage.counts(f"{cell}:completed")[key] == 2
    assert router.observed_counts(shape, tier) == {"claude": (1.5, 1)}
