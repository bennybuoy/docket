# Codex CLI, desktop, and IDE

Codex clients on the same host share MCP configuration. Register the safe
observation profile:

```bash
codex mcp add docket -- docket-mcp --profile observe
```

For a tightly governed execution profile:

```bash
codex mcp add docket-exec --env DOCKET_CONFIG=/absolute/path/to/execute.yaml -- \
  docket-mcp --profile execute
```

On native PowerShell, enter the second command on one line or use PowerShell's
line-continuation syntax. Run `codex mcp list` to inspect configuration. The
ChatGPT desktop app also lets you add a STDIO server under Settings, MCP servers.

Use `observe` for reviews and diagnosis. For `execute`, set
`policy.enforce_preview: true`, use narrow policy rules, and keep approval in the
operator CLI. Codex never receives a Docket approval tool.

The command and shared-host behavior are from OpenAI's current
[Codex MCP documentation](https://developers.openai.com/codex/mcp).
