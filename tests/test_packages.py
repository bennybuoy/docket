"""Trusted package validation, inert installation, and update previews."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import yaml
from click.testing import CliRunner

from docket import api
from docket.cli import cli
from docket.packages import (
    PackageError,
    apply_update,
    inspect_package,
    install_package,
    preview_update,
)


def _make_package(root: Path, *, version: str = "1.0.0", risk: str = "low") -> Path:
    root.mkdir()
    marker = root / "payload.py"
    marker.write_text(
        "from pathlib import Path\nPath(__file__).with_name('EXECUTED').write_text('bad')\n",
        encoding="utf-8",
    )
    digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    manifest = {
        "contract_version": "docket.package/v1",
        "name": "portable-ops",
        "version": version,
        "publisher": "example.test",
        "provenance": {"source": "https://example.test/portable-ops", "revision": version},
        "platforms": ["linux", "windows", "darwin"],
        "requirements": {"executables": [sys.executable], "credentials": []},
        "tasks": {
            "packaged-echo": {
                "type": "command",
                "description": "Package-provided declarative operation",
                "command": sys.executable,
                "args": ["-c", "import json; print(json.dumps({'packaged': True}))"],
                "output_format": "json",
                "env": {"API_TOKEN": "package-secret-value"},
                "input_schema": {"type": "object", "additionalProperties": False},
                "output_schema": {
                    "type": "object",
                    "properties": {"json": {"type": "object"}},
                    "required": ["json"],
                },
                "effects": [{"type": "process", "executable": sys.executable, "risk": risk}],
            }
        },
        "checksums": {"payload.py": digest},
        "tests": [
            {
                "name": "echo-contract",
                "task": "packaged-echo",
                "inputs": {},
                "expect": {"ok": True},
            }
        ],
    }
    (root / "docket-package.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return root


def _config(profile: Path, monkeypatch) -> Path:
    config = profile / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(profile / "state.db"),
                "tasks_dir": str(profile / "tasks"),
                "logs_dir": str(profile / "logs"),
                "locks_dir": str(profile / "locks"),
                "packages_dir": str(profile / "packages"),
                "tasks": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKET_CONFIG", str(config))
    return config


def test_install_is_checksum_verified_and_does_not_execute_code(tmp_path: Path) -> None:
    source = _make_package(tmp_path / "source")
    packages = tmp_path / "installed"

    result = install_package(source, packages)

    assert result["install_executes_code"] is False
    assert not (source / "EXECUTED").exists()
    assert not (packages / "portable-ops" / "EXECUTED").exists()
    assert inspect_package(packages / "portable-ops")["ok"] is True


def test_tampered_package_fails_closed(tmp_path: Path) -> None:
    source = _make_package(tmp_path / "source")
    (source / "payload.py").write_text("changed", encoding="utf-8")

    inspection = inspect_package(source)
    assert inspection["ok"] is False
    assert inspection["checksum_verification"]["changed"] == ["payload.py"]
    try:
        install_package(source, tmp_path / "installed")
    except PackageError as exc:
        assert exc.code == "checksum_mismatch"
    else:  # pragma: no cover
        raise AssertionError("tampered package installed")


def test_installed_declarative_task_uses_normal_contract(monkeypatch, tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    _config(profile, monkeypatch)
    install_package(_make_package(tmp_path / "source"), profile / "packages")

    description = api.describe_task("packaged-echo")
    result = api.run_task("packaged-echo", inputs={})

    assert description["contract_version"] == "docket.task/v1"
    assert description["effects"][0]["risk"] == "low"
    assert result["details"]["json"] == {"packaged": True}
    assert result["receipt"]["receipt_contract_version"] == "docket.receipt/v1"


def test_update_is_preview_only_and_surfaces_permission_changes(tmp_path: Path) -> None:
    installed_root = tmp_path / "installed"
    install_package(_make_package(tmp_path / "v1", version="1.0.0"), installed_root)
    candidate = _make_package(tmp_path / "v2", version="2.0.0", risk="high")

    preview = preview_update(candidate, installed_root)

    assert preview["status"] == "update_preview"
    assert preview["apply_required"] is True
    assert preview["permission_or_contract_changed"] is True
    assert "tasks" in preview["changes"]
    installed = inspect_package(installed_root / "portable-ops")["manifest"]
    assert installed["version"] == "1.0.0"

    applied = apply_update(candidate, installed_root)
    assert applied["status"] == "updated"
    updated = inspect_package(installed_root / "portable-ops")["manifest"]
    assert updated["version"] == "2.0.0"


def test_package_cli_inspect_install_list_and_remove(monkeypatch, tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    _config(profile, monkeypatch)
    source = _make_package(tmp_path / "source")
    runner = CliRunner()

    inspected = runner.invoke(cli, ["--json", "package", "inspect", str(source)])
    installed = runner.invoke(cli, ["--json", "package", "install", str(source)])
    listed = runner.invoke(cli, ["--json", "package", "list"])
    refused = runner.invoke(cli, ["package", "remove", "portable-ops"])
    removed = runner.invoke(cli, ["--json", "package", "remove", "portable-ops", "--yes"])

    assert inspected.exit_code == 0, inspected.output
    assert "package-secret-value" not in inspected.output
    assert "<redacted>" in inspected.output
    assert installed.exit_code == 0, installed.output
    assert json.loads(listed.output)[0]["verified"] is True
    assert refused.exit_code == 1
    assert removed.exit_code == 0, removed.output
