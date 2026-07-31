"""Tests for wakeAgent escalation payloads and delivery suppression."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import yaml

from docket import core
from docket.wake import deliver_wake, hermes_wake_payload


def test_success_suppresses_delivery(monkeypatch) -> None:
    run = MagicMock()
    monkeypatch.setattr("docket.wake.subprocess.run", run)
    result = {
        "wake_agent": False,
        "severity": "info",
        "task": "healthy",
        "run_id": "run-1",
    }

    delivery = deliver_wake(
        {"wake_agent": {"adapter": "hermes", "command": ["wake-helper"]}},
        result,
    )

    assert delivery["status"] == "suppressed"
    assert delivery["payload"]["wakeAgent"] is False
    run.assert_not_called()


def test_escalation_delivers_hermes_payload_over_stdin(monkeypatch) -> None:
    completed = MagicMock(returncode=0, stdout="accepted", stderr="")
    run = MagicMock(return_value=completed)
    monkeypatch.setattr("docket.wake.subprocess.run", run)
    result = {
        "wake_agent": True,
        "severity": "error",
        "reason": "verification failed",
        "evidence": {"artifact": "archive"},
        "recommended_action": "Inspect the archive",
        "task": "backup",
        "run_id": "run-2",
        "receipt": {"receipt_id": "receipt-2"},
    }

    delivery = deliver_wake(
        {
            "wake_agent": {
                "adapter": "hermes",
                "command": ["wake-helper", "--stdin"],
                "timeout_seconds": 5,
            }
        },
        result,
    )

    assert delivery["status"] == "delivered"
    call = run.call_args
    assert call.args[0] == ["wake-helper", "--stdin"]
    sent = json.loads(call.kwargs["input"])
    assert sent == hermes_wake_payload(result)
    assert sent["wakeAgent"] is True
    assert sent["receiptId"] == "receipt-2"


def test_failed_run_emits_terminal_escalation_contract(monkeypatch, tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    config_path = profile / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(profile / "state.db"),
                "tasks_dir": str(profile / "tasks"),
                "logs_dir": str(profile / "logs"),
                "locks_dir": str(profile / "locks"),
                "tasks": {
                    "fail": {
                        "type": "command",
                        "command": sys.executable,
                        "args": ["-c", "import sys; sys.exit(7)"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    result = core.run_task("fail")

    assert result["ok"] is False
    assert result["wake_agent"] is True
    assert result["wakeAgent"] is True
    assert result["severity"] == "error"
    assert result["reason"] == result["summary"]
    assert result["recommended_action"]
    assert result["wake_delivery"]["status"] == "requested"
    events = core.run_events(result["run_id"])
    assert events[-1]["event_type"] == "escalation.required"
    assert events[-1]["event"]["data"]["delivery"]["status"] == "requested"
