#!/usr/bin/env python3
"""Create one canonical middleware final status from batch + handoff artifacts.

Legacy batch/state files remain audit evidence. Consumers must use
middleware-effective-status.json after this reconciliation step.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def normalize(value: Any) -> str:
    text = str(value or "").strip().upper()
    aliases = {
        "SUCCESS": "SUCCEEDED",
        "SUCCEEDED": "SUCCEEDED",
        "SUCCESS_WITH_WARNINGS": "SUCCEEDED_WITH_WARNINGS",
        "SUCCEEDED_WITH_WARNINGS": "SUCCEEDED_WITH_WARNINGS",
        "COMPLETED_WITH_ACTIONS": "SUCCEEDED_WITH_WARNINGS",
        "FAIL": "FAILED",
        "FAILED": "FAILED",
        "BLOCKED": "BLOCKED",
    }
    return aliases.get(text, text or "UNKNOWN")


def reconcile(work_dir: Path) -> tuple[int, dict[str, Any]]:
    middleware = work_dir / "middleware"
    reports = middleware / "reports"
    state_dir = middleware / "state"
    batch_path = reports / "batch_migration_summary.json"
    request_path = reports / "middleware-agent-handoff.json"
    handoff_path = reports / "middleware-agent-handoff-result.json"
    out_path = reports / "middleware-effective-status.json"

    batch = load(batch_path)
    request = load(request_path)
    handoff = load(handoff_path)
    batch_status = normalize(batch.get("status"))
    handoff_status = str(handoff.get("status") or "").strip().upper()
    try:
        handoff_failed = int(handoff.get("failed") or 0)
    except (TypeError, ValueError):
        handoff_failed = 0
    request_items = request.get("items") if isinstance(request.get("items"), list) else []
    handoff_items = handoff.get("items") if isinstance(handoff.get("items"), list) else []

    resolution = "BATCH_ONLY"
    status = batch_status
    if request and not handoff:
        status = "AGENT_HANDOFF_REQUIRED"
        resolution = "HANDOFF_REQUEST_HAS_NO_RESULT"
    elif handoff:
        if handoff_status == "HANDOFF_DONE" and handoff_failed == 0:
            if request_items and len(handoff_items) < len(request_items):
                status = "FAILED"
                resolution = "HANDOFF_RESULT_INCOMPLETE"
            elif batch_status == "BLOCKED":
                status = "BLOCKED"
                resolution = "BATCH_BLOCKED_NOT_OVERRIDDEN_BY_HANDOFF"
            elif batch_status == "FAILED":
                status = "SUCCEEDED_WITH_WARNINGS"
                resolution = "HANDOFF_SUCCESS_OVERRIDES_PRE_HANDOFF_FAILURE"
            elif batch_status in {"SUCCEEDED", "SUCCEEDED_WITH_WARNINGS"}:
                status = batch_status
                resolution = "HANDOFF_SUCCESS_CONFIRMS_BATCH"
            else:
                status = "SUCCEEDED_WITH_WARNINGS"
                resolution = "HANDOFF_SUCCESS_WITH_UNKNOWN_BATCH_STATUS"
        else:
            status = "FAILED"
            resolution = "HANDOFF_REPORTED_FAILURE"

    legacy_state: list[dict[str, str]] = []
    if state_dir.is_dir():
        for path in sorted(state_dir.glob("*.status")):
            try:
                value = path.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                value = ""
            legacy_state.append({"file": str(path), "value": value})

    stale = []
    if status in {"SUCCEEDED", "SUCCEEDED_WITH_WARNINGS"}:
        stale = [x for x in legacy_state if x["value"].lower() in {"fail", "failed", "error"}]

    result = {
        "schema_version": "1.0",
        "status": status,
        "generated_at": now(),
        "resolution_rule": resolution,
        "authoritative": True,
        "sources": {
            "batch_summary": str(batch_path),
            "batch_status": batch_status,
            "handoff_request": str(request_path) if request else "",
            "handoff_result": str(handoff_path) if handoff else "",
            "handoff_status": handoff_status,
            "handoff_failed": handoff_failed,
        },
        "legacy_state_files": legacy_state,
        "stale_legacy_state_files": stale,
        "consumer_rule": "After handoff, use this file as the only middleware final status. Batch/handoff/state files are audit evidence only.",
    }
    write(out_path, result)
    code = 0 if status in {"SUCCEEDED", "SUCCEEDED_WITH_WARNINGS"} else 3 if status == "AGENT_HANDOFF_REQUIRED" else 2
    return code, result


def main() -> int:
    p = argparse.ArgumentParser(description="Reconcile middleware final state")
    p.add_argument("--work-dir", required=True, help="MIGRATION_WORK_DIR (<migration_work_dir>/<migration_id>)")
    args = p.parse_args()
    code, result = reconcile(Path(args.work_dir).expanduser().resolve())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
