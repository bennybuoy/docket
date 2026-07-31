"""Focused safety and behavior tests for the first Hermes operation set."""

from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path

import pytest
import yaml

from docket import api
from docket.tasks.hermes_ops import (
    HermesBackupVerifyTask,
    HermesBoundedRestartTask,
    HermesConfigDiffTask,
    HermesRestoreRehearsalTask,
    HermesServiceHealthTask,
)


def _zip(path: Path, member: str = "config/settings.yaml") -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(member, "gateway: true\n")
    return path


def test_backup_verification_returns_checksum_artifact(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "hermes.zip")

    result = HermesBackupVerifyTask().run({"archive": str(archive)})

    assert result.ok is True
    assert result.details["entry_count"] == 1
    assert len(result.details["sha256"]) == 64
    assert result.details["artifacts"][0]["path"] == str(archive.resolve())


def test_restore_rehearsal_never_extracts_and_rejects_traversal(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "unsafe.zip", "../escape.txt")

    result = HermesRestoreRehearsalTask().run(
        {
            "archive": str(archive),
            "max_entries": 100,
            "max_uncompressed_bytes": 1024,
        }
    )

    assert result.ok is False
    assert result.details["extracted"] is False
    assert result.details["unsafe_members"] == ["../escape.txt"]
    assert not (tmp_path / "escape.txt").exists()


def test_config_diff_reports_paths_but_never_values(tmp_path: Path) -> None:
    baseline = tmp_path / "before.yaml"
    current = tmp_path / "after.yaml"
    baseline.write_text(yaml.safe_dump({"gateway": {"token": "old-secret", "port": 1}}))
    current.write_text(yaml.safe_dump({"gateway": {"token": "new-secret", "port": 2}}))

    result = HermesConfigDiffTask().run({"baseline": str(baseline), "current": str(current)})

    assert result.ok is True
    assert result.details["changed_paths"] == ["$.gateway.port", "$.gateway.token"]
    assert "old-secret" not in str(result.details)
    assert "new-secret" not in str(result.details)
    assert result.details["values_included"] is False


def test_service_name_cannot_be_shell_injection() -> None:
    with pytest.raises(ValueError, match="Invalid service name"):
        HermesServiceHealthTask().dry_run({"service": "hermes; shutdown", "timeout_seconds": 5})


def test_bounded_restart_attempts_once_then_verifies(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr("docket.tasks.hermes_ops.os.name", "posix")

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="active\n", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    result = HermesBoundedRestartTask().run({"service": "hermes.service", "timeout_seconds": 10})

    assert result.ok is True
    assert result.details["attempts"] == 1
    assert len(calls) == 2
    assert calls[0][-2:] == ["restart", "hermes.service"]
    assert calls[1][-2:] == ["is-active", "hermes.service"]


def test_bounded_restart_preview_is_exact_and_requires_approval(
    monkeypatch, tmp_path: Path
) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    config_path = profile / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(profile / "state.db"),
                "tasks_dir": str(profile / "tasks"),
                "logs_dir": str(profile / "logs"),
                "locks_dir": str(profile / "locks"),
                "policy": {
                    "version": "hermes-ops-v1",
                    "approval_risk": "high",
                    "allowed_services": ["hermes.service"],
                    "allow_privilege": True,
                    "max_duration_seconds": 60,
                    "max_concurrency": 1,
                    "min_cooldown_seconds": 60,
                    "enforce_preview": True,
                },
                "tasks": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKET_CONFIG", str(config_path))

    preview = api.preview_task(
        "hermes-bounded-restart",
        inputs={"service": "hermes.service", "timeout_seconds": 30},
    )

    assert preview["policy"]["decision"] == "approval_required"
    assert preview["effects"][0] == {
        "type": "service",
        "action": "restart",
        "service": "hermes.service",
        "risk": "high",
    }
    assert preview["effects"][2]["seconds"] == 30
