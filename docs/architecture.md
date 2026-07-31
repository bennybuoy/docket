# Architecture

Docket is a deterministic execution layer for agents and operators. The CLI,
Python API, and MCP stdio adapter are interfaces over the same core; task
execution, validation, locking, state, and sanitization remain in-process and
interface-independent.

## Components

- `task.py`: `BaseTask` contract and frozen `TaskResult`.
- `config.py`: profile-aware YAML loading and validation. Relative default
  state, task, log, and lock locations follow the selected config profile.
- `registry.py`: built-in entry points in the `docket.tasks` group plus Python
  drop-ins from `tasks_dir` and verified declarative package tasks.
- `packages.py`: inert package inspection/install, checksum validation, and
  permission/contract update previews.
- `core.py`: discovery, synchronous/asynchronous execution, retries, locks,
  policy gates, history, logs, events, receipts, hooks, cancellation, and
  agent-safe output.
- `policy.py`: resolved effect evaluation and stable approval bindings.
- `approvals.py`: delegated approver scopes, requester separation, and
  short-lived HMAC approval signatures.
- `receipts.py`: provenance payloads, artifact checksums, and verification.
- `events.py`, `wake.py`: lifecycle envelopes and escalation-only wake delivery.
- `state.py`: SQLite latest state, immutable run history, previews, one-use
  approvals, delegated child tokens, hash-chained receipts, and run events.
- `security.py`: centralized fail-closed redaction for agent-facing values.
- `cli.py`, `api.py`, `mcp_server.py`: human, programmatic, and MCP adapters.

## Data flow

```text
Agent/operator -> CLI | Python API | MCP
                        |
                        v
                 Core + policy gates
                  |      |       |
             Registry  Config   Lock
                  |              |
                  v              v
                Task -------> TaskResult
                                  |
                  State / logs / events / receipts
                                  |
                       Sanitized interface result
```

In `--json` mode, the result envelope is emitted on stdout. Diagnostic logging
uses stderr. MCP uses newline-delimited JSON-RPC over stdio, so application code
must never write non-protocol output to stdout while that adapter is running.
