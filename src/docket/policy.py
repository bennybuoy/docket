"""Deterministic effect resolution and execution-policy evaluation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

POLICY_VERSION = "docket.policy/v1"
KNOWN_EFFECT_TYPES = {
    "observe",
    "filesystem",
    "network",
    "process",
    "service",
    "credential",
    "privilege",
    "cost",
    "duration",
    "concurrency",
    "cooldown",
    "resource",
}
RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class PolicyError(Exception):
    """Raised when an effect declaration or policy is malformed."""


def canonical_hash(value: Any) -> str:
    """Return a stable SHA-256 digest for a JSON-compatible value."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _lookup(context: dict[str, Any], reference: str) -> Any:
    current: Any = context
    for part in reference.split("."):
        if not isinstance(current, dict) or part not in current:
            raise PolicyError(f"Unknown effect template reference '{reference}'")
        current = current[part]
    return current


def _resolve(value: Any, context: dict[str, Any]) -> Any:
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return _lookup(context, value[2:-1])
    if isinstance(value, dict):
        return {str(key): _resolve(child, context) for key, child in value.items()}
    if isinstance(value, list):
        return [_resolve(child, context) for child in value]
    return value


def resolve_effects(
    effects: list[dict[str, Any]],
    *,
    inputs: dict[str, Any],
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Resolve exact declared effects against validated inputs and static config."""
    if not isinstance(effects, list) or not all(isinstance(item, dict) for item in effects):
        raise PolicyError("Task effects must be a list of mappings")
    resolved = _resolve(effects, {"inputs": inputs, "config": config})
    for index, effect in enumerate(resolved):
        effect_type = effect.get("type")
        if effect_type not in KNOWN_EFFECT_TYPES:
            raise PolicyError(f"Effect {index} has unknown type '{effect_type}'")
        risk = effect.get("risk", "low")
        if risk not in RISK_ORDER:
            raise PolicyError(f"Effect {index} has unknown risk '{risk}'")
        effect["risk"] = risk
    return resolved


def _under_allowed_root(target: str, roots: list[str]) -> bool:
    try:
        candidate = Path(target).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    for root in roots:
        try:
            candidate.relative_to(Path(root).expanduser().resolve())
            return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def _constraint_reason(effect: dict[str, Any], policy: dict[str, Any]) -> str | None:
    effect_type = effect["type"]
    if effect_type in set(policy.get("deny_effect_types", [])):
        return f"effect type '{effect_type}' is denied"

    if effect_type == "network" and policy.get("allowed_network_domains") is not None:
        domain = effect.get("domain")
        if domain not in policy["allowed_network_domains"]:
            return f"network domain '{domain}' is not allowed"
    if effect_type == "filesystem" and policy.get("allowed_filesystem_roots") is not None:
        target = effect.get("target")
        if not isinstance(target, str) or not _under_allowed_root(
            target, policy["allowed_filesystem_roots"]
        ):
            return "filesystem target is outside allowed roots"
    if effect_type == "process" and policy.get("allowed_processes") is not None:
        if effect.get("executable") not in policy["allowed_processes"]:
            return f"process '{effect.get('executable')}' is not allowed"
    if effect_type == "service" and policy.get("allowed_services") is not None:
        if effect.get("service") not in policy["allowed_services"]:
            return f"service '{effect.get('service')}' is not allowed"
    if effect_type == "credential" and policy.get("allowed_credentials") is not None:
        if effect.get("name") not in policy["allowed_credentials"]:
            return f"credential '{effect.get('name')}' is not allowed"
    if effect_type == "privilege" and not policy.get("allow_privilege", False):
        return "privilege escalation is not allowed"
    if effect_type == "cost" and policy.get("max_cost") is not None:
        if float(effect.get("amount", 0)) > float(policy["max_cost"]):
            return "declared cost exceeds policy maximum"
    if effect_type == "duration" and policy.get("max_duration_seconds") is not None:
        if float(effect.get("seconds", 0)) > float(policy["max_duration_seconds"]):
            return "declared duration exceeds policy maximum"
    if effect_type == "concurrency" and policy.get("max_concurrency") is not None:
        if int(effect.get("limit", 1)) > int(policy["max_concurrency"]):
            return "declared concurrency exceeds policy maximum"
    if effect_type == "cooldown" and policy.get("min_cooldown_seconds") is not None:
        if float(effect.get("seconds", 0)) < float(policy["min_cooldown_seconds"]):
            return "declared cooldown is below policy minimum"
    if effect_type == "resource":
        resource = effect.get("resource")
        limits = policy.get("resource_limits", {})
        if resource in limits and float(effect.get("amount", 0)) > float(limits[resource]):
            return f"resource '{resource}' exceeds policy maximum"
    return None


def evaluate_policy(
    effects: list[dict[str, Any]],
    policy: dict[str, Any] | None,
) -> dict[str, Any]:
    """Evaluate effects into a deterministic allow, approval, or deny decision."""
    policy = policy or {}
    policy_version = str(policy.get("version", POLICY_VERSION))
    reasons = [
        reason
        for effect in effects
        if (reason := _constraint_reason(effect, policy)) is not None
    ]
    if reasons:
        decision = "deny"
    else:
        threshold = str(policy.get("approval_risk", "high"))
        if threshold not in RISK_ORDER:
            raise PolicyError(f"Unknown approval_risk '{threshold}'")
        approval_required = any(
            RISK_ORDER[effect.get("risk", "low")] >= RISK_ORDER[threshold]
            for effect in effects
        )
        decision = "approval_required" if approval_required else "allow"

    normalized_policy = {"version": policy_version, **policy}
    return {
        "policy_contract_version": POLICY_VERSION,
        "policy_version": policy_version,
        "policy_hash": canonical_hash(normalized_policy),
        "decision": decision,
        "reasons": reasons,
    }
