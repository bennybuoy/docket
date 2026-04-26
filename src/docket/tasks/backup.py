"""Backup task — generic rclone/rsync backup wrapper."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

from docket.task import BaseTask, TaskResult


class BackupTask(BaseTask):
    """Sync a local directory to a remote destination using rclone or rsync.

    Config keys:
        source: Local directory path (default: /data/backup).
        remote: Remote destination (default: remote:backup).
        tool:   'rclone' (default) or 'rsync'.
        extra_args: Additional CLI arguments for the backup tool.
    """

    name = "backup"
    description = "Sync local folder to remote using rclone or rsync"

    def run(self, config: dict[str, Any]) -> TaskResult:
        tool = config.get("tool", "rclone")
        source = config.get("source", "/data/backup")
        remote = config.get("remote", "remote:backup")
        extra_args = config.get("extra_args", [])

        if tool == "rclone":
            return self._run_rclone(source, remote, extra_args, dry=False)
        elif tool == "rsync":
            return self._run_rsync(source, remote, extra_args, dry=False)
        else:
            return TaskResult(ok=False, summary=f"Unknown backup tool: {tool}")

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        tool = config.get("tool", "rclone")
        source = config.get("source", "/data/backup")
        remote = config.get("remote", "remote:backup")
        extra_args = config.get("extra_args", [])

        if tool == "rclone":
            return self._run_rclone(source, remote, extra_args, dry=True)
        elif tool == "rsync":
            return self._run_rsync(source, remote, extra_args, dry=True)
        else:
            return TaskResult(
                ok=False,
                summary=f"Unknown backup tool: {tool}",
                dry_run=True,
            )

    def _run_rclone(
        self, source: str, remote: str, extra_args: list[str], dry: bool
    ) -> TaskResult:
        if not shutil.which("rclone"):
            return TaskResult(
                ok=False,
                summary="rclone not found on PATH",
                dry_run=dry,
            )

        cmd = ["rclone", "sync", source, remote]
        cmd.extend(extra_args)
        if dry:
            cmd.append("--dry-run")

        result = subprocess.run(cmd, capture_output=True, text=True)
        summary = f"rclone sync {source} → {remote}"
        if dry:
            summary = f"Would {summary}"
        if result.returncode != 0:
            summary += f" (exit {result.returncode})"
            return TaskResult(
                ok=False,
                summary=summary,
                details={"stderr": result.stderr, "stdout": result.stdout},
                dry_run=dry,
            )
        return TaskResult(
            ok=True,
            summary=summary,
            details={"stdout": result.stdout},
            dry_run=dry,
        )

    def _run_rsync(
        self, source: str, remote: str, extra_args: list[str], dry: bool
    ) -> TaskResult:
        if not shutil.which("rsync"):
            return TaskResult(
                ok=False,
                summary="rsync not found on PATH",
                dry_run=dry,
            )

        cmd = ["rsync", "-avz"]
        if dry:
            cmd.append("--dry-run")
        cmd.extend(extra_args)
        cmd.extend([source if source.endswith("/") else source + "/", remote])

        result = subprocess.run(cmd, capture_output=True, text=True)
        summary = f"rsync {source} → {remote}"
        if dry:
            summary = f"Would {summary}"
        if result.returncode != 0:
            summary += f" (exit {result.returncode})"
            return TaskResult(
                ok=False,
                summary=summary,
                details={"stderr": result.stderr, "stdout": result.stdout},
                dry_run=dry,
            )
        return TaskResult(
            ok=True,
            summary=summary,
            details={"stdout": result.stdout},
            dry_run=dry,
        )