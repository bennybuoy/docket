# Security boundary

Docket is a local execution engine, not a sandbox. A task runs with the same OS
identity and filesystem/network permissions as the Docket process. Only install
task code and configure commands that you trust.

## Agent-facing sanitization

CLI/API/MCP task metadata, results, errors, command-task events, and capability
payloads are sanitized before they are returned to an agent-facing caller.
Docket redacts:

- values in `env` and `headers` mappings;
- secret-shaped fields such as tokens, passwords, API keys, authorization
  values, credentials, private keys, and webhook URLs;
- values resolved from `required_env` and `*_env` references in the active
  profile; and
- common credential forms embedded in free text.

Redaction is a backstop, not permission to print secrets. Task implementations
must avoid placing secret material in summaries, details, exceptions, logs, or
events. Raw child-process log files are local operator artifacts and should be
protected with OS permissions; do not expose them to untrusted callers.

## Execution controls

The human CLI retains `--force` for deliberate recovery and administration.
The MCP contract does not expose it, so a model cannot bypass locks or the
already-run guard through MCP input. MCP destructive execution is also denied
by default. The server operator must set `DOCKET_MCP_ALLOW_DESTRUCTIVE=1`, or
the caller must use dry-run.

Locks live in the active profile's `locks_dir`. This keeps separate profiles
isolated while ensuring all processes using one profile contend on the same
task lock.

These controls reduce accidental and model-driven risk; they do not turn
arbitrary task code or shell commands into safe code.

Policy evaluation happens before the legacy force-controlled guards. Force can
therefore never bypass a policy deny, required preview, or approval. Approval is
available only through the local operator CLI/core control plane; MCP and the
agent-facing Python API can preview and execute but cannot self-approve.
