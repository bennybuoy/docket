"""Tests for built-in backup task."""

from __future__ import annotations

import shutil
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from docket.task import TaskResult
from docket.tasks.backup import BackupTask


class TestBackupTask:
    def test_name_and_description(self) -> None:
        task = BackupTask()
        assert task.name == "backup"
        assert "rclone" in task.description.lower() or "rsync" in task.description.lower()

    def test_dry_run_with_unknown_tool(self) -> None:
        task = BackupTask()
        result = task.dry_run({"tool": "tar", "source": "/a", "remote": "/b"})
        assert not result.ok
        assert result.dry_run

    def test_run_with_unknown_tool(self) -> None:
        task = BackupTask()
        result = task.run({"tool": "tar", "source": "/a", "remote": "/b"})
        assert not result.ok
        assert not result.dry_run

    def test_dry_run_returns_dry_run_result(self) -> None:
        task = BackupTask()
        # rclone not installed in test env, so it will fail with "not found".
        result = task.dry_run({})
        assert result.dry_run

    def test_rclone_not_found_dry_run(self) -> None:
        task = BackupTask()
        with patch("docket.tasks.backup.shutil.which", return_value=None):
            result = task.dry_run({"tool": "rclone"})
        assert not result.ok
        assert "rclone" in result.summary.lower() or "not found" in result.summary.lower()
        assert result.dry_run

    def test_rclone_not_found_run(self) -> None:
        task = BackupTask()
        with patch("docket.tasks.backup.shutil.which", return_value=None):
            result = task.run({"tool": "rclone"})
        assert not result.ok
        assert not result.dry_run

    @patch("docket.tasks.backup.shutil.which", return_value="/usr/bin/rclone")
    @patch("docket.tasks.backup.subprocess.run")
    def test_rclone_success(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        task = BackupTask()
        result = task.run({"tool": "rclone", "source": "/src", "remote": "remote:dst"})
        assert result.ok
        assert "rclone" in result.summary
        assert not result.dry_run
        # Verify command includes sync and the paths.
        cmd = mock_run.call_args[0][0]
        assert "sync" in cmd
        assert "/src" in cmd
        assert "remote:dst" in cmd

    @patch("docket.tasks.backup.shutil.which", return_value="/usr/bin/rclone")
    @patch("docket.tasks.backup.subprocess.run")
    def test_rclone_dry_run_flag(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        task = BackupTask()
        result = task.dry_run({"tool": "rclone", "source": "/src", "remote": "remote:dst"})
        assert result.ok
        assert result.dry_run
        cmd = mock_run.call_args[0][0]
        assert "--dry-run" in cmd
        assert "Would" in result.summary

    @patch("docket.tasks.backup.shutil.which", return_value="/usr/bin/rclone")
    @patch("docket.tasks.backup.subprocess.run")
    def test_rclone_failure(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="error msg")
        task = BackupTask()
        result = task.run({"tool": "rclone", "source": "/src", "remote": "remote:dst"})
        assert not result.ok
        assert "exit 1" in result.summary

    @patch("docket.tasks.backup.shutil.which", return_value="/usr/bin/rsync")
    @patch("docket.tasks.backup.subprocess.run")
    def test_rsync_success(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        task = BackupTask()
        result = task.run({"tool": "rsync", "source": "/src", "remote": "/dst"})
        assert result.ok
        cmd = mock_run.call_args[0][0]
        assert "rsync" in cmd
        assert "-avz" in cmd

    @patch("docket.tasks.backup.shutil.which", return_value=None)
    def test_rsync_not_found(self, mock_which: MagicMock) -> None:
        task = BackupTask()
        result = task.run({"tool": "rsync"})
        assert not result.ok
        assert "rsync" in result.summary.lower() or "not found" in result.summary.lower()

    @patch("docket.tasks.backup.shutil.which", return_value="/usr/bin/rclone")
    @patch("docket.tasks.backup.subprocess.run")
    def test_extra_args_passed(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        task = BackupTask()
        result = task.run({
            "tool": "rclone",
            "source": "/src",
            "remote": "remote:dst",
            "extra_args": ["--verbose", "--transfers", "4"],
        })
        cmd = mock_run.call_args[0][0]
        assert "--verbose" in cmd
        assert "--transfers" in cmd