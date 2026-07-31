"""Inspectable, data-first Docket task packages."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from docket.schema import SchemaError, check_json_schema

PACKAGE_CONTRACT_VERSION = "docket.package/v1"
MANIFEST_NAMES = ("docket-package.yaml", "docket-package.yml", "docket-package.json")
NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


class PackageError(RuntimeError):
    """Raised when a package is invalid or an operation is unsafe."""

    def __init__(self, message: str, *, code: str = "package_error") -> None:
        super().__init__(message)
        self.code = code


def inspect_package(source: str | Path) -> dict[str, Any]:
    """Validate a package without importing or executing anything from it."""
    manifest_path = _manifest_path(Path(source).expanduser())
    root = manifest_path.parent
    manifest = _read_manifest(manifest_path)
    _validate_manifest(manifest)
    actual = _checksums(root, exclude={manifest_path.name})
    declared = manifest["checksums"]
    missing = sorted(set(declared) - set(actual))
    extra = sorted(set(actual) - set(declared))
    changed = sorted(
        path for path in declared.keys() & actual.keys() if declared[path] != actual[path]
    )
    checksum_ok = not missing and not extra and not changed
    platform = _platform_name()
    platform_supported = platform in manifest["platforms"]
    return {
        "ok": checksum_ok and platform_supported,
        "status": (
            "valid"
            if checksum_ok and platform_supported
            else "unsupported_platform"
            if checksum_ok
            else "checksum_mismatch"
        ),
        "contract_version": PACKAGE_CONTRACT_VERSION,
        "source": str(root.resolve()),
        "manifest_path": str(manifest_path.resolve()),
        "manifest": manifest,
        "checksum_verification": {
            "ok": checksum_ok,
            "missing": missing,
            "extra": extra,
            "changed": changed,
        },
        "platform": platform,
        "platform_supported": platform_supported,
        "install_executes_code": False,
    }


def install_package(source: str | Path, packages_dir: str | Path) -> dict[str, Any]:
    """Copy a verified package into the profile; never execute package code."""
    inspection = inspect_package(source)
    if not inspection["ok"]:
        raise PackageError("Package checksum verification failed", code="checksum_mismatch")
    manifest = inspection["manifest"]
    root = Path(inspection["source"])
    destination_root = Path(packages_dir).expanduser()
    destination = destination_root / manifest["name"]
    if destination.exists():
        raise PackageError(
            f"Package '{manifest['name']}' is already installed; preview an update instead",
            code="package_exists",
        )
    destination_root.mkdir(parents=True, exist_ok=True)
    _copy_verified_tree(root, destination, manifest)
    return {
        "ok": True,
        "status": "installed",
        "name": manifest["name"],
        "version": manifest["version"],
        "path": str(destination.resolve()),
        "install_executes_code": False,
    }


def list_packages(packages_dir: str | Path) -> list[dict[str, Any]]:
    """List installed manifests, surfacing invalid entries without importing them."""
    root = Path(packages_dir).expanduser()
    if not root.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            inspected = inspect_package(child)
            manifest = inspected["manifest"]
            results.append(
                {
                    "name": manifest["name"],
                    "version": manifest["version"],
                    "publisher": manifest["publisher"],
                    "path": str(child.resolve()),
                    "verified": inspected["ok"],
                }
            )
        except PackageError as exc:
            results.append(
                {
                    "name": child.name,
                    "path": str(child.resolve()),
                    "verified": False,
                    "error": str(exc),
                }
            )
    return results


def remove_package(name: str, packages_dir: str | Path) -> dict[str, Any]:
    """Remove one exactly named package directory."""
    if not NAME_RE.fullmatch(name):
        raise PackageError("Invalid package name", code="invalid_package_name")
    root = Path(packages_dir).expanduser().resolve()
    target = (root / name).resolve()
    if target.parent != root or not target.is_dir():
        raise PackageError(f"Package '{name}' is not installed", code="package_not_found")
    shutil.rmtree(target)
    return {"ok": True, "status": "removed", "name": name, "path": str(target)}


def preview_update(source: str | Path, packages_dir: str | Path) -> dict[str, Any]:
    """Compare a candidate with its installed manifest without changing files."""
    candidate = inspect_package(source)
    if not candidate["ok"]:
        raise PackageError("Candidate checksum verification failed", code="checksum_mismatch")
    new = candidate["manifest"]
    installed_path = Path(packages_dir).expanduser() / new["name"]
    if not installed_path.is_dir():
        raise PackageError(f"Package '{new['name']}' is not installed", code="package_not_found")
    current = inspect_package(installed_path)
    if not current["ok"]:
        raise PackageError(
            "Installed package checksum verification failed", code="checksum_mismatch"
        )
    old = current["manifest"]
    changes = {
        key: {"before": old.get(key), "after": new.get(key)}
        for key in (
            "version",
            "publisher",
            "provenance",
            "platforms",
            "requirements",
            "tasks",
            "tests",
        )
        if old.get(key) != new.get(key)
    }
    return {
        "ok": True,
        "status": "update_preview",
        "name": new["name"],
        "from_version": old["version"],
        "to_version": new["version"],
        "changes": changes,
        "permission_or_contract_changed": any(
            key in changes for key in ("platforms", "requirements", "tasks")
        ),
        "apply_required": True,
    }


def apply_update(source: str | Path, packages_dir: str | Path) -> dict[str, Any]:
    """Atomically replace an installed package after producing its change preview."""
    preview = preview_update(source, packages_dir)
    candidate = inspect_package(source)
    manifest = candidate["manifest"]
    root = Path(packages_dir).expanduser().resolve()
    destination = root / manifest["name"]
    staging = Path(tempfile.mkdtemp(prefix=f".{manifest['name']}-", dir=root))
    backup = root / f".{manifest['name']}.previous"
    try:
        _copy_verified_tree(Path(candidate["source"]), staging / "content", manifest)
        if backup.exists():
            shutil.rmtree(backup)
        destination.replace(backup)
        (staging / "content").replace(destination)
        shutil.rmtree(backup)
    except Exception:
        if not destination.exists() and backup.exists():
            backup.replace(destination)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return {**preview, "status": "updated", "apply_required": False}


def installed_task_configs(packages_dir: str | Path) -> dict[str, Any]:
    """Load only verified declarative task configs from installed packages."""
    tasks: dict[str, Any] = {}
    for package in list_packages(packages_dir):
        if not package.get("verified"):
            continue
        manifest = inspect_package(package["path"])["manifest"]
        for name, task in manifest["tasks"].items():
            if name in tasks:
                raise PackageError(f"Installed packages define duplicate task '{name}'")
            tasks[name] = task
    return tasks


def _manifest_path(source: Path) -> Path:
    if source.is_file():
        if source.name not in MANIFEST_NAMES:
            raise PackageError("Package manifest must use a docket-package filename")
        return source
    if not source.is_dir():
        raise PackageError(f"Package source does not exist: {source}", code="package_not_found")
    found = [source / name for name in MANIFEST_NAMES if (source / name).is_file()]
    if len(found) != 1:
        raise PackageError("Package must contain exactly one docket-package manifest")
    return found[0]


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        value = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.suffix == ".json"
            else yaml.safe_load(path.read_text(encoding="utf-8"))
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise PackageError(f"Cannot read package manifest: {exc}", code="invalid_manifest") from exc
    if not isinstance(value, dict):
        raise PackageError("Package manifest must be a mapping", code="invalid_manifest")
    return value


def _validate_manifest(manifest: dict[str, Any]) -> None:
    required = {
        "contract_version",
        "name",
        "version",
        "publisher",
        "provenance",
        "platforms",
        "requirements",
        "tasks",
        "checksums",
        "tests",
    }
    missing = sorted(required - manifest.keys())
    extra = sorted(manifest.keys() - required)
    if missing or extra:
        raise PackageError(
            f"Manifest keys invalid; missing={missing}, extra={extra}", code="invalid_manifest"
        )
    if manifest["contract_version"] != PACKAGE_CONTRACT_VERSION:
        raise PackageError("Unsupported package contract version", code="invalid_manifest")
    if not isinstance(manifest["name"], str) or not NAME_RE.fullmatch(manifest["name"]):
        raise PackageError("Invalid package name", code="invalid_manifest")
    for key in ("version", "publisher"):
        if not isinstance(manifest[key], str) or not manifest[key].strip():
            raise PackageError(
                f"Manifest {key} must be a non-empty string", code="invalid_manifest"
            )
    provenance = manifest["provenance"]
    if not isinstance(provenance, dict) or not all(
        isinstance(provenance.get(key), str) and provenance[key] for key in ("source", "revision")
    ):
        raise PackageError(
            "Manifest provenance requires source and revision", code="invalid_manifest"
        )
    platforms = manifest["platforms"]
    if (
        not isinstance(platforms, list)
        or not platforms
        or not all(item in {"linux", "windows", "darwin"} for item in platforms)
    ):
        raise PackageError("Manifest platforms are invalid", code="invalid_manifest")
    requirements = manifest["requirements"]
    if not isinstance(requirements, dict) or set(requirements) != {"executables", "credentials"}:
        raise PackageError(
            "Manifest requirements must contain executables and credentials",
            code="invalid_manifest",
        )
    if not all(
        isinstance(value, list) and all(isinstance(item, str) and item for item in value)
        for value in requirements.values()
    ):
        raise PackageError(
            "Manifest requirement values must be string lists", code="invalid_manifest"
        )
    tasks = manifest["tasks"]
    if not isinstance(tasks, dict) or not tasks:
        raise PackageError("Manifest tasks must be a non-empty mapping", code="invalid_manifest")
    for name, task in tasks.items():
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or not isinstance(task, dict):
            raise PackageError("Manifest task definitions are invalid", code="invalid_manifest")
        if task.get("type") != "command":
            raise PackageError(
                "Trusted packages currently allow declarative command tasks only",
                code="invalid_manifest",
            )
        missing_contract = sorted({"input_schema", "output_schema", "effects"} - task.keys())
        if missing_contract:
            raise PackageError(
                f"Task '{name}' is missing contract keys: {missing_contract}",
                code="invalid_manifest",
            )
        command = task.get("command")
        if not (
            isinstance(command, str)
            and command
            or isinstance(command, list)
            and command
            and all(isinstance(item, str) and item for item in command)
        ):
            raise PackageError(
                f"Task '{name}' command must be a string or non-empty string list",
                code="invalid_manifest",
            )
        for kind in ("input", "output"):
            try:
                check_json_schema(name, task.get(f"{kind}_schema", {}), kind=kind)
            except SchemaError as exc:
                raise PackageError(str(exc), code="invalid_manifest") from exc
        if not isinstance(task.get("effects", []), list):
            raise PackageError(f"Task '{name}' effects must be a list", code="invalid_manifest")
    checksums = manifest["checksums"]
    if not isinstance(checksums, dict) or not all(
        _safe_relative(path) and _sha256(value) for path, value in checksums.items()
    ):
        raise PackageError(
            "Manifest checksums must map safe paths to SHA-256 values", code="invalid_manifest"
        )
    tests = manifest["tests"]
    if not isinstance(tests, list) or not all(
        isinstance(test, dict)
        and isinstance(test.get("name"), str)
        and test.get("task") in tasks
        and isinstance(test.get("inputs", {}), dict)
        and isinstance(test.get("expect", {}), dict)
        for test in tests
    ):
        raise PackageError("Manifest tests must name a task", code="invalid_manifest")


def _copy_verified_tree(source: Path, destination: Path, manifest: dict[str, Any]) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    manifest_path = _manifest_path(source)
    shutil.copy2(manifest_path, destination / manifest_path.name)
    for relative in manifest["checksums"]:
        src = source / relative
        if src.is_symlink() or not src.is_file():
            raise PackageError(f"Package file is not a regular file: {relative}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
    if not inspect_package(destination)["ok"]:
        raise PackageError("Copied package failed checksum verification")


def _checksums(root: Path, *, exclude: set[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise PackageError(f"Package may not contain symlinks: {path.relative_to(root)}")
        if path.is_file() and path.name not in exclude:
            relative = path.relative_to(root).as_posix()
            if not _safe_relative(relative):
                raise PackageError(f"Unsafe package path: {relative}")
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _safe_relative(value: Any) -> bool:
    if not isinstance(value, str) or not value or "\\" in value:
        return False
    path = Path(value)
    return not path.is_absolute() and ".." not in path.parts and path.as_posix() == value


def _sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _platform_name() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "darwin"
    if os.name == "nt":
        return "windows"
    return sys.platform
