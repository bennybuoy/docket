"""Integration tests for provenance receipts and artifact verification."""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from click.testing import CliRunner

from docket import api
from docket.cli import cli

TASK_SOURCE = '''
from pathlib import Path
from docket.task import BaseTask, TaskResult

class ArtifactTask(BaseTask):
    name = "artifact-task"
    description = "Create one verifiable artifact"
    input_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
            "token": {"type": "string"},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    }
    effects = [{
        "type": "filesystem",
        "action": "write",
        "target": "${inputs.path}",
        "risk": "low",
    }]

    def run(self, config):
        path = Path(config["path"])
        path.write_text(config["content"], encoding="utf-8")
        return TaskResult(
            ok=True,
            summary=f"Wrote {path}",
            details={
                "artifacts": [{"path": str(path), "kind": "text"}],
                "token": config.get("token"),
            },
        )

    def dry_run(self, config):
        return TaskResult(
            ok=True,
            summary=f"Would write {config['path']}",
            details={"artifacts": []},
            dry_run=True,
        )
'''


def _profile(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    profile = tmp_path / "profile"
    tasks = profile / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "artifact_task.py").write_text(TASK_SOURCE, encoding="utf-8")
    config_path = profile / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(profile / "state.db"),
                "tasks_dir": str(tasks),
                "logs_dir": str(profile / "logs"),
                "locks_dir": str(profile / "locks"),
                "receipts": {"signing_key_env": "DOCKET_TEST_RECEIPT_KEY"},
                "tasks": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    monkeypatch.setenv("DOCKET_TEST_RECEIPT_KEY", "local-test-signing-key")
    return profile, config_path


def test_run_returns_signed_provenance_receipt(monkeypatch, tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path, monkeypatch)
    artifact = profile / "artifact.txt"

    payload = api.run_task(
        "artifact-task",
        inputs={"path": str(artifact), "content": "proof", "token": "secret-value"},
        context={
            "caller_id": "agent:hermes",
            "agent": "hermes",
            "session_id": "session-1",
            "correlation_id": "corr-1",
        },
    )

    receipt = payload["receipt"]
    assert receipt["receipt_contract_version"] == "docket.receipt/v1"
    assert receipt["caller"]["caller_id"] == "agent:hermes"
    assert receipt["caller"]["interface"] == "python"
    assert receipt["task"]["code"]["task_code"]["sha256"]
    assert receipt["bindings"]["input_hash"]
    assert receipt["bindings"]["redacted_config_hash"]
    assert receipt["attempts"] == 1
    assert receipt["result"]["details"]["token"] == "<redacted>"
    assert "secret-value" not in json.dumps(receipt)
    assert receipt["artifacts"][0]["verified"] is True
    assert receipt["artifacts"][0]["sha256"]
    assert receipt["verification"]["state"] == "verified"
    assert receipt["signature_algorithm"] == "hmac-sha256"
    assert receipt["signature"]

    verification = api.verify_receipt(receipt["receipt_id"])
    assert verification["ok"] is True
    assert verification["artifacts"]["state"] == "verified"


def test_artifact_change_is_detected_and_receipt_can_export(monkeypatch, tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path, monkeypatch)
    artifact = profile / "artifact.txt"
    payload = api.run_task(
        "artifact-task",
        inputs={"path": str(artifact), "content": "original"},
    )
    receipt_id = payload["receipt"]["receipt_id"]
    artifact.write_text("changed", encoding="utf-8")

    try:
        api.verify_receipt(receipt_id)
    except api.DocketAPIError as exc:
        assert exc.payload["artifacts"]["state"] == "failed"
    else:  # pragma: no cover
        raise AssertionError("changed artifact unexpectedly verified")

    output = tmp_path / "exports" / "receipt.json"
    result = CliRunner().invoke(
        cli,
        ["receipt", "export", receipt_id, "--output", str(output)],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8"))["receipt_id"] == receipt_id

    refused = CliRunner().invoke(
        cli,
        ["receipt", "export", receipt_id, "--output", str(output)],
    )
    assert refused.exit_code == 1
    assert "Refusing to overwrite" in refused.output


def test_missing_configured_signing_key_fails_before_execution(monkeypatch, tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path, monkeypatch)
    monkeypatch.delenv("DOCKET_TEST_RECEIPT_KEY")
    artifact = profile / "must-not-exist.txt"

    try:
        api.run_task(
            "artifact-task",
            inputs={"path": str(artifact), "content": "unsafe"},
        )
    except api.DocketAPIError as exc:
        assert exc.payload["error"]["code"] == "receipt_signing_key_missing"
    else:  # pragma: no cover
        raise AssertionError("execution ran without its configured signing key")
    assert not artifact.exists()
