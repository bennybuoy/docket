# Agent Integration Guide

Docket is designed to be driven by AI agents and automation tools — not just
humans.  This guide covers everything an agent (Hermes, Claude Code, a cron
daemon, etc.) needs to integrate with Docket reliably.

---

## Quick Start

Start with the self-describing contract, then describe before execution:

```bash
# 1. Discover what's available
docket --json capabilities

# 2. Run a task
docket --json describe backup

# 3. Check last-known status
docket --json run backup --dry-run
```

All three support `--json` for machine-readable output.  When in doubt, add
`--json`.

If `describe` returns a non-empty `input_schema`, pass invocation values with
`--inputs` rather than editing configuration or Python:

```bash
docket --json run health-check --dry-run \
  --inputs '{"checks":["disk"],"disk_threshold_pct":85}'
```

The Python API and MCP tools accept the same object as `inputs`. Undeclared
fields and wrong types are rejected before execution. The Python API and MCP
do not expose the human CLI's `--force` bypass.

For a policy-bound operation, use `preview` and retain the exact inputs:

```bash
docket --json preview cleanup --inputs '{"target":"/srv/agent-data/old"}'
# A human or separately scoped approver approves the returned preview_id.
docket --json execute cleanup --preview-id <preview_id> \
  --inputs '{"target":"/srv/agent-data/old"}'
```

Do not retry with modified inputs or reuse a preview. Changed, expired, denied,
unapproved, and consumed previews fail closed. In MCP, a worker on the
`execute-strict` profile uses `docket_preview_task` then `docket_execute_task`.
A separate `approve` profile can inspect that preview and call
`docket_approve_preview`; the worker never receives that tool and the approver
never receives execution tools. See [Policy and approvals](policy.md).

Successful execution returns a provenance receipt. Preserve its `receipt_id`
or the run ID and verify before trusting artifacts:

```bash
docket receipt verify <receipt_id>
```

In Python use `api.receipt(id)` and `api.verify_receipt(id)`; MCP exposes
`docket_receipt` and `docket_verify_receipt`. Supply caller correlation with
CLI `--context`, Python `context={...}`, or the MCP `context` field. Credential
values never belong in context.

Use `after_cursor` when resuming event observation. Every record contains a
`docket.event/v1` envelope and monotonically increasing per-run `event_index`.
On terminal results, inspect `wakeAgent`: false means no reasoning turn is
needed; true includes severity, reason, evidence, recommended action, and wake
delivery status. See [Events and wakeAgent](events-and-wake.md).

---

## How `--json` Mode Works

| Stream | Content |
|--------|---------|
| **stdout** | One structured JSON envelope with `ok`, `summary`, `details`, `exit_code`, etc. |
| **stderr** | Diagnostic log records enabled by `-v` / `-vv`; do not parse as the result. |
| **exit code** | 0 = success, 1 = failure, 2 = dry-run |

Parsing strategy:

```bash
# Capture the complete machine result from stdout
docket --json run backup >result.json
python3 -c "import json; d=json.load(open('result.json')); print(d['ok'])"
```

Example stdout JSON envelope:

```json
{
  "ok": true,
  "summary": "Backed up 142 files (2.3 GB)",
  "details": {
    "files_copied": 142,
    "bytes_transferred": 2465183744
  },
  "dry_run": false,
  "exit_code": 0
}
```

When **notification hooks** are configured, the JSON envelope includes a
`hooks` array:

```json
{
  "ok": true,
  "summary": "Backed up 142 files",
  "details": {},
  "dry_run": false,
  "exit_code": 0,
  "hooks": [
    {"command": "echo 'backup done'", "exit_code": 0, "stdout": "backup done", "stderr": ""},
    {"command": "curl https://hooks.example.com/done", "exit_code": 0, "stdout": "OK", "stderr": ""}
  ]
}
```

---

## Exit Code Mapping

| Code | Meaning | When |
|------|---------|------|
| `0` | Success | Task completed normally |
| `1` | Failure | Task raised an error or returned `ok=False` |
| `2` | Dry-run | `--dry-run` was passed and the preview succeeded |

Agent logic:

```python
import subprocess, json

proc = subprocess.run(
    ["docket", "run", "backup", "--json"],
    capture_output=True, text=True,
)
meta = json.loads(proc.stdout)  # structured result

if proc.returncode == 0:
    print("Success:", meta["summary"])
elif proc.returncode == 2:
    print("Dry run:", meta["summary"])
else:
    print("Failed:", meta["summary"])
```

---

## Example: Hermes Cron Job Using Docket

Instead of burning LLM tokens on a cron loop, use Docket for deterministic
scheduled tasks and reserve the LLM for decision-making:

```yaml
# Hermes job definition
- name: daily-backup
  schedule: "0 3 * * *"
  action: shell
  command: |
    docket run backup --json 2>/tmp/backup-meta.json
    EXIT=$?
    if [ $EXIT -ne 0 ]; then
      # Escalate to the LLM only on failure
      echo "Backup failed — analyze and fix" | hermes chat
    fi
```

Why this is better than `hermes chat "run my backup"`:

- **Zero tokens** for the happy path — Docket handles it deterministically.
- **Fast** — no LLM latency for routine operations.
- **Repeatable** — same config, same result, every time.
- **Observable** — `--json` gives structured state for monitoring.

---

## Example: systemd Timer Generated by `docket install`

Docket can generate systemd units from your task schedule:

```bash
# Generate and install systemd timer + service
docket install backup

# Or install all scheduled tasks at once
docket install
```

This writes two files:

**~/.config/systemd/user/docket-backup.service**
```ini
[Unit]
Description=Docket task: backup

[Service]
Type=oneshot
ExecStart=/usr/local/bin/docket run backup
```

**~/.config/systemd/user/docket-backup.timer**
```ini
[Unit]
Description=Docket timer: backup

[Timer]
OnCalendar=*-*-* 03:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

Activate:

```bash
systemctl --user daemon-reload
systemctl --user enable --now docket-backup.timer
```

---

## Example: Claude Code Calling Docket

Claude Code (or any tool-calling agent) can use Docket as a trusted execution
layer:

```python
# Inside a Claude Code tool handler
import subprocess, json

def run_docket_task(task_name: str, dry_run: bool = False) -> dict:
    """Execute a Docket task and return structured results."""
    args = ["docket", "run", task_name, "--json"]
    if dry_run:
        args.append("--dry-run")

    proc = subprocess.run(args, capture_output=True, text=True)
    return {
        "exit_code": proc.returncode,
        "metadata": json.loads(proc.stdout) if proc.stdout.strip() else {},
        "diagnostics": proc.stderr.strip(),
    }

# Usage: dry-run first, then commit
preview = run_docket_task("backup", dry_run=True)
if preview["exit_code"] == 2:
    print("Dry-run OK:", preview["metadata"]["summary"])
    result = run_docket_task("backup")
    print("Result:", result["metadata"]["summary"])
```

---

## How to Write a Custom Task

Drop a `.py` file into `~/.docket/tasks/`.  Any concrete `BaseTask` subclass
is auto-discovered:

```python
# ~/.docket/tasks/cleanup_downloads.py
from docket.task import BaseTask, TaskResult
import os, shutil

class CleanupDownloads(BaseTask):
    name = "cleanup-downloads"
    description = "Remove files older than 30 days from ~/Downloads"

    def run(self, config: dict) -> TaskResult:
        cutoff_days = config.get("cutoff_days", 30)
        downloads = os.path.expanduser("~/Downloads")
        removed = 0
        for f in os.listdir(downloads):
            path = os.path.join(downloads, f)
            # ... age check logic ...
            # os.remove(path)
            removed += 1
        return TaskResult(
            ok=True,
            summary=f"Removed {removed} old files",
            details={"files_removed": removed, "cutoff_days": cutoff_days},
        )

    def dry_run(self, config: dict) -> TaskResult:
        cutoff_days = config.get("cutoff_days", 30)
        return TaskResult(
            ok=True,
            summary=f"Would remove files older than {cutoff_days} days",
            details={"cutoff_days": cutoff_days},
            dry_run=True,
        )
```

Then configure it:

```yaml
# ~/.docket/config.yaml
tasks:
  cleanup-downloads:
    cutoff_days: 14
    on_success:
      - "echo 'cleanup done'"
      - "curl https://hooks.example.com/cleanup-done"
    on_failure: "echo 'cleanup failed'"
```

And run it:

```bash
docket run cleanup-downloads
```

---

## How to Parse JSON Output Programmatically

### Python

```python
import subprocess, json

proc = subprocess.run(
    ["docket", "run", "backup", "--json"],
    capture_output=True, text=True,
)
result = json.loads(proc.stdout)

assert result["ok"] is True
print(f"Summary: {result['summary']}")
print(f"Details: {result['details']}")
```

### Shell (jq)

```bash
docket --json run backup >result.json
jq -r '.summary' result.json
```

### Node.js

```javascript
const { execSync } = require("child_process");
const output = execSync("docket --json run backup", {
  encoding: "utf8",
});
const result = JSON.parse(output);
console.log(result.ok ? "Success" : "Failed");
```

### List tasks programmatically

```bash
docket list --json | jq '.[] | .name'
```

### Status query

```bash
docket status --json | jq '.[] | select(.exit_code != 0) | .task_name'
```

---

## Notification Hooks (on_success / on_failure)

Tasks can define shell commands that run after execution:

```yaml
tasks:
  backup-gdrive:
    source: /data
    remote: gdrive:backup
    on_success: "echo 'backup done'"
    on_failure: "echo 'backup failed'"
```

Or use a list for multiple hooks:

```yaml
tasks:
  backup-gdrive:
    on_success:
      - "echo 'backup done'"
      - "curl https://hooks.example.com/done"
    on_failure:
      - "echo 'backup failed'"
      - "notify-send 'Docket' 'Backup failed'"
```

**Key properties:**

- Commands run via shell (`/bin/sh`) — pipes and redirects work.
- 30-second timeout per command.
- Hook failure is **non-blocking**: it doesn't affect the task's exit code.
- Hook results appear in `--json` output under the `hooks` key.

---

## `docket configure` — Interactive Setup

Open and edit the config file with your `$EDITOR` (falls back to `vi`):

```bash
docket configure
```

- Creates `~/.docket/config.yaml` with defaults if it doesn't exist.
- Validates YAML after you save — prompts to re-edit if the file is invalid.

Useful for initial setup or when an agent needs to hand off config editing to
a human operator.
