#!/usr/bin/env python3
"""Single-source-of-truth migration state manager and report renderer (v7).

Consolidates timeline.log, user_decisions.txt, fix_history.txt, source_changes.txt,
and per-entry migration/benchmark decisions into `$WORK_DIR/reports/migration_state.json`,
and deterministically renders the final summary & Plan 9 optimization reports.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List

sys.dont_write_bytecode = True


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def state_path(work_dir: Path) -> Path:
    return work_dir / "reports" / "migration_state.json"


def load_state(work_dir: Path) -> Dict[str, Any]:
    p = state_path(work_dir)
    if not p.is_file():
        raise FileNotFoundError(f"State file not initialized: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(work_dir: Path, doc: Dict[str, Any]) -> None:
    p = state_path(work_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cmd_init(args: argparse.Namespace) -> None:
    doc: Dict[str, Any] = {
        "schema_version": 2,
        "source_root": str(args.source_root),
        "work_dir": str(args.work_dir),
        "created_at": now_iso(),
        "track": None,
        "phases": {},
        "decisions": {},
        "entries": [],
        "fixes": [],
        "build": {},
    }
    save_state(args.work_dir, doc)
    print(str(state_path(args.work_dir)))


def cmd_phase(args: argparse.Namespace) -> None:
    doc = load_state(args.work_dir)
    ph = doc["phases"].setdefault(str(args.phase), {})
    ph[args.event] = now_iso()
    save_state(args.work_dir, doc)


def cmd_set_track(args: argparse.Namespace) -> None:
    doc = load_state(args.work_dir)
    doc["track"] = args.track
    if args.reason:
        doc["track_reason"] = args.reason
    save_state(args.work_dir, doc)


def cmd_decision(args: argparse.Namespace) -> None:
    doc = load_state(args.work_dir)
    doc["decisions"][args.id] = {
        "choice": args.choice,
        "note": args.note or "",
        "recorded_at": now_iso(),
    }
    save_state(args.work_dir, doc)


def cmd_entry(args: argparse.Namespace) -> None:
    doc = load_state(args.work_dir)
    metrics = json.loads(args.metrics_json) if args.metrics_json else {}
    rec = {
        "package": args.pkg,
        "symbol": args.symbol,
        "route": args.route,
        "selected_isa": args.selected_isa or "pure-go",
        "status": args.status,
        "note": args.note or "",
        "metrics": metrics,
        "updated_at": now_iso(),
    }
    entries: List[Dict[str, Any]] = doc["entries"]
    for i, e in enumerate(entries):
        if e["package"] == args.pkg and e["symbol"] == args.symbol:
            entries[i] = rec
            break
    else:
        entries.append(rec)
    save_state(args.work_dir, doc)


def cmd_fix(args: argparse.Namespace) -> None:
    doc = load_state(args.work_dir)
    doc["fixes"].append({
        "time": now_iso(),
        "summary": args.summary,
        "root_cause": args.root_cause or "",
        "action": args.action or "",
        "files": args.files or [],
    })
    save_state(args.work_dir, doc)


def fmt_duration(start_s: str, end_s: str) -> str:
    if not start_s or not end_s:
        return "未完成"
    try:
        dt = int((datetime.strptime(end_s, "%Y-%m-%d %H:%M:%S") - datetime.strptime(start_s, "%Y-%m-%d %H:%M:%S")).total_seconds())
        if dt < 0:
            dt = 0
        m, s = divmod(dt, 60)
        return f"{m}分{s:02d}秒"
    except ValueError:
        return "-"


def git_changed_files(project_root: Path) -> List[str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(project_root), "status", "--short", "--untracked-files=all"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return [line.strip() for line in out.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError):
        return []


def cmd_render(args: argparse.Namespace) -> None:
    doc = load_state(args.work_dir)
    reports = args.work_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)

    changed = git_changed_files(args.project_root) if args.project_root else []

    lines = [
        "# Kunpeng (ARM64) Go 迁移总结报告",
        "",
        f"- 原始源码：`{doc['source_root']}`",
        f"- 迁移轨道：`{doc.get('track') or '未记录'}`（{doc.get('track_reason', '')}）",
        f"- 生成时间：{now_iso()}",
        "",
        "## 一、阶段耗时",
        "",
        "| 阶段 | 开始时间 | 结束时间 | 耗时 |",
        "| --- | --- | --- | --- |",
    ]
    for ph_id in sorted(doc["phases"], key=lambda x: int(x) if x.isdigit() else 99):
        p = doc["phases"][ph_id]
        lines.append(
            f"| Phase {ph_id} | {p.get('start', '-')} | {p.get('end', p.get('abort', '-'))} | "
            f"{fmt_duration(p.get('start', ''), p.get('end', ''))} |"
        )

    lines += [
        "",
        "## 二、关键决策",
        "",
    ]
    if doc["decisions"]:
        for k, v in doc["decisions"].items():
            lines.append(f"- `{k}`: **{v['choice']}** {('— ' + v['note']) if v['note'] else ''}")
    else:
        lines.append("- 无额外待确认决策")

    lines += [
        "",
        "## 三、Plan 9 入口迁移与优化选型",
        "",
        "| 包 | 入口 | 迁移路线 | 选定 ISA | 状态 | 说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for e in doc["entries"]:
        lines.append(
            f"| `{e['package']}` | `{e['symbol']}` | {e['route']} | {e['selected_isa']} | {e['status']} | {e['note']} |"
        )
    if not doc["entries"]:
        lines.append("| - | - | - | - | 无 Plan 9 汇编改造 | - |")

    lines += [
        "",
        "## 四、修改文件清单（相对临时副本基线）",
        "",
    ]
    if changed:
        for c in changed:
            lines.append(f"- `{c}`")
    else:
        lines.append("- 无源码改动")

    if doc["fixes"]:
        lines += ["", "## 五、修复记录", ""]
        for idx, fx in enumerate(doc["fixes"], 1):
            lines.append(f"{idx}. [{fx['time']}] **{fx['summary']}** — 根因：{fx['root_cause']}；处理：{fx['action']}")

    summary_path = reports / "migration_summary_report.md"
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(str(summary_path))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--work-dir", required=True, type=Path)
    p_init.add_argument("--source-root", required=True, type=Path)

    p_ph = sub.add_parser("phase")
    p_ph.add_argument("--work-dir", required=True, type=Path)
    p_ph.add_argument("--phase", required=True)
    p_ph.add_argument("--event", required=True, choices=["start", "end", "abort"])

    p_tr = sub.add_parser("set-track")
    p_tr.add_argument("--work-dir", required=True, type=Path)
    p_tr.add_argument("--track", required=True, choices=["lightweight", "generator", "perf-kernel"])
    p_tr.add_argument("--reason")

    p_dec = sub.add_parser("decision")
    p_dec.add_argument("--work-dir", required=True, type=Path)
    p_dec.add_argument("--id", required=True)
    p_dec.add_argument("--choice", required=True)
    p_dec.add_argument("--note")

    p_ent = sub.add_parser("entry")
    p_ent.add_argument("--work-dir", required=True, type=Path)
    p_ent.add_argument("--pkg", required=True)
    p_ent.add_argument("--symbol", required=True)
    p_ent.add_argument("--route", required=True)
    p_ent.add_argument("--selected-isa")
    p_ent.add_argument("--status", required=True)
    p_ent.add_argument("--note")
    p_ent.add_argument("--metrics-json")

    p_fix = sub.add_parser("fix")
    p_fix.add_argument("--work-dir", required=True, type=Path)
    p_fix.add_argument("--summary", required=True)
    p_fix.add_argument("--root-cause")
    p_fix.add_argument("--action")
    p_fix.add_argument("--files", nargs="*")

    p_ren = sub.add_parser("render")
    p_ren.add_argument("--work-dir", required=True, type=Path)
    p_ren.add_argument("--project-root", type=Path)

    args = ap.parse_args()
    handlers = {
        "init": cmd_init,
        "phase": cmd_phase,
        "set-track": cmd_set_track,
        "decision": cmd_decision,
        "entry": cmd_entry,
        "fix": cmd_fix,
        "render": cmd_render,
    }
    handlers[args.cmd](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
