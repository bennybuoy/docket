# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Delegated agent approvals with server-bound requester/approver principals,
  exact task/risk/effect scopes, short-lived HMAC-signed approval bindings, and
  requester-only execution.
- Separate MCP `execute-strict` and `approve` profiles so worker agents cannot
  approve and approver agents cannot execute, run asynchronously, or cancel.
- `backup` now supports `tool: gog`, which creates a temporary `.tar.zst` archive
  from `source`, honors `excludes` via `tar --exclude`, and uploads it with
  `gog drive upload` while preserving Docket's dry-run, run history, async,
  hook, and idle-timeout behaviour.

### Fixed
- Exact-preview MCP execution now honors the destructive-task server opt-in in
  the same way as raw MCP execution.
- Config-defined `type: command` tasks now override built-in/entry-point tasks
  with the same name. Explicit local config should win over packaged defaults.

## [0.1.0] - 2026-04-26

### Added
- Core task runner CLI with list, run, status, describe, doctor commands
- `--json` flag for structured machine-readable output
- `--dry-run` flag for safe task preview
- `--force` flag to bypass already-ran-today guard and lock acquisition
- BaseTask ABC with run()/dry_run() contract and TaskResult dataclass
- SQLite-backed state store tracking last run per task
- Task registry via entry points + drop-in directory (~/.docket/tasks/)
- YAML config loader with defaults and path expansion
- Built-in tasks: backup (rclone/rsync) and health-check (disk, memory, systemd)
- `docket install` command for systemd timer/service unit generation
- `docket configure` command for $EDITOR-based config editing
- Lock file support to prevent concurrent runs of the same task
- Configurable retry with exponential backoff (per-task retry/backoff_base)
- Notification hooks (on_success/on_failure shell commands)
- `docket doctor` self-diagnostic command
- Dual JSON/human logging
- 174 tests passing

### Security
- Hook commands use shell=True — only use config from trusted sources
- Environment variable expansion in hooks is intentional but allows arbitrary execution
