"""Narrow, typed operations for maintaining a Hermes installation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from docket.task import BaseTask, TaskResult

PATH_INPUT = {"type": "string", "minLength": 1}
SERVICE_RE = re.compile(r"^[A-Za-z0-9_.@:-]+$")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _archive_members(path: Path) -> list[tuple[str, int]]:
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            bad = archive.testzip()
            if bad is not None:
                raise ValueError(f"ZIP integrity check failed at member: {bad}")
            return [(item.filename, item.file_size) for item in archive.infolist()]
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as archive:
            return [(item.name, item.size) for item in archive.getmembers()]
    raise ValueError("Unsupported backup format; expected ZIP or TAR")


def _unsafe_member(name: str) -> bool:
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    return path.is_absolute() or ".." in path.parts or bool(re.match(r"^[A-Za-z]:", normalized))


class HermesBackupVerifyTask(BaseTask):
    name = "hermes-backup-verify"
    description = "Verify a Hermes ZIP/TAR backup and return a checksum-backed receipt"
    input_schema = {
        "type": "object",
        "properties": {"archive": PATH_INPUT},
        "required": ["archive"],
        "additionalProperties": False,
    }
    effects = [
        {"type": "filesystem", "action": "read", "target": "${inputs.archive}", "risk": "low"}
    ]

    def run(self, config: dict[str, Any]) -> TaskResult:
        path = Path(config["archive"]).expanduser().resolve()
        try:
            if not path.is_file():
                raise ValueError("Backup archive does not exist or is not a regular file")
            members = _archive_members(path)
            digest = _sha256(path)
        except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
            return TaskResult(
                ok=False,
                summary="Hermes backup verification failed",
                details={"error": str(exc), "archive": str(path)},
            )
        return TaskResult(
            ok=True,
            summary=f"Verified Hermes backup with {len(members)} entries",
            details={
                "archive": str(path),
                "entry_count": len(members),
                "uncompressed_bytes": sum(size for _, size in members),
                "sha256": digest,
                "artifacts": [{"path": str(path), "kind": "backup"}],
            },
        )

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        return TaskResult(
            ok=True,
            summary=f"Would verify backup {config['archive']}",
            details={"archive": config["archive"]},
            dry_run=True,
        )


class HermesRestoreRehearsalTask(BaseTask):
    name = "hermes-restore-rehearsal"
    description = "Rehearse Hermes backup restoration without extracting files"
    input_schema = {
        "type": "object",
        "properties": {
            "archive": PATH_INPUT,
            "max_entries": {"type": "integer", "minimum": 1, "maximum": 100000, "default": 10000},
            "max_uncompressed_bytes": {
                "type": "integer",
                "minimum": 1,
                "maximum": 1099511627776,
                "default": 10737418240,
            },
        },
        "required": ["archive"],
        "additionalProperties": False,
    }
    defaults = {"max_entries": 10000, "max_uncompressed_bytes": 10737418240}
    effects = [
        {"type": "filesystem", "action": "read", "target": "${inputs.archive}", "risk": "low"}
    ]

    def run(self, config: dict[str, Any]) -> TaskResult:
        path = Path(config["archive"]).expanduser().resolve()
        try:
            members = _archive_members(path)
        except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
            return TaskResult(
                ok=False,
                summary="Restore rehearsal failed",
                details={"error": str(exc), "archive": str(path)},
            )
        unsafe = sorted(name for name, _ in members if _unsafe_member(name))
        total = sum(size for _, size in members)
        reasons: list[str] = []
        if unsafe:
            reasons.append("unsafe archive paths")
        if len(members) > config["max_entries"]:
            reasons.append("entry limit exceeded")
        if total > config["max_uncompressed_bytes"]:
            reasons.append("uncompressed size limit exceeded")
        ok = not reasons
        return TaskResult(
            ok=ok,
            summary="Restore rehearsal passed without extraction"
            if ok
            else "Restore rehearsal rejected the archive",
            details={
                "archive": str(path),
                "extracted": False,
                "entry_count": len(members),
                "uncompressed_bytes": total,
                "unsafe_members": unsafe[:50],
                "reasons": reasons,
            },
        )

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        return TaskResult(
            ok=True,
            summary=f"Would rehearse {config['archive']} without extraction",
            details={"extracted": False},
            dry_run=True,
        )


class HermesGatewayDiagnosticsTask(BaseTask):
    name = "hermes-gateway-diagnostics"
    description = "Run the bounded Hermes gateway status diagnostic"
    input_schema = {
        "type": "object",
        "properties": {
            "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 60, "default": 15}
        },
        "additionalProperties": False,
    }
    defaults = {"timeout_seconds": 15}
    effects = [
        {"type": "process", "executable": "hermes", "risk": "low"},
        {"type": "observe", "resource": "hermes-gateway", "risk": "low"},
    ]

    def run(self, config: dict[str, Any]) -> TaskResult:
        command = ["hermes", "gateway", "status", "--json"]
        return _diagnostic_command(command, float(config["timeout_seconds"]), "Hermes gateway")

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        command = ["hermes", "gateway", "status", "--json"]
        return TaskResult(
            ok=True,
            summary="Would inspect Hermes gateway status",
            details={"command": command},
            dry_run=True,
        )


class HermesConfigDiffTask(BaseTask):
    name = "hermes-config-diff"
    description = "Compare Hermes configurations by changed path without returning values"
    input_schema = {
        "type": "object",
        "properties": {"baseline": PATH_INPUT, "current": PATH_INPUT},
        "required": ["baseline", "current"],
        "additionalProperties": False,
    }
    effects = [
        {"type": "filesystem", "action": "read", "target": "${inputs.baseline}", "risk": "low"},
        {"type": "filesystem", "action": "read", "target": "${inputs.current}", "risk": "low"},
    ]

    def run(self, config: dict[str, Any]) -> TaskResult:
        baseline = Path(config["baseline"]).expanduser().resolve()
        current = Path(config["current"]).expanduser().resolve()
        try:
            left = _load_data(baseline)
            right = _load_data(current)
            changed = sorted(_changed_paths(left, right))
        except (OSError, ValueError, yaml.YAMLError, json.JSONDecodeError) as exc:
            return TaskResult(
                ok=False, summary="Hermes configuration diff failed", details={"error": str(exc)}
            )
        return TaskResult(
            ok=True,
            summary=f"Hermes configuration has {len(changed)} changed paths",
            details={
                "baseline": str(baseline),
                "current": str(current),
                "changed_paths": changed,
                "values_included": False,
            },
        )

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        return TaskResult(
            ok=True,
            summary="Would compare Hermes configuration paths without values",
            details={"values_included": False},
            dry_run=True,
        )


class HermesServiceHealthTask(BaseTask):
    name = "hermes-service-health"
    description = "Check one strictly named Hermes-related operating-system service"
    input_schema = {
        "type": "object",
        "properties": {
            "service": {"type": "string", "pattern": r"^[A-Za-z0-9_.@:-]+$"},
            "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 10},
        },
        "required": ["service"],
        "additionalProperties": False,
    }
    defaults = {"timeout_seconds": 10}
    effects = [
        {"type": "service", "action": "inspect", "service": "${inputs.service}", "risk": "low"}
    ]

    def run(self, config: dict[str, Any]) -> TaskResult:
        service = _service(config["service"])
        command = (
            ["sc.exe", "query", service] if os.name == "nt" else ["systemctl", "is-active", service]
        )
        record = _run_command(command, float(config["timeout_seconds"]))
        ok = record["exit_code"] == 0 and (os.name != "nt" or "RUNNING" in record["stdout"].upper())
        return TaskResult(
            ok=ok,
            summary=f"Service {service} is healthy" if ok else f"Service {service} is unhealthy",
            details={"service": service, **record},
        )

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        service = _service(config["service"])
        return TaskResult(
            ok=True,
            summary=f"Would inspect service {service}",
            details={"service": service},
            dry_run=True,
        )


class HermesBoundedRestartTask(BaseTask):
    name = "hermes-bounded-restart"
    description = "Restart one approved service once, within a strict timeout, then verify it"
    destructive = True
    input_schema = {
        "type": "object",
        "properties": {
            "service": {"type": "string", "pattern": r"^[A-Za-z0-9_.@:-]+$"},
            "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 120, "default": 30},
        },
        "required": ["service"],
        "additionalProperties": False,
    }
    defaults = {"timeout_seconds": 30}
    effects = [
        {"type": "service", "action": "restart", "service": "${inputs.service}", "risk": "high"},
        {"type": "privilege", "level": "service-manager", "risk": "high"},
        {"type": "duration", "seconds": "${inputs.timeout_seconds}", "risk": "low"},
        {"type": "concurrency", "limit": 1, "risk": "medium"},
        {"type": "cooldown", "seconds": 60, "risk": "medium"},
    ]

    def run(self, config: dict[str, Any]) -> TaskResult:
        service = _service(config["service"])
        timeout = float(config["timeout_seconds"])
        commands = (
            (["sc.exe", "stop", service], ["sc.exe", "start", service])
            if os.name == "nt"
            else (["systemctl", "restart", service],)
        )
        records: list[dict[str, Any]] = []
        for command in commands:
            record = _run_command(list(command), timeout)
            records.append(record)
            if record["exit_code"] != 0:
                return TaskResult(
                    ok=False,
                    summary=f"Bounded restart failed for {service}",
                    details={"service": service, "commands": records},
                )
        health_command = (
            ["sc.exe", "query", service] if os.name == "nt" else ["systemctl", "is-active", service]
        )
        health = _run_command(health_command, timeout)
        records.append(health)
        ok = health["exit_code"] == 0
        return TaskResult(
            ok=ok,
            summary=f"Restarted and verified {service}"
            if ok
            else f"Restart completed but health verification failed for {service}",
            details={"service": service, "attempts": 1, "commands": records},
        )

    def dry_run(self, config: dict[str, Any]) -> TaskResult:
        service = _service(config["service"])
        return TaskResult(
            ok=True,
            summary=f"Would restart {service} once and verify health",
            details={
                "service": service,
                "attempts": 1,
                "timeout_seconds": config["timeout_seconds"],
            },
            dry_run=True,
        )


def _service(value: str) -> str:
    if not SERVICE_RE.fullmatch(value):
        raise ValueError("Invalid service name")
    return value


def _run_command(command: list[str], timeout: float) -> dict[str, Any]:
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        return {
            "command": command,
            "exit_code": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }
    except FileNotFoundError:
        return {
            "command": command,
            "exit_code": 127,
            "stdout": "",
            "stderr": "executable not found",
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "command": command,
            "exit_code": 124,
            "stdout": exc.stdout or "",
            "stderr": exc.stderr or "",
            "timed_out": True,
        }


def _diagnostic_command(command: list[str], timeout: float, label: str) -> TaskResult:
    record = _run_command(command, timeout)
    ok = record["exit_code"] == 0
    parsed: Any = None
    if record["stdout"].strip().startswith(("{", "[")):
        try:
            parsed = json.loads(record["stdout"])
        except json.JSONDecodeError:
            parsed = None
    return TaskResult(
        ok=ok,
        summary=f"{label} diagnostic passed" if ok else f"{label} diagnostic failed",
        details={**record, "json": parsed},
    )


def _load_data(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    value = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    if not isinstance(value, (dict, list)):
        raise ValueError(f"Configuration root must be a mapping or list: {path}")
    return value


def _changed_paths(left: Any, right: Any, prefix: str = "$") -> set[str]:
    if type(left) is not type(right):
        return {prefix}
    if isinstance(left, dict):
        changed: set[str] = set()
        for key in left.keys() | right.keys():
            path = f"{prefix}.{key}"
            if key not in left or key not in right:
                changed.add(path)
            else:
                changed.update(_changed_paths(left[key], right[key], path))
        return changed
    if isinstance(left, list):
        if len(left) != len(right):
            return {prefix}
        changed = set()
        for index, (old, new) in enumerate(zip(left, right, strict=True)):
            changed.update(_changed_paths(old, new, f"{prefix}[{index}]"))
        return changed
    return set() if left == right else {prefix}
