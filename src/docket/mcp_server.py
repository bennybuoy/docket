"""MCP stdio server for Docket."""

from __future__ import annotations

import os
import sys
from argparse import ArgumentParser
from collections.abc import Callable
from typing import Any

from docket import api, core
from docket.api import DocketAPIError


def _redact(key: str | None, value: Any) -> Any:
    """Backwards-compatible wrapper around centralized sanitization."""
    from docket.security import sanitize

    return sanitize(value, key=key)


def _redact_task_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    return core.sanitize_for_agent(meta)


def _safe_call(call: Callable[[], Any]) -> Any:
    try:
        return core.sanitize_for_agent(call())
    except DocketAPIError as exc:
        if isinstance(exc.payload, dict):
            return core.sanitize_for_agent(exc.payload)
        return core.sanitize_for_agent(
            {
                "ok": False,
                "status": "rejected",
                "error": {"code": "docket_error", "message": str(exc)},
                "contract_version": "docket.task/v1",
                "exit_code": exc.exit_code,
            }
        )


def _destructive_allowed() -> bool:
    return os.environ.get("DOCKET_MCP_ALLOW_DESTRUCTIVE", "").lower() in {
        "1",
        "true",
        "yes",
        "allow",
    }


def _check_destructive(task_name: str, dry_run: bool) -> None:
    """Refuse non-dry-run execution of destructive tasks unless explicitly opted in."""
    if dry_run or _destructive_allowed():
        return
    try:
        meta = api.describe_task(task_name)
    except DocketAPIError:
        return  # Unknown task — let api.run_task surface the real error.
    if meta.get("destructive"):
        raise DocketAPIError(
            f"Refusing to run destructive task '{task_name}' over MCP. "
            f"Set DOCKET_MCP_ALLOW_DESTRUCTIVE=1 in the server environment "
            f"or invoke with dry_run=True.",
            exit_code=1,
            payload={"task": task_name, "status": "destructive_blocked"},
        )


def _server(profile: str | None = None) -> Any:
    try:
        from mcp.server import MCPServer
        from mcp_types import ToolAnnotations
    except ImportError as exc:  # pragma: no cover - exercised without optional extra
        raise RuntimeError("Install MCP support with: pip install docket[mcp]") from exc

    active_profile = profile or os.environ.get("DOCKET_MCP_PROFILE", "observe")
    if active_profile not in {"observe", "execute"}:
        raise ValueError("MCP profile must be 'observe' or 'execute'")
    server = MCPServer(
        "docket",
        instructions=(
            f"Deterministic, policy-aware Docket access ({active_profile} profile). "
            "Begin with docket_capabilities, then list and describe the task. "
            "Never place credential values in inputs or context. In execute mode, "
            "preview exact typed inputs, obtain approval out of band, execute the "
            "unchanged preview, and verify its receipt. Do not retry a rejection by "
            "changing inputs or bypassing policy. Resume events with after_cursor. "
            "When wakeAgent is false, finish without another reasoning turn."
        ),
    )
    read_only = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
    planning = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    )
    mutating = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

    @server.tool(annotations=read_only)
    def docket_list_tasks() -> list[dict[str, Any]]:
        """List discovered Docket tasks and latest task state."""
        return _safe_call(api.list_tasks)

    @server.tool(annotations=read_only)
    def docket_describe_task(task_name: str) -> dict[str, Any]:
        """Describe a Docket task. Secret-shaped config values are redacted."""
        return _safe_call(lambda: api.describe_task(task_name))

    @server.tool(annotations=mutating)
    def docket_run_task(
        task_name: str,
        dry_run: bool = False,
        inputs: dict[str, Any] | None = None,
        preview_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run a Docket task synchronously."""
        def execute() -> dict[str, Any]:
            _check_destructive(task_name, dry_run)
            caller_context = {"interface": "mcp", **(context or {})}
            return api.run_task(
                task_name,
                dry_run=dry_run,
                inputs=inputs,
                preview_id=preview_id,
                context=caller_context,
            )

        return _safe_call(execute)

    @server.tool(annotations=mutating)
    def docket_run_task_async(
        task_name: str,
        dry_run: bool = False,
        inputs: dict[str, Any] | None = None,
        preview_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a Docket task asynchronously."""
        def execute() -> dict[str, Any]:
            _check_destructive(task_name, dry_run)
            caller_context = {"interface": "mcp", **(context or {})}
            return api.run_task_async(
                task_name,
                dry_run=dry_run,
                inputs=inputs,
                preview_id=preview_id,
                context=caller_context,
            )

        return _safe_call(execute)

    @server.tool(annotations=planning)
    def docket_preview_task(
        task_name: str,
        inputs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Preview exact effects and return an approval-bound preview ID."""
        return _safe_call(lambda: api.preview_task(task_name, inputs=inputs))

    @server.tool(annotations=mutating)
    def docket_execute_task(
        task_name: str,
        preview_id: str,
        inputs: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an exact preview after policy approval, with no force bypass."""
        return _safe_call(
            lambda: api.execute_task(
                task_name,
                preview_id=preview_id,
                inputs=inputs,
                context={"interface": "mcp", **(context or {})},
            )
        )

    @server.tool(annotations=read_only)
    def docket_receipt(receipt_or_run_id: str) -> dict[str, Any]:
        """Inspect a provenance receipt by receipt ID or run ID."""
        return _safe_call(lambda: api.receipt(receipt_or_run_id))

    @server.tool(annotations=read_only)
    def docket_verify_receipt(
        receipt_or_run_id: str,
        verify_artifacts: bool = True,
    ) -> dict[str, Any]:
        """Verify receipt integrity, signature, chain, and artifacts."""
        return _safe_call(
            lambda: api.verify_receipt(
                receipt_or_run_id,
                verify_artifacts=verify_artifacts,
            )
        )

    @server.tool(annotations=read_only)
    def docket_task_status(
        task_name: str | None = None,
        run_id: str | None = None,
    ) -> Any:
        """Return task or run status."""
        return _safe_call(lambda: api.task_status(task_name, run_id=run_id))

    @server.tool(annotations=read_only)
    def docket_task_runs(
        task_name: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return recent Docket run history."""
        return _safe_call(lambda: api.task_runs(task_name, limit=limit))

    @server.tool(annotations=read_only)
    def docket_wait_run(
        run_id: str,
        timeout: float | None = None,
        poll_interval: float = 1.0,
    ) -> dict[str, Any]:
        """Wait for a Docket run to finish."""
        return _safe_call(
            lambda: api.wait_run(run_id, timeout=timeout, poll_interval=poll_interval)
        )

    @server.tool(annotations=read_only)
    def docket_run_logs(run_id: str, tail: int | None = None) -> dict[str, Any]:
        """Return captured logs for an async Docket run."""
        return _safe_call(lambda: api.run_logs(run_id, tail=tail))

    @server.tool(annotations=read_only)
    def docket_run_events(
        run_id: str,
        limit: int = 500,
        after_cursor: int = 0,
    ) -> list[dict[str, Any]]:
        """Return structured events for a Docket run."""
        return _safe_call(
            lambda: api.run_events(run_id, limit=limit, after_cursor=after_cursor)
        )

    @server.tool(annotations=mutating)
    def docket_cancel_run(run_id: str) -> dict[str, Any]:
        """Cancel a running async Docket task."""
        return _safe_call(lambda: api.cancel_run(run_id))

    @server.tool(annotations=read_only)
    def docket_capabilities() -> dict[str, Any]:
        """Return Docket agent-facing capabilities."""
        return _safe_call(api.capabilities)

    if active_profile == "observe":
        for tool_name in (
            "docket_run_task",
            "docket_run_task_async",
            "docket_preview_task",
            "docket_execute_task",
            "docket_cancel_run",
        ):
            server.remove_tool(tool_name)

    return server


def main(profile: str | None = None) -> None:
    """Run the Docket MCP server over stdio."""
    if profile is None:
        parser = ArgumentParser(description="Run the Docket MCP stdio server")
        parser.add_argument(
            "--profile",
            choices=("observe", "execute"),
            default=os.environ.get("DOCKET_MCP_PROFILE", "observe"),
        )
        profile = parser.parse_args(sys.argv[1:]).profile
    _server(profile).run()


if __name__ == "__main__":
    main()
