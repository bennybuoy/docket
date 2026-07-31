# OpenClaw

Register the safe Docket profile and probe it:

```bash
openclaw mcp add docket --command docket-mcp --arg --profile --arg observe
openclaw mcp doctor docket --probe
```

Inspect available tools with `openclaw mcp tools docket`. For execution, create a
separate `docket-exec` definition with `--profile execute`, bind it to a dedicated
strict Docket configuration, and use OpenClaw's include filter to expose only the
needed Docket tools. Keep Docket approval outside OpenClaw.

After configuration changes, run `openclaw mcp reload`. Command names and
argument handling follow the current
[OpenClaw MCP CLI reference](https://docs.openclaw.ai/cli/mcp).
