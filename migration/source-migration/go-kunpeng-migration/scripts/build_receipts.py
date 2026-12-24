#!/usr/bin/env python3
"""全仓构建回执的读写规则：输入摘要、提前构建的沿用、失败归因、待确认项和交付前核对。

构建本身由 `go_verify_gate.py baseline` 执行，本模块只处理回执数据。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shlex
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from migration_workspace import EXCLUDED_DIRS  # noqa: E402
from script_common import amd64_target_state, hash_file_sha256, is_amd64_recall_candidate, load_json_dict  # noqa: E402

MODULE_FILES = frozenset({"go.mod", "go.sum", "go.work", "go.work.sum", "modules.txt"})
SOURCE_SUFFIXES = (".go", ".s", ".S", ".h", ".hpp", ".c", ".cc", ".cpp", ".cxx", ".syso")
PENDING_FILE = "stage_3_pending_items.md"
ABORT = {"id": "abort", "label": "中止"}


def receipt_path(work_dir: Path, phase: str) -> Path:
    """某一阶段构建回执的固定位置。"""
    return Path(work_dir) / "reports" / f"baseline_{phase}_receipt.json"


def input_digests(project_root: Path) -> Dict[str, str]:
    """工作副本的两个摘要：`module_digest` 只含依赖清单，`source_digest` 再加上参与构建的源码。

    vendor 随依赖切换变化，要计入；测试文件和 testdata 不影响 `go build`，不计入。
    """
    root = Path(project_root).resolve()
    modules, sources = hashlib.sha256(), hashlib.sha256()
    for directory, names, files in os.walk(root):
        names[:] = sorted(name for name in names if name == "vendor" or name not in EXCLUDED_DIRS and name != "testdata")
        for name in sorted(files):
            listed = name in MODULE_FILES
            if not listed and (not name.endswith(SOURCE_SUFFIXES) or name.endswith("_test.go")):
                continue
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            row = f"{path.relative_to(root).as_posix()}\0{hash_file_sha256(path)}\n".encode()
            sources.update(row)
            if listed:
                modules.update(row)
    return {"source_digest": sources.hexdigest(), "module_digest": modules.hexdigest()}


def plan9_packages(preflight: Dict[str, Any]) -> List[str]:
    """有待迁移 AMD64 汇编的包目录。只有 CPU 探测函数，或已有 ARM64 实现的不算。"""
    files = ((preflight.get("project") or {}).get("plan9_asm") or {}).get("files") or []
    return sorted({
        Path(item["path"]).parent.as_posix() for item in files
        if isinstance(item, dict) and item.get("path") and not item.get("has_sibling_arm64") and item.get("kernel_kind") != "hw-probe"
        and (amd64_target_state(item) == "target" or is_amd64_recall_candidate(item))
    })


def reusable_early(early: Dict[str, Any], digests: Dict[str, str], amd64_mode: str) -> bool:
    """阶段 3 的构建已通过，且源码、依赖、Go 版本和 amd64 的构建条件都没变，可以直接当作入口摸底的结果。"""
    return bool(early.get("passed") and not early.get("skipped") and early.get("amd64_mode") == amd64_mode
                and all(early.get(key) == digests[key] for key in ("source_digest", "go_version")))


def failure_origin(early: Dict[str, Any], packages: Iterable[str], digests: Dict[str, str]) -> str:
    """amd64 构建失败的来源：与依赖切换之前的那次构建比较得出，没有可比的记录时为 `unknown`。"""
    if early.get("amd64_verified"):
        return "environment" if early.get("source_digest") == digests["source_digest"] else "dependency-switch"
    before = set(early.get("amd64_error_packages") or [])
    if not before:
        return "unknown"
    return "dependency-switch" if set(packages) - before else "project"


ORIGIN_ACTIONS = {
    "dependency-switch": "amd64 默认构建在依赖切换之前能通过，切换后失败：核查或回滚阶段 3 依赖切换（go.mod/go.sum/replace）后重跑 baseline --phase probe",
    "project": "amd64 默认构建在依赖切换之前就不通过，不要回滚切换：按 build_source_broken 的决策补齐构建条件后重跑 baseline --phase probe",
    "environment": "源码和依赖没有变化，之前能通过的 amd64 构建现在失败：核对 Go 版本、缓存与磁盘空间后重跑 baseline --phase probe",
    "unknown": "amd64 默认构建失败：核查或回滚阶段 3 依赖切换（go.mod/go.sum/replace）后重跑 baseline --phase probe",
}


def pending_items(receipt: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把提前构建的失败转成待确认项，与阶段 1、2 的项一起提问。ARM64 编译错误是阶段 4 的工作，不提问。"""
    from preflight_scan import go_proxy_offline_item

    kind = receipt.get("error_kind")
    if kind == "network_timeout":
        return [go_proxy_offline_item("提前构建时下载 Go 模块依赖超时。如何处理？", "详情见 reports/baseline_early_receipt.json 的 steps")]
    if kind == "dependency_auth":
        return [{
            "id": "build_dependency_auth", "category": "构建",
            "question": "提前构建时拉取私有依赖鉴权失败。如何处理？",
            "options": [
                {"id": "configure_credentials", "label": "我在本机配置好该仓库的访问凭据后重试（推荐）"},
                {"id": "provide_local_path", "label": "提供该仓库在本地的已下载路径，用 replace 指向它"},
                ABORT,
            ],
            "context": _last_line(receipt),
        }]
    if receipt.get("amd64_error_packages") and not receipt.get("amd64_inconclusive"):
        packages = receipt["amd64_error_packages"]
        return [{
            "id": "build_source_broken", "category": "构建",
            "question": f"原项目在切换依赖之前，amd64 默认构建就不通过（{len(packages)} 个包）。如何处理？",
            "options": [
                {"id": "provide_conditions", "label": "补充构建条件（标签、Go 版本、系统库或代码生成步骤）后重试（推荐）"},
                {"id": "change_revision", "label": "换成能编译的提交或分支"},
                ABORT,
            ],
            "context": "失败的包：" + "、".join(packages[:8]) + (" 等" if len(packages) > 8 else "") + "；" + _last_line(receipt),
        }]
    return []


def _last_line(receipt: Dict[str, Any]) -> str:
    """第一个失败步骤输出的最后一行，供提问时引用。"""
    for step in receipt.get("steps") or []:
        lines = [line.strip() for line in str(step.get("output_tail") or "").splitlines() if line.strip()]
        if not step.get("passed") and lines:
            return lines[-1][:300]
    return ""


def missing_baselines(work_dir: Path, project_root: Path) -> List[Tuple[str, str]]:
    """逐包迁移前还缺的全仓构建及原因：没有运行、没有通过，或之后依赖清单变了。"""
    current: Optional[str] = None
    missing = []
    for phase in ("probe", "ready"):
        receipt = load_json_dict(receipt_path(work_dir, phase))
        if not receipt:
            missing.append((phase, "not run"))
        elif not receipt.get("passed"):
            packages = receipt.get("unexpected_error_packages") or receipt.get("amd64_error_packages") or []
            missing.append((phase, f"did not pass: {receipt.get('error_kind') or ', '.join(packages[:8]) or 'see the receipt'}"))
        else:
            current = current or input_digests(project_root)["module_digest"]
            if receipt.get("module_digest") != current:
                missing.append((phase, "the dependency files changed after it ran"))
    return missing


def baseline_command(phase: str, work_dir: Path, project_root: Path, go: str) -> str:
    """可直接执行的全仓构建命令。"""
    return shlex.join([
        "python3", "-B", str(_SCRIPT_DIR / "go_verify_gate.py"), "baseline", "--phase", phase, "--project-root", str(project_root),
        "--work-dir", str(work_dir), "--preflight", str(Path(work_dir) / "reports" / "preflight.json"), "--go", go,
    ])
