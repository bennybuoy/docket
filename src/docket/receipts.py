"""Provenance receipt construction and artifact verification."""

from __future__ import annotations

import hashlib
import inspect
import shutil
import sys
from pathlib import Path
from typing import Any

from docket.policy import canonical_hash

CONTEXT_KEYS = {
    "caller_id",
    "interface",
    "agent",
    "platform",
    "session_id",
    "correlation_id",
}


def normalize_context(
    context: dict[str, Any] | None,
    *,
    interface: str = "core",
) -> dict[str, str | None]:
    """Normalize caller correlation fields without accepting arbitrary values."""
    supplied = context or {}
    return {
        "caller_id": str(supplied.get("caller_id", "unknown")),
        "interface": str(supplied.get("interface", interface)),
        "agent": str(supplied["agent"]) if supplied.get("agent") is not None else None,
        "platform": str(supplied.get("platform", sys.platform)),
        "session_id": (
            str(supplied["session_id"]) if supplied.get("session_id") is not None else None
        ),
        "correlation_id": (
            str(supplied["correlation_id"])
            if supplied.get("correlation_id") is not None
            else None
        ),
    }


def sha256_file(path: Path) -> str:
    """Hash a file without loading it all into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def code_identity(task_cls: type[Any], effective_config: dict[str, Any]) -> dict[str, Any]:
    """Return task source and external executable fingerprints when available."""
    identity: dict[str, Any] = {}
    try:
        declared_path = getattr(task_cls, "_docket_source_path", None)
        source_path = Path(declared_path or inspect.getfile(task_cls)).resolve()
        if source_path.is_file():
            identity["task_code"] = {
                "path": str(source_path),
                "sha256": sha256_file(source_path),
            }
    except (OSError, TypeError):
        identity["task_code"] = {"path": None, "sha256": None}

    command = effective_config.get("command")
    executable = command[0] if isinstance(command, list) and command else command
    if isinstance(executable, str):
        resolved = shutil.which(executable)
        if resolved:
            executable_path = Path(resolved).resolve()
            try:
                identity["executable"] = {
                    "path": str(executable_path),
                    "sha256": sha256_file(executable_path),
                }
            except OSError:
                identity["executable"] = {"path": str(executable_path), "sha256": None}
    return identity


def collect_artifacts(details: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Normalize declared result artifacts and calculate file checksums."""
    declared = details.get("artifacts", [])
    if not isinstance(declared, list):
        return [], "invalid_declaration"
    artifacts: list[dict[str, Any]] = []
    for item in declared:
        candidate = {"path": item} if isinstance(item, str) else item
        if not isinstance(candidate, dict) or not isinstance(candidate.get("path"), str):
            artifacts.append({"path": None, "verified": False, "reason": "invalid_artifact"})
            continue
        path = Path(candidate["path"]).expanduser()
        artifact = {
            "path": str(path),
            "kind": str(candidate.get("kind", "file")),
            "declared_sha256": candidate.get("sha256"),
        }
        if path.is_file():
            digest = sha256_file(path)
            artifact.update(
                {
                    "size_bytes": path.stat().st_size,
                    "sha256": digest,
                    "verified": candidate.get("sha256") in {None, digest},
                }
            )
        else:
            artifact.update({"sha256": None, "verified": False, "reason": "not_found"})
        artifacts.append(artifact)
    if not artifacts:
        return [], "not_declared"
    return artifacts, "verified" if all(item["verified"] for item in artifacts) else "failed"


def build_receipt_payload(
    *,
    task_name: str,
    task_cls: type[Any],
    task_config: dict[str, Any],
    effective_config: dict[str, Any],
    invocation_inputs: dict[str, Any],
    contract_fields: dict[str, str],
    authorization: dict[str, Any] | None,
    approval: dict[str, Any] | None,
    caller_context: dict[str, Any] | None,
    retry_count: int,
    run_record: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    """Build the secret-free payload stored inside a hash-chained receipt."""
    artifacts, verification_state = collect_artifacts(result.get("details", {}))
    return {
        "caller": normalize_context(caller_context),
        "task": {
            "name": task_name,
            **contract_fields,
            "code": code_identity(task_cls, effective_config),
        },
        "bindings": {
            "input_hash": canonical_hash(invocation_inputs),
            "redacted_config_hash": canonical_hash(task_config),
        },
        "policy": authorization.get("policy") if authorization else None,
        "approval": approval,
        "attempts": retry_count + 1,
        "timing": {
            "started_at": run_record.get("started_at"),
            "finished_at": run_record.get("finished_at"),
            "duration_seconds": run_record.get("duration_seconds"),
        },
        "result": result,
        "artifacts": artifacts,
        "verification": {"state": verification_state},
    }


def verify_receipt_artifacts(receipt: dict[str, Any]) -> dict[str, Any]:
    """Re-hash receipt artifacts against their recorded checksums."""
    checks: list[dict[str, Any]] = []
    for artifact in receipt.get("artifacts", []):
        path_value = artifact.get("path")
        recorded = artifact.get("sha256")
        if not isinstance(path_value, str) or not recorded:
            checks.append({"path": path_value, "ok": False, "reason": "not_verifiable"})
            continue
        path = Path(path_value)
        if not path.is_file():
            checks.append({"path": path_value, "ok": False, "reason": "not_found"})
            continue
        actual = sha256_file(path)
        checks.append({"path": path_value, "ok": actual == recorded, "sha256": actual})
    return {
        "ok": all(check["ok"] for check in checks) if checks else True,
        "state": "verified" if checks and all(check["ok"] for check in checks) else (
            "not_declared" if not checks else "failed"
        ),
        "checks": checks,
    }
