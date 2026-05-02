"""Programmatic adapters for agent-facing Docket operations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from docket.cli import cli


class DocketAPIError(RuntimeError):
    """Raised when a Docket API operation fails."""

    def __init__(self, message: str, *, exit_code: int = 1, payload: Any = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.payload = payload


def _invoke_json(args: list[str]) -> Any:
    runner = CliRunner()
    result = runner.invoke(cli, ["--json", *args])
    payload: Any = None
    if result.output.strip():
        try:
            payload = json.loads(result.output)
        except json.JSONDecodeError:
            payload = {"output": result.output}
    if result.exit_code != 0:
        message = result.output.strip() or str(result.exception) or "Docket command failed"
        raise DocketAPIError(message, exit_code=result.exit_code, payload=payload)
    return payload


def list_tasks() -> list[dict[str, Any]]:
    return _invoke_json(["list"])


def describe_task(task_name: str) -> dict[str, Any]:
    return _invoke_json(["describe", task_name])


def run_task(task_name: str, *, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
    args = ["run"]
    if dry_run:
        args.append("--dry-run")
    if force:
        args.append("--force")
    args.append(task_name)
    return _invoke_json(args)


def run_task_async(task_name: str, *, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
    args = ["run", "--async"]
    if dry_run:
        args.append("--dry-run")
    if force:
        args.append("--force")
    args.append(task_name)
    return _invoke_json(args)


def task_status(task_name: str | None = None, *, run_id: str | None = None) -> Any:
    args = ["status"]
    if run_id:
        args.extend(["--run-id", run_id])
    elif task_name:
        args.append(task_name)
    return _invoke_json(args)


def task_runs(task_name: str | None = None, *, limit: int = 20) -> list[dict[str, Any]]:
    args = ["runs", "--limit", str(limit)]
    if task_name:
        args.append(task_name)
    return _invoke_json(args)


def wait_run(
    run_id: str,
    *,
    timeout: float | None = None,
    poll_interval: float = 1.0,
) -> dict[str, Any]:
    args = ["wait", "--poll-interval", str(poll_interval)]
    if timeout is not None:
        args.extend(["--timeout", str(timeout)])
    args.append(run_id)
    return _invoke_json(args)


def run_logs(run_id: str, *, tail: int | None = None) -> dict[str, Any]:
    args = ["logs"]
    if tail is not None:
        args.extend(["--tail", str(tail)])
    args.append(run_id)
    return _invoke_json(args)


def run_events(run_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
    return _invoke_json(["events", "--limit", str(limit), run_id])


def cancel_run(run_id: str) -> dict[str, Any]:
    return _invoke_json(["cancel", run_id])


def capabilities() -> dict[str, Any]:
    return _invoke_json(["capabilities"])


def health() -> dict[str, Any]:
    return _invoke_json(["health"])


def doctor(*, agent: bool = False) -> dict[str, Any]:
    args = ["doctor"]
    if agent:
        args.append("--agent")
    return _invoke_json(args)

