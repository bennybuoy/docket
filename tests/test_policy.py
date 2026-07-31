"""Tests for deterministic effect planning and policy decisions."""

from __future__ import annotations

import pytest

from docket.policy import PolicyError, canonical_hash, evaluate_policy, resolve_effects


def test_resolve_effects_binds_validated_inputs_and_config() -> None:
    effects = [
        {
            "type": "filesystem",
            "action": "write",
            "target": "${inputs.output}",
            "risk": "high",
        },
        {
            "type": "network",
            "action": "connect",
            "domain": "${config.domain}",
        },
    ]

    assert resolve_effects(
        effects,
        inputs={"output": "/safe/archive"},
        config={"domain": "backup.example"},
    ) == [
        {
            "type": "filesystem",
            "action": "write",
            "target": "/safe/archive",
            "risk": "high",
        },
        {
            "type": "network",
            "action": "connect",
            "domain": "backup.example",
            "risk": "low",
        },
    ]


def test_unknown_effect_or_template_fails_closed() -> None:
    with pytest.raises(PolicyError, match="Unknown effect template"):
        resolve_effects(
            [{"type": "network", "domain": "${inputs.missing}"}],
            inputs={},
            config={},
        )
    with pytest.raises(PolicyError, match="unknown type"):
        resolve_effects([{"type": "magic"}], inputs={}, config={})


def test_policy_denies_constraint_violation_before_approval() -> None:
    decision = evaluate_policy(
        [{"type": "network", "domain": "blocked.example", "risk": "critical"}],
        {"version": "site-v2", "allowed_network_domains": ["allowed.example"]},
    )

    assert decision["decision"] == "deny"
    assert decision["policy_version"] == "site-v2"
    assert "not allowed" in decision["reasons"][0]


def test_high_risk_requires_approval_and_low_risk_is_allowed() -> None:
    assert evaluate_policy(
        [{"type": "filesystem", "target": "/safe/file", "risk": "high"}],
        {"approval_risk": "high"},
    )["decision"] == "approval_required"
    assert evaluate_policy(
        [{"type": "observe", "resource": "health", "risk": "low"}],
        {"approval_risk": "high"},
    )["decision"] == "allow"


def test_canonical_hash_is_order_independent_for_mappings() -> None:
    assert canonical_hash({"a": 1, "b": 2}) == canonical_hash({"b": 2, "a": 1})
