# Docket

**Deterministic task runner for AI agents.**

Docket gives AI agents and systemd timers a structured, self-documenting entry point for deterministic scheduled tasks — replacing shell scripts and token-burning LLM cron jobs for ops work that doesn't need reasoning.

```bash
# Discover available tasks
docket list

# Preview what would happen
docket run backup --dry-run

# Execute for real
docket run backup

# Check status
docket status backup

# Machine-readable JSON for agents
docket run backup --json
```

## Why this exists

AI agents route everything through LLM turns — including scheduled backup/sync/healthcheck tasks that are purely deterministic. This wastes tokens, adds latency, and creates a dependency on model availability for ops work that doesn't need reasoning.

Docket gives agents a `docket run backup` they can call without thinking — and gives systemd/cron the same clean entry point. No shell script archaeology, no token spend, no fragile quoting.

## Install

```bash
pip install docket
```

## Quick start

1. Create `~/.docket/config.yaml`:
   ```yaml
   tasks:
     backup:
       source: /home/user/data
       remote: remote:backup
       tool: rclone
     health-check:
       checks: [disk, memory]
   ```

2. Run a task:
   ```bash
   docket run backup --dry-run   # preview
   docket run backup             # execute
   ```

3. Check status:
   ```bash
   docket status
   ```

## Writing tasks

Create a Python class that extends `BaseTask`:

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

Register it via an entry point in your `pyproject.toml`:

```toml
[project.entry-points."docket.tasks"]
my-task = "my_package:MyTask"
```

Or drop a `.py` file into `~/.docket/tasks/`.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Failure |
| 2 | Dry-run no-op |
| 10+ | Task-specific |

## Architecture

See [docs/architecture.md](docs/architecture.md) for the full design.

## Development

```bash
pip install -e ".[dev]"
pytest
```

## License

MIT