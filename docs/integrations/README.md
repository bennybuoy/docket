# Agent integration matrix

Docket has one versioned operation contract and several transport adapters. The
task, policy, receipt, event, and escalation semantics do not change with the
client.

| Client | Adapter | Observe profile | Execute profile | Approval exposed to agent |
| --- | --- | --- | --- | --- |
| Hermes Agent | MCP stdio | Yes | Yes | No |
| Codex CLI / desktop / IDE | MCP stdio | Yes | Yes | No |
| Claude Code | MCP stdio | Yes | Yes | No |
| OpenClaw | MCP stdio | Yes | Yes | No |
| Any shell agent | JSON CLI | Yes | Yes | Operator CLI only |
| Python agent | `docket.api` | Yes | Yes | No |

Hermes, Codex, Claude Code, and OpenClaw all consume the same MCP implementation.
`tests/test_cross_agent_conformance.py` invokes an identical typed operation
through CLI, Python, and MCP and compares the normalized result, input binding,
policy binding, receipt, event sequence, and wake decision.

Start every client with `observe`. Use `execute` only for an agent that genuinely
needs operations, and enable `policy.enforce_preview: true` in its Docket profile.
Approval remains an operator action:

```bash
docket --json approve <preview-id>
```

The agent must then execute the same task, inputs, configuration, effects, and
policy version before expiry. It cannot approve its own preview or use the human
CLI's `--force` escape hatch.

Client guides:

- [Hermes](hermes.md)
- [Codex](codex.md)
- [Claude Code](claude-code.md)
- [OpenClaw](openclaw.md)
- [CLI and Python](cli-python.md)
