#!/usr/bin/env python3
"""Deterministically resolve, precheck and deploy collected frontend resources.

The archive source of truth is route.application[].frontend_resources[].local_path.
No find/glob fallback is used. route.application[].frontend_resources[].source_path
is also the deterministic deployment path on the target.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import tarfile
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
import sys
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from migration_plan import load_json, migration_work_dir, require_valid_migration_plan


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def existing_file(value: Any, base: Path | None = None) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute() and base is not None:
        path = base / path
    try:
        path = path.resolve()
    except OSError:
        return None
    return path if path.is_file() and os.access(path, os.R_OK) else None


def safe_extract(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    lower = archive.name.lower()
    if lower.endswith((".zip", ".jar", ".war")):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                mode = (info.external_attr >> 16) & 0o170000
                if stat.S_ISLNK(mode):
                    raise ValueError(f"unsafe archive symlink: {info.filename}")
                target = (destination / info.filename).resolve()
                if target != root and root not in target.parents:
                    raise ValueError(f"unsafe archive member: {info.filename}")
            zf.extractall(destination)
        return
    if lower.endswith((".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tar.xz")):
        with tarfile.open(archive, "r:*") as tf:
            for member in tf.getmembers():
                target = (destination / member.name).resolve()
                if target != root and root not in target.parents:
                    raise ValueError(f"unsafe archive member: {member.name}")
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f"unsafe archive link/device: {member.name}")
            try:
                tf.extractall(destination, filter="data")
            except TypeError:
                tf.extractall(destination)
        return
    raise ValueError(f"unsupported frontend archive: {archive}")


def collection_roots(plan: dict[str, Any], plan_dir: Path, work_dir: Path) -> list[Path]:
    roots = [plan_dir]
    source = plan.get("source_environment") or {}
    cache_root = work_dir / "frontend-resources" / "source-cache"
    collection = existing_file(source.get("collection_package"), plan_dir)
    collection_root: Path | None = None
    if collection:
        collection_root = cache_root / "collection"
        marker = collection_root / ".source"
        signature = f"{collection}|{collection.stat().st_size}|{collection.stat().st_mtime_ns}"
        if not marker.is_file() or marker.read_text(encoding="utf-8", errors="ignore") != signature:
            shutil.rmtree(collection_root, ignore_errors=True)
            safe_extract(collection, collection_root)
            marker.write_text(signature, encoding="utf-8")
        roots.append(collection_root)
    details_value = source.get("details_archive")
    if details_value:
        details = None
        for base in (collection_root, plan_dir):
            if base:
                details = existing_file(details_value, base)
                if details:
                    break
        if details:
            details_root = cache_root / "details"
            marker = details_root / ".source"
            signature = f"{details}|{details.stat().st_size}|{details.stat().st_mtime_ns}"
            if not marker.is_file() or marker.read_text(encoding="utf-8", errors="ignore") != signature:
                shutil.rmtree(details_root, ignore_errors=True)
                safe_extract(details, details_root)
                marker.write_text(signature, encoding="utf-8")
            roots.append(details_root)
    return roots


def resolve_resource(local_path: str, roots: list[Path]) -> Path:
    if not local_path.strip():
        raise FileNotFoundError("frontend resource local_path is empty")
    for root in roots:
        candidates = [local_path]
        if local_path.startswith("details/"):
            candidates.append(local_path[len("details/"):])
        for candidate in candidates:
            found = existing_file(candidate, root)
            if found:
                return found
    raise FileNotFoundError(f"frontend resource archive not found: {local_path}")


def selected_apps(plan: dict[str, Any], application_id: str | None) -> list[dict[str, Any]]:
    apps = [x for x in (plan.get("route") or {}).get("application") or [] if isinstance(x, dict)]
    if application_id:
        apps = [x for x in apps if str(x.get("id") or "") == application_id]
        if not apps:
            raise ValueError(f"application not found: {application_id}")
    return apps


def deployment_path(resource: dict[str, Any]) -> Path:
    value = str(resource.get("source_path") or "").strip()
    path = Path(value).expanduser()
    if not value or not path.is_absolute():
        raise ValueError("frontend resource source_path must be an absolute path")
    return path.resolve()


def payload_root(extracted: Path) -> Path:
    children = [p for p in extracted.iterdir() if p.name != ".source"]
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return extracted


def deploy_one(archive: Path, target: Path, staging_root: Path, backup_root: Path) -> dict[str, Any]:
    staging_root.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="frontend-", dir=staging_root) as temp:
        extracted = Path(temp) / "extract"
        safe_extract(archive, extracted)
        payload = payload_root(extracted)
        if not any(payload.iterdir()):
            raise ValueError(f"frontend archive is empty: {archive}")
        replacement = target.parent / ("." + target.name + ".migration-new")
        if replacement.exists():
            shutil.rmtree(replacement, ignore_errors=True)
        shutil.copytree(payload, replacement, symlinks=False)
        backup = ""
        if target.exists():
            backup_root.mkdir(parents=True, exist_ok=True)
            backup_path = backup_root / target.name
            if backup_path.exists():
                shutil.rmtree(backup_path, ignore_errors=True)
            shutil.copytree(target, backup_path, symlinks=False)
            backup = str(backup_path)
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        os.replace(replacement, target)
    file_count = sum(1 for p in target.rglob("*") if p.is_file())
    return {"source_path": str(target), "backup_path": backup, "file_count": file_count}


def run(mode: str, plan_path: Path, application_id: str | None) -> int:
    plan_path = plan_path.expanduser().resolve()
    plan = load_json(plan_path)
    require_valid_migration_plan(plan, phase="execution", plan_path=plan_path, check_files=False)
    apps = selected_apps(plan, application_id)
    resource_count = sum(
        1
        for app in apps
        for res in app.get("frontend_resources") or []
        if isinstance(res, dict)
    )
    if resource_count == 0:
        print(json.dumps({
            "status": "SKIPPED",
            "reason": "NO_FRONTEND_RESOURCES",
            "application_id": application_id or "",
            "summary": {"total": 0, "failed": 0, "successful": 0},
        }, ensure_ascii=False, indent=2))
        return 0

    work_dir = migration_work_dir(plan, create=True)
    roots = collection_roots(plan, plan_path.parent, work_dir)
    items: list[dict[str, Any]] = []
    failures = 0
    for app in apps:
        app_id = str(app.get("id") or "")
        for res in app.get("frontend_resources") or []:
            if not isinstance(res, dict):
                continue
            item = {
                "application_id": app_id,
                "resource_id": str(res.get("id") or ""),
                "served_by": str(res.get("served_by") or ""),
                "local_path": str(res.get("local_path") or ""),
                "source_path": str(res.get("source_path") or ""),
            }
            try:
                archive = resolve_resource(item["local_path"], roots)
                target = deployment_path(res)
                item["resolved_archive"] = str(archive)
                item["status"] = "READY"
                if mode == "deploy":
                    app_root = work_dir / "applications" / app_id / "frontend-resources"
                    details = deploy_one(
                        archive,
                        target,
                        app_root / "staging",
                        app_root / "backup" / item["resource_id"],
                    )
                    item.update(details)
                    item["status"] = "DEPLOYED"
            except Exception as exc:
                failures += 1
                item["status"] = "FAILED"
                item["error"] = str(exc)
            items.append(item)
    status = "SUCCESS" if failures == 0 else "FAILED"
    report = {
        "schema_version": "1.0",
        "status": status,
        "mode": mode,
        "generated_at": now(),
        "migration_plan": str(plan_path),
        "application_id": application_id or "",
        "items": items,
        "summary": {"total": len(items), "failed": failures, "successful": len(items) - failures},
    }
    name = "frontend-resources-check.json" if mode == "check" else "frontend-resources-deployment.json"
    report_path = work_dir / "reports" / name
    write_json(report_path, report)
    print(json.dumps({"status": status, "report": str(report_path), "summary": report["summary"]}, ensure_ascii=False, indent=2))
    return 0 if failures == 0 else 2


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Deterministic frontend resource resolver/deployer")
    commands = root.add_subparsers(dest="command", required=True)
    for command in ("check", "deploy"):
        p = commands.add_parser(command)
        p.add_argument("--migration-plan", required=True)
        p.add_argument("--application-id")
    return root


def main() -> int:
    args = parser().parse_args()
    return run(args.command, Path(args.migration_plan), args.application_id)


if __name__ == "__main__":
    raise SystemExit(main())
