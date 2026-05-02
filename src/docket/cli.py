"""Click CLI — root group and subcommands."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import click
import yaml
from click.testing import CliRunner

from docket import __version__
from docket.config import DEFAULT_CONFIG_PATH, ConfigError, get_task_config, load_config
from docket.hooks import Hooks
from docket.lockfile import LockFile
from docket.logging import setup_logging
from docket.registry import Registry, RegistryError
from docket.retry import retry
from docket.schema import SchemaError, validate_task_schema
from docket.state import StateError, StateStore
from docket.systemd import (
    cron_to_systemd,
    generate_service_unit,
    generate_timer_unit,
    get_scheduled_tasks,
    install_units,
)
from docket.task import TaskResult

logger = logging.getLogger("docket.cli")
TASK_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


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
]


def _load_config() -> dict[str, Any]:
    try:
        return load_config()
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _editor_command(editor: str, config_path: Path) -> list[str]:
    """Build a portable editor command for configure."""
    if editor in {"true", "false"}:
        exit_code = "0" if editor == "true" else "1"
        return [sys.executable, "-c", f"import sys; sys.exit({exit_code})", str(config_path)]

    parts = shlex.split(editor, posix=os.name != "nt")
    if not parts:
        raise click.ClickException("EDITOR is empty")

    executable = Path(parts[0])
    if os.name == "nt" and executable.suffix.lower() == ".py":
        return [sys.executable, *parts, str(config_path)]

    return [*parts, str(config_path)]


def _config_path_for_child() -> str:
    return str(Path(os.environ.get("DOCKET_CONFIG", DEFAULT_CONFIG_PATH)))


def _spawn_async_run(
    task_name: str,
    *,
    run_id: str,
    dry_run: bool,
    force: bool,
    log_path: Path,
) -> subprocess.Popen[bytes]:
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
    cmd.append(task_name)

    env = os.environ.copy()
    env["DOCKET_CONFIG"] = _config_path_for_child()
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


def _log_path(config: dict[str, Any], run_id: str) -> Path:
    return Path(config["logs_dir"]) / f"{run_id}.log"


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


def _tail_lines(text: str, count: int | None) -> str:
    if count is None:
        return text
    if count <= 0:
        return ""
    lines = text.splitlines(keepends=True)
    return "".join(lines[-count:])


def _follow_log(
    log_path: Path,
    run_id: str,
    state_path: str,
    poll_interval: float,
    start_position: int = 0,
) -> None:
    terminal_statuses = {"succeeded", "failed", "timed_out", "cancelled", "skipped"}
    position = start_position
    while True:
        if log_path.exists():
            with log_path.open("r", errors="replace") as handle:
                handle.seek(position)
                chunk = handle.read()
                position = handle.tell()
            if chunk:
                click.echo(chunk, nl=False)

        with StateStore(state_path) as state:
            rec = state.get_run(run_id)
        if rec is None or rec["status"] in terminal_statuses:
            if log_path.exists():
                with log_path.open("r", errors="replace") as handle:
                    handle.seek(position)
                    chunk = handle.read()
                if chunk:
                    click.echo(chunk, nl=False)
            return

        time.sleep(max(poll_interval, 0.1))


def _print_event_records(records: list[dict[str, Any]]) -> int:
    last_index = 0
    for record in records:
        event_type = record["event_type"] or "event"
        click.echo(
            f"  #{record['event_index']} {record['timestamp']} "
            f"{event_type}: {json.dumps(record['event'], default=str)}"
        )
        last_index = max(last_index, int(record["event_index"]))
    return last_index


def _follow_events(
    run_id: str,
    state_path: str,
    last_seen_index: int,
    poll_interval: float,
) -> None:
    terminal_statuses = {"succeeded", "failed", "timed_out", "cancelled", "skipped"}
    while True:
        with StateStore(state_path) as state:
            rec = state.get_run(run_id)
            records = state.list_events(run_id, limit=5000)

        new_records = [
            record for record in records if int(record["event_index"]) > last_seen_index
        ]
        if new_records:
            last_seen_index = _print_event_records(new_records)

        if rec is None or rec["status"] in terminal_statuses:
            return

        time.sleep(max(poll_interval, 0.1))


def _record_result_events(
    state: StateStore,
    run_record: dict[str, Any],
    result: TaskResult,
) -> None:
    events = result.details.get("events")
    if isinstance(events, list) and all(isinstance(event, dict) for event in events):
        state.add_events(run_record["run_id"], events, replace=True)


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


def _terminate_pid(pid: int) -> dict[str, Any]:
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


def _wait_for_pid_exit(pid: int, timeout_seconds: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not _pid_running(pid):
            return True
        time.sleep(0.1)
    return not _pid_running(pid)


def _task_metadata(
    name: str,
    cls: type[Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = config or {}
    return {
        "name": name,
        "description": cls.description,
        "agent_notes": config.get("agent_notes", ""),
        "inputs": getattr(cls, "inputs", {}),
        "outputs": getattr(cls, "outputs", {}),
        "schema": getattr(cls, "schema", {}),
        "required_env": getattr(cls, "required_env", []),
        "destructive": bool(getattr(cls, "destructive", False)),
        "network": bool(getattr(cls, "network", False)),
        "configured": bool(config),
        "config": config,
    }


def _class_name_from_task_name(task_name: str) -> str:
    return "".join(part.capitalize() for part in task_name.split("-")) + "Task"


def _task_template(task_name: str, class_name: str, description: str) -> str:
    return f'''"""Drop-in Docket task: {task_name}."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from docket.task import BaseTask, TaskResult


class {class_name}(BaseTask):
    name = "{task_name}"
    description = "{description}"
    inputs = {{
        "output_path": "File path for the generated artifact",
    }}
    outputs = {{
        "output_path": "Path written by the task",
    }}
    schema = {{
        "output_path": {{"type": "string", "required": False}},
    }}
    required_env: list[str] = []
    destructive = False
    network = False

    def run(self, config: dict[str, Any]) -> TaskResult:
        default_path = "~/.docket/output/{task_name}.txt"
        output_path = Path(config.get("output_path", default_path)).expanduser()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("Hello from {task_name}\\n", encoding="utf-8")
        return TaskResult(
            ok=True,
            summary=f"Wrote {{output_path}}",
            details={{"output_path": str(output_path)}},
        )

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        default_path = "~/.docket/output/{task_name}.txt"
        output_path = Path(config.get("output_path", default_path)).expanduser()
        return TaskResult(
            ok=True,
            summary=f"Would write {{output_path}}",
            details={{"output_path": str(output_path)}},
            dry_run=True,
        )
'''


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


def _health_payload(config: dict[str, Any]) -> dict[str, Any]:
    registry = Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))
    try:
        tasks = registry.discover()
    except RegistryError as exc:
        raise click.ClickException(str(exc)) from exc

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
        for name in sorted(tasks):
            task_config = get_task_config(config, name)
            latest = state.get(name)
            runs = state.list_runs(task_name=name, limit=10)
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


def _run_dependencies(
    *,
    task_name: str,
    task_config: dict[str, Any],
    dry_run: bool,
    json_mode: bool,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    dependencies = task_config.get("depends_on", [])
    if not dependencies:
        return True, [], None
    if not isinstance(dependencies, list):
        return False, [], "depends_on must be a list"

    results: list[dict[str, Any]] = []
    runner = CliRunner()
    for dependency in dependencies:
        if not isinstance(dependency, str):
            return False, results, "depends_on must contain only task names"
        args = ["--json", "run", "--force"]
        if dry_run:
            args.extend(["--dry-run"])
        args.append(dependency)
        result = runner.invoke(cli, args)
        payload: dict[str, Any]
        try:
            loaded = json.loads(result.output) if result.output.strip() else {}
            payload = loaded if isinstance(loaded, dict) else {"output": loaded}
        except json.JSONDecodeError:
            payload = {"output": result.output}
        payload.setdefault("task", dependency)
        payload.setdefault("exit_code", result.exit_code)
        results.append(payload)

        succeeded = result.exit_code in (0, 2) and payload.get("status") != "failed"
        if not succeeded:
            reason = f'predecessor "{dependency}" failed'
            if not json_mode:
                click.echo(f"Skipping '{task_name}': {reason}.")
            return False, results, reason
    return True, results, None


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
        registry = Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))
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


def _build_result_output(
    result: TaskResult,
    json_mode: bool,
    retry_count: int = 0,
    hook_results: list[tuple[str, int, str, str]] | None = None,
    run_record: dict[str, Any] | None = None,
    duration_stats: dict[str, Any] | None = None,
) -> str:
    """Format a TaskResult for terminal output or JSON consumption."""
    if json_mode:
        payload: dict[str, Any] = {
            "ok": result.ok,
            "status": "succeeded" if result.ok else "failed",
            "summary": result.summary,
            "details": result.details,
            "dry_run": result.dry_run,
            "exit_code": result.exit_code,
            "retry_count": retry_count,
        }
        if run_record:
            payload.update(
                {
                    "run_id": run_record["run_id"],
                    "task": run_record["task_name"],
                    "started_at": run_record["started_at"],
                    "finished_at": run_record["finished_at"],
                    "duration_seconds": run_record["duration_seconds"],
                }
            )
        if duration_stats and duration_stats.get("sample_size", 0) > 0:
            payload["typical_duration"] = duration_stats
        if hook_results:
            payload["hooks"] = [
                {"command": cmd, "exit_code": ec, "stdout": out, "stderr": err}
                for cmd, ec, out, err in hook_results
            ]
        return json.dumps(payload, indent=2, default=str)
    prefix = "[DRY RUN] " if result.dry_run else ""
    status = "OK" if result.ok else "FAILED"
    retry_suffix = f" (after {retry_count} retries)" if retry_count > 0 else ""
    duration_suffix = ""
    if run_record and run_record.get("duration_seconds") is not None:
        duration_suffix = f" [{run_record['duration_seconds']:.2f}s]"
    run_suffix = f" (run {run_record['run_id']})" if run_record else ""
    return f"{prefix}{status}{retry_suffix}{duration_suffix}: {result.summary}{run_suffix}"


@click.group()
@click.version_option(version=__version__, prog_name="docket")
@click.option("-v", "--verbose", count=True, help="Increase verbosity (-v INFO, -vv DEBUG).")
@click.option(
    "--json", "json_mode", is_flag=True, help="Output structured JSON for agent consumption."
)
@click.pass_context
def cli(ctx: click.Context, verbose: int, json_mode: bool) -> None:
    """Docket — Deterministic task runner for AI agents."""
    ctx.ensure_object(dict)
    ctx.obj["json_mode"] = json_mode
    setup_logging(json_mode=json_mode, verbosity=verbose)


@cli.command("list")
@click.pass_context
def list_tasks(ctx: click.Context) -> None:
    """List all available tasks and their last run status."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    registry = Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))

    with StateStore(config["state_dir"]) as state:
        try:
            tasks = registry.discover()
        except RegistryError as exc:
            raise click.ClickException(str(exc)) from exc

        if json_mode:
            entries = []
            for name, cls in sorted(tasks.items()):
                rec = state.get(name)
                entries.append(
                    {
                        "name": name,
                        "description": cls.description,
                        "last_run": rec,
                    }
                )
            click.echo(json.dumps(entries, indent=2, default=str))
        else:
            if not tasks:
                click.echo("No tasks available.")
                return
            for name, cls in sorted(tasks.items()):
                rec = state.get(name)
                status_line = ""
                if rec:
                    status_line = f"  (last: exit={rec['exit_code']} at {rec['last_run']})"
                click.echo(f"  {name:30s} {cls.description}{status_line}")


@cli.command("capabilities")
@click.pass_context
def capabilities(ctx: click.Context) -> None:
    """Return agent-facing command and task metadata."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    registry = Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))
    try:
        tasks = registry.discover()
    except RegistryError as exc:
        raise click.ClickException(str(exc)) from exc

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
        },
        "commands": COMMAND_CAPABILITIES,
        "tasks": task_payload,
    }

    if json_mode:
        click.echo(json.dumps(payload, indent=2, default=str))
        return

    click.echo("Docket capabilities:")
    click.echo(f"  tasks_dir: {config['tasks_dir']}")
    click.echo(f"  logs_dir:  {config['logs_dir']}")
    click.echo("\nCommands:")
    for command in COMMAND_CAPABILITIES:
        click.echo(f"  {command['name']:24s} {command['summary']}")
    click.echo("\nTasks:")
    if not task_payload:
        click.echo("  No tasks available.")
    for task in task_payload:
        flags = []
        if task["network"]:
            flags.append("network")
        if task["destructive"]:
            flags.append("destructive")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        click.echo(f"  {task['name']:24s} {task['description']}{suffix}")


@cli.command("new-task")
@click.argument("task_name")
@click.option("--description", default=None, help="Task description for docket list/describe.")
@click.option("--force", is_flag=True, help="Overwrite an existing drop-in task file.")
@click.pass_context
def new_task(ctx: click.Context, task_name: str, description: str | None, force: bool) -> None:
    """Scaffold a personalized drop-in task."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    if not TASK_NAME_RE.match(task_name):
        raise click.ClickException(
            "Task name must start with a lowercase letter and contain only lowercase "
            "letters, digits, and hyphens."
        )

    tasks_dir = Path(config["tasks_dir"])
    tasks_dir.mkdir(parents=True, exist_ok=True)
    task_path = tasks_dir / f"{task_name.replace('-', '_')}.py"
    if task_path.exists() and not force:
        raise click.ClickException(f"Task file already exists: {task_path}")

    class_name = _class_name_from_task_name(task_name)
    task_description = description or f"Personalized task: {task_name}"
    task_path.write_text(_task_template(task_name, class_name, task_description), encoding="utf-8")

    payload = {
        "created": True,
        "task": task_name,
        "class_name": class_name,
        "path": str(task_path),
        "next_steps": [
            f"Edit {task_path}",
            f"docket describe {task_name}",
            f"docket run {task_name} --dry-run",
        ],
    }
    if json_mode:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(f"Created task '{task_name}' at {task_path}")
        click.echo(f"Next: edit the file, then run `docket run {task_name} --dry-run`.")


@cli.command()
@click.argument("task_name")
@click.option(
    "--dry-run", is_flag=True, help="Preview what the task would do without side effects."
)
@click.option("--force", is_flag=True, help="Skip 'already ran today' guard and lock acquisition.")
@click.option(
    "--async",
    "async_mode",
    is_flag=True,
    help="Start the task in the background and return a run ID immediately.",
)
@click.option("--run-id", "existing_run_id", hidden=True)
@click.option("--skip-daily-guard", is_flag=True, hidden=True)
@click.pass_context
def run(
    ctx: click.Context,
    task_name: str,
    dry_run: bool,
    force: bool,
    async_mode: bool,
    existing_run_id: str | None,
    skip_daily_guard: bool,
) -> None:
    """Execute a task."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    registry = Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))

    try:
        task_cls = registry.get(task_name)
    except RegistryError as exc:
        raise click.ClickException(str(exc)) from exc

    task = task_cls()
    task_config = get_task_config(config, task_name)
    try:
        validate_task_schema(task_name, task_config, getattr(task_cls, "schema", {}))
    except SchemaError as exc:
        raise click.ClickException(str(exc)) from exc

    if not existing_run_id:
        dependencies_ok, dependency_results, skip_reason = _run_dependencies(
            task_name=task_name,
            task_config=task_config,
            dry_run=dry_run,
            json_mode=json_mode,
        )
        if not dependencies_ok:
            details = {"reason": skip_reason, "dependencies": dependency_results}
            with StateStore(config["state_dir"]) as state:
                run_record = state.record(
                    task_name=task_name,
                    exit_code=0,
                    summary=f"Skipped: {skip_reason}",
                    details=details,
                    dry_run=dry_run,
                    status="skipped",
                )
            payload = {
                "ok": False,
                "status": "skipped",
                "task": task_name,
                "run_id": run_record["run_id"],
                "summary": f"Skipped: {skip_reason}",
                "details": details,
                "dry_run": dry_run,
                "exit_code": 0,
            }
            if json_mode:
                click.echo(json.dumps(payload, indent=2, default=str))
            else:
                click.echo(f"SKIPPED: {skip_reason} (run {run_record['run_id']})")
            ctx.exit(0)
            return

    with StateStore(config["state_dir"]) as state:
        duration_stats = state.duration_stats(task_name)

        # Guard: skip if task already ran successfully today unless --force.
        if not dry_run and not force and not skip_daily_guard:
            prev = state.get(task_name)
            if prev and prev["exit_code"] == 0 and not prev["dry_run"]:
                last = datetime.fromisoformat(prev["last_run"])
                now = datetime.now(timezone.utc)
                if last.date() == now.date():
                    if not json_mode:
                        click.echo(
                            f"Task '{task_name}' already ran today. Use --force to override."
                        )
                    else:
                        click.echo(
                            json.dumps(
                                {"skipped": True, "reason": "already_ran_today", "task": task_name}
                            )
                        )
                    ctx.exit(0)
                    return

        if async_mode:
            recommendation = _poll_recommendation(duration_stats)
            run_record = state.start_run(
                task_name,
                summary="Task started asynchronously",
                details={"mode": "async", **recommendation},
                dry_run=dry_run,
            )
            log_path = _log_path(config, run_record["run_id"])
            try:
                proc = _spawn_async_run(
                    task_name,
                    run_id=run_record["run_id"],
                    dry_run=dry_run,
                    force=force,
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
                raise click.ClickException(f"Failed to start async task: {exc}") from exc

            run_record = state.update_run(
                run_record["run_id"],
                status="running",
                summary="Task running asynchronously",
                details={
                    "mode": "async",
                    "pid": proc.pid,
                    "log_path": str(log_path),
                    **recommendation,
                },
            )
            payload: dict[str, Any] = {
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
                **recommendation,
            }
            if duration_stats.get("sample_size", 0) > 0:
                payload["typical_duration"] = duration_stats

            if json_mode:
                click.echo(json.dumps(payload, indent=2, default=str))
            else:
                click.echo(
                    f"Started '{task_name}' asynchronously as run {run_record['run_id']} "
                    f"(PID {proc.pid})."
                )
            ctx.exit(0)
            return

        # --- Lock acquisition ---
        lock: LockFile | None = None
        if not force:
            lock = LockFile(task_name=task_name)
            if lock.is_locked():
                lock.clean_stale()
                if not lock.acquire():
                    pid = lock._read_pid()
                    msg = (
                        f"Task '{task_name}' is already running (PID {pid})"
                        if pid
                        else f"Task '{task_name}' is already running"
                    )
                    if json_mode:
                        click.echo(json.dumps({"error": msg, "task": task_name}))
                    else:
                        click.echo(msg)
                    if existing_run_id:
                        state.complete_run(
                            existing_run_id,
                            exit_code=1,
                            summary=msg,
                            details={"error": msg},
                            status="failed",
                        )
                    ctx.exit(1)
                    return
            else:
                if not lock.acquire():
                    if json_mode:
                        click.echo(
                            json.dumps(
                                {
                                    "error": f"Cannot acquire lock for '{task_name}'",
                                    "task": task_name,
                                }
                            )
                        )
                    else:
                        click.echo(f"Cannot acquire lock for '{task_name}'")
                    if existing_run_id:
                        msg = f"Cannot acquire lock for '{task_name}'"
                        state.complete_run(
                            existing_run_id,
                            exit_code=1,
                            summary=msg,
                            details={"error": msg},
                            status="failed",
                        )
                    ctx.exit(1)
                    return

        try:
            # --- Execute task (with optional retry) ---
            started_at = datetime.now(timezone.utc)
            max_retries = int(task_config.get("retry", 0))
            backoff_base = float(task_config.get("backoff_base", 2.0))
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
                    result = task.dry_run(task_config)
                elif max_retries > 0:
                    attempt_counter = [0]

                    def _run_and_track() -> TaskResult:
                        res = task.run(task_config)
                        if res.ok:
                            return res
                        attempt_counter[0] += 1
                        raise TaskExecutionError(res)

                    class TaskExecutionError(Exception):
                        """Wraps a failed TaskResult for retry logic."""

                        def __init__(self, result: TaskResult) -> None:
                            self.result = result
                            super().__init__(result.summary)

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
                    result = task.run(task_config)

            except Exception as exc:
                result = TaskResult(ok=False, summary=f"Task raised unexpected error: {exc}")
            finally:
                _restore_env(env_snapshot)

            assert result is not None  # Guaranteed after the try/except above

            # Record state.
            if existing_run_id:
                run_record = state.complete_run(
                    existing_run_id,
                    exit_code=result.exit_code,
                    summary=result.summary,
                    details=result.details,
                    dry_run=result.dry_run,
                )
            else:
                run_record = state.record(
                    task_name=task_name,
                    exit_code=result.exit_code,
                    summary=result.summary,
                    details=result.details,
                    dry_run=result.dry_run,
                    started_at=started_at,
                )
            _record_result_events(state, run_record, result)

            # --- Run notification hooks (non-blocking) ---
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

            # Output.
            output = _build_result_output(
                result,
                json_mode,
                retry_count=retry_count,
                hook_results=hook_results if hook_results else None,
                run_record=run_record,
                duration_stats=duration_stats,
            )
            if json_mode:
                click.echo(output)
            else:
                click.echo(output)

            ctx.exit(result.exit_code)
        finally:
            if lock is not None:
                lock.release()


@cli.command()
@click.argument("task_name", required=False)
@click.option("--run-id", help="Show a specific historical run by ID.")
@click.pass_context
def status(ctx: click.Context, task_name: str | None, run_id: str | None) -> None:
    """Show last run status for all tasks or a specific task."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]

    with StateStore(config["state_dir"]) as state:
        if run_id:
            rec = state.get_run(run_id)
            if rec is None:
                if json_mode:
                    click.echo(json.dumps({"run_id": run_id, "status": "not_found"}))
                else:
                    click.echo(f"Run '{run_id}' was not found.")
                ctx.exit(1)
                return
            if json_mode:
                click.echo(json.dumps(rec, indent=2, default=str))
            else:
                status_text = rec["status"].upper()
                duration = rec.get("duration_seconds")
                duration_text = f" in {duration:.2f}s" if duration is not None else ""
                click.echo(
                    f"  {rec['task_name']} {status_text}{duration_text} "
                    f"at {rec['finished_at']}"
                )
                if rec["summary"]:
                    click.echo(f"    {rec['summary']}")
            return

        if task_name:
            rec = state.get(task_name)
            if rec is None:
                if json_mode:
                    click.echo(json.dumps({"task": task_name, "status": "never_run"}))
                else:
                    click.echo(f"Task '{task_name}' has never been run.")
            else:
                if json_mode:
                    click.echo(json.dumps(rec, indent=2, default=str))
                else:
                    status = "OK" if rec["exit_code"] == 0 else f"FAILED (exit {rec['exit_code']})"
                    dr = " [DRY RUN]" if rec["dry_run"] else ""
                    run = f" run={rec['run_id']}" if rec.get("run_id") else ""
                    click.echo(f"  {rec['task_name']}: {status}{dr} at {rec['last_run']}{run}")
                    if rec["summary"]:
                        click.echo(f"    {rec['summary']}")
        else:
            records = state.list_all()
            if not records:
                click.echo("No tasks have been run yet." if not json_mode else "[]")
            elif json_mode:
                click.echo(json.dumps(records, indent=2, default=str))
            else:
                for rec in records:
                    status = "OK" if rec["exit_code"] == 0 else f"FAIL({rec['exit_code']})"
                    dr = " [DRY]" if rec["dry_run"] else ""
                    run = f"  {rec['run_id']}" if rec.get("run_id") else ""
                    click.echo(f"  {rec['task_name']:30s} {status}{dr}  {rec['last_run']}{run}")


@cli.command("runs")
@click.argument("task_name", required=False)
@click.option("--limit", default=20, show_default=True, help="Maximum runs to show.")
@click.pass_context
def runs(ctx: click.Context, task_name: str | None, limit: int) -> None:
    """List recent historical task runs."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]

    with StateStore(config["state_dir"]) as state:
        records = state.list_runs(task_name=task_name, limit=limit)

    if json_mode:
        click.echo(json.dumps(records, indent=2, default=str))
        return

    if not records:
        target = f" for '{task_name}'" if task_name else ""
        click.echo(f"No runs found{target}.")
        return

    for rec in records:
        duration = rec.get("duration_seconds")
        duration_text = f"{duration:.2f}s" if duration is not None else "-"
        exit_code = "-" if rec["exit_code"] is None else str(rec["exit_code"])
        click.echo(
            f"  {rec['run_id']}  {rec['task_name']:30s} "
            f"{rec['status']:10s} exit={exit_code:>2s} duration={duration_text}"
        )
        if rec["summary"]:
            click.echo(f"    {rec['summary']}")


@cli.command("wait")
@click.argument("run_id")
@click.option(
    "--timeout",
    "timeout_seconds",
    type=float,
    default=None,
    help="Maximum seconds to wait before returning a timeout error.",
)
@click.option(
    "--poll-interval",
    type=float,
    default=1.0,
    show_default=True,
    help="Seconds between state checks.",
)
@click.pass_context
def wait_for_run(
    ctx: click.Context,
    run_id: str,
    timeout_seconds: float | None,
    poll_interval: float,
) -> None:
    """Wait for a historical run to finish and return its final state."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    deadline = None if timeout_seconds is None else time.monotonic() + max(timeout_seconds, 0)
    terminal_statuses = {"succeeded", "failed", "timed_out", "cancelled", "skipped"}

    with StateStore(config["state_dir"]) as state:
        while True:
            rec = state.get_run(run_id)
            if rec is None:
                if json_mode:
                    click.echo(json.dumps({"run_id": run_id, "status": "not_found"}))
                else:
                    click.echo(f"Run '{run_id}' was not found.")
                ctx.exit(1)
                return

            if rec["status"] in terminal_statuses:
                if json_mode:
                    click.echo(json.dumps(rec, indent=2, default=str))
                else:
                    status_text = rec["status"].upper()
                    duration = rec.get("duration_seconds")
                    duration_text = f" in {duration:.2f}s" if duration is not None else ""
                    click.echo(f"{rec['task_name']} {status_text}{duration_text}: {rec['summary']}")
                ctx.exit(rec["exit_code"] if rec["exit_code"] is not None else 1)
                return

            if deadline is not None and time.monotonic() >= deadline:
                payload = {
                    "run_id": run_id,
                    "task_name": rec["task_name"],
                    "status": "wait_timeout",
                    "last_seen_status": rec["status"],
                }
                if json_mode:
                    click.echo(json.dumps(payload, indent=2, default=str))
                else:
                    click.echo(
                        f"Timed out waiting for run '{run_id}' "
                        f"(last status: {rec['status']})."
                    )
                ctx.exit(1)
                return

            time.sleep(max(poll_interval, 0.1))


@cli.command("logs")
@click.argument("run_id")
@click.option("--tail", type=int, default=None, help="Show only the last N log lines.")
@click.option("--follow", is_flag=True, help="Follow log output until the run finishes.")
@click.option(
    "--poll-interval",
    type=float,
    default=1.0,
    show_default=True,
    help="Seconds between follow checks.",
)
@click.pass_context
def logs(
    ctx: click.Context,
    run_id: str,
    tail: int | None,
    follow: bool,
    poll_interval: float,
) -> None:
    """Show captured stdout/stderr for an async run."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]

    if follow and json_mode:
        raise click.ClickException("logs --follow cannot be combined with --json")

    with StateStore(config["state_dir"]) as state:
        rec = state.get_run(run_id)

    if rec is None:
        if json_mode:
            click.echo(json.dumps({"run_id": run_id, "status": "not_found"}))
        else:
            click.echo(f"Run '{run_id}' was not found.")
        ctx.exit(1)
        return

    log_path_raw = rec["details"].get("log_path")
    if not log_path_raw:
        if json_mode:
            click.echo(json.dumps({"run_id": run_id, "status": "no_log"}))
        else:
            click.echo(f"Run '{run_id}' has no captured log.")
        ctx.exit(1)
        return

    log_path = Path(log_path_raw)
    if not log_path.exists():
        if json_mode:
            click.echo(
                json.dumps({"run_id": run_id, "status": "log_missing", "path": str(log_path)})
            )
        else:
            click.echo(f"Log file does not exist: {log_path}")
        ctx.exit(1)
        return

    content = _tail_lines(log_path.read_text(errors="replace"), tail)
    if follow:
        if content:
            click.echo(content, nl=False)
        _follow_log(
            log_path,
            run_id,
            config["state_dir"],
            poll_interval,
            start_position=log_path.stat().st_size,
        )
        return

    if json_mode:
        click.echo(
            json.dumps(
                {
                    "run_id": run_id,
                    "status": "ok",
                    "path": str(log_path),
                    "content": content,
                },
                indent=2,
            )
        )
    else:
        click.echo(content, nl=not content.endswith("\n"))


@cli.command("events")
@click.argument("run_id")
@click.option("--limit", default=500, show_default=True, help="Maximum events to show.")
@click.option("--follow", is_flag=True, help="Follow events until the run finishes.")
@click.option(
    "--poll-interval",
    type=float,
    default=1.0,
    show_default=True,
    help="Seconds between follow checks.",
)
@click.pass_context
def events(
    ctx: click.Context,
    run_id: str,
    limit: int,
    follow: bool,
    poll_interval: float,
) -> None:
    """Show structured JSONL events recorded for a run."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    if follow and json_mode:
        raise click.ClickException("events --follow cannot be combined with --json")

    with StateStore(config["state_dir"]) as state:
        rec = state.get_run(run_id)
        if rec is None:
            if json_mode:
                click.echo(json.dumps({"run_id": run_id, "status": "not_found"}))
            else:
                click.echo(f"Run '{run_id}' was not found.")
            ctx.exit(1)
            return
        records = state.list_events(run_id, limit=limit)

    if json_mode:
        click.echo(json.dumps(records, indent=2, default=str))
        return

    printed = _print_event_records(records)
    if follow:
        _follow_events(run_id, config["state_dir"], printed, poll_interval)
        return

    if not records:
        click.echo(f"No events recorded for run '{run_id}'.")
        return

    _print_event_records(records)


@cli.command("cancel")
@click.argument("run_id")
@click.pass_context
def cancel(ctx: click.Context, run_id: str) -> None:
    """Cancel a running async run by terminating its child process."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]

    with StateStore(config["state_dir"]) as state:
        rec = state.get_run(run_id)
        if rec is None:
            if json_mode:
                click.echo(json.dumps({"run_id": run_id, "status": "not_found"}))
            else:
                click.echo(f"Run '{run_id}' was not found.")
            ctx.exit(1)
            return

        if rec["status"] != "running":
            if json_mode:
                click.echo(json.dumps({**rec, "cancelled": False}, indent=2, default=str))
            else:
                click.echo(f"Run '{run_id}' is already {rec['status']}.")
            ctx.exit(0)
            return

        pid = rec["details"].get("pid")
        if not isinstance(pid, int):
            msg = f"Run '{run_id}' does not have a cancellable PID."
            if json_mode:
                click.echo(
                    json.dumps({"run_id": run_id, "status": "not_cancellable", "error": msg})
                )
            else:
                click.echo(msg)
            ctx.exit(1)
            return

        try:
            termination = _terminate_pid(pid)
        except OSError as exc:
            msg = f"Failed to terminate PID {pid}: {exc}"
            if json_mode:
                click.echo(json.dumps({"run_id": run_id, "status": "cancel_failed", "error": msg}))
            else:
                click.echo(msg)
            ctx.exit(1)
            return

        stopped = _wait_for_pid_exit(pid)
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

    if json_mode:
        click.echo(json.dumps({**rec, "cancelled": stopped}, indent=2, default=str))
    else:
        if stopped:
            click.echo(f"Cancelled run '{run_id}' (PID {pid}).")
        else:
            click.echo(f"Cancellation requested for run '{run_id}' (PID {pid}).")


@cli.command("mcp")
def mcp() -> None:
    """Run Docket's MCP stdio server."""
    try:
        from docket.mcp_server import main as mcp_main
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc

    mcp_main()


@cli.command()
@click.argument("task_name")
@click.pass_context
def describe(ctx: click.Context, task_name: str) -> None:
    """Show a task's description and configuration."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    registry = Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))

    try:
        task_cls = registry.get(task_name)
    except RegistryError as exc:
        raise click.ClickException(str(exc)) from exc

    task_config = get_task_config(config, task_name)

    if json_mode:
        click.echo(
            json.dumps(
                _task_metadata(task_cls.name, task_cls, task_config),
                indent=2,
                default=str,
            )
        )
    else:
        click.echo(f"Task: {task_cls.name}")
        click.echo(f"Description: {task_cls.description}")
        if task_config:
            click.echo(f"Config: {json.dumps(task_config, indent=2, default=str)}")
        else:
            click.echo("Config: (default)")


@cli.command()
@click.argument("task_name", required=False)
@click.option(
    "--list", "list_only", is_flag=True, help="Show what would be generated without writing files."
)
@click.option(
    "--output-dir",
    default=None,
    help="Write units to this directory instead of ~/.config/systemd/user/.",
)
@click.pass_context
def install(
    ctx: click.Context, task_name: str | None, list_only: bool, output_dir: str | None
) -> None:
    """Generate systemd timer + service units for scheduled tasks."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    scheduled = get_scheduled_tasks(config)

    if not scheduled:
        if json_mode:
            click.echo(json.dumps({"installed": [], "message": "No scheduled tasks found"}))
        else:
            click.echo("No scheduled tasks found.")
        return

    # Filter to a specific task if requested.
    if task_name:
        if task_name not in config.get("tasks", {}):
            raise click.ClickException(f"Unknown task: {task_name}")
        if task_name not in scheduled:
            if json_mode:
                click.echo(
                    json.dumps({"installed": [], "message": f"Task '{task_name}' has no schedule"})
                )
            else:
                click.echo(f"Task '{task_name}' has no schedule key.")
            return
        scheduled = {task_name: scheduled[task_name]}

    if list_only:
        # Dry-run: show what would be generated.
        entries = {}
        for name, cfg in sorted(scheduled.items()):
            entries[name] = {
                "schedule": cfg.get("schedule", ""),
                "service": generate_service_unit(name, cfg),
                "timer": generate_timer_unit(name, cfg),
            }
        if json_mode:
            click.echo(json.dumps(entries, indent=2, default=str))
        else:
            click.echo("Scheduled tasks:")
            for name, info in sorted(entries.items()):
                click.echo(f"  {name}:")
                click.echo(f"    schedule: {info['schedule']}")
                click.echo(f"    timer unit OnCalendar: {cron_to_systemd(info['schedule'])}")
        return

    # Determine output directory.
    if output_dir:
        unit_output_dir = Path(output_dir)
    else:
        unit_output_dir = Path.home() / ".config" / "systemd" / "user"

    installed_paths: list[str] = []
    for name, cfg in sorted(scheduled.items()):
        paths = install_units(name, cfg, output_dir=unit_output_dir)
        installed_paths.extend(str(p) for p in paths)

    if json_mode:
        click.echo(
            json.dumps(
                {
                    "installed": installed_paths,
                    "count": len(installed_paths),
                },
                indent=2,
            )
        )
    else:
        for p in installed_paths:
            click.echo(f"  Written: {p}")
        click.echo("\nRun 'systemctl --user daemon-reload' to activate")


@cli.command()
@click.pass_context
def configure(ctx: click.Context) -> None:
    """Open the Docket configuration file in your editor.

    If the config file does not exist, it is created with sensible defaults
    before opening.  After editing, the YAML is validated — if it cannot
    be parsed, you are prompted to re-edit or abort.
    """
    config_path = DEFAULT_CONFIG_PATH

    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        defaults = {
            "state_dir": str(DEFAULT_CONFIG_PATH.parent / "state.db"),
            "tasks_dir": str(DEFAULT_CONFIG_PATH.parent / "tasks"),
            "logs_dir": str(DEFAULT_CONFIG_PATH.parent / "logs"),
            "tasks": {},
        }
        config_path.write_text(yaml.dump(defaults, default_flow_style=False, sort_keys=False))
        click.echo(f"Created default config at {config_path}")

    editor = os.environ.get("EDITOR", "vi")

    while True:
        try:
            subprocess.run(_editor_command(editor, config_path), check=False)
        except FileNotFoundError:
            raise click.ClickException(f"Editor '{editor}' not found. Set $EDITOR or install vi.")
        except OSError as exc:
            raise click.ClickException(f"Failed to launch editor: {exc}")

        # Validate the edited YAML and Docket's shared config contract.
        try:
            load_config(config_path)
            click.echo("Configuration validated successfully.")
            break
        except (yaml.YAMLError, ConfigError) as exc:
            click.echo(f"Invalid configuration: {exc}", err=True)
            if not click.confirm("Re-edit to fix?", default=True):
                raise click.ClickException("Aborted; config file may be invalid.") from None


@cli.command()
@click.pass_context
def health(ctx: click.Context) -> None:
    """Summarize task health from latest state and run history."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    payload = _health_payload(config)

    if json_mode:
        click.echo(json.dumps(payload, indent=2, default=str))
        return

    click.echo(payload["summary"])
    for category in ("failed", "degraded", "stale", "never_run", "healthy"):
        tasks = payload[category]
        if tasks:
            click.echo(f"  {category}: {', '.join(tasks)}")


@cli.command()
@click.option("--agent", is_flag=True, help="Run deeper agent-oriented operational checks.")
@click.pass_context
def doctor(ctx: click.Context, agent: bool) -> None:
    """Health check for the Docket installation itself."""
    config = _load_config()
    json_mode = ctx.obj["json_mode"]
    checks: list[dict[str, Any]] = []
    all_ok = True

    # Check config directory.
    config_dir = os.path.expanduser("~/.docket")
    config_file = os.path.join(config_dir, "config.yaml")
    if os.path.isfile(config_file):
        checks.append({"check": "config_file", "status": "ok", "path": config_file})
    else:
        checks.append({"check": "config_file", "status": "missing", "path": config_file})
        all_ok = False

    # Check state database.
    try:
        state = StateStore(config["state_dir"])
        state._connect()
        checks.append({"check": "state_db", "status": "ok", "path": config["state_dir"]})
        state.close()
    except StateError as exc:
        checks.append({"check": "state_db", "status": "error", "error": str(exc)})
        all_ok = False

    # Check tasks discovery.
    try:
        registry = Registry(tasks_dir=config.get("tasks_dir"), task_configs=config.get("tasks"))
        tasks = registry.discover()
        checks.append({"check": "task_discovery", "status": "ok", "tasks_found": len(tasks)})
    except RegistryError as exc:
        checks.append({"check": "task_discovery", "status": "error", "error": str(exc)})
        all_ok = False

    # Check tasks dir.
    tasks_dir = config.get("tasks_dir", "")
    if tasks_dir and os.path.isdir(tasks_dir):
        checks.append({"check": "tasks_dir", "status": "ok", "path": tasks_dir})
    elif tasks_dir:
        checks.append({"check": "tasks_dir", "status": "missing", "path": tasks_dir})

    if agent:
        agent_checks = _agent_doctor_checks(config)
        agent_ok = all(check["ok"] for check in agent_checks)
        all_ok = all_ok and agent_ok
        if json_mode:
            click.echo(
                json.dumps(
                    {
                        "healthy": all_ok,
                        "checks": agent_checks,
                        "installation_checks": checks,
                    },
                    indent=2,
                    default=str,
                )
            )
            ctx.exit(0 if all_ok else 1)
            return
        for check in agent_checks:
            status = "ok" if check["ok"] else "error"
            detail = f": {check['detail']}" if check.get("detail") else ""
            checks.append({"check": check["name"], "status": status, "detail": detail})

    if json_mode:
        click.echo(json.dumps({"ok": all_ok, "checks": checks}, indent=2))
    else:
        for c in checks:
            icon = "✓" if c["status"] == "ok" else "✗"
            click.echo(f"  {icon} {c['check']}: {c['status']}")
        if all_ok:
            click.echo("\nAll checks passed.")
        else:
            click.echo("\nSome checks failed. Run with --json for details.")

    ctx.exit(0 if all_ok else 1)


if __name__ == "__main__":
    cli()
