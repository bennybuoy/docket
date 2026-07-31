"""Cross-interface tests for the versioned typed invocation contract."""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import yaml
from click.testing import CliRunner

from docket import api
from docket.cli import cli


def _write_config(path: Path, task: dict) -> Path:
    profile = path / "profile"
    profile.mkdir()
    config_path = profile / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(profile / "state.db"),
                "tasks_dir": str(profile / "tasks"),
                "logs_dir": str(profile / "logs"),
                "locks_dir": str(profile / "locks"),
                "tasks": {"typed-echo": task},
            }
        ),
        encoding="utf-8",
    )
    return config_path


def _typed_command() -> dict:
    return {
        "type": "command",
        "description": "Echo typed JSON",
        "command": sys.executable,
        "args": ["-c", "import json; print(json.dumps({'message': 'static'}))"],
        "output_format": "json",
        "input_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "args": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["args"],
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "properties": {"json": {"type": "object"}},
            "required": ["json"],
        },
        "examples": [{"args": ["--version"]}],
        "defaults": {"args": ["--version"]},
        "effects": [{"type": "process", "executable": sys.executable}],
        "preview_supported": True,
    }


def test_python_agent_api_has_no_force_bypass() -> None:
    assert "force" not in inspect.signature(api.run_task).parameters
    assert "force" not in inspect.signature(api.run_task_async).parameters


def test_cli_accepts_typed_json_inputs(monkeypatch, tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, _typed_command())
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))
    inputs = {
        "args": ["-c", "import json; print(json.dumps({'message': 'invoked'}))"]
    }

    result = CliRunner().invoke(
        cli,
        ["--json", "run", "typed-echo", "--inputs", json.dumps(inputs)],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["contract_version"] == "docket.task/v1"
    assert payload["task_version"] == "1"
    assert payload["details"]["json"] == {"message": "invoked"}


def test_python_api_uses_the_same_input_validation(monkeypatch, tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, _typed_command())
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    try:
        api.run_task("typed-echo", inputs={"unexpected": "secret-value"})
    except api.DocketAPIError as exc:
        assert exc.payload["error"]["code"] == "input_schema_violation"
        assert "secret-value" not in str(exc)
    else:  # pragma: no cover - guards the intended failure
        raise AssertionError("invalid typed inputs were accepted")


def test_output_schema_violation_is_an_explicit_failed_result(monkeypatch, tmp_path: Path) -> None:
    task = _typed_command()
    task["output_schema"] = {
        "type": "object",
        "properties": {"artifact": {"type": "string"}},
        "required": ["artifact"],
    }
    config_path = _write_config(tmp_path, task)
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    result = CliRunner().invoke(cli, ["--json", "run", "typed-echo"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "failed"
    assert payload["details"]["error"]["code"] == "output_schema_violation"


def test_capabilities_expose_typed_contract_metadata(monkeypatch, tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, _typed_command())
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    task = next(item for item in api.capabilities()["tasks"] if item["name"] == "typed-echo")

    assert task["contract_version"] == "docket.task/v1"
    assert task["input_schema"]["additionalProperties"] is False
    assert task["output_schema"]["required"] == ["json"]
    assert task["examples"]
    assert task["defaults"]
    assert task["effects"]
    assert task["preview_supported"] is True
