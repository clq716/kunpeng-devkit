"""Compare a failed vet invocation with the independently verified original tree."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple

from migration_workspace import require_unchanged
from script_common import hash_file_sha256, load_json_dict, run_process_group


_VET_DIAG_RE = re.compile(r"^(?:vet: |\t)?([^:\s]+):([0-9]+):([0-9]+): (\S.*)$")
_VET_HEADER_RE = re.compile(r"^# (\S+)$")


def parse_vet_diagnostics(text: str) -> Optional[List[Tuple[str, str, int, int]]]:
    """严格解析 go vet 全量输出为 `(文件, 消息, 行, 列)` 列表，任何异常形态返回 None。

    仅接受 `文件:行:列: 消息`（允许 `vet: ` 工具前缀或单个前导制表符的续报行）以及
    `# 包路径` 头部行；连续头部组（go1.26 的 `# pkg` 与 `# [pkg]`）后必须出现诊断。
    空输出、未以换行结尾的截断输出、无诊断的头部组或任何非诊断行（含无位置的
    tab 续行）都判为输出异常，不做告警关键词判定。
    """
    if not text or not text.endswith("\n"):
        return None
    diagnostics: List[Tuple[str, str, int, int]] = []
    headers_pending = 0
    for raw_line in text.splitlines():
        if not raw_line.strip():
            continue
        m = _VET_DIAG_RE.match(raw_line)
        if m:
            headers_pending = 0
            diagnostics.append((m.group(1), m.group(4), int(m.group(2)), int(m.group(3))))
            continue
        if _VET_HEADER_RE.match(raw_line):
            headers_pending += 1
            continue
        return None
    if headers_pending:
        return None
    return diagnostics or None


def normalize_vet_diagnostics(
    raw: List[Tuple[str, str, int, int]], root: Path
) -> Optional[List[Tuple[str, str, int, int]]]:
    """把诊断路径规范化为 `root` 相对 POSIX 路径并核对文件存在、行列不越界；任一不满足返回 None。

    拒绝含 `..` 组件的路径与 realpath 落在 `root` 之外的路径（含经树内符号链接逃逸）；
    `./file.go` 相对形态与树内完整路径均为合法正例。
    """
    resolved_root = root.resolve()
    normalized: List[Tuple[str, str, int, int]] = []
    for path_text, message, line, col in raw:
        path = Path(path_text)
        if ".." in path.parts:
            return None
        try:
            original = path if path.is_absolute() else resolved_root / path
            resolved = original.resolve(strict=True)
            if original != resolved or not resolved.is_file():
                return None
            rel = resolved.relative_to(resolved_root).as_posix()
        except (ValueError, RuntimeError, OSError):
            return None
        if not rel or rel == ".":
            return None
        if line < 1 or col < 1:
            return None
        try:
            source_lines = resolved.read_bytes().splitlines()
        except OSError:
            return None
        if line > len(source_lines) or col > len(source_lines[line - 1]) + 1:
            return None
        normalized.append((rel, message, line, col))
    return normalized


def compare_vet_diagnostic_multisets(
    project_diags: List[Tuple[str, str, int, int]],
    baseline_diags: List[Tuple[str, str, int, int]],
) -> Tuple[bool, str]:
    """忽略顺序比较两边规范化诊断多重集；必须按计数比较，集合去重会漏掉重复次数差异。"""
    project_counts = Counter(project_diags)
    baseline_counts = Counter(baseline_diags)
    if project_counts == baseline_counts:
        return True, "normalized diagnostic multisets are identical"
    only_project = project_counts - baseline_counts
    only_baseline = baseline_counts - project_counts
    return False, (
        f"{sum(only_project.values())} project-only and {sum(only_baseline.values())} "
        "baseline-only diagnostic occurrence(s); see evidence outputs for details"
    )


def eligible(item: Dict[str, Any], step: Dict[str, Any], enabled: bool) -> bool:
    """仅 repo 阶段 vet 步骤实际失败（rc=1、非超时、非 OOM 等进程异常）时允许基线对比。"""
    return bool(enabled) and len(item["cmd"]) > 1 and item["cmd"][1] == "vet" \
        and step.get("rc") == 1 and not step.get("timed_out") and not step.get("oom_killed_pkgs")


def _validate_source_tree_path(recorded: str, project_root: Path) -> Optional[str]:
    """校验基线记录的原始源树路径；返回 None 表示可用，否则返回拒绝原因。

    拒绝空值、相对路径、含 `..` 组件、任一组件为符号链接的路径别名，以及与
    --project-root 同树或互相嵌套的源树。
    """
    if not recorded:
        return "source path is empty"
    path = Path(recorded)
    if not path.is_absolute():
        return f"source path is not absolute: {recorded}"
    if ".." in path.parts:
        return f"source path contains '..': {recorded}"
    probe = Path(path.anchor)
    for part in path.parts[1:]:
        probe = probe / part
        if probe.is_symlink():
            return f"source path contains a symlink component: {probe}"
    resolved = path.resolve()
    if not resolved.is_dir():
        return f"source path is not an existing directory: {recorded}"
    project_resolved = project_root.resolve()
    if resolved == project_resolved:
        return "source tree is the same directory as --project-root"
    if resolved.is_relative_to(project_resolved) or project_resolved.is_relative_to(resolved):
        return f"source tree {resolved} and --project-root {project_resolved} are nested"
    return None


def _verify_diagnostic_files(
    diags: List[Tuple[str, str, int, int]], root: Path, entries: Dict[str, Any]
) -> Optional[str]:
    """核对每个诊断文件属于原始 entries 且内容哈希与当前树一致；返回 None 表示全部一致。

    entries 值为 `[mode, sha256]`（复用 script_common.hash_file_sha256 计算）。任一文件
    缺失于 entries 或哈希不符都返回原因，说明该文件相对迁移起始基线已变化。
    """
    for rel in sorted({rel for rel, _, _, _ in diags}):
        entry = entries.get(rel)
        if not (isinstance(entry, list) and len(entry) >= 2 and isinstance(entry[1], str)):
            return f"diagnostic file {rel} is not part of the original baseline entries"
        try:
            digest = hash_file_sha256(root / rel)
        except OSError as exc:
            return f"diagnostic file {rel} could not be hashed: {exc}"
        if digest != entry[1]:
            return f"diagnostic file {rel} differs from its baseline entry (sha256 mismatch)"
    return None


def compare_baseline_vet_step(
    item: Dict[str, Any],
    project_step: Dict[str, Any],
    project_output: str,
    project_root: Path,
    work_dir: Path,
    env: Dict[str, str],
) -> Dict[str, Any]:
    """对失败的 vet 步骤做基线对比：候选只取 run_step 的第一次完整输出，基线复验一次。

    基线读取与路径校验、完整性核查（复用 migration_workspace.require_unchanged，复跑前后
    各一次）、基线复跑、输出解析、诊断文件 entries/哈希一致与多重集对比任一不满足都以
    非 matched 状态失败；调用方据此维持原失败结论，不重跑候选。
    """
    evidence_dir = work_dir / "reports" / "baseline_vet" / item["name"]
    record: Dict[str, Any] = {"step": item["name"]}

    def finish(status: str, reason: str, **extra: Any) -> Dict[str, Any]:
        record.update({"status": status, "reason": reason, "evidence_dir": str(evidence_dir)})
        record.update(extra)
        try:
            (evidence_dir / "comparison.json").write_text(
                json.dumps(record, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
        except OSError as exc:
            record["status"] = "evidence_write_failed"
            record["reason"] = f"{reason}; writing comparison evidence failed: {exc}"
        return record

    try:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        baseline_file = work_dir / "reports" / "source_baseline.json"
        doc = load_json_dict(baseline_file)
        entries = doc.get("entries")
        if not doc or not entries or not doc.get("head"):
            return finish("baseline_unavailable", f"missing or incomplete {baseline_file}")
        if not doc.get("project") or Path(doc["project"]).resolve() != project_root.resolve():
            return finish(
                "project_mismatch",
                f"source_baseline.json project {doc.get('project')} does not match --project-root {project_root}")
        source_reason = _validate_source_tree_path(doc.get("source") or "", project_root)
        if source_reason:
            return finish("source_tree_invalid", source_reason)
        source_tree = Path(doc["source"])
        try:
            require_unchanged(source_tree, entries, snapshot_mode=doc.get("snapshot_mode"))
        except (ValueError, OSError) as exc:
            return finish("baseline_modified", f"original source tree failed baseline integrity check: {exc}")

        version_rc, version_out, _, _ = run_process_group(
            [item["cmd"][0], "version"], cwd=project_root, env=env, timeout=60, merge_stderr=True)
        if version_rc != 0:
            return finish("go_version_failed", f"go version exited with rc={version_rc}")
        record["go_version"] = version_out.strip()

        baseline_rc, baseline_out, _, baseline_timed_out = run_process_group(
            item["cmd"], cwd=source_tree, env=env, timeout=item["timeout"], merge_stderr=True)
        try:
            (evidence_dir / "project_output.txt").write_text(project_output, encoding="utf-8")
            (evidence_dir / "baseline_output.txt").write_text(baseline_out, encoding="utf-8")
        except OSError as exc:
            return finish("evidence_write_failed", f"writing vet outputs failed: {exc}")
        record["project_rc"], record["baseline_rc"] = project_step.get("rc"), baseline_rc
        if baseline_timed_out or baseline_rc != 1:
            return finish(
                "baseline_vet_not_failing",
                f"baseline re-run rc={baseline_rc} timed_out={baseline_timed_out}; "
                "a comparable legacy failure needs rc=1 on both sides")
        try:
            require_unchanged(source_tree, entries, snapshot_mode=doc.get("snapshot_mode"))
        except (ValueError, OSError) as exc:
            return finish("baseline_modified_after_run", f"original source tree changed during baseline re-run: {exc}")

        project_raw = parse_vet_diagnostics(project_output)
        baseline_raw = parse_vet_diagnostics(baseline_out)
        if not project_raw:
            return finish("project_output_invalid", "project vet output is not strictly file:line:col: diagnostics")
        if not baseline_raw:
            return finish("baseline_output_invalid", "baseline vet output is not strictly file:line:col: diagnostics")
        project_diags = normalize_vet_diagnostics(project_raw, project_root)
        baseline_diags = normalize_vet_diagnostics(baseline_raw, source_tree)
        if project_diags is None:
            return finish(
                "project_output_invalid",
                "project diagnostics reference missing files, out-of-range positions, or paths outside the tree")
        if baseline_diags is None:
            return finish(
                "baseline_output_invalid",
                "baseline diagnostics reference missing files, out-of-range positions, or paths outside the tree")
        drift_reason = _verify_diagnostic_files(project_diags, project_root, entries)
        if not drift_reason:
            drift_reason = _verify_diagnostic_files(baseline_diags, source_tree, entries)
        if drift_reason:
            return finish("diagnostic_file_drifted", drift_reason)
        record["diagnostic_count"] = len(project_diags)
        record["project_diagnostics"] = [list(d) for d in project_diags]
        record["baseline_diagnostics"] = [list(d) for d in baseline_diags]
        equal, detail = compare_vet_diagnostic_multisets(project_diags, baseline_diags)
        if not equal:
            return finish("diagnostics_differ", detail)
        return finish(
            "matched",
            "all failing vet diagnostics are identical legacy issues in files matching the baseline entries")
    except Exception as exc:  # noqa: BLE001 - 对比基础设施故障不得让门禁通过，按失败关闭
        return finish("error", f"baseline comparison failed: {type(exc).__name__}: {exc}")


def summarize_baseline_vet(compared: List[Dict[str, Any]], steps: List[Dict[str, Any]]) -> Dict[str, Any]:
    """汇总基线 vet 对比结果。

    `no_new_vet_issues` 仅在全部对比 matched 且未参与对比的步骤全部通过时为 True；
    `go_vet_passed` 恒为 False：对比只在 vet 步骤失败时发生，验收结论仍是失败，绝不写成 go vet 全绿。
    """
    compared_names = {c.get("step") for c in compared}
    other_steps_passed = all(s.get("passed") for s in steps if s.get("name") not in compared_names)
    all_matched = bool(compared) and all(c.get("status") == "matched" for c in compared)
    return {
        "enabled": True,
        "go_vet_passed": False,
        "other_steps_passed": other_steps_passed,
        "no_new_vet_issues": bool(all_matched and other_steps_passed),
        "steps": compared,
    }
