# Policy and approvals

Docket evaluates policy after typed inputs validate and before dependencies,
locks, subprocesses, or task code execute. `force` affects legacy daily/lock
guards only; it is evaluated after policy and cannot bypass a deny, preview, or
approval requirement.

## Declared effects

A task's `effects` list supports these stable effect types:

- `filesystem`: `action`, exact `target`, and risk;
- `network`: `action`, exact `domain`, and risk;
- `process`: `action`, `executable`, and risk;
- `service`: `action`, `service`, and risk;
- `credential`: credential `name`, never its value;
- `privilege`, `cost`, `duration`, `concurrency`, `cooldown`, and `resource`;
- `observe` for read-only inspection.

An entire string may reference a validated value using `${inputs.name}` or a
resolved task setting using `${config.name}`. Missing references and unknown
effect/risk types fail closed. Legacy `network` and `destructive` flags are
translated into compatibility effects; new tasks should declare effects.

## Policy decisions

The active profile's `policy` can deny effect types, allow-list network domains,
filesystem roots, processes, services, and credential names, forbid privilege,
and cap cost, duration, concurrency, cooldown, and named resources. Constraint
violations are denied before approval is considered. Otherwise effects at or
above `approval_risk` require approval.

Set `enforce_preview: true` for an execution profile where every real operation
must use `preview` then `execute`. It defaults to false for backward
compatibility, while high-risk effects still require approval by default.

## Approval lifecycle

`docket preview` runs the task's side-effect-free `dry_run`, validates its typed
output, resolves effects, evaluates policy, and stores an expiring preview. The
record contains sanitized inputs/effects/results and binding hashes; it does not
store credential values.

`docket approve --approved-by ...` is a local operator control. MCP and the
agent-facing Python API do not expose approval, so a model cannot approve its
own request through those adapters. OS access to the Docket profile remains the
trust boundary; protect the state database and CLI account accordingly.

Execution recomputes every binding and atomically consumes the preview. Any
task/contract version, policy, inputs, config, effects, expiry, or prior-use
change rejects execution. Approval-bound async execution passes a random,
single-use delegation to the child. Its stored hash is bound to the task,
inputs, redacted config, caller context, and parent policy decision; the child
atomically consumes it before task code runs.
