"""Unit and protocol tests for Docket's MCP server."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from docket import mcp_server
from docket.api import DocketAPIError
from docket.security import REDACTED, sanitize

EXPECTED_TOOLS = {
    "docket_list_tasks",
    "docket_describe_task",
    "docket_run_task",
    "docket_run_task_async",
    "docket_preview_task",
    "docket_execute_task",
    "docket_receipt",
    "docket_verify_receipt",
    "docket_task_status",
    "docket_task_runs",
    "docket_wait_run",
    "docket_run_logs",
    "docket_run_events",
    "docket_cancel_run",
    "docket_capabilities",
}

OBSERVE_TOOLS = EXPECTED_TOOLS - {
    "docket_run_task",
    "docket_run_task_async",
    "docket_preview_task",
    "docket_execute_task",
    "docket_cancel_run",
}


def _tools() -> dict[str, Any]:
    return mcp_server._server("execute")._tool_manager._tools


def test_server_registers_contract_without_force_bypass() -> None:
    tools = _tools()

    assert set(tools) == EXPECTED_TOOLS
    assert "force" not in tools["docket_run_task"].parameters["properties"]
    assert "force" not in tools["docket_run_task_async"].parameters["properties"]
    assert "inputs" in tools["docket_run_task"].parameters["properties"]
    assert tools["docket_preview_task"].annotations.read_only_hint is False
    assert tools["docket_preview_task"].annotations.destructive_hint is False
    assert tools["docket_execute_task"].annotations.destructive_hint is True
    assert tools["docket_list_tasks"].annotations.read_only_hint is True
    assert tools["docket_run_task"].annotations.destructive_hint is True


def test_observe_profile_omits_every_mutating_tool() -> None:
    tools = mcp_server._server("observe")._tool_manager._tools

    assert set(tools) == OBSERVE_TOOLS


def test_run_tool_forwards_typed_inputs(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def run_task(task_name: str, **kwargs: Any) -> dict[str, Any]:
        seen.update({"task_name": task_name, **kwargs})
        return {"ok": True}

    monkeypatch.setattr(mcp_server.api, "describe_task", lambda _name: {"destructive": False})
    monkeypatch.setattr(mcp_server.api, "run_task", run_task)
    monkeypatch.setattr(mcp_server.core, "sanitize_for_agent", lambda value: value)

    _tools()["docket_run_task"].fn("typed", inputs={"limit": 2})

    assert seen == {
        "task_name": "typed",
        "dry_run": False,
        "inputs": {"limit": 2},
        "preview_id": None,
        "context": {"interface": "mcp", "caller_id": "mcp:anonymous"},
    }


def test_capabilities_tool_sanitizes_agent_facing_payload(monkeypatch) -> None:
    monkeypatch.setattr(
        mcp_server.api,
        "capabilities",
        lambda: {
            "env": {"TOKEN": "leaked"},
            "summary": "Bearer abc.def and configured-secret",
        },
    )
    monkeypatch.setattr(
        mcp_server.core,
        "sanitize_for_agent",
        lambda value: sanitize(value, secret_values={"configured-secret"}),
    )

    result = _tools()["docket_capabilities"].fn()

    assert result["env"] == {"TOKEN": REDACTED}
    assert "abc.def" not in result["summary"]
    assert "configured-secret" not in result["summary"]


def test_safe_call_returns_structured_sanitized_errors(monkeypatch) -> None:
    monkeypatch.setattr(
        mcp_server.core,
        "sanitize_for_agent",
        lambda value: sanitize(value, secret_values={"configured-secret"}),
    )

    def fail() -> None:
        raise DocketAPIError(
            "failed with configured-secret",
            payload={"headers": {"Authorization": "configured-secret"}},
        )

    result = mcp_server._safe_call(fail)

    assert result == {"headers": {"Authorization": REDACTED}}


def test_destructive_task_requires_server_side_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("DOCKET_MCP_ALLOW_DESTRUCTIVE", raising=False)
    monkeypatch.setattr(mcp_server.api, "describe_task", lambda _name: {"destructive": True})

    mcp_server._check_destructive("danger", dry_run=True)
    with pytest.raises(DocketAPIError) as exc_info:
        mcp_server._check_destructive("danger", dry_run=False)
    assert exc_info.value.payload["status"] == "destructive_blocked"

    monkeypatch.setenv("DOCKET_MCP_ALLOW_DESTRUCTIVE", "true")
    mcp_server._check_destructive("danger", dry_run=False)


def test_exact_execute_also_requires_destructive_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("DOCKET_MCP_ALLOW_DESTRUCTIVE", raising=False)
    monkeypatch.setattr(mcp_server.api, "describe_task", lambda _name: {"destructive": True})
    monkeypatch.setattr(
        mcp_server.api,
        "execute_task",
        lambda *_args, **_kwargs: pytest.fail("execution must remain blocked"),
    )

    result = _tools()["docket_execute_task"].fn("danger", "preview-1")

    assert result["status"] == "destructive_blocked"


def test_mcp_stdio_initialize_list_and_call(tmp_path: Path) -> None:
    config_dir = tmp_path / "profile"
    config_dir.mkdir()
    config_path = config_dir / "config.yaml"
    config_path.write_text(yaml.safe_dump({"tasks": {}}), encoding="utf-8")
    child_env = os.environ.copy()
    child_env["DOCKET_CONFIG"] = str(config_path)

    async def exercise() -> None:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "docket.mcp_server", "--profile", "execute"],
            env=child_env,
            cwd=str(Path(__file__).parents[1]),
        )
        async with stdio_client(parameters) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                listed = await session.list_tools()
                assert {tool.name for tool in listed.tools} == EXPECTED_TOOLS

                result = await session.call_tool("docket_capabilities", {})
                assert result.is_error is False
                assert result.structured_content is not None
                assert result.structured_content["tool"] == "docket"

    anyio.run(exercise)


def test_cli_mcp_parity_supports_execute_strict_and_approve(monkeypatch) -> None:
    from click.testing import CliRunner

    from docket.cli import cli

    calls: list[dict[str, Any]] = []

    def fake_main(
        profile: str | None = None,
        *,
        principal: str | None = None,
        approver_id: str | None = None,
    ) -> None:
        calls.append({"profile": profile, "principal": principal, "approver_id": approver_id})

    monkeypatch.setattr(mcp_server, "main", fake_main)
    runner = CliRunner()

    res_strict = runner.invoke(
        cli,
        ["mcp", "--profile", "execute-strict", "--principal", "agent:worker"],
    )
    assert res_strict.exit_code == 0, res_strict.output

    res_approve = runner.invoke(
        cli,
        ["mcp", "--profile", "approve", "--approver-id", "agent:approver"],
    )
    assert res_approve.exit_code == 0, res_approve.output

    assert calls == [
        {"profile": "execute-strict", "principal": "agent:worker", "approver_id": None},
        {"profile": "approve", "principal": None, "approver_id": "agent:approver"},
    ]
