# Initial Hermes operations

Docket includes six narrow typed operations intended to replace improvised
shell commands in Hermes maintenance flows:

| Task | Behavior | Side effects / risk |
| --- | --- | --- |
| `hermes-backup-verify` | Integrity-check ZIP/TAR and hash it | filesystem read, low |
| `hermes-restore-rehearsal` | Validate entries, traversal and size limits without extraction | filesystem read, low |
| `hermes-gateway-diagnostics` | Run bounded `hermes gateway status --json` | process + observe, low |
| `hermes-config-diff` | Report changed paths, never configuration values | filesystem read, low |
| `hermes-service-health` | Inspect one strictly named OS service | service inspect, low |
| `hermes-bounded-restart` | Restart one service once and verify health | service, privilege, high |

Examples:

```bash
docket --json run hermes-backup-verify \
  --inputs '{"archive":"/srv/backups/hermes.tar.gz"}'

docket --json run hermes-restore-rehearsal \
  --inputs '{"archive":"/srv/backups/hermes.tar.gz","max_entries":10000}'

docket --json run hermes-config-diff \
  --inputs '{"baseline":"/srv/baseline.yaml","current":"~/.hermes/config.yaml"}'

docket --json preview hermes-bounded-restart \
  --inputs '{"service":"hermes.service","timeout_seconds":30}'
```

For restart, policy should constrain `allowed_services`, allow the privilege
effect only for the dedicated execution profile, require approval at high risk,
and enforce preview. A separate delegated approver can approve only this task
and service; see the [Hermes integration](integrations/hermes.md). Keep critical,
novel, credential-changing, and scope-changing operations human-approved.

The archive rehearsal never extracts. Configuration diff reports structural
paths only, which avoids returning changed credential values. Commands use
argument arrays without a shell, service names accept a restricted character
set, and timeouts are schema-bounded. Windows uses `sc.exe`; Linux uses
`systemctl`. Gateway diagnostics requires a compatible Hermes CLI in `PATH`.
