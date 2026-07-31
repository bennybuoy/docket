"""Security contract tests for delegated agent approvals."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

from docket import api, core, mcp_server
from docket.api import DocketAPIError
from docket.config import ConfigError, validate_config
from docket.state import StateStore

SIGNING_KEY = "agent-approval-test-key-that-is-at-least-32-bytes"


def _config(tmp_path: Path) -> Path:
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
                "policy": {
                    "version": "agent-approval-policy-v1",
                    "approval_risk": "high",
                    "approval_ttl_seconds": 300,
                    "enforce_preview": True,
                    "allowed_processes": [sys.executable],
                },
                "approvals": {
                    "require_distinct_principal": True,
                    "require_requester_principal": True,
                    "approvers": {
                        "agent:approver": {
                            "signing_key_env": "DOCKET_TEST_APPROVER_KEY",
                            "tasks": ["approved-echo"],
                            "max_risk": "high",
                            "allowed_effect_types": ["process"],
                            "allowed_processes": [sys.executable],
                            "approval_ttl_seconds": 120,
                        }
                    },
                },
                "tasks": {
                    "approved-echo": {
                        "type": "command",
                        "command": sys.executable,
                        "args": ["-c", "print('static')"],
                        "output_format": "text",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                }
                            },
                            "required": ["args"],
                            "additionalProperties": False,
                        },
                        "effects": [
                            {
                                "type": "process",
                                "action": "spawn",
                                "executable": "${config.command}",
                                "risk": "high",
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return config_path


def _inputs(message: str) -> dict[str, list[str]]:
    return {"args": ["-c", f"print({message!r})"]}


def test_worker_and_approver_profiles_enforce_separation(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    monkeypatch.setenv("DOCKET_TEST_APPROVER_KEY", SIGNING_KEY)

    worker = mcp_server._server(
        "execute-strict", principal="agent:worker"
    )._tool_manager._tools
    approver = mcp_server._server(
        "approve", approver_id="agent:approver"
    )._tool_manager._tools

    assert "docket_preview_task" in worker
    assert "docket_execute_task" in worker
    assert "docket_approve_preview" not in worker
    assert "docket_run_task" not in worker
    assert "docket_run_task_async" not in worker
    assert "docket_cancel_run" not in worker
    assert "docket_preview_status" in approver
    assert "docket_approve_preview" in approver
    assert set(approver) == {
        "docket_list_tasks",
        "docket_describe_task",
        "docket_preview_status",
        "docket_approve_preview",
        "docket_capabilities",
    }

    preview = worker["docket_preview_task"].fn("approved-echo", inputs=_inputs("signed"))
    assert preview["requester"]["caller_id"] == "agent:worker"
    assert preview["requester"]["identity_bound"] is True
    inspected = approver["docket_preview_status"].fn(preview["preview_id"])
    assert inspected["effects"] == preview["effects"]

    approval = approver["docket_approve_preview"].fn(
        preview["preview_id"], "Exact high-risk echo is within the maintenance scope"
    )
    assert approval["approval_kind"] == "agent"
    assert approval["approval_signature_algorithm"] == "hmac-sha256"
    assert len(approval["approval_signature"]) == 64

    result = worker["docket_execute_task"].fn(
        "approved-echo",
        preview["preview_id"],
        inputs=_inputs("signed"),
        context={"caller_id": "agent:spoofed", "interface": "spoofed"},
    )
    assert result["ok"] is True
    assert result["receipt"]["caller"]["caller_id"] == "agent:worker"
    assert result["receipt"]["approval"]["kind"] == "agent"
    assert result["receipt"]["approval"]["requester"]["caller_id"] == "agent:worker"
    assert SIGNING_KEY not in json.dumps(result)


def test_same_principal_and_wrong_executor_are_rejected(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    monkeypatch.setenv("DOCKET_TEST_APPROVER_KEY", SIGNING_KEY)

    same_worker = mcp_server._server(
        "execute-strict", principal="agent:approver"
    )._tool_manager._tools
    same_principal = same_worker["docket_preview_task"].fn(
        "approved-echo", inputs=_inputs("same")
    )
    with pytest.raises(DocketAPIError, match="must be different"):
        api.approve_preview_as_agent(
            same_principal["preview_id"],
            approver_id="agent:approver",
            reason="should fail",
        )

    worker = mcp_server._server(
        "execute-strict", principal="agent:worker"
    )._tool_manager._tools
    preview = worker["docket_preview_task"].fn(
        "approved-echo", inputs=_inputs("bound")
    )
    api.approve_preview_as_agent(
        preview["preview_id"],
        approver_id="agent:approver",
        reason="within scope",
    )
    with pytest.raises(DocketAPIError) as exc_info:
        api.execute_task(
            "approved-echo",
            preview_id=preview["preview_id"],
            inputs=_inputs("bound"),
            context={"caller_id": "agent:other"},
        )
    assert exc_info.value.payload["error"]["code"] == "requester_mismatch"


def test_scope_key_and_scope_changes_fail_closed(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    worker = mcp_server._server(
        "execute-strict", principal="agent:worker"
    )._tool_manager._tools
    preview = worker["docket_preview_task"].fn(
        "approved-echo", inputs=_inputs("scoped")
    )
    with pytest.raises(DocketAPIError, match="is not set"):
        api.approve_preview_as_agent(
            preview["preview_id"],
            approver_id="agent:approver",
            reason="missing key",
        )

    monkeypatch.setenv("DOCKET_TEST_APPROVER_KEY", SIGNING_KEY)
    api.approve_preview_as_agent(
        preview["preview_id"],
        approver_id="agent:approver",
        reason="scope initially permits this",
    )
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["approvals"]["approvers"]["agent:approver"]["approval_ttl_seconds"] = 60
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(DocketAPIError) as exc_info:
        api.execute_task(
            "approved-echo",
            preview_id=preview["preview_id"],
            inputs=_inputs("scoped"),
            context={"caller_id": "agent:worker"},
        )
    assert exc_info.value.payload["error"]["code"] == "agent_approval_invalid"
    assert "scope" in exc_info.value.payload["error"]["message"]


def test_tampered_agent_signature_is_rejected(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    monkeypatch.setenv("DOCKET_TEST_APPROVER_KEY", SIGNING_KEY)
    worker = mcp_server._server(
        "execute-strict", principal="agent:worker"
    )._tool_manager._tools
    preview = worker["docket_preview_task"].fn(
        "approved-echo", inputs=_inputs("tamper")
    )
    api.approve_preview_as_agent(
        preview["preview_id"],
        approver_id="agent:approver",
        reason="valid before database tampering",
    )
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    with sqlite3.connect(config["state_dir"]) as conn:
        conn.execute(
            "UPDATE task_previews SET approval_signature = ? WHERE preview_id = ?",
            ("0" * 64, preview["preview_id"]),
        )

    with pytest.raises(DocketAPIError) as exc_info:
        api.execute_task(
            "approved-echo",
            preview_id=preview["preview_id"],
            inputs=_inputs("tamper"),
            context={"caller_id": "agent:worker"},
        )
    assert exc_info.value.payload["error"]["code"] == "agent_approval_invalid"
    assert "signature" in exc_info.value.payload["error"]["message"]


def test_scope_rejects_task_risk_and_unbounded_effect_configuration(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    monkeypatch.setenv("DOCKET_TEST_APPROVER_KEY", SIGNING_KEY)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    scope = config["approvals"]["approvers"]["agent:approver"]
    scope["max_risk"] = "medium"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    worker = mcp_server._server(
        "execute-strict", principal="agent:worker"
    )._tool_manager._tools
    preview = worker["docket_preview_task"].fn(
        "approved-echo", inputs=_inputs("risk")
    )
    with pytest.raises(DocketAPIError, match="exceeds approver maximum"):
        api.approve_preview_as_agent(
            preview["preview_id"],
            approver_id="agent:approver",
            reason="out of scope",
        )

    invalid = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    del invalid["approvals"]["approvers"]["agent:approver"]["allowed_processes"]
    with pytest.raises(ConfigError, match="allowed_processes"):
        validate_config(invalid)


def test_approve_profile_requires_one_server_bound_identity() -> None:
    with pytest.raises(ValueError, match="requires --principal"):
        mcp_server._server("execute-strict")
    with pytest.raises(ValueError, match="requires --approver-id"):
        mcp_server._server("approve")
    with pytest.raises(ValueError, match="must match"):
        mcp_server._server(
            "approve",
            principal="agent:different",
            approver_id="agent:approver",
        )


def test_python_context_cannot_claim_a_server_bound_requester(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    monkeypatch.setenv("DOCKET_TEST_APPROVER_KEY", SIGNING_KEY)
    preview = api.preview_task(
        "approved-echo",
        inputs=_inputs("unbound"),
        context={"caller_id": "agent:worker", "identity_bound": True},
    )

    assert preview["requester"]["identity_bound"] is False
    with pytest.raises(DocketAPIError, match="server-bound requester"):
        api.approve_preview_as_agent(
            preview["preview_id"],
            approver_id="agent:approver",
            reason="must fail",
        )


def test_operator_approval_remains_compatible(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    preview = core.preview_task("approved-echo", inputs=_inputs("operator"))
    approval = core.approve_task_preview(
        preview["preview_id"], approved_by="operator:alice"
    )
    assert approval["status"] == "approved"
    result = core.run_task(
        "approved-echo",
        inputs=_inputs("operator"),
        preview_id=preview["preview_id"],
    )
    assert result["ok"] is True
    assert result["receipt"]["approval"]["kind"] == "operator"


def test_existing_preview_table_is_migrated_for_delegated_approval(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE task_previews (
                preview_id TEXT PRIMARY KEY, task_name TEXT NOT NULL,
                task_version TEXT NOT NULL, contract_version TEXT NOT NULL,
                policy_version TEXT NOT NULL, policy_hash TEXT NOT NULL,
                policy_decision TEXT NOT NULL, input_hash TEXT NOT NULL,
                config_hash TEXT NOT NULL, inputs TEXT NOT NULL,
                effects TEXT NOT NULL, preview_result TEXT NOT NULL,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                approved_at TEXT, approved_by TEXT, used_at TEXT, run_id TEXT
            )
            """
        )

    with StateStore(db_path) as state:
        columns = {
            row["name"]
            for row in state._connect().execute("PRAGMA table_info(task_previews)").fetchall()
        }

    assert {
        "requester",
        "approval_kind",
        "approval_expires_at",
        "approval_signature",
        "approval_payload",
    } <= columns
