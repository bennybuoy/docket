# Claude Code

Add Docket to the current project in observation mode:

```bash
claude mcp add docket -- docket-mcp --profile observe
```

To share the definition through the project's `.mcp.json`, add `--scope project`
before `--`:

```bash
claude mcp add docket --scope project -- docket-mcp --profile observe
```

Use `claude mcp list`, `claude mcp get docket`, and Claude Code's `/mcp` command
to inspect the connection. For execution, use a distinct `docket-exec` entry,
pass a dedicated `DOCKET_CONFIG` with `--env`, select `--profile execute`, and
require policy preview plus out-of-band operator approval.

The syntax and scopes follow Anthropic's current
[Claude Code MCP documentation](https://docs.anthropic.com/en/docs/claude-code/mcp).
