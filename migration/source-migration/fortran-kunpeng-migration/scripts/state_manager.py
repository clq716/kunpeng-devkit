#!/usr/bin/env python3
"""Six-phase state ledger, three-profile lock, findings/waiver audit, and tiered release gate."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from migration_workspace import require_unchanged  # noqa: E402

PHASE_IDS = ("1", "2", "3", "4", "5", "6")
PHASE_NAMES = {
    "1": "环境检测与准备",
    "2": "依赖分析与静态兼容性评估",
    "3": "汇总待确认项与画像锁定",
    "4": "源码适配与分模块推进",
    "5": "全仓构建、测试与数值回归验收",
    "6": "报告、补丁与交付",
}
VERIFY_LEVELS = ("L1_build", "L2_test", "L3_numeric")


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def state_path(work_dir: Path) -> Path:
    return work_dir / "reports" / "migration_state.json"


def load_state(work_dir: Path) -> Dict[str, Any]:
    path = state_path(work_dir)
    if not path.is_file():
        raise ValueError(f"Missing migration_state.json: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(work_dir: Path, doc: Dict[str, Any]) -> None:
    path = state_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def require_partial_bypass_opt_in(action: str) -> None:
    if os.environ.get("KUNPENG_MIGRATION_ALLOW_PARTIAL", "").strip() != "1":
        raise ValueError(
            f"--allow-partial for {action} requires KUNPENG_MIGRATION_ALLOW_PARTIAL=1"
        )


def set_partial_bypass(doc: Dict[str, Any], action: str, enabled: bool) -> bool:
    bypass = doc.setdefault("partial_bypass", {})
    if enabled:
        bypass[action] = now_iso()
        return True
    if action in bypass:
        del bypass[action]
        return True
    return False


def _parse_pending_item_ids(path: Path) -> List[str]:
    if not path.is_file():
        return []
    ids: List[str] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r"^\s*-\s+id:\s*([A-Za-z0-9_.-]+)\s*$", line)
        if m:
            ids.append(m.group(1))
    return ids


def _load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def cmd_init(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc: Dict[str, Any] = {
        "schema_version": 1,
        "language": "fortran",
        "phase_scheme": 6,
        "source_root": str(args.source_root.resolve()),
        "task_id": str(args.task_id or work_dir.name),
        "work_dir": str(work_dir),
        "created_at": now_iso(),
        "profiles_locked": False,
        "profiles": {
            "source": {"os": "unknown", "compiler": "unknown", "form": "unknown"},
            "target": {"compiler": "gfortran", "math_lib": "none", "mpi": "none"},
            "verify": {"level": "L1_build", "rtol": 1e-10, "atol": 1e-12},
        },
        "phases": {"1": {"start": now_iso()}},
        "decisions": {},
        "switch_items": [],
        "delegations": [],
        "findings": [],
        "waivers": [],
        "fixes": [],
        "gate": {},
        "delivery": {},
    }
    save_state(work_dir, doc)
    print(json.dumps({"status": "ok", "state_file": str(state_path(work_dir))}, ensure_ascii=False))
    return 0


def cmd_phase(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    ph_id = str(args.phase)
    if ph_id == "6" and args.event == "end":
        missing = [
            name for name in ("migration_summary_report.md", "migration.patch")
            if not (work_dir / "reports" / name).is_file()
        ]
        if missing:
            raise ValueError("阶段 6 cannot close before artifacts exist: " + ", ".join(missing))
        if doc.get("partial_bypass"):
            raise ValueError("阶段 6 blocked: --allow-partial was used; rerun gate, render, and patch cleanly.")
        if not (doc.get("gate") or {}).get("passed"):
            raise ValueError("阶段 6 blocked: Stage 5 gate has not passed.")
    ph = doc.setdefault("phases", {}).setdefault(ph_id, {})
    ph[args.event] = now_iso()
    save_state(work_dir, doc)
    print(json.dumps({"status": "ok", "phase": ph_id, "event": args.event, "at": ph[args.event]}, ensure_ascii=False))
    return 0


def cmd_decision(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    doc.setdefault("decisions", {})[args.id] = {
        "choice": args.choice,
        "question": args.question or "",
        "note": args.note or "",
        "recorded_at": now_iso(),
    }
    save_state(work_dir, doc)
    print(json.dumps({"status": "ok", "id": args.id, "choice": args.choice}, ensure_ascii=False))
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    items: List[Dict[str, Any]] = doc.setdefault("switch_items", [])
    proj = (args.project_root or (work_dir / "source")).resolve()
    if args.action == "plan":
        if not args.dep:
            raise ValueError("switch --action plan requires --dep")
        entry = next((i for i in items if i.get("dep") == args.dep), None)
        if entry is None:
            entry = {"dep": args.dep}
            items.append(entry)
        entry.update({
            "kind": args.kind or "replace",
            "target": args.target or "",
            "files": list(args.files or []),
            "status": "planned",
            "planned_at": now_iso(),
            "note": args.note or "",
        })
        backup_dir = work_dir / "build" / "switch_backup" / re.sub(r"[^A-Za-z0-9_.-]+", "_", args.dep)
        backed = []
        for rel in entry["files"]:
            src = proj / rel
            if src.is_file():
                dst = backup_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                backed.append(rel)
        entry["backup_dir"] = str(backup_dir)
        entry["backed_up"] = backed
        save_state(work_dir, doc)
        print(json.dumps(entry, ensure_ascii=False, indent=2))
        return 0

    entry = next((i for i in items if i.get("dep") == args.dep), None)
    if entry is None:
        raise ValueError(f"Unknown switch dep {args.dep!r}; run --action plan first")

    if args.action == "record":
        entry["status"] = "applied" if args.result == "applied" else "failed"
        entry["recorded_at"] = now_iso()
        if args.note:
            entry["note"] = args.note
    elif args.action == "verify":
        problems = []
        for rel in entry.get("files") or []:
            if not (proj / rel).is_file():
                problems.append(f"missing file {rel}")
        if problems:
            entry["status"] = "failed"
            entry["verify_problems"] = problems
            save_state(work_dir, doc)
            print(json.dumps({"dep": args.dep, "status": "failed", "problems": problems}, ensure_ascii=False))
            return 2
        entry["status"] = "verified"
        entry["verified_at"] = now_iso()
    elif args.action == "rollback":
        bdir = Path(entry.get("backup_dir") or "")
        for rel in entry.get("backed_up") or []:
            bfile = bdir / rel
            if bfile.is_file():
                shutil.copy2(bfile, proj / rel)
        entry["status"] = "rolled-back"
    save_state(work_dir, doc)
    print(json.dumps({"dep": args.dep, "status": entry["status"]}, ensure_ascii=False))
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    preflight = json.loads(args.preflight.resolve().read_text(encoding="utf-8"))
    proj = preflight.get("project") or {}
    inferred = proj.get("profiles_inferred") or {}
    decisions = doc.get("decisions") or {}

    missing = []
    for pname in ("stage_1_pending_items.md", "stage_2_pending_items.md"):
        for pid in _parse_pending_item_ids(work_dir / "reports" / pname):
            if pid not in decisions:
                missing.append(pid)
    if missing and not args.allow_defaults:
        print(json.dumps({"status": "blocked", "unresolved_pending_items": missing}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    src_p = dict(inferred.get("source") or {})
    tgt_p = dict(inferred.get("target") or {})
    ver_p = dict(inferred.get("verify") or {})

    if "target_compiler" in decisions:
        tgt_p["compiler"] = decisions["target_compiler"]["choice"].split("(")[0].strip()
    if args.target_compiler:
        tgt_p["compiler"] = args.target_compiler
    if "dep_math_backend" in decisions:
        tgt_p["math_lib"] = decisions["dep_math_backend"]["choice"].split("(")[0].strip()
    if args.math_lib:
        tgt_p["math_lib"] = args.math_lib

    v_level = ver_p.get("recommended_level", "L1_build")
    if "verify_level" in decisions:
        v_level = decisions["verify_level"]["choice"].split("(")[0].strip()
    if args.verify_level:
        v_level = args.verify_level
    if v_level not in VERIFY_LEVELS:
        raise ValueError(f"Invalid verify level {v_level!r}; expected one of {VERIFY_LEVELS}")

    doc["profiles"] = {
        "source": src_p,
        "target": tgt_p,
        "verify": {"level": v_level, "rtol": args.rtol, "atol": args.atol},
    }
    doc["profiles_locked"] = True
    doc["confirmed_at"] = now_iso()
    save_state(work_dir, doc)
    print(json.dumps({"status": "ok", "profiles_locked": True, "profiles": doc["profiles"]}, ensure_ascii=False, indent=2))
    return 0


def cmd_finding(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    existing = {f["id"]: f for f in (doc.get("findings") or []) if "id" in f}

    if args.sub == "sync":
        scan_doc = json.loads(args.findings_json.resolve().read_text(encoding="utf-8"))
        merged: List[Dict[str, Any]] = []
        for f in scan_doc.get("findings") or []:
            fid = f["id"]
            if fid in existing and existing[fid].get("status") in ("fixed", "accepted", "waived"):
                f = dict(f)
                f["status"] = existing[fid]["status"]
                if existing[fid].get("note"):
                    f["note"] = existing[fid]["note"]
            merged.append(f)
        doc["findings"] = merged
        save_state(work_dir, doc)
        print(json.dumps({"status": "ok", "synced": len(merged)}, ensure_ascii=False))
        return 0

    if args.sub == "resolve":
        found = next((f for f in (doc.get("findings") or []) if f.get("id") == args.id), None)
        if not found:
            raise ValueError(f"Finding id not found: {args.id}")
        found["status"] = args.status
        found["note"] = args.note or ""
        found["resolved_at"] = now_iso()
        save_state(work_dir, doc)
        print(json.dumps({"status": "ok", "id": args.id, "finding_status": args.status}, ensure_ascii=False))
        return 0

    if args.sub == "list":
        print(json.dumps({"count": len(doc.get("findings") or []), "findings": doc.get("findings") or []}, ensure_ascii=False, indent=2))
        return 0
    return 1


def cmd_waiver(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    waivers: List[Dict[str, Any]] = doc.setdefault("waivers", [])
    if args.sub == "add":
        item = next((w for w in waivers if w.get("flag") == args.flag), None)
        if item is None:
            item = {"flag": args.flag}
            waivers.append(item)
        item["reason"] = args.reason
        item["recorded_at"] = now_iso()
        save_state(work_dir, doc)
        print(json.dumps({"status": "ok", "waiver": item}, ensure_ascii=False))
        return 0
    print(json.dumps({"count": len(waivers), "waivers": waivers}, ensure_ascii=False, indent=2))
    return 0


def cmd_fix(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    fixes: List[Dict[str, Any]] = doc.setdefault("fixes", [])
    fixes.append({
        "summary": args.summary,
        "root_cause": args.root_cause,
        "action": args.action,
        "files": args.files,
        "recorded_at": now_iso(),
    })
    same_count = sum(1 for fx in fixes if fx.get("summary") == args.summary)
    save_state(work_dir, doc)
    escalate = same_count >= 3 or len(fixes) > 20
    print(json.dumps({"status": "ok", "total_fixes": len(fixes), "same_summary_count": same_count, "escalate": escalate}, ensure_ascii=False))
    return 0


def _format_duration(start_iso: Optional[str], end_iso: Optional[str]) -> Tuple[str, int]:
    if not start_iso or not end_iso:
        return "进行中" if start_iso else "—", 0
    try:
        dt = max(0, int((datetime.fromisoformat(end_iso) - datetime.fromisoformat(start_iso)).total_seconds()))
    except ValueError:
        return "—", 0
    mins, secs = divmod(dt, 60)
    hrs, mins = divmod(mins, 60)
    if hrs:
        return f"{hrs}小时{mins:02d}分{secs:02d}秒", dt
    return f"{mins:02d}分{secs:02d}秒", dt


def cmd_next_batch(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    graph_path = args.module_graph or (work_dir / "reports" / "module_graph.json")
    graph = _load_json(graph_path)
    if not graph:
        raise ValueError(f"Missing module_graph.json: {graph_path} (run fortran_module_graph.py first)")

    open_by_file: Dict[str, List[Dict[str, Any]]] = {}
    for f in doc.get("findings") or []:
        if f.get("status", "open") == "open":
            open_by_file.setdefault(f.get("file", ""), []).append(f)

    batches: List[Dict[str, Any]] = []
    for layer in graph.get("layers") or []:
        layer_hits = []
        for fentry in layer.get("files") or []:
            rel = fentry["file"]
            hits = open_by_file.get(rel) or []
            if hits or args.include_clean:
                layer_hits.append({
                    "file": rel,
                    "defines": fentry.get("defines") or [],
                    "internal_deps": fentry.get("internal_deps") or [],
                    "open_count": len(hits),
                    "blocking_count": sum(1 for h in hits if h.get("severity") in ("build_break", "silent_wrong")),
                })
        if layer_hits:
            batches.append({
                "layer": layer["layer"],
                "cyclic": bool(layer.get("cyclic")),
                "files": layer_hits[: args.max_files],
                "total_layer_files": len(layer_hits),
            })

    selected = batches[: max(1, args.max_parallel)]
    print(json.dumps({
        "status": "ok",
        "remaining_layers": len(batches),
        "next_batches": selected,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_delegation(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    items: List[Dict[str, Any]] = doc.setdefault("delegations", [])
    if args.action == "plan":
        entry = next((i for i in items if i.get("task_id") == args.task_id), None)
        if entry is None:
            entry = {"task_id": args.task_id}
            items.append(entry)
        entry.update({
            "target_skill": args.target_skill,
            "sub_work_dir": str(args.sub_work_dir or ""),
            "whitelist": list(args.whitelist or []),
            "source_os": args.source_os or "unknown",
            "abi_contract": str(args.abi_contract or ""),
            "status": "planned",
            "planned_at": now_iso(),
        })
    else:
        entry = next((i for i in items if i.get("task_id") == args.task_id), None)
        if entry is None:
            raise ValueError(f"Unknown delegation task_id {args.task_id!r}; run --action plan first")
        if args.action == "record":
            entry["patch_path"] = str(args.patch_path or "")
            entry["status"] = "applied"
            entry["note"] = args.note or ""
            entry["recorded_at"] = now_iso()
        elif args.action == "verify":
            if entry.get("patch_path") and not Path(entry["patch_path"]).is_file():
                entry["status"] = "failed"
                save_state(work_dir, doc)
                raise ValueError(f"Delegation patch file missing: {entry['patch_path']}")
            entry["status"] = "verified"
            entry["verified_at"] = now_iso()
    save_state(work_dir, doc)
    print(json.dumps({"status": "ok", "delegation": entry}, ensure_ascii=False, indent=2))
    return 0


def evaluate_gate(
    doc: Dict[str, Any],
    work_dir: Path,
    project_root: Optional[Path] = None,
    source_root: Optional[Path] = None,
) -> Dict[str, Any]:
    failures: List[str] = []
    warnings: List[str] = []

    if not doc.get("profiles_locked"):
        failures.append("Profiles not locked in migration_state.json (run state_manager.py confirm)")

    decisions = doc.get("decisions") or {}
    for pname in ("stage_1_pending_items.md", "stage_2_pending_items.md"):
        for pid in _parse_pending_item_ids(work_dir / "reports" / pname):
            if pid not in decisions:
                failures.append(f"Unresolved pending item {pid} from {pname}")

    for sw in doc.get("switch_items") or []:
        if sw.get("status") != "verified":
            failures.append(f"Dependency switch {sw.get('dep')} not verified (status={sw.get('status')!r})")

    for dl in doc.get("delegations") or []:
        if dl.get("status") != "verified":
            failures.append(f"C/C++ delegation {dl.get('task_id')} not verified (status={dl.get('status')!r})")

    waiver_flags = {w.get("flag") for w in (doc.get("waivers") or []) if w.get("flag")}
    for f in doc.get("findings") or []:
        sev = f.get("severity")
        st = f.get("status", "open")
        if sev == "build_break" and st not in ("fixed", "waived"):
            failures.append(f"Unresolved build_break finding {f.get('id')} ({f.get('rule_id')}) at {f.get('file')}:{f.get('line')}")
        elif sev == "silent_wrong":
            if st == "open":
                failures.append(f"Unresolved silent_wrong finding {f.get('id')} ({f.get('rule_id')}) at {f.get('file')}:{f.get('line')}")
            elif st == "accepted" and not waiver_flags:
                failures.append(f"silent_wrong finding {f.get('id')} marked accepted without registered waiver")

    v_level = ((doc.get("profiles") or {}).get("verify") or {}).get("level", "L1_build")
    build_rec = _load_json(work_dir / "reports" / "build_receipt.json")
    if not build_rec:
        failures.append("Missing Stage 5 receipt: reports/build_receipt.json")
    elif not build_rec.get("passed"):
        failures.append("Stage 5 build_receipt.json failed (check compiler flags, ELF arch, or build exit code)")
    else:
        unwaived = [fl for fl in (build_rec.get("unwaived_relaxers") or []) if fl not in waiver_flags]
        if unwaived:
            failures.append(f"Build used unregistered compatibility/math flags: {', '.join(unwaived)}")

    test_rec = _load_json(work_dir / "reports" / "test_receipt.json")
    if v_level in ("L2_test", "L3_numeric"):
        if not test_rec:
            failures.append(f"Missing required test receipt for {v_level}: reports/test_receipt.json")
        elif not test_rec.get("passed"):
            failures.append("Stage 5 test_receipt.json failed")
    elif not test_rec:
        warnings.append("L1_build mode: unit tests were not executed.")

    num_rec = _load_json(work_dir / "reports" / "numeric_receipt.json")
    if v_level == "L3_numeric":
        if not num_rec:
            failures.append("Missing required numeric receipt for L3_numeric: reports/numeric_receipt.json")
        elif not num_rec.get("passed"):
            failures.append("Stage 5 numeric_receipt.json exceeded tolerance")
    elif not num_rec:
        warnings.append(f"{v_level} mode: cross-platform numeric comparison was not performed.")

    # Source immutability check
    baseline_doc = _load_json(work_dir / "reports" / "source_baseline.json")
    src = source_root or (Path(doc["source_root"]) if doc.get("source_root") else None)
    if baseline_doc and src and src.is_dir():
        try:
            require_unchanged(src, baseline_doc["entries"], snapshot_mode=baseline_doc.get("snapshot_mode"))
        except ValueError as exc:
            failures.append(str(exc))

    achieved = "none"
    if build_rec and build_rec.get("passed") and not failures:
        achieved = "L1_build"
        if test_rec and test_rec.get("passed"):
            achieved = "L2_test"
            if num_rec and num_rec.get("passed"):
                achieved = "L3_numeric"

    return {
        "passed": len(failures) == 0,
        "target_level": v_level,
        "achieved_level": achieved,
        "failures": failures,
        "warnings": warnings,
        "checked_at": now_iso(),
    }


def cmd_gate(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    if (doc.get("gate") or {}).get("passed") and not args.rerun:
        res = doc["gate"]
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    res = evaluate_gate(doc, work_dir, args.project_root, args.source_root)
    doc["gate"] = res
    if res["passed"]:
        doc.setdefault("phases", {}).setdefault("5", {})["end"] = now_iso()
        doc.setdefault("phases", {}).setdefault("6", {}).setdefault("start", now_iso())
    save_state(work_dir, doc)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["passed"] else 1


def cmd_render(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    doc = load_state(work_dir)
    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    if (doc.get("phases") or {}).get("6", {}).get("end") and not args.allow_late_render:
        raise ValueError("阶段 6 already closed; pass --allow-late-render to re-render.")
    if args.allow_late_render:
        doc.setdefault("delivery", {})["late_render"] = now_iso()

    gate = evaluate_gate(doc, work_dir, args.project_root, None)
    if not gate["passed"]:
        raise ValueError("Cannot render delivery report before Stage 5 gate passes:\n- " + "\n- ".join(gate["failures"]))

    deliv = doc.setdefault("delivery", {})
    if args.followup:
        deliv["followup"] = list(dict.fromkeys([*(deliv.get("followup") or []), *args.followup]))
    if args.attention:
        deliv["attention"] = list(dict.fromkeys([*(deliv.get("attention") or []), *args.attention]))

    profiles = doc.get("profiles") or {}
    waivers = doc.get("waivers") or []
    findings = doc.get("findings") or []
    build_rec = _load_json(reports_dir / "build_receipt.json") or {}

    level_label = {
        "L1_build": "L1 构建已验证（未完成测试与数值回归）",
        "L2_test": "L2 测试已验证（缺跨平台数值对照）",
        "L3_numeric": "L3 数值已验证",
    }.get(gate["achieved_level"], gate["achieved_level"])

    summary_lines = [
        "# Fortran 鲲鹏迁移总结报告",
        "",
        f"- 任务 ID: `{doc.get('task_id')}`",
        f"- 原始源码: `{doc.get('source_root')}`",
        f"- 验收等级: **{level_label}**",
        f"- 源画像: `{json.dumps(profiles.get('source'), ensure_ascii=False)}`",
        f"- 目标画像: `{json.dumps(profiles.get('target'), ensure_ascii=False)}`",
        f"- 验证画像: `{json.dumps(profiles.get('verify'), ensure_ascii=False)}`",
        "",
        "## 一、阶段执行时长",
        "",
        "| 阶段 | 开始 | 结束 | 耗时 |",
        "| :--- | :--- | :--- | :--- |",
    ]
    total_sec = 0
    for pid in PHASE_IDS:
        pinfo = (doc.get("phases") or {}).get(pid) or {}
        dur_str, secs = _format_duration(pinfo.get("start"), pinfo.get("end"))
        total_sec += secs
        summary_lines.append(f"| {pid} {PHASE_NAMES[pid]} | {pinfo.get('start', '—')} | {pinfo.get('end', '进行中')} | {dur_str} |")
    tm, ts = divmod(total_sec, 60)
    summary_lines.append(f"| 合计 | — | — | {tm:02d}分{ts:02d}秒 |")

    summary_lines.extend([
        "",
        "## 二、兼容放宽开关清单（Waivers）与 C/C++ 委托",
        "",
    ])
    if waivers:
        for w in waivers:
            summary_lines.append(f"- Waiver `{w['flag']}`: {w['reason']}")
    else:
        summary_lines.append("- Waiver: 无（未使用放宽兼容开关）")
    delegations = doc.get("delegations") or []
    if delegations:
        for d in delegations:
            summary_lines.append(f"- C/C++ 委托 `{d.get('task_id')}` ({d.get('target_skill')}): status=`{d.get('status')}`, source_os=`{d.get('source_os')}`, files={len(d.get('whitelist') or [])}")

    diag_rec = _load_json(reports_dir / "diag_receipt.json")
    init_rec = _load_json(reports_dir / "init_sensitivity_receipt.json")
    if diag_rec:
        diag_summary = (
            f"uninit={diag_rec.get('uninitialized_warnings', 0)}, "
            f"array_temp={diag_rec.get('array_temporary_warnings', 0)}"
        )
    else:
        diag_summary = "未执行"
    if init_rec:
        init_summary = "存在未初始化依赖" if init_rec.get("uninitialized_dependency_detected") else "无差异（通过）"
    else:
        init_summary = "未执行"
    summary_lines.extend([
        "",
        "## 三、验证回执、诊断与编译命令",
        "",
        f"- 构建命令: `{build_rec.get('cmd', '未记录')}`",
        f"- 构建耗时: {build_rec.get('elapsed_s', '—')} s",
        f"- 诊断构建告警: {diag_summary}",
        f"- 零初始化灵敏度对拍: {init_summary}",
        f"- 告警/未实测项: {'; '.join(gate.get('warnings') or ['无'])}",
        "",
        "## 四、后续必须执行与建议关注",
        "",
    ])
    for item in deliv.get("followup") or ["在目标环境应用 migration.patch 并按实际数据复核业务场景"]:
        summary_lines.append(f"- [ ] {item}")
    for item in deliv.get("attention") or []:
        summary_lines.append(f"- 关注: {item}")

    (reports_dir / "migration_summary_report.md").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")

    dec_lines = ["# 阶段 3 用户决策记录", ""]
    for did, dinfo in (doc.get("decisions") or {}).items():
        dec_lines.append(f"- `{did}` -> `{dinfo.get('choice')}` ({dinfo.get('note') or '无补充'})")
    (reports_dir / "user_decisions.md").write_text("\n".join(dec_lines) + "\n", encoding="utf-8")

    find_lines = ["# 规则发现项处理台账", "", f"总计 {len(findings)} 条。", ""]
    for f in findings:
        find_lines.append(f"- [{f.get('status')}] `{f.get('id')}` ({f.get('rule_id')}, {f.get('severity')}) {f.get('file')}:{f.get('line')}")
    (reports_dir / "findings_report.md").write_text("\n".join(find_lines) + "\n", encoding="utf-8")

    save_state(work_dir, doc)
    print(json.dumps({
        "status": "ok",
        "achieved_level": gate["achieved_level"],
        "summary_report": str(reports_dir / "migration_summary_report.md"),
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize migration_state.json")
    p_init.add_argument("--work-dir", type=Path, required=True)
    p_init.add_argument("--source-root", type=Path, required=True)
    p_init.add_argument("--task-id", default="")

    p_ph = sub.add_parser("phase", help="Record phase start/end")
    p_ph.add_argument("--work-dir", type=Path, required=True)
    p_ph.add_argument("--phase", required=True, choices=PHASE_IDS)
    p_ph.add_argument("--event", required=True, choices=("start", "end"))

    p_dec = sub.add_parser("decision", help="Record Stage 3 user decision")
    p_dec.add_argument("--work-dir", type=Path, required=True)
    p_dec.add_argument("--id", required=True)
    p_dec.add_argument("--choice", required=True)
    p_dec.add_argument("--question", default="")
    p_dec.add_argument("--note", default="")

    p_sw = sub.add_parser("switch", help="Plan, record, verify, or rollback dependency switch")
    p_sw.add_argument("--work-dir", type=Path, required=True)
    p_sw.add_argument("--project-root", type=Path)
    p_sw.add_argument("--action", required=True, choices=("plan", "record", "verify", "rollback"))
    p_sw.add_argument("--dep", default="")
    p_sw.add_argument("--kind", default="replace")
    p_sw.add_argument("--target", default="")
    p_sw.add_argument("--files", nargs="*", default=[])
    p_sw.add_argument("--result", choices=("applied", "failed"), default="applied")
    p_sw.add_argument("--note", default="")

    p_cf = sub.add_parser("confirm", help="Lock source/target/verify profiles at Stage 3 end")
    p_cf.add_argument("--work-dir", type=Path, required=True)
    p_cf.add_argument("--preflight", type=Path, required=True)
    p_cf.add_argument("--target-compiler", choices=("gfortran", "bisheng_flang"))
    p_cf.add_argument("--math-lib", choices=("kml", "openblas_fftw", "none"))
    p_cf.add_argument("--verify-level", choices=VERIFY_LEVELS)
    p_cf.add_argument("--rtol", type=float, default=1e-10)
    p_cf.add_argument("--atol", type=float, default=1e-12)
    p_cf.add_argument("--allow-defaults", action="store_true")

    p_fn = sub.add_parser("finding", help="Sync, resolve, or list rule findings")
    p_fn.add_argument("--work-dir", type=Path, required=True)
    p_fn.add_argument("sub", choices=("sync", "resolve", "list"))
    p_fn.add_argument("--findings-json", type=Path)
    p_fn.add_argument("--id", default="")
    p_fn.add_argument("--status", choices=("open", "fixed", "accepted", "waived"), default="fixed")
    p_fn.add_argument("--note", default="")

    p_wv = sub.add_parser("waiver", help="Register or list compatibility flag waivers")
    p_wv.add_argument("--work-dir", type=Path, required=True)
    p_wv.add_argument("sub", choices=("add", "list"))
    p_wv.add_argument("--flag", default="")
    p_wv.add_argument("--reason", default="")

    p_fx = sub.add_parser("fix", help="Record build/test fix entry")
    p_fx.add_argument("--work-dir", type=Path, required=True)
    p_fx.add_argument("--summary", required=True)
    p_fx.add_argument("--root-cause", required=True)
    p_fx.add_argument("--action", required=True)
    p_fx.add_argument("--files", nargs="*", default=[])

    p_nb = sub.add_parser("next-batch", help="Claim next bottom-up topological Fortran module batch")
    p_nb.add_argument("--work-dir", type=Path, required=True)
    p_nb.add_argument("--module-graph", type=Path, help="Override reports/module_graph.json")
    p_nb.add_argument("--max-parallel", type=int, default=1)
    p_nb.add_argument("--max-files", type=int, default=10)
    p_nb.add_argument("--include-clean", action="store_true")

    p_dl = sub.add_parser("delegation", help="Track cpp-kunpeng-migration delegated sub-tasks")
    p_dl.add_argument("--work-dir", type=Path, required=True)
    p_dl.add_argument("--action", required=True, choices=("plan", "record", "verify"))
    p_dl.add_argument("--task-id", required=True)
    p_dl.add_argument("--target-skill", default="cpp-kunpeng-migration")
    p_dl.add_argument("--sub-work-dir", default="")
    p_dl.add_argument("--whitelist", nargs="*", default=[])
    p_dl.add_argument("--source-os", default="unknown")
    p_dl.add_argument("--abi-contract", default="")
    p_dl.add_argument("--patch-path", default="")
    p_dl.add_argument("--note", default="")

    p_gt = sub.add_parser("gate", help="Evaluate Stage 5 tiered release gate")
    p_gt.add_argument("--work-dir", type=Path, required=True)
    p_gt.add_argument("--project-root", type=Path)
    p_gt.add_argument("--source-root", type=Path)
    p_gt.add_argument("--rerun", action="store_true")

    p_rd = sub.add_parser("render", help="Render Stage 6 deterministic reports")
    p_rd.add_argument("--work-dir", type=Path, required=True)
    p_rd.add_argument("--project-root", type=Path, required=True)
    p_rd.add_argument("--followup", action="append", default=[])
    p_rd.add_argument("--attention", action="append", default=[])
    p_rd.add_argument("--allow-late-render", action="store_true")

    raw_argv = sys.argv[1:] if argv is None else argv
    norm_argv: List[str] = []
    i = 0
    while i < len(raw_argv):
        if raw_argv[i] == "--flag" and i + 1 < len(raw_argv):
            norm_argv.append(f"--flag={raw_argv[i + 1]}")
            i += 2
            continue
        norm_argv.append(raw_argv[i])
        i += 1
    args = parser.parse_args(norm_argv)
    dispatch = {
        "init": cmd_init,
        "phase": cmd_phase,
        "decision": cmd_decision,
        "switch": cmd_switch,
        "confirm": cmd_confirm,
        "finding": cmd_finding,
        "waiver": cmd_waiver,
        "fix": cmd_fix,
        "next-batch": cmd_next_batch,
        "delegation": cmd_delegation,
        "gate": cmd_gate,
        "render": cmd_render,
    }
    try:
        return dispatch[args.cmd](args)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
