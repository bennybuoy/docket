"""Stable lifecycle event envelopes shared by every task implementation."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

EVENT_CONTRACT_VERSION = "docket.event/v1"
EVENT_TYPES = {
    "run.started",
    "progress",
    "artifact.produced",
    "warning",
    "approval.accepted",
    "run.retry",
    "run.completed",
    "verification.completed",
    "escalation.required",
}


def lifecycle_event(
    event_type: str,
    *,
    message: str,
    severity: str = "info",
    data: dict[str, Any] | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Create a versioned event envelope."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unknown lifecycle event type: {event_type}")
    if severity not in {"debug", "info", "warning", "error", "critical"}:
        raise ValueError(f"Unknown event severity: {severity}")
    return {
        "event_contract_version": EVENT_CONTRACT_VERSION,
        "type": event_type,
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "severity": severity,
        "message": message,
        "data": data or {},
    }
