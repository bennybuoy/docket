# Agent integration matrix

Docket has one versioned operation contract and several transport adapters. The
task, policy, receipt, event, and escalation semantics do not change with the
client.

| Client | Adapter | Observe | Strict worker | Isolated approver |
| --- | --- | --- | --- | --- |
| Hermes Agent | MCP stdio | Yes | Yes | Yes |
| Codex CLI / desktop / IDE | MCP stdio | Yes | Yes | Yes |
| Claude Code | MCP stdio | Yes | Yes | Yes |
| OpenClaw | MCP stdio | Yes | Yes | Yes |
| Any shell agent | JSON CLI | Yes | Operator-controlled | Human CLI only |
| Python agent | `docket.api` | Yes | Yes | Scoped API, key required |

Hermes, Codex, Claude Code, and OpenClaw all consume the same MCP implementation.
`tests/test_cross_agent_conformance.py` invokes an identical typed operation
through CLI, Python, and MCP and compares the normalized result, input binding,
policy binding, receipt, event sequence, and wake decision.

Start every client with `observe`. Use `execute-strict` only for a worker that
genuinely needs operations, set a server-bound principal, and enable
`policy.enforce_preview: true`. Approval can remain a human action:

```bash
docket --json approve <preview-id>
```

Or launch a second, separately credentialed `approve` server. The original
worker must execute the same task, inputs, configuration, effects, and policy
version before expiry. Requester/approver separation, scoped effects, the signed
approval, and the worker identity are checked again before execution. Neither
agent gets the human CLI's `--force` escape hatch.

Client guides:

- [Hermes](hermes.md)
- [Codex](codex.md)
- [Claude Code](claude-code.md)
- [OpenClaw](openclaw.md)
- [CLI and Python](cli-python.md)
