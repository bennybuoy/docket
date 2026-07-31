# Events, escalation, and wakeAgent

Every Docket run uses the versioned `docket.event/v1` envelope regardless of
task implementation. Backend JSONL becomes `progress` event data instead of
changing the public event type contract.

Stable lifecycle types are `run.started`, `progress`, `artifact.produced`,
`warning`, `approval.accepted`, `run.retry`, `run.completed`,
`verification.completed`, and `escalation.required`. Each envelope has a
contract version, type, timestamp, severity, message, and data.

The database-assigned `event_index` is the resumable cursor:

```bash
docket --json events <run_id> --after 17
```

Python and MCP call this `after_cursor`. Cursors are per-run and exclusive: an
`after_cursor` of 17 returns index 18 onward.

## Terminal escalation contract

Tasks can return:

```python
TaskResult(
    ok=True,
    summary="Backup created but verification was inconclusive",
    wake_agent=True,
    severity="warning",
    reason="Archive verifier could not inspect one optional section",
    evidence={"section": "metadata"},
    recommended_action="Ask the operator whether to retain the archive",
)
```

Failures default to `wake_agent: true` with error severity and an inspection
recommendation. Ordinary success defaults false. Results also carry the
Hermes-style spelling `wakeAgent`.

## Hermes delivery bridge

Configure `wake_agent.command` as an argv list. Docket runs it without a shell
and sends one JSON object on stdin only when `wakeAgent` is true. The payload
contains severity, reason, evidence, recommended action, task/run IDs, and the
receipt ID. This bridge is operator-configured because Hermes gateway commands
and authentication vary by installation.

Without a bridge, escalation returns delivery status `requested`; the caller
can route it. Successful deterministic work reports `suppressed`, makes no
bridge call, and need not consume an LLM turn. Delivery failure is recorded in
the escalation event without hiding the task result.
