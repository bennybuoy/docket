"""One operation contract and receipt shape across every supported adapter."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from click.testing import CliRunner

from docket import api, mcp_server
from docket.cli import cli

FIXTURE = json.loads(
    (Path(__file__).parent / "conformance" / "expected_contract.json").read_text(
        encoding="utf-8"
    )
)


def _profile(root: Path) -> Path:
    root.mkdir()
    config_path = root / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(root / "state.db"),
                "tasks_dir": str(root / "tasks"),
                "logs_dir": str(root / "logs"),
                "locks_dir": str(root / "locks"),
                "tasks": {
                    "conformance-echo": {
                        "type": "command",
                        "description": "Portable typed conformance operation",
                        "command": sys.executable,
                        "args": [
                            "-c",
                            "import json; print(json.dumps({'value': 'default'}))",
                        ],
                        "output_format": "json",
                        "input_schema": {
                            "$schema": "https://json-schema.org/draft/2020-12/schema",
                            "type": "object",
                            "properties": {
                                "args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "minItems": 2,
                                }
                            },
                            "required": ["args"],
                            "additionalProperties": False,
                        },
                        "effects": [
                            {
                                "type": "process",
                                "executable": sys.executable,
                                "risk": "low",
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return config_path


def _inputs() -> dict[str, Any]:
    return {
        "args": [
            "-c",
            "import json; print(json.dumps({'value': 'portable'}))",
        ]
    }


def _normalize(payload: dict[str, Any]) -> dict[str, Any]:
    receipt = payload["receipt"]
    return {
        "task_contract_version": payload["contract_version"],
        "receipt_contract_version": receipt["receipt_contract_version"],
        "status": payload["status"],
        "ok": payload["ok"],
        "wakeAgent": payload["wakeAgent"],
        "verification_state": receipt["verification"]["state"],
        "event_types": [event["event_type"] for event in api.run_events(payload["run_id"])],
        "value": payload["details"]["json"]["value"],
        "input_hash": receipt["bindings"]["input_hash"],
        "policy_hash": receipt["policy"]["policy_hash"],
    }


def test_cli_python_and_mcp_share_one_contract(monkeypatch, tmp_path: Path) -> None:
    adapters: list[tuple[str, Callable[[], dict[str, Any]]]] = []

    cli_config = _profile(tmp_path / "cli")

    def call_cli() -> dict[str, Any]:
        monkeypatch.setenv("DOCKET_CONFIG", str(cli_config))
        result = CliRunner().invoke(
            cli,
            ["--json", "run", "conformance-echo", "--inputs", json.dumps(_inputs())],
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    adapters.append(("cli", call_cli))

    python_config = _profile(tmp_path / "python")

    def call_python() -> dict[str, Any]:
        monkeypatch.setenv("DOCKET_CONFIG", str(python_config))
        return api.run_task("conformance-echo", inputs=_inputs())

    adapters.append(("python", call_python))

    mcp_config = _profile(tmp_path / "mcp")

    def call_mcp() -> dict[str, Any]:
        monkeypatch.setenv("DOCKET_CONFIG", str(mcp_config))
        return mcp_server._server("execute")._tool_manager._tools["docket_run_task"].fn(
            "conformance-echo", inputs=_inputs()
        )

    adapters.append(("mcp", call_mcp))

    normalized = {name: _normalize(call()) for name, call in adapters}
    stable = {
        key: value
        for key, value in normalized["cli"].items()
        if key not in {"input_hash", "policy_hash"}
    }
    assert stable == {**FIXTURE, "value": "portable"}
    assert normalized["python"] == normalized["cli"]
    assert normalized["mcp"] == normalized["cli"]


def test_mcp_client_profiles_are_capability_separated() -> None:
    observe = set(mcp_server._server("observe")._tool_manager._tools)
    execute = set(mcp_server._server("execute")._tool_manager._tools)

    assert observe < execute
    assert not any(name in observe for name in {"docket_run_task", "docket_execute_task"})
    assert "docket_preview_task" in execute
    assert "docket_execute_task" in execute
    assert "docket_approve_task" not in execute
