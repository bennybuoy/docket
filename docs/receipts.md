# Receipts and verification

A completed Docket run produces a durable `docket.receipt/v1` record in the
active profile's SQLite state database. The result payload includes that same
receipt so callers do not need a second lookup.

## Recorded provenance

Receipts contain:

- caller ID, interface, agent/platform, session, and correlation IDs;
- task contract/version and source-code hash;
- external executable path/hash when a command task resolves one;
- exact input hash and a redacted static-config hash;
- policy decision, resolved effects, preview ID, approval identity/timing;
- attempt count, start/finish/duration, and the redacted result;
- declared artifact paths, sizes, SHA-256 checksums, and verification state.

Secret values are not included. Credential names may be recorded. Inputs are
represented by a hash and agent-facing results pass through the central
sanitizer before the receipt is appended. Do not place low-entropy secrets in
ordinary invocation inputs; pass credentials by declared environment name.

## Integrity and signatures

Each receipt hashes its canonical JSON and includes the previous receipt hash.
Verification checks the stored/content hashes and chain predecessor. Configure
`receipts.signing_key_env` to add HMAC-SHA256 authentication. Only the
environment-variable name is configured; Docket never writes the key.

If a signing key is configured but unavailable, Docket rejects execution before
task code runs. Verification of a signed receipt also requires that key.

The chain is tamper-evident, not an external timestamp authority. An attacker
with full database and key access can rewrite history. Export or anchor receipt
hashes outside the host when that threat matters.

## Artifact contract

Return artifacts under `TaskResult.details`:

```python
return TaskResult(
    ok=True,
    summary="Created archive",
    details={
        "artifacts": [
            {"path": "/srv/backups/archive.tar.zst", "kind": "archive"}
        ]
    },
)
```

Docket hashes regular files. A task may supply an expected `sha256`; the
receipt marks verification failed if it differs. `docket receipt verify`
re-hashes current files, so later deletion or modification is visible.

Exports refuse to overwrite existing files. MCP and the Python API expose
read-only receipt inspection/verification; filesystem export remains a local
operator CLI operation.
