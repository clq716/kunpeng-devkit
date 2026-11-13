#!/usr/bin/env python3
"""批量迁移进度查询入口：只读扫描运行目录，返回任务统计及结果/日志位置。

调用时机：批量迁移启动后随时查询；用户询问进度、成功/失败数量或结果/日志
位置时，由当前受理 Agent 调用。控制器不会自动调用，不自动定时轮询。
用法：python3 batch_progress.py --run-dir <本次实际运行目录> [--json]
输出：默认可读文本；--json 返回各状态计数、更新时间、任务阶段及工件路径。
依据：优先 state.json，回退到汇总、清单和任务终态记录；不凭日志推断成功。
边界：只读取文件，不修改状态、不启动/重试 Worker；RUNNING 不代表进程存活。
依赖：Python 3.7+ 标准库，无需 Docker、Agent CLI 或 Worker Adapter。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

STATES = (
    "SUCCESS", "FAILED", "BLOCKED", "TIMEOUT", "CANCELLED", "SKIPPED",
    "RUNNING", "PENDING", "RETRY_WAIT", "UNKNOWN",
)
TASK_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def is_within_root(path: Path, root: Path) -> bool:
    """使用 Python 3.7 支持的 relative_to 检查真实路径是否位于运行目录内。"""
    try:
        path.resolve().relative_to(root)
        return True
    except ValueError:
        return False


def read_json(path: Path, root: Path, warnings: List[str]) -> Any:
    """缺失文件允许；损坏、越界或符号链接只告警，不中断其他任务扫描。"""
    try:
        if not is_within_root(path, root) or path.is_symlink():
            warnings.append("拒绝读取符号链接或运行目录外文件: " + str(path))
            return None
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warnings.append("无法读取 {} ({})".format(path, type(exc).__name__))
        return None


def task_map(items: Any, source: Path, warnings: List[str]) -> Dict[str, Dict[str, Any]]:
    if not isinstance(items, list):
        if items is not None:
            warnings.append("任务列表格式错误: " + str(source))
        return {}
    tasks = {}
    for item in items:
        task_id = item.get("task_id") if isinstance(item, dict) else None
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            warnings.append("忽略非法 task_id: " + str(source))
            continue
        if task_id in tasks:
            warnings.append("忽略重复 task_id {}: {}".format(task_id, source))
            continue
        tasks[task_id] = item
    return tasks


def scan_progress(run_dir: Path) -> Dict[str, Any]:
    root = run_dir.expanduser().resolve()
    if not root.is_dir():
        raise ValueError("运行目录不存在或不是目录: " + str(root))
    warnings: List[str] = []
    state_path = root / "state.json"
    state = read_json(state_path, root, warnings)
    if state is not None and not isinstance(state, dict):
        warnings.append("状态文件必须为 JSON 对象: " + str(state_path))
        state = None
    tasks = task_map(state.get("tasks") if state else None, state_path, warnings)
    source = str(state_path) if tasks else None
    # state.json 是当前调度事实来源；不得用旧 summary 或终态文件覆盖恢复重试状态。
    if not tasks:
        summary_path = root / "build_reports" / "summary.json"
        summary = read_json(summary_path, root, warnings)
        tasks = task_map(summary.get("projects") if isinstance(summary, dict) else None, summary_path, warnings)
        source = str(summary_path) if tasks else None
    if not tasks:
        for name in ("confirmed-tasks.json", "candidate-tasks.json"):
            path = root / "input" / name
            tasks = task_map(read_json(path, root, warnings), path, warnings)
            if tasks:
                # 清单里的状态不是实时执行状态，仅用来确定任务集合。
                tasks = {task_id: {**item, "state": "PENDING"} for task_id, item in tasks.items()}
                source = str(path)
                break
    runtime_source = source in {str(state_path), str(root / "build_reports" / "summary.json")}
    task_root = root / "tasks"
    if not tasks and task_root.is_dir() and is_within_root(task_root, root):
        for directory in sorted(task_root.iterdir()):
            if directory.is_dir() and not directory.is_symlink() and TASK_ID_PATTERN.fullmatch(directory.name):
                tasks[directory.name] = {"task_id": directory.name, "state": "UNKNOWN"}
    projects = []
    for task_id, task in tasks.items():
        directory = task_root / task_id
        final_path = directory / "task-final-result.json"
        final = read_json(final_path, root, warnings)
        record = task
        record_source = source
        if not runtime_source and isinstance(final, dict):
            if final.get("task_id", task_id) == task_id:
                record = final
                record_source = str(final_path)
            else:
                warnings.append("终态文件 task_id 不匹配: " + str(final_path))
        status = str(record.get("state", record.get("status", "UNKNOWN"))).upper()
        if status not in STATES:
            warnings.append("任务 {} 状态无法识别，记为 UNKNOWN".format(task_id))
            status = "UNKNOWN"
        execution_path = directory / "task-execution-status.json"
        execution = read_json(execution_path, root, warnings)
        # Worker 自报阶段/成功只作展示；不代替控制器报告校验和最终状态。
        logs = []
        log_dir = directory / "logs"
        if log_dir.is_dir() and is_within_root(log_dir, root):
            logs = [str(path) for path in sorted(log_dir.glob("*.log"))
                    if path.is_file() and not path.is_symlink()]
        projects.append({
            "task_id": task_id, "state": status, "state_source": record_source,
            "source_image": record.get("source_image", task.get("source_image")),
            "target_image": record.get("target_image", task.get("target_image")),
            "stage": execution.get("stage") if isinstance(execution, dict) else None,
            "paths": {
                "task_result": str(final_path),
                "migration_report": str(directory / "build_reports" / (task_id + ".json")),
                "execution_status": str(execution_path),
                "manual_intervention": str(directory / "manual-intervention-guide.json"),
                "logs_dir": str(log_dir), "logs": logs,
                "validation_dir": str(directory / "validation"),
            },
        })
    counts = Counter(item["state"] for item in projects)
    if not tasks:
        warnings.append("尚未发现任务清单、状态或任务目录；批次可能尚未受理。")
    if counts["RUNNING"]:
        warnings.append("RUNNING 是落盘状态，不是进程存活证明；中断后可能陈旧，请结合更新时间和控制器日志检查。")
    return {
        "run_dir": str(root), "observed_at": datetime.now(timezone.utc).isoformat(),
        "state_updated_at": state.get("updated_at") if state else None,
        "state_source": source, "paused": state.get("paused") if state else None,
        "total": len(projects), "success": counts["SUCCESS"],
        "failed": counts["FAILED"] + counts["BLOCKED"] + counts["TIMEOUT"],
        "blocked": counts["BLOCKED"], "timeout": counts["TIMEOUT"],
        "running": counts["RUNNING"], "pending": counts["PENDING"],
        "retry_wait": counts["RETRY_WAIT"], "cancelled": counts["CANCELLED"],
        "skipped": counts["SKIPPED"], "unknown": counts["UNKNOWN"],
        "states": {name: counts[name] for name in STATES},
        "paths": {
            "summary_json": str(root / "build_reports" / "summary.json"),
            "summary_markdown": str(root / "build_reports" / "summary.md"),
            "controller_log": str(root / "logs" / "controller.log"),
        },
        "tasks": projects, "warnings": warnings,
    }


def format_progress(progress: Dict[str, Any]) -> str:
    lines = [
        "运行目录: " + progress["run_dir"],
        "总任务: {total} | 成功: {success} | 失败/阻塞/超时: {failed} | 正在执行（已记录）: {running}".format(**progress),
        "失败明细（已包含在失败总数中）: 阻塞 {} | 超时 {}".format(progress.get("blocked", 0), progress.get("timeout", 0)),
        "待执行: {pending} | 等待重试: {retry_wait} | 已取消: {cancelled} | 已跳过: {skipped} | 未知: {unknown}".format(**progress),
        "状态更新时间: {} | 暂停派发: {}".format(progress["state_updated_at"], progress["paused"]),
        "汇总结果: " + progress["paths"]["summary_json"],
        "可读报告: " + progress["paths"]["summary_markdown"],
        "控制器日志: " + progress["paths"]["controller_log"],
    ]
    for task in progress["tasks"]:
        lines.extend([
            "\n{}: {} | 阶段: {}".format(task["task_id"], task["state"], task["stage"] or "未记录"),
            "  结果: " + task["paths"]["task_result"],
            "  迁移报告: " + task["paths"]["migration_report"],
            "  日志目录: " + task["paths"]["logs_dir"],
        ])
    lines.extend("提示: " + warning for warning in progress["warnings"])
    lines.append("路径表示约定位置；报告/日志可能尚未生成。查询不会修改运行目录。")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True, help="批量迁移运行目录")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON，供 Agent 或自动化消费")
    args = parser.parse_args()
    try:
        progress = scan_progress(args.run_dir)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(progress, ensure_ascii=False, indent=2) if args.json else format_progress(progress))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
