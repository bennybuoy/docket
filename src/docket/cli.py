"""Click CLI — root group and subcommands."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import click
import yaml

from docket import __version__
from docket.config import DEFAULT_CONFIG_PATH, get_task_config, load_config
from docket.hooks import Hooks
from docket.lockfile import LockFile
from docket.logging import setup_logging
from docket.registry import Registry, RegistryError
from docket.retry import retry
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


def _build_result_output(
    result: TaskResult,
    json_mode: bool,
    retry_count: int = 0,
    hook_results: list[tuple[str, int, str, str]] | None = None,
) -> str:
    """Format a TaskResult for terminal output or JSON consumption."""
    if json_mode:
        payload: dict[str, Any] = {
            "ok": result.ok,
            "summary": result.summary,
            "details": result.details,
            "dry_run": result.dry_run,
            "exit_code": result.exit_code,
            "retry_count": retry_count,
        }
        if hook_results:
            payload["hooks"] = [
                {"command": cmd, "exit_code": ec, "stdout": out, "stderr": err}
                for cmd, ec, out, err in hook_results
            ]
        return json.dumps(payload, indent=2, default=str)
    prefix = "[DRY RUN] " if result.dry_run else ""
    status = "OK" if result.ok else "FAILED"
    retry_suffix = f" (after {retry_count} retries)" if retry_count > 0 else ""
    return f"{prefix}{status}{retry_suffix}: {result.summary}"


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
    config = load_config()
    json_mode = ctx.obj["json_mode"]
    registry = Registry(tasks_dir=config.get("tasks_dir"))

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


@cli.command()
@click.argument("task_name")
@click.option(
    "--dry-run", is_flag=True, help="Preview what the task would do without side effects."
)
@click.option("--force", is_flag=True, help="Skip 'already ran today' guard and lock acquisition.")
@click.pass_context
def run(ctx: click.Context, task_name: str, dry_run: bool, force: bool) -> None:
    """Execute a task."""
    config = load_config()
    json_mode = ctx.obj["json_mode"]
    registry = Registry(tasks_dir=config.get("tasks_dir"))

    try:
        task_cls = registry.get(task_name)
    except RegistryError as exc:
        raise click.ClickException(str(exc)) from exc

    task = task_cls()
    task_config = get_task_config(config, task_name)

    with StateStore(config["state_dir"]) as state:
        # Guard: skip if task already ran successfully today unless --force.
        if not dry_run and not force:
            prev = state.get(task_name)
            if prev and prev["exit_code"] == 0 and not prev["dry_run"]:
                from datetime import datetime, timezone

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
                    ctx.exit(1)
                    return

        try:
            # --- Execute task (with optional retry) ---
            max_retries = int(task_config.get("retry", 0))
            backoff_base = float(task_config.get("backoff_base", 2.0))
            retry_count = 0
            result: TaskResult | None = None
            hook_results: list[tuple[str, int, str, str]] | None = None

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

            assert result is not None  # Guaranteed after the try/except above

            # --- Run notification hooks (non-blocking) ---
            try:
                hooks = Hooks(task_config)
                hook_type = "on_success" if result.ok else "on_failure"
                hook_results = hooks.run_hooks(hook_type, result)
            except Exception:
                logger.exception("Hook execution failed")
                hook_results = None

            # Record state.
            state.record(
                task_name=task_name,
                exit_code=result.exit_code,
                summary=result.summary,
                details=result.details,
                dry_run=result.dry_run,
            )

            # Output.
            output = _build_result_output(
                result,
                json_mode,
                retry_count=retry_count,
                hook_results=hook_results if hook_results else None,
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
@click.pass_context
def status(ctx: click.Context, task_name: str | None) -> None:
    """Show last run status for all tasks or a specific task."""
    config = load_config()
    json_mode = ctx.obj["json_mode"]

    with StateStore(config["state_dir"]) as state:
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
                    click.echo(f"  {rec['task_name']}: {status}{dr} at {rec['last_run']}")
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
                    click.echo(f"  {rec['task_name']:30s} {status}{dr}  {rec['last_run']}")


@cli.command()
@click.argument("task_name")
@click.pass_context
def describe(ctx: click.Context, task_name: str) -> None:
    """Show a task's description and configuration."""
    config = load_config()
    json_mode = ctx.obj["json_mode"]
    registry = Registry(tasks_dir=config.get("tasks_dir"))

    try:
        task_cls = registry.get(task_name)
    except RegistryError as exc:
        raise click.ClickException(str(exc)) from exc

    task_config = get_task_config(config, task_name)

    if json_mode:
        click.echo(
            json.dumps(
                {
                    "name": task_cls.name,
                    "description": task_cls.description,
                    "config": task_config,
                },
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
    config = load_config()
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
            "tasks": {},
        }
        config_path.write_text(yaml.dump(defaults, default_flow_style=False, sort_keys=False))
        click.echo(f"Created default config at {config_path}")

    editor = os.environ.get("EDITOR", "vi")

    while True:
        try:
            subprocess.run([editor, str(config_path)], check=False)
        except FileNotFoundError:
            raise click.ClickException(f"Editor '{editor}' not found. Set $EDITOR or install vi.")
        except OSError as exc:
            raise click.ClickException(f"Failed to launch editor: {exc}")

        # Validate the edited YAML.
        try:
            with open(config_path) as f:
                yaml.safe_load(f)
            click.echo("Configuration validated successfully.")
            break
        except yaml.YAMLError as exc:
            click.echo(f"Invalid YAML: {exc}", err=True)
            if not click.confirm("Re-edit to fix?", default=True):
                raise click.ClickException("Aborted; config file may be invalid.") from None


@cli.command()
@click.pass_context
def doctor(ctx: click.Context) -> None:
    """Health check for the Docket installation itself."""
    config = load_config()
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
        registry = Registry(tasks_dir=config.get("tasks_dir"))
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
