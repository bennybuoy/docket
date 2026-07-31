# Trusted task packages

Docket packages are local, inspectable directories. Installation verifies and
copies bytes only: it does not import Python, invoke package commands, run hooks,
install dependencies, or execute manifest tests.

## Manifest contract

Every package contains exactly one `docket-package.yaml`,
`docket-package.yml`, or `docket-package.json`:

```yaml
contract_version: docket.package/v1
name: example-ops
version: 1.0.0
publisher: example.org
provenance:
  source: https://example.org/example-ops
  revision: 0123456789abcdef
platforms: [linux]
requirements:
  executables: [/usr/bin/example]
  credentials: [EXAMPLE_TOKEN]
tasks:
  example-status:
    type: command
    description: Inspect example status
    command: /usr/bin/example
    args: [status, --json]
    output_format: json
    input_schema:
      type: object
      additionalProperties: false
    output_schema:
      type: object
      properties:
        json: {type: object}
      required: [json]
    effects:
      - {type: observe, resource: example, risk: low}
checksums:
  README.md: 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
tests:
  - name: status-contract
    task: example-status
    inputs: {}
    expect: {ok: true}
```

Package tasks are declarative command tasks. They enter the same schema,
policy, execution, event, receipt, and redaction path as locally configured
tasks. Local profile configuration wins on a task-name collision. Installed
packages defining the same name fail closed.

## Lifecycle

```bash
docket --json package inspect ./example-ops
docket --json package install ./example-ops
docket --json package list
docket --json package update ./example-ops-v2
docket --json package update ./example-ops-v2 --apply
docket --json package remove example-ops --yes
```

`update` is a preview unless `--apply` is present. Its `changes` object shows
version, publisher, provenance, supported platforms, requirements, complete task
contracts (including schemas and effects), checksums, and declared tests. The
`permission_or_contract_changed` flag calls out changes that can alter authority
or invocation behavior.

Checksums detect changed, missing, and undeclared files. Symlinks and traversal
paths are rejected. The current host must appear in `platforms`. A package's
publisher and provenance are inspectable assertions, not a cryptographic
identity guarantee; operators must still obtain packages from a trusted source.
