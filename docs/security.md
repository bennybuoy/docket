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
therefore never bypass a policy deny, required preview, or approval.

There are two approval paths. Human approval stays on the local CLI. Delegated
agent approval is available only on a separately launched `approve` MCP profile
whose identity is fixed by `--approver-id`; that profile has no execution tools.
The recommended worker profile is `execute-strict`, whose identity is fixed by
`--principal`; caller-supplied context cannot override it, and it has no approval,
raw-run, async-run, or cancellation tools. Signed agent approvals bind the exact
requester, approver scope, preview, reason, and expiry and are reverified at
execution.

Tool separation is not an OS sandbox. Keep the approver HMAC key out of the
worker environment and prevent worker agents from editing the configuration or
state database, invoking the operator CLI, or launching a new approver process.
Use distinct service accounts or a locked-down launcher when the agents are not
equally trusted. Keep human review for critical risk, novel effect classes,
policy/config changes, credential rotation, and expansion of an approver scope.
