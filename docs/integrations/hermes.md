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

## Execution profile

Use a separate server name so its authority is obvious:

```bash
hermes mcp add docket-exec --command docket-mcp --args --profile execute
```

Before enabling it, use a dedicated `DOCKET_CONFIG` whose policy contains:

```yaml
policy:
  enforce_preview: true
  default_decision: deny
  rules:
    - name: allow-reviewed-low-risk-operations
      decision: approval
      max_risk: low
```

Prefer Hermes `tools.include` filtering to expose only the tools the agent needs.
A conservative execution set is capabilities, list, describe, preview, execute,
status, events, receipt, and receipt verification. Raw run, async run, and cancel
are compatibility tools and can remain filtered out.

The safe sequence is:

1. Hermes calls `docket_preview_task` with exact typed inputs.
2. A human reviews effects and runs `docket --json approve <preview-id>`.
3. Hermes calls `docket_execute_task` with the unchanged preview and inputs.
4. Hermes verifies the returned receipt.
5. It yields without another model turn when `wakeAgent` is false; otherwise it
   uses the structured reason, evidence, and recommended action.

Hermes MCP command syntax and tool filtering are documented by the
[Hermes MCP guide](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/features/mcp.md)
and [configuration reference](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/reference/mcp-config-reference.md).
