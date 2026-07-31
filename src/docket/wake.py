"""Hermes-compatible wakeAgent delivery for terminal escalation results."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import Any


def hermes_wake_payload(result: dict[str, Any]) -> dict[str, Any]:
    """Map Docket's escalation contract to Hermes-style wakeAgent fields."""
    return {
        "wakeAgent": bool(result.get("wake_agent", False)),
        "severity": result.get("severity", "info"),
        "reason": result.get("reason"),
        "evidence": result.get("evidence", {}),
        "recommendedAction": result.get("recommended_action"),
        "task": result.get("task"),
        "runId": result.get("run_id"),
        "receiptId": (result.get("receipt") or {}).get("receipt_id"),
    }


def deliver_wake(config: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Deliver a wake request only when terminal results require reasoning."""
    payload = hermes_wake_payload(result)
    if not payload["wakeAgent"]:
        return {"attempted": False, "status": "suppressed", "payload": payload}

    wake_config = config.get("wake_agent", {})
    if not isinstance(wake_config, dict) or not wake_config.get("command"):
        return {"attempted": False, "status": "requested", "payload": payload}
    configured = wake_config["command"]
    command = (
        list(configured)
        if isinstance(configured, list)
        else shlex.split(str(configured), posix=os.name != "nt")
    )
    if not command:
        return {"attempted": False, "status": "invalid_command", "payload": payload}
    timeout = float(wake_config.get("timeout_seconds", 10))
    try:
        completed = subprocess.run(
            command,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "attempted": True,
            "status": "failed",
            "error": str(exc),
            "payload": payload,
        }
    return {
        "attempted": True,
        "status": "delivered" if completed.returncode == 0 else "failed",
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "payload": payload,
    }
