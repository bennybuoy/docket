# Writing Tasks

Every Docket task is a Python class that extends `BaseTask` and implements two methods.

## The contract

```python
from docket.task import BaseTask, TaskResult

class MyTask(BaseTask):
    name = "my-task"           # Unique slug used in CLI commands
    description = "What it does"  # Shown in `docket list`

    def run(self, config: dict) -> TaskResult:
        # Execute the task for real.
        return TaskResult(ok=True, summary="Did the thing")

    def dry_run(self, config: dict) -> TaskResult:
        # Preview — no side effects.
        return TaskResult(ok=True, summary="Would do the thing", dry_run=True)
```

## TaskResult fields

| Field | Type | Description |
|-------|------|-------------|
| `ok` | `bool` | Whether the task succeeded |
| `summary` | `str` | Human-readable one-line summary |
| `details` | `dict` | Optional machine-readable details (JSON output) |
| `dry_run` | `bool` | True if from `dry_run()` |

## Exit codes

- `0` = success
- `1` = failure
- `2` = dry-run no-op
- Task can return custom codes via `exit_code` property override.

## Config

Task-specific config comes from `~/.docket/config.yaml` under `tasks.<name>`:

```yaml
tasks:
  my-task:
    source: /data/stuff
    retries: 3
```

The `config` dict passed to `run()` / `dry_run()` is exactly the `tasks.my-task` mapping.

## Registration

### Option A: Entry point (recommended for packages)

In your `pyproject.toml`:

```toml
[project.entry-points."docket.tasks"]
my-task = "my_package.tasks:MyTask"
```

### Option B: Drop-in file

Place a `.py` file in `~/.docket/tasks/`. Any concrete `BaseTask` subclass in the file is automatically discovered.

## Best practices

1. **Always implement `dry_run()`** — it's required by the ABC and essential for agent preview.
2. **Return structured `details`** — agents consume JSON; include counts, paths, durations.
3. **Don't swallow exceptions** — let unexpected errors propagate; the CLI catches them.
4. **Keep tasks idempotent** — re-running a successful task should be safe.
5. **Use the `--force` flag** — skip the "already ran today" guard in config if needed.