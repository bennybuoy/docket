"""End-to-end policy preview and approval enforcement tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from docket import api, core, mcp_server
from docket.cli import cli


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
                    "version": "site-v1",
                    "approval_risk": "high",
                    "approval_ttl_seconds": 300,
                    "enforce_preview": True,
                    "allowed_processes": [sys.executable],
                },
                "tasks": {
                    "approved-echo": {
                        "type": "command",
                        "description": "High-risk typed echo used for policy tests",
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


def test_force_cannot_bypass_preview_or_approval(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    with pytest.raises(core.DocketError) as exc_info:
        core.run_task("approved-echo", inputs=_inputs("blocked"), force=True)

    assert exc_info.value.payload["error"]["code"] == "preview_required"


def test_cli_preview_approve_execute_and_replay_rejection(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    runner = CliRunner()
    inputs = _inputs("approved")

    preview_result = runner.invoke(
        cli,
        ["--json", "preview", "approved-echo", "--inputs", json.dumps(inputs)],
    )
    assert preview_result.exit_code == 0, preview_result.output
    preview = json.loads(preview_result.output)
    assert preview["policy"]["decision"] == "approval_required"
    assert preview["approval_required"] is True
    assert preview["effects"][0]["executable"] == sys.executable

    unapproved = runner.invoke(
        cli,
        [
            "--json",
            "execute",
            "approved-echo",
            "--preview-id",
            preview["preview_id"],
            "--inputs",
            json.dumps(inputs),
        ],
    )
    assert unapproved.exit_code == 1
    assert json.loads(unapproved.output)["error"]["code"] == "approval_required"

    approval = runner.invoke(
        cli,
        [
            "--json",
            "approve",
            preview["preview_id"],
            "--approved-by",
            "operator:alice",
        ],
    )
    assert approval.exit_code == 0, approval.output
    assert json.loads(approval.output)["status"] == "approved"

    execution = runner.invoke(
        cli,
        [
            "--json",
            "execute",
            "approved-echo",
            "--preview-id",
            preview["preview_id"],
            "--inputs",
            json.dumps(inputs),
        ],
    )
    assert execution.exit_code == 0, execution.output
    payload = json.loads(execution.output)
    assert payload["details"]["stdout"].strip() == "approved"
    assert payload["authorization"]["preview_id"] == preview["preview_id"]

    replay = runner.invoke(
        cli,
        [
            "--json",
            "execute",
            "approved-echo",
            "--preview-id",
            preview["preview_id"],
            "--inputs",
            json.dumps(inputs),
        ],
    )
    assert replay.exit_code == 1
    assert "already_used" in json.loads(replay.output)["error"]["changed"]


def test_changed_inputs_or_policy_invalidate_approved_preview(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    inputs = _inputs("original")
    preview = core.preview_task("approved-echo", inputs=inputs)
    core.approve_task_preview(preview["preview_id"], approved_by="operator:bob")

    with pytest.raises(core.DocketError) as changed_inputs:
        core.run_task(
            "approved-echo",
            inputs=_inputs("changed"),
            preview_id=preview["preview_id"],
            force=True,
        )
    assert "inputs" in changed_inputs.value.payload["error"]["changed"]

    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["policy"]["version"] = "site-v2"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(core.DocketError) as changed_policy:
        core.run_task(
            "approved-echo",
            inputs=inputs,
            preview_id=preview["preview_id"],
            force=True,
        )
    assert "policy" in changed_policy.value.payload["error"]["changed"]


def test_policy_constraint_denial_cannot_be_approved(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["policy"]["allowed_processes"] = ["different-program"]
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    preview = core.preview_task("approved-echo", inputs=_inputs("denied"))

    assert preview["status"] == "denied"
    assert preview["policy"]["decision"] == "deny"
    with pytest.raises(core.DocketError, match="denied by policy"):
        core.approve_task_preview(preview["preview_id"], approved_by="operator:alice")


def test_approved_preview_delegates_once_to_async_child(monkeypatch, tmp_path: Path) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    inputs = _inputs("async-approved")
    preview = core.preview_task("approved-echo", inputs=inputs)
    core.approve_task_preview(preview["preview_id"], approved_by="operator:async")

    started = api.run_task_async(
        "approved-echo",
        inputs=inputs,
        preview_id=preview["preview_id"],
        context={"caller_id": "agent:hermes", "session_id": "async-session"},
    )
    finished = api.wait_run(started["run_id"], timeout=15, poll_interval=0.05)

    assert finished["status"] == "succeeded"
    receipt = api.receipt(started["run_id"])
    assert receipt["approval"]["preview_id"] == preview["preview_id"]
    assert receipt["caller"]["caller_id"] == "agent:hermes"
    events = api.run_events(started["run_id"])
    assert [event["event_type"] for event in events].count("run.started") == 1
    assert events[-1]["event_type"] == "verification.completed"


def test_mcp_exact_flow_uses_operator_approval_and_verifiable_receipt(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = _config(tmp_path)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    inputs = _inputs("mcp-approved")
    tools = mcp_server._server("execute")._tool_manager._tools

    preview = tools["docket_preview_task"].fn("approved-echo", inputs=inputs)
    assert preview["policy"]["decision"] == "approval_required"

    approval = CliRunner().invoke(
        cli,
        [
            "--json",
            "approve",
            preview["preview_id"],
            "--approved-by",
            "operator:mcp-e2e",
        ],
    )
    assert approval.exit_code == 0, approval.output

    result = tools["docket_execute_task"].fn(
        "approved-echo",
        preview["preview_id"],
        inputs=inputs,
        context={"agent": "hermes", "session_id": "mcp-e2e"},
    )
    events = tools["docket_run_events"].fn(result["run_id"])
    verification = tools["docket_verify_receipt"].fn(result["receipt"]["receipt_id"])

    assert result["ok"] is True
    assert result["receipt"]["caller"]["interface"] == "mcp"
    assert result["receipt"]["caller"]["agent"] == "hermes"
    assert events[-1]["event_type"] == "verification.completed"
    assert verification["ok"] is True
    assert result["wakeAgent"] is False


def test_async_delegation_token_passed_via_env_not_argv(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    class DummyProc:
        pid = 4242

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return DummyProc()

    monkeypatch.setattr(core.subprocess, "Popen", fake_popen)
    core.spawn_async_run(
        "approved-echo",
        run_id="run-env-token",
        dry_run=False,
        force=False,
        inputs={"args": ["-c", "print('ok')"]},
        delegation_token="super-secret-delegation-token",
        caller_context={"caller_id": "agent:worker"},
        log_path=tmp_path / "run.log",
    )

    cmd = captured["cmd"]
    env = captured["env"]
    assert isinstance(cmd, list)
    assert "--delegation-token" not in cmd
    assert "super-secret-delegation-token" not in " ".join(cmd)
    assert isinstance(env, dict)
    assert env["DOCKET_DELEGATION_TOKEN"] == "super-secret-delegation-token"


def test_preview_not_consumed_when_blocked_by_lock_daily_guard_or_dependency(
    monkeypatch, tmp_path: Path
) -> None:
    from docket.lockfile import LockFile
    from docket.state import StateStore

    config_path = _config(tmp_path)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["tasks"]["failing-dep"] = {
        "type": "command",
        "command": sys.executable,
        "args": ["-c", "import sys; sys.exit(1)"],
    }
    raw["tasks"]["approved-echo"]["depends_on"] = ["failing-dep"]
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    inputs = _inputs("still-valid")
    preview = core.preview_task("approved-echo", inputs=inputs)
    core.approve_task_preview(preview["preview_id"], approved_by="operator:alice")

    # 1. Dependency failure must NOT consume the preview.
    skipped_dep = core.run_task("approved-echo", inputs=inputs, preview_id=preview["preview_id"])
    assert skipped_dep["status"] == "skipped"
    assert core.preview_status(preview["preview_id"])["used_at"] is None

    # Clear latest state and remove dependency so lock check is reached next.
    with StateStore(raw["state_dir"]) as state:
        state.delete("approved-echo")
    raw["tasks"]["approved-echo"].pop("depends_on")
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    preview2 = core.preview_task("approved-echo", inputs=inputs)
    core.approve_task_preview(preview2["preview_id"], approved_by="operator:alice")

    # 2. Lock contention must NOT consume the preview.
    lock = LockFile(task_name="approved-echo", locks_dir=raw["locks_dir"])
    assert lock.acquire()
    try:
        locked = core.run_task("approved-echo", inputs=inputs, preview_id=preview2["preview_id"])
        assert locked["status"] == "locked"
        assert core.preview_status(preview2["preview_id"])["used_at"] is None
    finally:
        lock.release()

    # 3. Execute once successfully (consumes preview2).
    ran = core.run_task("approved-echo", inputs=inputs, preview_id=preview2["preview_id"])
    assert ran["ok"] is True
    assert core.preview_status(preview2["preview_id"])["used_at"] is not None

    # 4. Daily guard (already_ran_today) must NOT consume preview3.
    preview3 = core.preview_task("approved-echo", inputs=inputs)
    core.approve_task_preview(preview3["preview_id"], approved_by="operator:alice")
    already = core.run_task("approved-echo", inputs=inputs, preview_id=preview3["preview_id"])
    assert already.get("skipped") is True
    assert already.get("reason") == "already_ran_today"
    assert core.preview_status(preview3["preview_id"])["used_at"] is None
