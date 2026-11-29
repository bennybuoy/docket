"""Core business logic for Docket operations.

These functions return structured data and raise :class:`DocketError` on
failure. They have no Click, formatting, or process-exit concerns. Both
the CLI and the programmatic API call into this module.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from docket import __version__
from docket.approvals import ApprovalError, create_agent_approval, verify_agent_approval
from docket.config import ConfigError, get_task_config, load_config
from docket.events import lifecycle_event
from docket.hooks import Hooks
from docket.lockfile import LockFile
from docket.policy import PolicyError, canonical_hash, evaluate_policy, resolve_effects
from docket.receipts import build_receipt_payload, normalize_context, verify_receipt_artifacts
from docket.registry import Registry, RegistryError
from docket.retry import retry
from docket.schema import (
    SchemaError,
    check_json_schema,
    prepare_invocation_inputs,
    validate_json_schema,
    validate_task_schema,
)
from docket.security import sanitize_with_config
from docket.state import StateError, StateStore
from docket.task import TaskResult
from docket.wake import deliver_wake

logger = logging.getLogger("docket.core")

TERMINAL_STATUSES = {"succeeded", "failed", "timed_out", "cancelled", "skipped"}

COMMAND_CAPABILITIES = [
    {
        "name": "list",
        "summary": "List discovered tasks and latest task state.",
        "agent_use": "Discover personalized tasks available in this Docket installation.",
        "json": True,
    },
    {
        "name": "capabilities",
        "summary": "Return agent-facing command and task metadata.",
        "agent_use": "Bootstrap an agent without prior Docket knowledge.",
        "json": True,
    },
    {
        "name": "new-task",
        "summary": "Scaffold a drop-in task file.",
        "agent_use": "Create a personalized scripted task for later runs.",
        "json": True,
    },
    {
        "name": "describe <task>",
        "summary": "Show task config, inputs, outputs, and safety metadata.",
        "agent_use": "Understand what a task needs before running it.",
        "json": True,
    },
    {
        "name": "run <task>",
        "summary": "Run a task synchronously.",
        "agent_use": "Execute deterministic work and receive a structured result.",
        "json": True,
    },
    {
        "name": "run <task> --dry-run",
        "summary": "Preview a task without side effects.",
        "agent_use": "Check expected behavior before real execution.",
        "json": True,
    },
    {
        "name": "preview <task>",
        "summary": "Resolve exact effects and create an expiring policy preview.",
        "agent_use": "Obtain a preview ID before policy-bound execution.",
        "json": True,
    },
    {
        "name": "execute <task> --preview-id <id>",
        "summary": "Execute inputs bound to an approved preview.",
        "agent_use": "Execute without a force or policy bypass.",
        "json": True,
    },
    {
        "name": "run <task> --async",
        "summary": "Start a task in the background and return a run receipt.",
        "agent_use": "Launch long-running work and poll, wait, cancel, or read logs later.",
        "json": True,
    },
    {
        "name": "status --run-id <id>",
        "summary": "Inspect one historical run.",
        "agent_use": "Check whether a specific run has finished.",
        "json": True,
    },
    {
        "name": "runs [task]",
        "summary": "List recent run history.",
        "agent_use": "Learn previous outcomes and durations.",
        "json": True,
    },
    {
        "name": "wait <run_id>",
        "summary": "Block until a run reaches a terminal status.",
        "agent_use": "Wait intentionally instead of guessing sleep durations.",
        "json": True,
    },
    {
        "name": "logs <run_id> [--follow]",
        "summary": "Read captured async output.",
        "agent_use": "Debug long-running or failed async work.",
        "json": True,
    },
    {
        "name": "events <run_id>",
        "summary": "Read structured JSONL events recorded for a run.",
        "agent_use": "Inspect machine-readable progress or result events.",
        "json": True,
    },
    {
        "name": "cancel <run_id>",
        "summary": "Cancel a running async task.",
        "agent_use": "Stop work that is no longer needed or appears unsafe.",
        "json": True,
    },
    {
        "name": "health",
        "summary": "Summarize task health across the Docket installation.",
        "agent_use": "Check for failed, degraded, stale, or never-run tasks in one call.",
        "json": True,
    },
    {
        "name": "receipt show|verify|export <id>",
        "summary": "Inspect, verify, or export a provenance receipt.",
        "agent_use": "Verify who ran what, under which policy, and whether artifacts changed.",
        "json": True,
    },
    {
        "name": "package inspect|list",
        "summary": "Inspect trusted task-package contracts and installed integrity.",
        "agent_use": "Review provenance, schemas, effects, requirements, and checksums.",
        "json": True,
    },
]


class DocketError(Exception):
    """Raised when a Docket operation cannot complete normally.

    Carries an ``exit_code`` (the CLI exit code that should be emitted)
    and an optional structured ``payload`` for JSON consumers.
    """

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.payload = payload


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config() -> dict[str, Any]:
    try:
        return load_config()
    except ConfigError as exc:
        raise DocketError(str(exc)) from exc


def _registry(config: dict[str, Any]) -> Registry:
    return Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))


def _prepare_invocation(
    config: dict[str, Any],
    task_name: str,
    inputs: dict[str, Any] | None,
) -> tuple[
    type[Any],
    Any,
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, str],
]:
    registry = _registry(config)
    try:
        task_cls = registry.get(task_name)
    except RegistryError as exc:
        raise DocketError(str(exc)) from exc

    task = task_cls()
    task_config = get_task_config(config, task_name)
    contract_version = getattr(task_cls, "contract_version", "docket.task/v1")
    contract_fields = {
        "contract_version": contract_version,
        "task_version": getattr(task_cls, "task_version", "1"),
    }
    input_schema = getattr(task_cls, "input_schema", {})
    declared_properties = input_schema.get("properties", {}) if input_schema else {}
    static_inputs = (
        {key: task_config[key] for key in declared_properties if key in task_config}
        if isinstance(declared_properties, dict)
        else {}
    )
    supplied_inputs = {**static_inputs, **(inputs or {})}
    try:
        validate_task_schema(task_name, task_config, getattr(task_cls, "schema", {}))
        invocation_inputs = prepare_invocation_inputs(task_name, supplied_inputs, input_schema)
    except SchemaError as exc:
        payload = exc.payload(task_name=task_name, contract_version=contract_version)
        raise DocketError(str(exc), payload=payload) from exc
    effective_config = {**task_config, **invocation_inputs}
    return (
        task_cls,
        task,
        task_config,
        invocation_inputs,
        effective_config,
        contract_fields,
    )


def _declared_effects(task_cls: type[Any]) -> list[dict[str, Any]]:
    effects = list(getattr(task_cls, "effects", []) or [])
    if effects:
        return effects
    compatibility: list[dict[str, Any]] = []
    if bool(getattr(task_cls, "network", False)):
        compatibility.append(
            {"type": "network", "action": "connect", "domain": "*", "risk": "medium"}
        )
    if bool(getattr(task_cls, "destructive", False)):
        compatibility.append(
            {
                "type": "filesystem",
                "action": "mutate",
                "target": "*",
                "risk": "high",
            }
        )
    return compatibility


def _receipt_signing_key(config: dict[str, Any]) -> str | None:
    receipts = config.get("receipts", {})
    env_name = receipts.get("signing_key_env") if isinstance(receipts, dict) else None
    if not env_name:
        return None
    value = os.environ.get(str(env_name))
    if not value:
        raise DocketError(
            f"Receipt signing key environment variable '{env_name}' is not set",
            payload={
                "ok": False,
                "status": "rejected",
                "error": {
                    "code": "receipt_signing_key_missing",
                    "message": "Configured receipt signing key is unavailable",
                },
                "contract_version": "docket.task/v1",
                "exit_code": 1,
            },
        )
    return value


def _task_metadata(
    name: str,
    cls: type[Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = config or {}
    try:
        check_json_schema(name, getattr(cls, "input_schema", {}), kind="input")
        check_json_schema(name, getattr(cls, "output_schema", {}), kind="output")
    except SchemaError as exc:
        raise DocketError(str(exc), payload=exc.payload(
            task_name=name,
            contract_version=getattr(cls, "contract_version", "docket.task/v1"),
        )) from exc
    payload = {
        "name": name,
        "description": cls.description,
        "agent_notes": config.get("agent_notes", ""),
        "inputs": getattr(cls, "inputs", {}),
        "outputs": getattr(cls, "outputs", {}),
        "schema": getattr(cls, "schema", {}),
        "contract_version": getattr(cls, "contract_version", "docket.task/v1"),
        "task_version": getattr(cls, "task_version", "1"),
        "input_schema": getattr(cls, "input_schema", {}),
        "output_schema": getattr(cls, "output_schema", {}),
        "examples": getattr(cls, "examples", []),
        "defaults": getattr(cls, "defaults", {}),
        "effects": getattr(cls, "effects", []),
        "required_credentials": getattr(cls, "required_credentials", []),
        "preview_supported": bool(getattr(cls, "preview_supported", True)),
        "required_env": getattr(cls, "required_env", []),
        "destructive": bool(getattr(cls, "destructive", False)),
        "network": bool(getattr(cls, "network", False)),
        "configured": bool(config),
        "config": sanitize_with_config(config, config),
    }
    return sanitize_with_config(payload, config)


def _log_path(config: dict[str, Any], run_id: str) -> Path:
    return Path(config["logs_dir"]) / f"{run_id}.log"


def _config_path_for_child() -> str:
    from docket.config import DEFAULT_CONFIG_PATH

    return str(Path(os.environ.get("DOCKET_CONFIG", DEFAULT_CONFIG_PATH)))


def spawn_async_run(
    task_name: str,
    *,
    run_id: str,
    dry_run: bool,
    force: bool,
    inputs: dict[str, Any] | None,
    delegation_token: str,
    caller_context: dict[str, Any] | None,
    log_path: Path,
) -> subprocess.Popen[bytes]:
    """Spawn `python -m docket.cli ... run --run-id <id>` as a child process."""
    cmd = [
        sys.executable,
        "-m",
        "docket.cli",
        "--json",
        "run",
        "--run-id",
        run_id,
        "--skip-daily-guard",
    ]
    if dry_run:
        cmd.append("--dry-run")
    if force:
        cmd.append("--force")
    if inputs:
        import json

        cmd.extend(["--inputs", json.dumps(inputs, separators=(",", ":"))])
    if caller_context:
        import json

        cmd.extend(["--context", json.dumps(caller_context, separators=(",", ":"))])
    cmd.append(task_name)

    env = os.environ.copy()
    env["DOCKET_CONFIG"] = _config_path_for_child()
    env["DOCKET_DELEGATION_TOKEN"] = delegation_token
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "ab")
    try:
        kwargs: dict[str, Any] = {
            "env": env,
            "stdout": log_file,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen(cmd, **kwargs)
    finally:
        log_file.close()


def terminate_pid(pid: int) -> dict[str, Any]:
    """Best-effort terminate a process group / process by PID."""
    if os.name == "nt":
        completed = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            os.kill(pid, signal.SIGTERM)
        return {
            "method": "taskkill",
            "exit_code": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }
    try:
        os.killpg(pid, signal.SIGTERM)
        return {"method": "process_group", "signal": signal.SIGTERM}
    except ProcessLookupError:
        return {"method": "process_group", "already_exited": True}
    except OSError:
        os.kill(pid, signal.SIGTERM)
        return {"method": "process", "signal": signal.SIGTERM}


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def wait_for_pid_exit(pid: int, timeout_seconds: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not _pid_running(pid):
            return True
        time.sleep(0.1)
    return not _pid_running(pid)


def _set_run_env(
    *,
    run_id: str | None,
    task_name: str,
    state_path: str,
) -> dict[str, str | None]:
    previous = {
        "DOCKET_RUN_ID": os.environ.get("DOCKET_RUN_ID"),
        "DOCKET_TASK_NAME": os.environ.get("DOCKET_TASK_NAME"),
        "DOCKET_STATE_PATH": os.environ.get("DOCKET_STATE_PATH"),
    }
    if run_id:
        os.environ["DOCKET_RUN_ID"] = run_id
        os.environ["DOCKET_TASK_NAME"] = task_name
        os.environ["DOCKET_STATE_PATH"] = state_path
    return previous


def _restore_env(previous: dict[str, str | None]) -> None:
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _sanitize_task_result(
    result: TaskResult,
    config: dict[str, Any],
    *,
    dry_run: bool | None = None,
) -> TaskResult:
    """Sanitize a task result and derive conservative escalation defaults."""
    wake_agent = bool(result.wake_agent or not result.ok)
    severity = result.severity
    if severity not in {"debug", "info", "warning", "error", "critical"}:
        severity = "error" if not result.ok else "info"
    elif not result.ok and severity in {"debug", "info"}:
        severity = "error"
    reason = result.reason or (result.summary if wake_agent else None)
    recommended_action = result.recommended_action
    if wake_agent and not recommended_action:
        recommended_action = "Inspect the receipt, events, and task configuration."
    return TaskResult(
        ok=result.ok,
        summary=sanitize_with_config(result.summary, config),
        details=sanitize_with_config(result.details, config),
        dry_run=result.dry_run if dry_run is None else dry_run,
        wake_agent=wake_agent,
        severity=severity,
        reason=sanitize_with_config(reason, config),
        evidence=sanitize_with_config(result.evidence, config),
        recommended_action=sanitize_with_config(recommended_action, config),
    )


def _record_lifecycle_events(
    state: StateStore,
    run_record: dict[str, Any],
    result: TaskResult,
    *,
    retry_count: int,
    authorization: dict[str, Any] | None,
    receipt: dict[str, Any],
    wake_delivery: dict[str, Any],
    include_task_events: bool,
    include_start: bool,
) -> None:
    events: list[dict[str, Any]] = []
    if include_start:
        events.append(lifecycle_event(
            "run.started",
            message=f"Started task '{run_record['task_name']}'",
            data={"run_id": run_record["run_id"]},
            timestamp=run_record["started_at"],
        ))
    if authorization and authorization.get("preview_id"):
        events.append(
            lifecycle_event(
                "approval.accepted",
                message="Accepted policy-bound preview",
                data={"preview_id": authorization["preview_id"]},
            )
        )
    for attempt in range(1, retry_count + 1):
        events.append(
            lifecycle_event(
                "run.retry",
                message=f"Retrying task after failed attempt {attempt}",
                severity="warning",
                data={"failed_attempt": attempt, "next_attempt": attempt + 1},
            )
        )
    task_events = result.details.get("events")
    if include_task_events and isinstance(task_events, list):
        events.extend(
            lifecycle_event(
                "progress",
                message=str(event.get("message") or event.get("event") or "Task progress"),
                data=event,
            )
            for event in task_events
            if isinstance(event, dict)
        )
    warnings = result.details.get("warnings")
    if isinstance(warnings, list):
        events.extend(
            lifecycle_event("warning", message=str(warning), severity="warning")
            for warning in warnings
        )
    for artifact in receipt.get("artifacts", []):
        events.append(
            lifecycle_event(
                "artifact.produced",
                message=f"Recorded artifact {artifact.get('path')}",
                data=artifact,
            )
        )
    events.append(
        lifecycle_event(
            "run.completed",
            message=result.summary,
            severity="info" if result.ok else "error",
            data={"ok": result.ok, "exit_code": result.exit_code},
            timestamp=run_record["finished_at"],
        )
    )
    events.append(
        lifecycle_event(
            "verification.completed",
            message=f"Verification state: {receipt['verification']['state']}",
            severity="error" if receipt["verification"]["state"] == "failed" else "info",
            data={
                "receipt_id": receipt["receipt_id"],
                "state": receipt["verification"]["state"],
            },
        )
    )
    if result.wake_agent:
        events.append(
            lifecycle_event(
                "escalation.required",
                message=result.reason or result.summary,
                severity=result.severity,
                data={
                    "reason": result.reason,
                    "evidence": result.evidence,
                    "recommended_action": result.recommended_action,
                    "delivery": wake_delivery,
                },
            )
        )
    state.add_events(run_record["run_id"], events)


def _poll_recommendation(duration_stats: dict[str, Any]) -> dict[str, Any]:
    if duration_stats.get("sample_size", 0) <= 0:
        return {"next_check_after_seconds": 5}
    median = float(duration_stats.get("median_seconds", 5))
    p90 = float(duration_stats.get("p90_seconds", median))
    return {
        "next_check_after_seconds": max(1, min(int(median / 4), 300)),
        "estimated_duration_seconds": median,
        "p90_duration_seconds": p90,
    }


def _cron_interval_seconds(schedule: str) -> float | None:
    parts = schedule.strip().split()
    if len(parts) != 5:
        return None
    minute, hour, day_of_month, month, day_of_week = parts
    if minute.startswith("*/") and hour == day_of_month == month == day_of_week == "*":
        return _positive_int_seconds(minute[2:], 60)
    if minute == "0" and hour.startswith("*/") and day_of_month == month == day_of_week == "*":
        return _positive_int_seconds(hour[2:], 3600)
    if minute not in {"*", ""} and hour == "*" and day_of_month == month == day_of_week == "*":
        return 3600
    if minute not in {"*", ""} and hour not in {"*", ""}:
        if day_of_month == month == day_of_week == "*":
            return 86400
        if day_of_week != "*" and day_of_month == "*" and month == "*":
            return 7 * 86400
        if day_of_month != "*" and month == "*" and day_of_week == "*":
            return 31 * 86400
    return None


def _positive_int_seconds(value: str, multiplier: int) -> float | None:
    try:
        number = int(value)
    except ValueError:
        return None
    if number <= 0:
        return None
    return float(number * multiplier)


def _consecutive_failures(runs: list[dict[str, Any]]) -> int:
    count = 0
    for run_record in runs:
        if run_record["status"] == "succeeded" or run_record["exit_code"] in (0, 2):
            break
        if run_record["status"] in {"failed", "timed_out", "cancelled"} or (
            run_record["exit_code"] not in (None, 0, 2)
        ):
            count += 1
    return count


# ---------------------------------------------------------------------------
# Public core operations
# ---------------------------------------------------------------------------


def list_tasks() -> list[dict[str, Any]]:
    """Return all discovered tasks with their latest state."""
    config = _config()
    registry = _registry(config)
    try:
        tasks = registry.discover()
    except RegistryError as exc:
        raise DocketError(str(exc)) from exc

    entries: list[dict[str, Any]] = []
    with StateStore(config["state_dir"]) as state:
        for name, cls in sorted(tasks.items()):
            rec = state.get(name)
            entries.append(
                {
                    "name": name,
                    "description": cls.description,
                    "last_run": rec,
                }
            )
    return entries


def describe_task(task_name: str) -> dict[str, Any]:
    """Return metadata for a single task. Raises :class:`DocketError`."""
    config = _config()
    registry = _registry(config)
    try:
        task_cls = registry.get(task_name)
    except RegistryError as exc:
        raise DocketError(str(exc)) from exc
    task_config = get_task_config(config, task_name)
    return _task_metadata(task_cls.name, task_cls, task_config)


def capabilities() -> dict[str, Any]:
    """Return the agent-facing capabilities payload."""
    config = _config()
    registry = _registry(config)
    try:
        tasks = registry.discover()
    except RegistryError as exc:
        raise DocketError(str(exc)) from exc

    task_payload = [
        _task_metadata(name, cls, get_task_config(config, name) or None)
        for name, cls in sorted(tasks.items())
    ]
    payload = {
        "tool": "docket",
        "version": __version__,
        "agent_contract_version": 1,
        "config": {
            "state_dir": config["state_dir"],
            "tasks_dir": config["tasks_dir"],
            "logs_dir": config["logs_dir"],
            "packages_dir": config["packages_dir"],
        },
        "commands": COMMAND_CAPABILITIES,
        "tasks": task_payload,
    }
    return sanitize_with_config(payload, config)


def sanitize_for_agent(value: Any) -> Any:
    """Return a redacted representation safe for an agent-facing interface."""
    config = _config()
    return sanitize_with_config(value, config)


def receipt_status(receipt_or_run_id: str) -> dict[str, Any]:
    """Return one sanitized provenance receipt by receipt or run ID."""
    config = _config()
    with StateStore(config["state_dir"]) as state:
        receipt = state.get_receipt(receipt_or_run_id)
    if receipt is None:
        raise DocketError(
            f"Receipt '{receipt_or_run_id}' was not found",
            payload={
                "ok": False,
                "status": "not_found",
                "error": {"code": "receipt_not_found", "message": "Receipt was not found"},
                "exit_code": 1,
            },
        )
    return sanitize_with_config(receipt, config)


def verify_receipt(receipt_or_run_id: str, *, verify_artifacts: bool = True) -> dict[str, Any]:
    """Verify receipt integrity, signature, chain link, and current artifacts."""
    config = _config()
    signing_key = _receipt_signing_key(config)
    try:
        with StateStore(config["state_dir"]) as state:
            integrity = state.verify_receipt(receipt_or_run_id, signing_key=signing_key)
            receipt = state.get_receipt(receipt_or_run_id)
    except StateError as exc:
        raise DocketError(str(exc)) from exc
    assert receipt is not None
    artifact_result = (
        verify_receipt_artifacts(receipt)
        if verify_artifacts
        else {"ok": True, "state": "not_checked", "checks": []}
    )
    return sanitize_with_config(
        {
            "ok": integrity["ok"] and artifact_result["ok"],
            "status": "verified" if integrity["ok"] and artifact_result["ok"] else "failed",
            "integrity": integrity,
            "artifacts": artifact_result,
            "exit_code": 0 if integrity["ok"] and artifact_result["ok"] else 1,
        },
        config,
    )


def task_status(
    task_name: str | None = None,
    *,
    run_id: str | None = None,
) -> Any:
    """Return latest task state, a single task's state, or one historical run."""
    config = _config()
    with StateStore(config["state_dir"]) as state:
        if run_id:
            rec = state.get_run(run_id)
            if rec is None:
                raise DocketError(
                    f"Run '{run_id}' was not found.",
                    payload={"run_id": run_id, "status": "not_found"},
                )
            return rec
        if task_name:
            rec = state.get(task_name)
            if rec is None:
                return {"task": task_name, "status": "never_run"}
            return rec
        return state.list_all()


def task_runs(task_name: str | None = None, *, limit: int = 20) -> list[dict[str, Any]]:
    """Return recent historical task runs."""
    config = _config()
    with StateStore(config["state_dir"]) as state:
        return state.list_runs(task_name=task_name, limit=limit)


def wait_for_run(
    run_id: str,
    *,
    timeout: float | None = None,
    poll_interval: float = 1.0,
) -> dict[str, Any]:
    """Block until *run_id* hits a terminal status, then return the record.

    Raises :class:`DocketError` for unknown runs, wait timeouts, and
    completed runs whose ``exit_code`` is non-zero.
    """
    config = _config()
    deadline = None if timeout is None else time.monotonic() + max(timeout, 0)

    with StateStore(config["state_dir"]) as state:
        while True:
            rec = state.get_run(run_id)
            if rec is None:
                raise DocketError(
                    f"Run '{run_id}' was not found.",
                    payload={"run_id": run_id, "status": "not_found"},
                )

            if rec["status"] in TERMINAL_STATUSES:
                exit_code = rec["exit_code"] if rec["exit_code"] is not None else 1
                if exit_code != 0:
                    raise DocketError(
                        rec["summary"] or f"Run '{run_id}' ended with exit code {exit_code}.",
                        exit_code=exit_code,
                        payload=rec,
                    )
                return rec

            if deadline is not None and time.monotonic() >= deadline:
                payload = {
                    "run_id": run_id,
                    "task_name": rec["task_name"],
                    "status": "wait_timeout",
                    "last_seen_status": rec["status"],
                }
                raise DocketError(
                    f"Timed out waiting for run '{run_id}' (last status: {rec['status']}).",
                    payload=payload,
                )

            time.sleep(max(poll_interval, 0.1))


def run_logs(run_id: str, *, tail: int | None = None) -> dict[str, Any]:
    """Return captured stdout/stderr for an async run."""
    config = _config()
    with StateStore(config["state_dir"]) as state:
        rec = state.get_run(run_id)

    if rec is None:
        raise DocketError(
            f"Run '{run_id}' was not found.",
            payload={"run_id": run_id, "status": "not_found"},
        )

    log_path_raw = rec["details"].get("log_path")
    if not log_path_raw:
        raise DocketError(
            f"Run '{run_id}' has no captured log.",
            payload={"run_id": run_id, "status": "no_log"},
        )

    log_path = Path(log_path_raw)
    if not log_path.exists():
        raise DocketError(
            f"Log file does not exist: {log_path}",
            payload={"run_id": run_id, "status": "log_missing", "path": str(log_path)},
        )

    text = log_path.read_text(errors="replace")
    if tail is not None:
        if tail <= 0:
            text = ""
        else:
            lines = text.splitlines(keepends=True)
            text = "".join(lines[-tail:])

    return {
        "run_id": run_id,
        "status": "ok",
        "path": str(log_path),
        "content": text,
    }


def run_events(
    run_id: str,
    *,
    limit: int = 500,
    after_cursor: int = 0,
) -> list[dict[str, Any]]:
    """Return structured events for a run, ordered by event index."""
    config = _config()
    with StateStore(config["state_dir"]) as state:
        rec = state.get_run(run_id)
        if rec is None:
            raise DocketError(
                f"Run '{run_id}' was not found.",
                payload={"run_id": run_id, "status": "not_found"},
            )
        return state.list_events(run_id, limit=limit, after_cursor=after_cursor)


def cancel_run(
    run_id: str,
    *,
    _terminate: Callable[[int], dict[str, Any]] | None = None,
    _wait_for_exit: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Cancel a running async run by terminating its child process.

    The ``_terminate`` and ``_wait_for_exit`` parameters exist so callers
    (notably the CLI) can substitute test-patched helpers.
    """
    terminate = _terminate or terminate_pid
    wait_for_exit = _wait_for_exit or wait_for_pid_exit
    config = _config()

    with StateStore(config["state_dir"]) as state:
        rec = state.get_run(run_id)
        if rec is None:
            raise DocketError(
                f"Run '{run_id}' was not found.",
                payload={"run_id": run_id, "status": "not_found"},
            )

        if rec["status"] != "running":
            return {**rec, "cancelled": False}

        pid = rec["details"].get("pid")
        if not isinstance(pid, int):
            msg = f"Run '{run_id}' does not have a cancellable PID."
            raise DocketError(
                msg,
                payload={"run_id": run_id, "status": "not_cancellable", "error": msg},
            )

        try:
            termination = terminate(pid)
        except OSError as exc:
            msg = f"Failed to terminate PID {pid}: {exc}"
            raise DocketError(
                msg,
                payload={"run_id": run_id, "status": "cancel_failed", "error": msg},
            ) from exc

        stopped = wait_for_exit(pid)
        if stopped:
            rec = state.complete_run(
                run_id,
                exit_code=130,
                summary=f"Cancelled async run (PID {pid})",
                details={"cancelled": True, "termination": termination},
                status="cancelled",
            )
        else:
            rec = state.update_run(
                run_id,
                status="cancel_requested",
                summary=f"Cancellation requested for PID {pid}, but it is still running",
                details={
                    **rec["details"],
                    "cancelled": False,
                    "cancel_requested": True,
                    "termination": termination,
                },
            )

    return {**rec, "cancelled": stopped}


def health() -> dict[str, Any]:
    """Summarize task health from latest state and run history."""
    config = _config()
    registry = _registry(config)
    try:
        tasks = registry.discover()
    except RegistryError as exc:
        raise DocketError(str(exc)) from exc

    categories: dict[str, list[str]] = {
        "healthy": [],
        "degraded": [],
        "failed": [],
        "stale": [],
        "never_run": [],
    }
    details: dict[str, dict[str, Any]] = {}
    now = datetime.now(timezone.utc)

    with StateStore(config["state_dir"]) as state:
        configured_tasks = config.get("tasks", {}) if isinstance(config.get("tasks"), dict) else {}
        for name in sorted(tasks):
            task_config = get_task_config(config, name)
            latest = state.get(name)
            runs = state.list_runs(task_name=name, limit=10)
            # Health should report operational tasks, not every built-in starter
            # task merely because it is discoverable. Skip built-ins that have
            # never been configured and have no recorded state/history.
            if name not in configured_tasks and latest is None and not runs:
                continue
            consecutive_failures = _consecutive_failures(runs)
            task_detail: dict[str, Any] = {
                "last_run": latest,
                "consecutive_failures": consecutive_failures,
            }

            if latest is None:
                category = "never_run"
            elif latest["exit_code"] not in (0, 2):
                category = "failed"
            else:
                category = "healthy"
                interval_seconds = None
                schedule = task_config.get("schedule")
                if isinstance(schedule, str):
                    interval_seconds = _cron_interval_seconds(schedule)
                    task_detail["schedule"] = schedule
                    task_detail["schedule_interval_seconds"] = interval_seconds
                if interval_seconds:
                    last_run = datetime.fromisoformat(latest["last_run"])
                    if last_run.tzinfo is None:
                        last_run = last_run.replace(tzinfo=timezone.utc)
                    age = now - last_run
                    task_detail["seconds_since_last_run"] = round(age.total_seconds(), 3)
                    if age > timedelta(seconds=2 * interval_seconds):
                        category = "stale"
                if category == "healthy" and any(
                    run["status"] in {"failed", "timed_out", "cancelled"}
                    or run["exit_code"] not in (None, 0, 2)
                    for run in runs[1:5]
                ):
                    category = "degraded"

            task_detail["category"] = category
            details[name] = task_detail
            categories[category].append(name)

    summary = ", ".join(
        f"{len(categories[name])} {name.replace('_', ' ')}"
        for name in ("healthy", "degraded", "failed", "stale", "never_run")
    )
    return {**categories, "summary": summary, "details": details}


def doctor(*, agent: bool = False) -> dict[str, Any]:
    """Health check for the Docket installation itself."""
    config = _config()
    checks: list[dict[str, Any]] = []
    all_ok = True

    import docket.config as cfg_mod

    config_file = str(
        Path(os.environ.get("DOCKET_CONFIG") or cfg_mod.DEFAULT_CONFIG_PATH).expanduser()
    )
    if os.path.isfile(config_file):
        checks.append({"check": "config_file", "status": "ok", "path": config_file})
    else:
        checks.append({"check": "config_file", "status": "missing", "path": config_file})
        all_ok = False

    try:
        state = StateStore(config["state_dir"])
        state._connect()
        checks.append({"check": "state_db", "status": "ok", "path": config["state_dir"]})
        state.close()
    except StateError as exc:
        checks.append({"check": "state_db", "status": "error", "error": str(exc)})
        all_ok = False

    try:
        registry = _registry(config)
        tasks = registry.discover()
        checks.append({"check": "task_discovery", "status": "ok", "tasks_found": len(tasks)})
    except RegistryError as exc:
        checks.append({"check": "task_discovery", "status": "error", "error": str(exc)})
        all_ok = False

    tasks_dir = config.get("tasks_dir", "")
    if tasks_dir and os.path.isdir(tasks_dir):
        checks.append({"check": "tasks_dir", "status": "ok", "path": tasks_dir})
    elif tasks_dir:
        checks.append({"check": "tasks_dir", "status": "missing", "path": tasks_dir})

    if agent:
        agent_checks = _agent_doctor_checks(config)
        agent_ok = all(check["ok"] for check in agent_checks)
        all_ok = all_ok and agent_ok
        return {
            "ok": all_ok,
            "healthy": all_ok,
            "checks": agent_checks,
            "installation_checks": checks,
        }

    return {"ok": all_ok, "checks": checks}


def _agent_doctor_checks(config: dict[str, Any]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    try:
        load_config()
        checks.append({"name": "config_valid", "ok": True})
    except ConfigError as exc:
        checks.append({"name": "config_valid", "ok": False, "detail": str(exc)})

    try:
        with StateStore(config["state_dir"]) as state:
            state.list_all()
        checks.append({"name": "state_db_accessible", "ok": True})
    except StateError as exc:
        checks.append({"name": "state_db_accessible", "ok": False, "detail": str(exc)})

    try:
        registry = _registry(config)
        tasks = registry.discover()
        checks.append({"name": "task_discovery", "ok": True, "detail": f"{len(tasks)} tasks"})
    except RegistryError as exc:
        checks.append({"name": "task_discovery", "ok": False, "detail": str(exc)})
        tasks = {}

    task_configs = config.get("tasks", {})
    task_configs = task_configs if isinstance(task_configs, dict) else {}
    with StateStore(config["state_dir"]) as state:
        for task_name in sorted(tasks):
            task_config = get_task_config(config, task_name)
            if task_config.get("type") == "command":
                ok, detail = _command_exists(task_config.get("command"))
                checks.append(
                    {"name": f"{task_name}:command_exists", "ok": ok, "detail": detail}
                )

            if task_config.get("tool") == "rclone" and isinstance(task_config.get("remote"), str):
                ok, detail = _rclone_remote_exists(task_config["remote"])
                checks.append(
                    {"name": f"{task_name}:rclone_remote_exists", "ok": ok, "detail": detail}
                )

            for env_name in task_config.get("required_env", []):
                ok = bool(os.environ.get(env_name))
                detail = "set" if ok else "missing or empty"
                checks.append(
                    {"name": f"{task_name}:env:{env_name}", "ok": ok, "detail": detail}
                )

            if "schedule" in task_config:
                ok, detail = _timer_active(task_name)
                checks.append({"name": f"{task_name}:timer_active", "ok": ok, "detail": detail})

            runs = state.list_runs(task_name=task_name, limit=3)
            if len(runs) == 3 and all(
                run["status"] in {"failed", "timed_out", "cancelled"}
                or run["exit_code"] not in (None, 0, 2)
                for run in runs
            ):
                checks.append(
                    {
                        "name": f"{task_name}:last_3_runs_all_failed",
                        "ok": False,
                        "detail": f"3 consecutive failures, last at {runs[0]['finished_at']}",
                    }
                )
            elif runs:
                checks.append(
                    {
                        "name": f"{task_name}:failure_pattern",
                        "ok": True,
                        "detail": "no last-3 failure streak",
                    }
                )

    for task_name in sorted(set(task_configs) - set(tasks)):
        checks.append(
            {"name": f"{task_name}:configured_task_discovered", "ok": False, "detail": "not found"}
        )

    return checks


def _command_exists(command_config: Any) -> tuple[bool, str]:
    command = command_config[0] if isinstance(command_config, list) else command_config
    if not isinstance(command, str) or not command:
        return False, "command is missing"
    path = Path(command)
    if path.is_absolute() or path.parent != Path("."):
        return (path.exists() and os.access(path, os.X_OK), f"{command} checked")
    found = shutil.which(command)
    if found:
        return True, f"{found} found"
    return False, f"{command} not found in PATH"


def _rclone_remote_exists(remote: str) -> tuple[bool, str]:
    import re

    remote_name = remote.split(":", 1)[0]
    if not remote_name:
        return False, "remote is empty"
    rclone = shutil.which("rclone")
    if not rclone:
        return False, "rclone not found in PATH"
    try:
        completed = subprocess.run(
            [rclone, "config", "show"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "rclone config show timed out"
    if completed.returncode != 0:
        return False, completed.stderr.strip() or "rclone config show failed"
    pattern = re.compile(rf"^\[{re.escape(remote_name)}\]\s*$", re.MULTILINE)
    if pattern.search(completed.stdout):
        return True, f"remote '{remote_name}' found"
    return False, f"remote '{remote_name}' not found"


def _timer_active(task_name: str) -> tuple[bool, str]:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False, "systemctl not found"
    unit = f"docket-{task_name}.timer"
    completed = subprocess.run(
        [systemctl, "--user", "is-active", unit],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    status_text = completed.stdout.strip() or completed.stderr.strip() or "unknown"
    return completed.returncode == 0 and status_text == "active", f"{unit}: {status_text}"


# ---------------------------------------------------------------------------
# run_task — the most complex operation
# ---------------------------------------------------------------------------


def _run_dependencies(
    *,
    task_name: str,
    task_config: dict[str, Any],
    dry_run: bool,
    spawn_async: Callable[..., subprocess.Popen[bytes]],
) -> tuple[bool, list[dict[str, Any]], str | None]:
    dependencies = task_config.get("depends_on", [])
    if not dependencies:
        return True, [], None
    if not isinstance(dependencies, list):
        return False, [], "depends_on must be a list"

    results: list[dict[str, Any]] = []
    for dependency in dependencies:
        if not isinstance(dependency, str):
            return False, results, "depends_on must contain only task names"
        try:
            payload = run_task(
                dependency,
                dry_run=dry_run,
                force=False,
                spawn_async=spawn_async,
            )
        except DocketError as exc:
            payload = exc.payload if isinstance(exc.payload, dict) else {}
            payload = {**payload}
            payload.setdefault("task", dependency)
            payload.setdefault("exit_code", exc.exit_code)
            payload.setdefault("status", "failed")
            results.append(payload)
            return False, results, f'predecessor "{dependency}" failed'
        payload = {**payload}
        payload.setdefault("task", dependency)
        results.append(payload)
        succeeded = payload.get("exit_code") in (0, 2) and payload.get("status") != "failed"
        if not succeeded:
            return False, results, f'predecessor "{dependency}" failed'
    return True, results, None


def _policy_failure(
    task_name: str,
    contract_fields: dict[str, str],
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> DocketError:
    payload = {
        **contract_fields,
        "ok": False,
        "status": "rejected",
        "task": task_name,
        "error": {"code": code, "message": message, **(details or {})},
        "exit_code": 1,
    }
    return DocketError(message, payload=payload)


def preview_task(
    task_name: str,
    *,
    inputs: dict[str, Any] | None = None,
    caller_context: dict[str, Any] | None = None,
    requester_identity_bound: bool = False,
) -> dict[str, Any]:
    """Create a deterministic, expiring effect plan for a typed invocation."""
    config = _config()
    (
        task_cls,
        task,
        task_config,
        invocation_inputs,
        effective_config,
        contract_fields,
    ) = _prepare_invocation(config, task_name, inputs)
    if not bool(getattr(task_cls, "preview_supported", True)):
        raise _policy_failure(
            task_name,
            contract_fields,
            code="preview_not_supported",
            message=f"Task '{task_name}' does not support preview",
        )

    try:
        effects = resolve_effects(
            _declared_effects(task_cls),
            inputs=invocation_inputs,
            config=effective_config,
        )
        policy_decision = evaluate_policy(effects, config.get("policy"))
    except PolicyError as exc:
        raise _policy_failure(
            task_name,
            contract_fields,
            code="invalid_effect_or_policy",
            message=str(exc),
        ) from exc

    try:
        result = task.dry_run(effective_config)
    except Exception as exc:
        result = TaskResult(
            ok=False,
            summary=f"Preview raised unexpected error: {exc}",
            dry_run=True,
        )
    try:
        validate_json_schema(
            task_name,
            result.details,
            getattr(task_cls, "output_schema", {}),
            kind="output",
        )
    except SchemaError as exc:
        result = TaskResult(
            ok=False,
            summary=str(exc),
            details={"error": exc.payload(
                task_name=task_name,
                contract_version=contract_fields["contract_version"],
            )["error"]},
            dry_run=True,
        )
    result = _sanitize_task_result(result, effective_config, dry_run=True)
    if not result.ok:
        policy_decision = {
            **policy_decision,
            "decision": "deny",
            "reasons": [*policy_decision["reasons"], "task preview failed"],
        }

    policy = config.get("policy", {})
    ttl_seconds = float(policy.get("approval_ttl_seconds", 900))
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
    safe_inputs = sanitize_with_config(invocation_inputs, effective_config)
    safe_effects = sanitize_with_config(effects, effective_config)
    preview_result = {
        "ok": result.ok,
        "summary": result.summary,
        "details": result.details,
        "dry_run": True,
        "exit_code": result.exit_code,
    }
    requester = {
        **normalize_context(caller_context),
        "identity_bound": bool(requester_identity_bound),
    }
    with StateStore(config["state_dir"]) as state:
        preview = state.create_preview(
            task_name=task_name,
            task_version=contract_fields["task_version"],
            contract_version=contract_fields["contract_version"],
            policy_version=policy_decision["policy_version"],
            policy_hash=policy_decision["policy_hash"],
            policy_decision=policy_decision["decision"],
            input_hash=canonical_hash(invocation_inputs),
            config_hash=canonical_hash(sanitize_with_config(task_config, task_config)),
            inputs=safe_inputs,
            effects=safe_effects,
            preview_result=preview_result,
            requester=requester,
            expires_at=expires_at,
        )
    return {
        **contract_fields,
        "ok": result.ok and policy_decision["decision"] != "deny",
        "status": "previewed" if policy_decision["decision"] != "deny" else "denied",
        "task": task_name,
        "preview_id": preview["preview_id"],
        "created_at": preview["created_at"],
        "expires_at": preview["expires_at"],
        "inputs": safe_inputs,
        "effects": safe_effects,
        "requester": requester,
        "policy": policy_decision,
        "approval_required": policy_decision["decision"] == "approval_required",
        "preview": preview_result,
        "exit_code": 0 if policy_decision["decision"] != "deny" else 1,
    }


def approve_task_preview(preview_id: str, *, approved_by: str) -> dict[str, Any]:
    """Record an operator approval for one exact, unexpired preview."""
    config = _config()
    try:
        with StateStore(config["state_dir"]) as state:
            preview = state.approve_preview(preview_id, approved_by=approved_by)
    except StateError as exc:
        raise DocketError(str(exc)) from exc
    return sanitize_with_config(
        {
            "ok": True,
            "status": "approved",
            "preview_id": preview_id,
            "task": preview["task_name"],
            "approved_at": preview["approved_at"],
            "approved_by": preview["approved_by"],
            "expires_at": preview["expires_at"],
            "contract_version": preview["contract_version"],
            "task_version": preview["task_version"],
            "exit_code": 0,
        },
        config,
    )


def preview_status(preview_id: str) -> dict[str, Any]:
    """Return the safe exact preview needed by an isolated approver."""
    config = _config()
    with StateStore(config["state_dir"]) as state:
        preview = state.get_preview(preview_id)
    if preview is None:
        raise DocketError(f"Preview '{preview_id}' was not found")
    return sanitize_with_config(preview, config)


def approve_task_preview_as_agent(
    preview_id: str,
    *,
    approver_id: str,
    reason: str,
) -> dict[str, Any]:
    """Approve an exact preview under a configured, signed agent scope."""
    config = _config()
    try:
        with StateStore(config["state_dir"]) as state:
            preview = state.get_preview(preview_id)
            if preview is None:
                raise StateError(f"Unknown preview_id: {preview_id}")
            if preview["policy_decision"] != "approval_required":
                raise ApprovalError("Delegated approval is only valid when policy requires it")
            safe_reason = sanitize_with_config(reason, config)
            if not isinstance(safe_reason, str):
                raise ApprovalError("Delegated approval reason must be a string")
            approval = create_agent_approval(
                preview,
                config=config,
                approver_id=approver_id,
                reason=safe_reason,
            )
            preview = state.approve_preview_as_agent(
                preview_id,
                approved_by=approver_id,
                approval=approval,
            )
    except (ApprovalError, StateError, KeyError, TypeError, ValueError) as exc:
        raise DocketError(str(exc)) from exc
    return sanitize_with_config(
        {
            "ok": True,
            "status": "approved",
            "preview_id": preview_id,
            "task": preview["task_name"],
            "approval_kind": "agent",
            "approved_at": preview["approved_at"],
            "approved_by": preview["approved_by"],
            "approval_reason": preview["approval_reason"],
            "approval_expires_at": preview["approval_expires_at"],
            "approval_contract_version": preview["approval_contract_version"],
            "approval_scope_hash": preview["approval_scope_hash"],
            "approval_signature_algorithm": preview["approval_signature_algorithm"],
            "approval_signature": preview["approval_signature"],
            "requester": preview["requester"],
            "contract_version": preview["contract_version"],
            "task_version": preview["task_version"],
            "exit_code": 0,
        },
        config,
    )


def _authorize_execution(
    *,
    state: StateStore,
    config: dict[str, Any],
    task_name: str,
    task_cls: type[Any],
    task_config: dict[str, Any],
    invocation_inputs: dict[str, Any],
    effective_config: dict[str, Any],
    contract_fields: dict[str, str],
    preview_id: str | None,
    caller_context: dict[str, Any] | None,
) -> dict[str, Any]:
    try:
        effects = resolve_effects(
            _declared_effects(task_cls),
            inputs=invocation_inputs,
            config=effective_config,
        )
        decision = evaluate_policy(effects, config.get("policy"))
    except PolicyError as exc:
        raise _policy_failure(
            task_name,
            contract_fields,
            code="invalid_effect_or_policy",
            message=str(exc),
        ) from exc
    if decision["decision"] == "deny":
        raise _policy_failure(
            task_name,
            contract_fields,
            code="policy_denied",
            message=f"Policy denied execution of task '{task_name}'",
            details={"reasons": decision["reasons"]},
        )

    preview_required = bool(config.get("policy", {}).get("enforce_preview", False))
    preview_required = preview_required or decision["decision"] == "approval_required"
    if not preview_id:
        if preview_required:
            raise _policy_failure(
                task_name,
                contract_fields,
                code="preview_required",
                message=f"Task '{task_name}' requires an approved preview",
            )
        return {
            "preview_id": None,
            "effects": sanitize_with_config(effects, effective_config),
            "policy": decision,
        }

    preview = state.get_preview(preview_id)
    if preview is None:
        raise _policy_failure(
            task_name,
            contract_fields,
            code="preview_not_found",
            message=f"Preview '{preview_id}' was not found",
        )
    checks = {
        "task": preview["task_name"] == task_name,
        "task_version": preview["task_version"] == contract_fields["task_version"],
        "contract_version": preview["contract_version"] == contract_fields["contract_version"],
        "policy": preview["policy_hash"] == decision["policy_hash"],
        "inputs": preview["input_hash"] == canonical_hash(invocation_inputs),
        "config": preview["config_hash"]
        == canonical_hash(sanitize_with_config(task_config, task_config)),
        "effects": preview["effects"] == sanitize_with_config(effects, effective_config),
    }
    changed = [name for name, matches in checks.items() if not matches]
    if preview["expired"]:
        changed.append("expiry")
    if preview["used_at"]:
        changed.append("already_used")
    if not preview["preview_result"].get("ok", False):
        changed.append("preview_result")
    if changed:
        raise _policy_failure(
            task_name,
            contract_fields,
            code="preview_mismatch",
            message=f"Preview '{preview_id}' is no longer valid",
            details={"changed": changed},
        )
    if decision["decision"] == "approval_required" and not preview["approved_at"]:
        raise _policy_failure(
            task_name,
            contract_fields,
            code="approval_required",
            message=f"Preview '{preview_id}' requires approval",
        )
    if preview.get("approval_kind") == "agent":
        try:
            verify_agent_approval(preview, config=config)
        except (ApprovalError, KeyError, TypeError, ValueError) as exc:
            raise _policy_failure(
                task_name,
                contract_fields,
                code="agent_approval_invalid",
                message=str(exc) or "Delegated approval is invalid",
            ) from exc
        requester_id = str((preview.get("requester") or {}).get("caller_id", "unknown"))
        executor_id = str(normalize_context(caller_context).get("caller_id", "unknown"))
        if executor_id != requester_id:
            raise _policy_failure(
                task_name,
                contract_fields,
                code="requester_mismatch",
                message="Delegated approval may only be executed by its bound requester",
            )
    return {
        "preview_id": preview_id,
        "effects": sanitize_with_config(effects, effective_config),
        "policy": decision,
        "approval_kind": preview.get("approval_kind") or "operator",
        "approved_by": preview.get("approved_by"),
    }


def _consume_preview(
    state: StateStore,
    preview_id: str | None,
    *,
    task_name: str,
    contract_fields: dict[str, str],
) -> None:
    if not preview_id:
        return
    try:
        state.mark_preview_used(preview_id)
    except StateError as exc:
        raise _policy_failure(
            task_name,
            contract_fields,
            code="preview_mismatch",
            message=f"Preview '{preview_id}' is no longer valid",
            details={"changed": ["already_used"]},
        ) from exc


def run_task(
    task_name: str,
    *,
    dry_run: bool = False,
    force: bool = False,
    async_mode: bool = False,
    existing_run_id: str | None = None,
    skip_daily_guard: bool = False,
    spawn_async: Callable[..., subprocess.Popen[bytes]] | None = None,
    inputs: dict[str, Any] | None = None,
    preview_id: str | None = None,
    caller_context: dict[str, Any] | None = None,
    delegation_token: str | None = None,
) -> dict[str, Any]:
    """Execute a task and return a structured result.

    The returned dict mirrors the JSON payload produced by ``docket run``
    in ``--json`` mode. ``exit_code`` (0 success, 1 failure, 2 dry-run)
    is included for callers that need to surface it.

    Raises :class:`DocketError` for unrecoverable conditions: unknown
    task, schema validation failure, or a failed async spawn.
    """
    spawn = spawn_async or spawn_async_run
    config = _config()
    (
        task_cls,
        task,
        task_config,
        invocation_inputs,
        effective_config,
        contract_fields,
    ) = _prepare_invocation(config, task_name, inputs)
    contract_version = contract_fields["contract_version"]
    signing_key = _receipt_signing_key(config)
    authorization: dict[str, Any] | None = None
    env_delegation_token = os.environ.pop("DOCKET_DELEGATION_TOKEN", None)
    effective_delegation_token = delegation_token or env_delegation_token
    if existing_run_id:
        if not effective_delegation_token:
            raise _policy_failure(
                task_name,
                contract_fields,
                code="delegation_required",
                message="Async child execution requires a one-time delegation token",
            )
        try:
            with StateStore(config["state_dir"]) as delegation_state:
                delegation = delegation_state.consume_delegation(
                    existing_run_id,
                    task_name=task_name,
                    token_hash=canonical_hash(effective_delegation_token),
                    input_hash=canonical_hash(invocation_inputs),
                    config_hash=canonical_hash(
                        sanitize_with_config(task_config, task_config)
                    ),
                )
        except StateError as exc:
            raise _policy_failure(
                task_name,
                contract_fields,
                code="invalid_delegation",
                message=str(exc),
            ) from exc
        authorization = delegation.get("authorization")
        caller_context = delegation.get("caller_context") or caller_context
    elif not dry_run:
        with StateStore(config["state_dir"]) as authorization_state:
            authorization = _authorize_execution(
                state=authorization_state,
                config=config,
                task_name=task_name,
                task_cls=task_cls,
                task_config=task_config,
                invocation_inputs=invocation_inputs,
                effective_config=effective_config,
                contract_fields=contract_fields,
                preview_id=preview_id,
                caller_context=caller_context,
            )

    if not existing_run_id:
        deps_ok, dep_results, skip_reason = _run_dependencies(
            task_name=task_name,
            task_config=task_config,
            dry_run=dry_run,
            spawn_async=spawn,
        )
        if not deps_ok:
            details = {"reason": skip_reason, "dependencies": dep_results}
            with StateStore(config["state_dir"]) as state:
                run_record = state.record(
                    task_name=task_name,
                    exit_code=0,
                    summary=f"Skipped: {skip_reason}",
                    details=details,
                    dry_run=dry_run,
                    status="skipped",
                )
            return {
                **contract_fields,
                "ok": False,
                "status": "skipped",
                "task": task_name,
                "run_id": run_record["run_id"],
                "summary": f"Skipped: {skip_reason}",
                "details": details,
                "dry_run": dry_run,
                "exit_code": 0,
            }

    with StateStore(config["state_dir"]) as state:
        duration_stats = state.duration_stats(task_name)

        if not dry_run and not force and not skip_daily_guard:
            prev = state.get(task_name)
            if prev and prev["exit_code"] == 0 and not prev["dry_run"]:
                last = datetime.fromisoformat(prev["last_run"])
                now = datetime.now(timezone.utc)
                if last.date() == now.date():
                    return {
                        **contract_fields,
                        "skipped": True,
                        "reason": "already_ran_today",
                        "task": task_name,
                        "exit_code": 0,
                    }

        preview_to_consume = (
            str(authorization["preview_id"])
            if authorization and authorization.get("preview_id") and not existing_run_id
            else None
        )

        if async_mode:
            _consume_preview(
                state,
                preview_to_consume,
                task_name=task_name,
                contract_fields=contract_fields,
            )
            recommendation = _poll_recommendation(duration_stats)
            child_token = secrets.token_urlsafe(32)
            safe_context = sanitize_with_config(
                normalize_context(caller_context),
                effective_config,
            )
            delegation_record = {
                "token_hash": canonical_hash(child_token),
                "input_hash": canonical_hash(invocation_inputs),
                "config_hash": canonical_hash(
                    sanitize_with_config(task_config, task_config)
                ),
                "authorization": authorization,
                "caller_context": safe_context,
            }
            run_record = state.start_run(
                task_name,
                summary="Task started asynchronously",
                details={
                    "mode": "async",
                    "delegation": delegation_record,
                    **recommendation,
                },
                dry_run=dry_run,
            )
            log_path = _log_path(config, run_record["run_id"])
            try:
                proc = spawn(
                    task_name,
                    run_id=run_record["run_id"],
                    dry_run=dry_run,
                    force=force,
                    inputs=invocation_inputs,
                    delegation_token=child_token,
                    caller_context=safe_context,
                    log_path=log_path,
                )
            except OSError as exc:
                state.complete_run(
                    run_record["run_id"],
                    exit_code=1,
                    summary=f"Failed to start async task: {exc}",
                    details={"error": str(exc), "mode": "async"},
                    dry_run=dry_run,
                    status="failed",
                )
                raise DocketError(f"Failed to start async task: {exc}") from exc

            run_record = state.update_run(
                run_record["run_id"],
                status="running",
                summary="Task running asynchronously",
                details={
                    "mode": "async",
                    "pid": proc.pid,
                    "log_path": str(log_path),
                    "delegation": delegation_record,
                    **recommendation,
                },
            )
            state.add_events(
                run_record["run_id"],
                [
                    lifecycle_event(
                        "run.started",
                        message=f"Started task '{task_name}' asynchronously",
                        data={"run_id": run_record["run_id"], "pid": proc.pid},
                        timestamp=run_record["started_at"],
                    )
                ],
            )
            payload: dict[str, Any] = {
                **contract_fields,
                "ok": True,
                "status": "running",
                "task": task_name,
                "run_id": run_record["run_id"],
                "pid": proc.pid,
                "started_at": run_record["started_at"],
                "log_path": str(log_path),
                "status_command": f"docket --json status --run-id {run_record['run_id']}",
                "wait_command": f"docket --json wait {run_record['run_id']}",
                "logs_command": f"docket logs {run_record['run_id']}",
                "exit_code": 0,
                **recommendation,
            }
            if authorization:
                payload["authorization"] = authorization
            if duration_stats.get("sample_size", 0) > 0:
                payload["typical_duration"] = duration_stats
            return payload

        lock: LockFile | None = None
        if not force:
            lock = LockFile(task_name=task_name, locks_dir=config["locks_dir"])
            if lock.is_locked():
                lock.clean_stale()
                if not lock.acquire():
                    pid = lock._read_pid()
                    msg = (
                        f"Task '{task_name}' is already running (PID {pid})"
                        if pid
                        else f"Task '{task_name}' is already running"
                    )
                    if existing_run_id:
                        state.complete_run(
                            existing_run_id,
                            exit_code=1,
                            summary=msg,
                            details={"error": msg},
                            status="failed",
                        )
                    return {
                        **contract_fields,
                        "ok": False,
                        "error": msg,
                        "task": task_name,
                        "exit_code": 1,
                        "status": "locked",
                    }
            else:
                if not lock.acquire():
                    msg = f"Cannot acquire lock for '{task_name}'"
                    if existing_run_id:
                        state.complete_run(
                            existing_run_id,
                            exit_code=1,
                            summary=msg,
                            details={"error": msg},
                            status="failed",
                        )
                    return {
                        **contract_fields,
                        "ok": False,
                        "error": msg,
                        "task": task_name,
                        "exit_code": 1,
                        "status": "locked",
                    }

        try:
            _consume_preview(
                state,
                preview_to_consume,
                task_name=task_name,
                contract_fields=contract_fields,
            )
            started_at = datetime.now(timezone.utc)
            max_retries = int(effective_config.get("retry", 0))
            backoff_base = float(effective_config.get("backoff_base", 2.0))
            retry_count = 0
            result: TaskResult | None = None
            hook_results: list[tuple[str, int, str, str]] | None = None
            env_snapshot = _set_run_env(
                run_id=existing_run_id,
                task_name=task_name,
                state_path=config["state_dir"],
            )

            try:
                if dry_run:
                    result = task.dry_run(effective_config)
                elif max_retries > 0:
                    attempt_counter = [0]

                    class TaskExecutionError(Exception):
                        def __init__(self, result: TaskResult) -> None:
                            self.result = result
                            super().__init__(result.summary)

                    def _run_and_track() -> TaskResult:
                        res = task.run(effective_config)
                        if res.ok:
                            return res
                        attempt_counter[0] += 1
                        raise TaskExecutionError(res)

                    try:
                        result = retry(
                            _run_and_track,
                            max_retries=max_retries,
                            backoff_base=backoff_base,
                        )
                    except TaskExecutionError as exc:
                        result = exc.result
                    retry_count = attempt_counter[0]
                else:
                    result = task.run(effective_config)

            except Exception as exc:
                result = TaskResult(ok=False, summary=f"Task raised unexpected error: {exc}")
            finally:
                _restore_env(env_snapshot)

            assert result is not None
            try:
                validate_json_schema(
                    task_name,
                    result.details,
                    getattr(task_cls, "output_schema", {}),
                    kind="output",
                )
            except SchemaError as exc:
                result = TaskResult(
                    ok=False,
                    summary=str(exc),
                    details={"error": exc.payload(
                        task_name=task_name,
                        contract_version=contract_version,
                    )["error"]},
                    dry_run=dry_run,
                )
            result = _sanitize_task_result(result, effective_config)

            if existing_run_id:
                existing_rec = state.get_run(existing_run_id)
                if existing_rec is None:
                    raise StateError(f"Unknown run_id: {existing_run_id}")
                finished_at = datetime.now(timezone.utc)
                existing_started = datetime.fromisoformat(existing_rec["started_at"])
                if existing_started.tzinfo is None:
                    existing_started = existing_started.replace(tzinfo=timezone.utc)
                run_record = {
                    **existing_rec,
                    "status": "succeeded" if result.exit_code in (0, 2) else "failed",
                    "finished_at": finished_at.isoformat(),
                    "duration_seconds": max((finished_at - existing_started).total_seconds(), 0.0),
                    "exit_code": result.exit_code,
                    "summary": result.summary,
                    "details": {**existing_rec["details"], **(result.details or {})},
                    "dry_run": result.dry_run,
                }
            else:
                finished_at = None
                run_record = state.record(
                    task_name=task_name,
                    exit_code=result.exit_code,
                    summary=result.summary,
                    details=result.details,
                    dry_run=result.dry_run,
                    started_at=started_at,
                )
            try:
                hooks = Hooks(task_config)
                hook_type = "on_success" if result.ok else "on_failure"
                hook_results = hooks.run_hooks(hook_type, result, run_record)
                hook_results.extend(hooks.run_hooks("on_complete", result, run_record))
                notify_event = "success" if result.ok else "failure"
                hook_results.extend(hooks.run_notifications(notify_event, result, run_record))
            except Exception:
                logger.exception("Hook execution failed")
                hook_results = None

            payload = {
                **contract_fields,
                "ok": result.ok,
                "status": "succeeded" if result.ok else "failed",
                "summary": result.summary,
                "details": result.details,
                "dry_run": result.dry_run,
                "exit_code": result.exit_code,
                "retry_count": retry_count,
                "run_id": run_record["run_id"],
                "task": run_record["task_name"],
                "started_at": run_record["started_at"],
                "finished_at": run_record["finished_at"],
                "duration_seconds": run_record["duration_seconds"],
                "wake_agent": result.wake_agent,
                "severity": result.severity,
                "reason": result.reason,
                "evidence": result.evidence,
                "recommended_action": result.recommended_action,
                "wakeAgent": result.wake_agent,
            }
            if authorization:
                payload["authorization"] = authorization
            if duration_stats.get("sample_size", 0) > 0:
                payload["typical_duration"] = duration_stats
            if hook_results:
                payload["hooks"] = sanitize_with_config(
                    [
                        {"command": cmd, "exit_code": ec, "stdout": out, "stderr": err}
                        for cmd, ec, out, err in hook_results
                    ],
                    {"config": config, "task": effective_config},
                )
            approval = None
            if authorization and authorization.get("preview_id"):
                preview = state.get_preview(str(authorization["preview_id"]))
                if preview:
                    approval = {
                        "preview_id": preview["preview_id"],
                        "kind": preview.get("approval_kind") or "operator",
                        "approved_at": preview["approved_at"],
                        "approved_by": preview["approved_by"],
                        "reason": preview.get("approval_reason"),
                        "approval_expires_at": preview.get("approval_expires_at"),
                        "approval_contract_version": preview.get(
                            "approval_contract_version"
                        ),
                        "scope_hash": preview.get("approval_scope_hash"),
                        "signature_algorithm": preview.get(
                            "approval_signature_algorithm"
                        ),
                        "signature": preview.get("approval_signature"),
                        "requester": preview.get("requester"),
                        "expires_at": preview["expires_at"],
                    }
            receipt_payload = build_receipt_payload(
                task_name=task_name,
                task_cls=task_cls,
                task_config=sanitize_with_config(task_config, task_config),
                effective_config=effective_config,
                invocation_inputs=invocation_inputs,
                contract_fields=contract_fields,
                authorization=authorization,
                approval=approval,
                caller_context=caller_context,
                retry_count=retry_count,
                run_record=run_record,
                result={
                    "ok": payload["ok"],
                    "status": payload["status"],
                    "summary": payload["summary"],
                    "details": payload["details"],
                    "exit_code": payload["exit_code"],
                    "wake_agent": payload["wake_agent"],
                    "severity": payload["severity"],
                    "reason": payload["reason"],
                    "evidence": payload["evidence"],
                    "recommended_action": payload["recommended_action"],
                },
            )
            receipt = state.append_receipt(
                run_id=run_record["run_id"],
                payload=sanitize_with_config(receipt_payload, effective_config),
                signing_key=signing_key,
            )
            payload["receipt"] = receipt
            wake_delivery = sanitize_with_config(
                deliver_wake(config, payload),
                effective_config,
            )
            payload["wake_delivery"] = wake_delivery
            _record_lifecycle_events(
                state,
                run_record,
                result,
                retry_count=retry_count,
                authorization=authorization,
                receipt=receipt,
                wake_delivery=wake_delivery,
                include_task_events=existing_run_id is None,
                include_start=existing_run_id is None,
            )
            if existing_run_id:
                state.complete_run(
                    existing_run_id,
                    exit_code=result.exit_code,
                    summary=result.summary,
                    details=result.details,
                    dry_run=result.dry_run,
                    finished_at=finished_at,
                )
            return payload
        finally:
            if lock is not None:
                lock.release()
