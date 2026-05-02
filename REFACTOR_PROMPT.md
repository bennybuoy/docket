# Refactor: Remove CliRunner from production code in Docket

## Problem
`src/docket/api.py` and `src/docket/cli.py` both import `click.testing.CliRunner` — a test utility — to invoke CLI commands programmatically. This is wrong for production code: CliRunner creates isolated Click contexts that don't share real config, state, or signal handling.

## Two locations to fix

1. **`src/docket/api.py`** — Every function calls `_invoke_json(args)` which uses `CliRunner().invoke(cli, ["--json", *args])`. These should call core business logic functions directly.

2. **`src/docket/cli.py` line 579** — `_run_dependencies()` uses `CliRunner().invoke(cli, args)` to run predecessor tasks. This should call a core function directly.

## Strategy: Extract core logic into `src/docket/core.py`

Create a new `core.py` module with pure Python functions that return structured data (dicts, lists, None for errors). Each function does the business logic and returns a result — no Click, no output formatting, no exit codes. Then:

- **CLI commands** become thin wrappers that call core functions and format output (JSON, human-readable, exit codes)
- **api.py** calls core functions directly
- **_run_dependencies** calls core's run_task function

## What core.py should contain

Extract these operations from cli.py into core.py as plain functions:

- `run_task(task_name, dry_run=False, force=False, async_mode=False, existing_run_id=None, skip_daily_guard=False)` → returns a result dict (the same shape as the JSON payloads currently built inline in the `run` command)
- `list_tasks()` → returns list of task dicts
- `describe_task(task_name)` → returns task metadata dict
- `task_status(task_name=None, run_id=None)` → returns status dict/list
- `task_runs(task_name=None, limit=20)` → returns list of run dicts
- `wait_for_run(run_id, timeout=None, poll_interval=1.0)` → returns final run dict
- `run_logs(run_id, tail=None)` → returns log content
- `run_events(run_id, limit=500)` → returns list of event dicts
- `cancel_run(run_id)` → returns cancellation dict
- `capabilities()` → returns capabilities dict
- `health()` → returns health dict
- `doctor(agent=False)` → returns doctor checks dict

Each function should:
1. Load config via `load_config()` (from docket.config)
2. Create Registry, StateStore etc. as needed
3. Do the work
4. Return a dict with `ok`, `status`, `summary`, `details`, `exit_code` etc.

The `run_task` function is the most complex — it currently does: config load, task discovery, schema validation, dependency resolution, daily guard check, lock acquisition, retry logic, async spawn, state recording, hook execution. All of this should move to core.py.

For errors, raise custom exceptions (e.g. `DocketError` with `exit_code` and `payload` attributes) rather than `click.ClickException`.

## Then update

1. **cli.py** — Remove CliRunner import. Each @cli.command function calls the corresponding core function, catches DocketError exceptions, and formats output. Keep _run_dependencies but have it call `core.run_task()` instead of CliRunner.

2. **api.py** — Remove CliRunner import. Each function calls the corresponding core function directly and returns the result. Remove the `_invoke_json` helper entirely.

3. **mcp_server.py** — Already calls api.py functions, so it's automatically fixed.

## Rules

- Keep ALL 332+ existing tests passing without modification
- The CLI interface must not change — same flags, same output, same exit codes
- The api.py interface must not change — same function signatures, same return shapes
- Don't add new dependencies
- Run `python -m pytest tests/ -q` after completing to verify

## Files to read first

- `src/docket/cli.py` — all of it, especially the `run` command (line 952-1255)
- `src/docket/api.py` — all of it
- `src/docket/mcp_server.py` — all of it
- `src/docket/config.py` — to understand config loading
- `src/docket/state.py` — to understand state management
- `src/docket/hooks.py` — to understand hook execution
- `tests/test_cli.py` — to understand test patterns