"""MCP stdio server for Docket."""

from __future__ import annotations

from typing import Any

from docket import api


def _server() -> Any:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:  # pragma: no cover - exercised without optional extra
        raise RuntimeError("Install MCP support with: pip install docket[mcp]") from exc

    server = FastMCP("docket")

    @server.tool()
    def docket_list_tasks() -> list[dict[str, Any]]:
        """List discovered Docket tasks and latest task state."""
        return api.list_tasks()

    @server.tool()
    def docket_describe_task(task_name: str) -> dict[str, Any]:
        """Describe a Docket task."""
        return api.describe_task(task_name)

    @server.tool()
    def docket_run_task(
        task_name: str,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run a Docket task synchronously."""
        return api.run_task(task_name, dry_run=dry_run, force=force)

    @server.tool()
    def docket_run_task_async(
        task_name: str,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Start a Docket task asynchronously."""
        return api.run_task_async(task_name, dry_run=dry_run, force=force)

    @server.tool()
    def docket_task_status(
        task_name: str | None = None,
        run_id: str | None = None,
    ) -> Any:
        """Return task or run status."""
        return api.task_status(task_name, run_id=run_id)

    @server.tool()
    def docket_task_runs(
        task_name: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return recent Docket run history."""
        return api.task_runs(task_name, limit=limit)

    @server.tool()
    def docket_wait_run(
        run_id: str,
        timeout: float | None = None,
        poll_interval: float = 1.0,
    ) -> dict[str, Any]:
        """Wait for a Docket run to finish."""
        return api.wait_run(run_id, timeout=timeout, poll_interval=poll_interval)

    @server.tool()
    def docket_run_logs(run_id: str, tail: int | None = None) -> dict[str, Any]:
        """Return captured logs for an async Docket run."""
        return api.run_logs(run_id, tail=tail)

    @server.tool()
    def docket_run_events(run_id: str, limit: int = 500) -> list[dict[str, Any]]:
        """Return structured events for a Docket run."""
        return api.run_events(run_id, limit=limit)

    @server.tool()
    def docket_cancel_run(run_id: str) -> dict[str, Any]:
        """Cancel a running async Docket task."""
        return api.cancel_run(run_id)

    @server.tool()
    def docket_capabilities() -> dict[str, Any]:
        """Return Docket agent-facing capabilities."""
        return api.capabilities()

    return server


def main() -> None:
    """Run the Docket MCP server over stdio."""
    _server().run()


if __name__ == "__main__":
    main()
