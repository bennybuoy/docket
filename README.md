# Docket

**Deterministic task runner for AI agents and systemd timers.**

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![MIT License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-174%20passing-brightgreen.svg)](tests/)

Docket gives AI agents and systemd timers a structured, self-documenting entry point for deterministic scheduled tasks — replacing shell scripts and token-burning LLM cron jobs for ops work that doesn't need reasoning. Every task produces structured JSON output, supports dry-run previews, and tracks state in SQLite so agents and schedulers can inspect results without re-running.

## Features

- ✅ **Deterministic task runner** — a clean CLI for ops work that doesn't need LLM reasoning
- ✅ **Structured JSON output** — `--json` flag for machine / agent consumption
- ✅ **Dry-run support** — `--dry-run` on every task, no side effects
- ✅ **Configurable retry with exponential backoff** — per-task `retry` and `backoff_base`
- ✅ **Lock files** — prevent concurrent runs of the same task (`--force` to bypass)
- ✅ **Notification hooks** — `on_success` / `on_failure` shell commands
- ✅ **systemd timer generation** — `docket install` writes `.service` + `.timer` units
- ✅ **Config editing** — `docket configure` opens config in `$EDITOR` with validation
- ✅ **Health self-check** — `docket doctor` verifies your installation
- ✅ **Drop-in task discovery** — entry points + `~/.docket/tasks/` directory
- ✅ **SQLite-backed state tracking** — last run, exit code, and summary per task

## Installation

```bash
# Install from PyPI
pip install docket

# Install for development
pip install -e ".[dev]"
```

## Quick start

**1. Create a config file:**

```bash
docket configure
```

Or manually create `~/.docket/config.yaml`:

```yaml
tasks:
  backup:
    source: /home/user/data
    remote: remote:backup
    tool: rclone
    schedule: "0 2 * * *"
    retry: 3
    backoff_base: 2.0
    on_success: "notify-send 'Backup succeeded'"
    on_failure: "notify-send 'Backup failed'"
  health-check:
    checks: [disk, memory, systemd-units]
    disk_threshold_pct: 85
    memory_threshold_pct: 90
    systemd_units: [nginx.service, postgresql.service]
```

**2. Run a task:**

```bash
docket run backup --dry-run   # preview
docket run backup             # execute for real
```

**3. Check status:**

```bash
docket status
docket status backup          # specific task
```

## Commands

| Command | Description |
|---------|-------------|
| `docket list` | List all discovered tasks and their last run status |
| `docket run <task>` | Execute a task (`--dry-run` to preview, `--force` to bypass guards) |
| `docket status [<task>]` | Show last run status for all tasks or a specific task |
| `docket describe <task>` | Show a task's description and resolved configuration |
| `docket install [<task>]` | Generate systemd timer + service units for scheduled tasks (`--list` to preview) |
| `docket configure` | Open config in `$EDITOR` with YAML validation on save |
| `docket doctor` | Self-diagnostic: checks config, state DB, and task discovery |

All commands support `--json` for structured output and `-v` / `-vv` for logging.

## Configuration

Configuration lives in `~/.docket/config.yaml`. The full schema:

```yaml
# Top-level settings
state_dir: ~/.docket/state.db       # SQLite database for run history
tasks_dir: ~/.docket/tasks          # Drop-in directory for custom task .py files

# Per-task configuration under "tasks"
tasks:
  backup:
    source: /data/backup            # Local path to back up
    remote: remote:backup           # rclone remote destination
    tool: rclone                    # "rclone" or "rsync"
    extra_args: []                  # Additional CLI args for the backup tool
    schedule: "0 2 * * *"          # Cron schedule (for docket install)
    retry: 3                        # Max retry attempts on failure
    backoff_base: 2.0               # Exponential backoff base (seconds)
    on_success: "notify-send 'Backup done'"      # Shell command(s) on success
    on_failure: "notify-send 'Backup failed'"    # Shell command(s) on failure
    docket_bin: docket              # Override docket binary path for systemd units

  health-check:
    checks: [disk, memory, systemd-units]  # Which checks to run
    disk_threshold_pct: 90                  # Fail if disk usage exceeds this %
    memory_threshold_pct: 90                # Fail if memory usage exceeds this %
    systemd_units: []                        # Units that must be active
    schedule: "*/15 * * * *"                # Every 15 minutes
```

### Per-task config keys

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `schedule` | string | — | Cron expression for systemd timer generation |
| `retry` | int | `0` | Max retry attempts when task fails |
| `backoff_base` | float | `2.0` | Base for exponential backoff (wait = `backoff_base ** attempt`) |
| `on_success` | string or list | — | Shell command(s) to run on task success |
| `on_failure` | string or list | — | Shell command(s) to run on task failure |
| `docket_bin` | string | `docket` | Path to docket binary for generated systemd units |

All other keys are passed directly to the task's `run()` / `dry_run()` as the `config` dict.

## Writing custom tasks

Create a Python class extending `BaseTask`:

```python
from docket.task import BaseTask, TaskResult

class MyTask(BaseTask):
    name = "my-task"
    description = "Does something useful"

    def run(self, config: dict) -> TaskResult:
        # ... actual work ...
        return TaskResult(ok=True, summary="Done")

    def dry_run(self, config: dict) -> TaskResult:
        return TaskResult(ok=True, summary="Would do something", dry_run=True)
```

Register via entry point in `pyproject.toml`:

```toml
[project.entry-points."docket.tasks"]
my-task = "my_package.tasks:MyTask"
```

Or drop a `.py` file into `~/.docket/tasks/`.

See [docs/writing-tasks.md](docs/writing-tasks.md) for the full guide.

## Built-in tasks

### `backup`

Syncs a local directory to a remote destination using **rclone** (default) or **rsync**.

Config keys: `source`, `remote`, `tool` (`rclone` or `rsync`), `extra_args`.

```yaml
tasks:
  backup:
    source: /home/user/data
    remote: remote:backup
    tool: rclone
```

### `health-check`

Runs system health checks: disk usage, memory usage, and systemd unit status.

Config keys: `checks` (list of `disk`, `memory`, `systemd-units`), `disk_threshold_pct`, `memory_threshold_pct`, `systemd_units`.

```yaml
tasks:
  health-check:
    checks: [disk, memory, systemd-units]
    disk_threshold_pct: 85
    memory_threshold_pct: 90
    systemd_units: [nginx.service]
```

## Exit codes

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | Failure (task error, lock contention, config error) |
| `2` | Dry-run completed (no side effects) |

## Architecture

```
CLI (click)
  │
  ├─► Registry ── discovers ──► BaseTask subclasses
  │     (entry points + ~/.docket/tasks/)
  │
  ├─► Config (YAML loader with defaults)
  │
  ├─► Task.run() / Task.dry_run()
  │     ├─► Retry (exponential backoff)
  │     ├─► LockFile (prevent concurrent runs)
  │     └─► Hooks (on_success / on_failure shell commands)
  │
  └─► StateStore (SQLite)
        └─ last run, exit code, summary per task
```

**Key modules:**

| Module | Role |
|--------|------|
| `docket.cli` | Click CLI — all commands |
| `docket.task` | `BaseTask` ABC + `TaskResult` dataclass |
| `docket.registry` | Task discovery via entry points and drop-in directory |
| `docket.config` | YAML config loader with path expansion and defaults |
| `docket.state` | SQLite-backed state store (last run per task) |
| `docket.lockfile` | fcntl-based lock files to prevent concurrent runs |
| `docket.retry` | Exponential backoff retry logic |
| `docket.hooks` | Notification hooks (`on_success` / `on_failure`) |
| `docket.systemd` | systemd unit generation and cron↔OnCalendar conversion |
| `docket.logging` | Dual JSON / human-readable log setup |

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
python -m pytest tests/ -q

# Lint
ruff check .

# Build
python -m build
```

## License

[MIT](LICENSE)