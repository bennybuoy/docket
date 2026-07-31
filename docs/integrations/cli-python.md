# JSON CLI and Python

These adapters are useful when an agent cannot act as an MCP client. They retain
the same input validation, policy evaluation, receipts, events, and escalation
contract.

## CLI

```bash
docket --json capabilities
docket --json describe <task>
docket --json preview <task> --inputs '{"target":"/bounded/path"}'
docket --json execute <task> --preview-id <id> \
  --inputs '{"target":"/bounded/path"}'
docket --json receipt verify <receipt-or-run-id>
```

Parse stdout as one JSON value and use stderr only for diagnostics. Exit codes
are 0 for success, 1 for failure/rejection, and 2 for a successful dry run.
`--force` is a human/operator compatibility switch; model-facing adapters do not
have it, and it cannot override policy.

## Python

```python
from docket import api

preview = api.preview_task("operation", inputs={"target": "/bounded/path"})
# An operator approves preview["preview_id"] with the CLI.
result = api.execute_task(
    "operation",
    preview_id=preview["preview_id"],
    inputs={"target": "/bounded/path"},
    context={"agent": "my-agent", "correlation_id": "job-123"},
)
verification = api.verify_receipt(result["receipt"]["receipt_id"])
```

Do not put credentials in `inputs` or `context`. Reference credential names in
the task contract and resolve their values from the execution environment.
