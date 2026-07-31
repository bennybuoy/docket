"""Scoped, signed approvals for delegated agent approvers."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from docket.policy import RISK_ORDER, PolicyError, canonical_hash, evaluate_policy

APPROVAL_CONTRACT_VERSION = "docket.approval/v1"
SIGNATURE_ALGORITHM = "hmac-sha256"


class ApprovalError(Exception):
    """Raised when a delegated approval is unauthorized or invalid."""


def _approval_config(config: dict[str, Any]) -> dict[str, Any]:
    value = config.get("approvals", {})
    return value if isinstance(value, dict) else {}


def _scope(config: dict[str, Any], approver_id: str) -> dict[str, Any]:
    approvers = _approval_config(config).get("approvers", {})
    scope = approvers.get(approver_id) if isinstance(approvers, dict) else None
    if not isinstance(scope, dict):
        raise ApprovalError(f"Approver '{approver_id}' is not configured")
    return scope


def _signing_key(scope: dict[str, Any]) -> bytes:
    env_name = scope.get("signing_key_env")
    if not isinstance(env_name, str) or not env_name:
        raise ApprovalError("Approver signing_key_env is not configured")
    value = os.environ.get(env_name)
    if value is None:
        raise ApprovalError(f"Approver signing key environment variable '{env_name}' is not set")
    key = value.encode("utf-8")
    if len(key) < 32:
        raise ApprovalError("Approver signing key must be at least 32 bytes")
    return key


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _binding(preview: dict[str, Any]) -> dict[str, Any]:
    return {
        "preview_id": preview["preview_id"],
        "task_name": preview["task_name"],
        "task_version": preview["task_version"],
        "contract_version": preview["contract_version"],
        "policy_hash": preview["policy_hash"],
        "input_hash": preview["input_hash"],
        "config_hash": preview["config_hash"],
        "effects_hash": canonical_hash(preview["effects"]),
        "created_at": preview["created_at"],
        "preview_expires_at": preview["expires_at"],
    }


def _scope_policy(scope: dict[str, Any]) -> dict[str, Any]:
    allowed_types = set(scope["allowed_effect_types"])
    policy: dict[str, Any] = {
        "version": "delegated-approver-scope",
        "deny_effect_types": sorted(
            {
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
            - allowed_types
        ),
        "approval_risk": "critical",
        "allow_privilege": bool(scope.get("allow_privilege", False)),
    }
    for key in (
        "allowed_network_domains",
        "allowed_filesystem_roots",
        "allowed_processes",
        "allowed_services",
        "allowed_credentials",
        "max_cost",
        "max_duration_seconds",
        "max_concurrency",
        "min_cooldown_seconds",
        "resource_limits",
    ):
        if key in scope:
            policy[key] = scope[key]
    return policy


def authorize_scope(
    preview: dict[str, Any],
    *,
    config: dict[str, Any],
    approver_id: str,
) -> dict[str, Any]:
    """Validate requester separation and every exact preview effect."""
    approvals = _approval_config(config)
    scope = _scope(config, approver_id)
    requester = preview.get("requester") or {}
    if not isinstance(requester, dict):
        raise ApprovalError("Preview requester binding is invalid")
    requester_id = str(requester.get("caller_id", "unknown")).strip()
    require_requester = approvals.get("require_requester_principal", True)
    if require_requester and (
        requester_id in {"", "unknown", "mcp:anonymous"}
        or requester.get("identity_bound") is not True
    ):
        raise ApprovalError("Delegated approval requires a server-bound requester principal")
    if approvals.get("require_distinct_principal", True) and requester_id == approver_id:
        raise ApprovalError("Requester and approver principals must be different")

    tasks = scope["tasks"]
    if "*" not in tasks and preview["task_name"] not in tasks:
        raise ApprovalError(
            f"Approver '{approver_id}' cannot approve task '{preview['task_name']}'"
        )

    max_risk = scope["max_risk"]
    effects = preview.get("effects")
    if not isinstance(effects, list) or not all(isinstance(effect, dict) for effect in effects):
        raise ApprovalError("Preview effects are invalid")
    risks = [effect.get("risk", "low") for effect in effects]
    if any(not isinstance(risk, str) or risk not in RISK_ORDER for risk in risks):
        raise ApprovalError("Preview contains an invalid risk level")
    excessive = [risk for risk in risks if RISK_ORDER[risk] > RISK_ORDER[max_risk]]
    if excessive:
        raise ApprovalError(f"Preview risk exceeds approver maximum '{max_risk}'")

    try:
        decision = evaluate_policy(effects, _scope_policy(scope))
    except (PolicyError, TypeError, ValueError) as exc:
        raise ApprovalError("Preview effects are invalid for delegated approval") from exc
    if decision["decision"] == "deny":
        raise ApprovalError("Preview is outside approver scope: " + "; ".join(decision["reasons"]))
    return {
        "scope_hash": canonical_hash({"approver_id": approver_id, "scope": scope}),
        "requester_id": requester_id,
    }


def create_agent_approval(
    preview: dict[str, Any],
    *,
    config: dict[str, Any],
    approver_id: str,
    reason: str,
) -> dict[str, Any]:
    """Create an HMAC-authenticated approval bound to one exact preview."""
    if not isinstance(approver_id, str) or not approver_id.strip():
        raise ApprovalError("approver_id must be non-empty")
    if not isinstance(reason, str) or not reason.strip():
        raise ApprovalError("Delegated approvals require a non-empty reason")
    authorization = authorize_scope(preview, config=config, approver_id=approver_id)
    scope = _scope(config, approver_id)
    now = datetime.now(timezone.utc)
    try:
        preview_expiry = datetime.fromisoformat(preview["expires_at"])
    except (TypeError, ValueError) as exc:
        raise ApprovalError("Preview expiry is invalid") from exc
    if preview_expiry.tzinfo is None:
        raise ApprovalError("Preview expiry must include a timezone")
    ttl = float(scope.get("approval_ttl_seconds", 300))
    approval_expiry = min(preview_expiry, now + timedelta(seconds=ttl))
    payload = {
        "approval_contract_version": APPROVAL_CONTRACT_VERSION,
        "approval_kind": "agent",
        "approver_id": approver_id,
        "requester": preview.get("requester") or {},
        "reason": reason.strip(),
        "approved_at": now.isoformat(),
        "expires_at": approval_expiry.isoformat(),
        "scope_hash": authorization["scope_hash"],
        "binding": _binding(preview),
    }
    signature = hmac.new(_signing_key(scope), _canonical_bytes(payload), hashlib.sha256).hexdigest()
    return {
        "payload": payload,
        "signature": signature,
        "signature_algorithm": SIGNATURE_ALGORITHM,
    }


def verify_agent_approval(preview: dict[str, Any], *, config: dict[str, Any]) -> None:
    """Fail closed unless a stored delegated approval is current and authentic."""
    approver_id = str(preview.get("approved_by") or "")
    payload = preview.get("approval_payload")
    if not isinstance(payload, dict):
        raise ApprovalError("Delegated approval payload is missing")
    if preview.get("approval_contract_version") != APPROVAL_CONTRACT_VERSION:
        raise ApprovalError("Delegated approval contract version is invalid")
    if preview.get("approval_signature_algorithm") != SIGNATURE_ALGORITHM:
        raise ApprovalError("Delegated approval signature algorithm is invalid")

    authorization = authorize_scope(preview, config=config, approver_id=approver_id)
    if preview.get("approval_scope_hash") != authorization["scope_hash"]:
        raise ApprovalError("Delegated approval scope has changed")
    expected = {
        "approval_contract_version": APPROVAL_CONTRACT_VERSION,
        "approval_kind": "agent",
        "approver_id": approver_id,
        "requester": preview.get("requester") or {},
        "reason": preview.get("approval_reason"),
        "approved_at": preview.get("approved_at"),
        "expires_at": preview.get("approval_expires_at"),
        "scope_hash": authorization["scope_hash"],
        "binding": _binding(preview),
    }
    if payload != expected:
        raise ApprovalError("Delegated approval binding or scope has changed")
    try:
        expires_at = datetime.fromisoformat(str(payload["expires_at"]))
    except ValueError as exc:
        raise ApprovalError("Delegated approval expiry is invalid") from exc
    if expires_at.tzinfo is None:
        raise ApprovalError("Delegated approval expiry must include a timezone")
    if expires_at <= datetime.now(timezone.utc):
        raise ApprovalError("Delegated approval has expired")
    actual = str(preview.get("approval_signature") or "")
    expected_signature = hmac.new(
        _signing_key(_scope(config, approver_id)),
        _canonical_bytes(payload),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(actual, expected_signature):
        raise ApprovalError("Delegated approval signature is invalid")
