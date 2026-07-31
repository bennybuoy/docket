# Hermes Agent

Hermes is Docket's primary agent integration. Install Docket with MCP support in
the same environment from which Hermes will launch it:

```bash
python -m pip install 'docket-cli[mcp]'
```

## One-command safe setup

Register the observation-only server:

```bash
hermes mcp add docket --command docket-mcp --args --profile observe
```

Check it and reload an already-running Hermes session:

```bash
hermes mcp test docket
# In Hermes: /reload-mcp
```

Hermes prefixes imported tool names with the server name. For example,
`docket_capabilities` is normally presented as
`mcp_docket_docket_capabilities`.

## Strict worker profile

Use a separate server name so its authority is obvious:

```bash
hermes mcp add docket-worker --command docket-mcp \
  --args --profile execute-strict --principal agent:hermes-worker
```

Before enabling it, use a dedicated `DOCKET_CONFIG` whose policy contains:

```yaml
policy:
  enforce_preview: true
  approval_risk: high
  allowed_services: [hermes.service]
  allow_privilege: true
```

Prefer Hermes `tools.include` filtering to expose only the tools the agent needs.
`execute-strict` already omits raw run, async run, cancel, preview inspection,
and approval. It retains capabilities, list, describe, preview, exact execute,
status, events, receipt, and receipt verification.

## Delegated approver profile

Configure the exact authority in the same protected Docket configuration:

```yaml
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

Launch a second MCP server for a separate approver agent:

```bash
hermes mcp add docket-approver --command docket-mcp \
  --args --profile approve --approver-id agent:hermes-approver
```

Give `DOCKET_HERMES_APPROVER_KEY` (at least 32 random bytes) only to that
approver server. Do not expose both `docket-worker` and `docket-approver` to the
same Hermes session: distinct names alone are not separation if one model can
call both. Use separate Hermes agents/sessions with MCP allow-lists, and ideally
separate service accounts or launchers. The worker needs access to the shared
state database but must not be able to read the approver key, edit policy/state,
or invoke the human CLI.

The safe sequence is:

1. The worker calls `docket_preview_task`; Docket binds `agent:hermes-worker`.
2. The approver calls `docket_preview_status`, checks exact effects against its
   own instructions, then calls `docket_approve_preview` with a reason.
3. Docket checks distinct principals and the configured task/risk/effect scope,
   then signs a short-lived approval without exposing the key.
4. The original worker calls `docket_execute_task` with unchanged inputs.
5. Docket rechecks the requester, scope, bindings, expiry, and signature and
   atomically consumes the preview.
6. The worker verifies the returned receipt.
7. It yields without another model turn when `wakeAgent` is false; otherwise it
   uses the structured reason, evidence, and recommended action.

Keep human approval for critical risk, new task/effect types, credentials,
policy or configuration edits, scope expansion, and anything outside a narrow,
well-tested runbook. `DOCKET_MCP_ALLOW_DESTRUCTIVE=1` is still required in the
worker server environment for a destructive task such as bounded restart; it
does not bypass policy, preview, or approval.

Hermes MCP command syntax and tool filtering are documented by the
[Hermes MCP guide](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/features/mcp.md)
and [configuration reference](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/reference/mcp-config-reference.md).
