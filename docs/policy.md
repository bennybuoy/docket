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

`docket approve --approved-by ...` remains the local human/operator control.
Docket can also delegate approval to a separately launched MCP server using the
`approve` profile. That server binds one configured approver identity, exposes
inspection plus approval only, and has no preview, execute, raw-run, async, or
cancel tools. Use `execute-strict` for the requesting worker so it receives
preview and exact execution without raw-run or cancellation authority.

Delegated approval is fail closed. The preview records a server-bound requester
principal. Docket requires a different approver principal, checks the exact task,
maximum risk and every effect against the approver scope, and stores an
HMAC-SHA256 approval bound to the preview, requester, reason, scope, timestamps,
and all execution hashes. The approval is single-use and expires at the earlier
of preview expiry or the approver's `approval_ttl_seconds`. Execution recomputes
the scope and signature, requires the original requester, and rejects a changed
key, configuration, effect, binding, identity, expiry, or signature.

Example:

```yaml
policy:
  approval_risk: high
  enforce_preview: true
  allowed_services: [hermes.service]
  allow_privilege: true

approvals:
  require_distinct_principal: true
  require_requester_principal: true
  approvers:
    agent:hermes-approver:
      signing_key_env: DOCKET_HERMES_APPROVER_KEY
      tasks: [hermes-bounded-restart]
      max_risk: high
      allowed_effect_types: [service, privilege]
      allowed_services: [hermes.service]
      allow_privilege: true
      approval_ttl_seconds: 120
```

Every non-observation effect type allowed in an approver scope must carry its
matching bound: network domains, filesystem roots, processes, services,
credential names, cost, duration, concurrency, cooldown, named resources, or an
explicit privilege flag. This prevents a broad effect-type grant from silently
becoming an unbounded grant.

The signing key must be at least 32 bytes and available only to the approver
process. It is never stored in the preview or receipt. Generate and inject it
through the service manager or secret store; do not put its value in YAML.
OS access remains the ultimate trust boundary: if one agent can read the
approver key, modify Docket config/state, or launch arbitrary Docket processes,
the separation collapses. Run the worker and approver under separately scoped
launchers/service accounts and protect the config, state database, and
environment.

Execution recomputes every binding and atomically consumes the preview. Any
task/contract version, policy, inputs, config, effects, expiry, or prior-use
change rejects execution. Approval-bound async execution passes a random,
single-use delegation to the child. Its stored hash is bound to the task,
inputs, redacted config, caller context, and parent policy decision; the child
atomically consumes it before task code runs.
