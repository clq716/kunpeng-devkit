#!/usr/bin/env python3
"""宿主机工具发现模块：定位 Clang、objdump 与鲲鹏 AI Migration Tool。

供 `preflight_scan.py` 及命令行自检调用，按机器级登记表与约定安装目录查找可执行文件。
只读，纯标准库，Python 3.9+。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Dict, List, Optional

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import load_json_dict, pick_executable  # noqa: E402
from tool_registry import MANIFEST_DEFAULT  # noqa: E402

# 阶段 1 的 tool_installer.py 把工具装到 /opt/kunpeng-migration/tools/<工具>/，
# 登记表未命中时按这些固定路径兜底。
AI_MIGRATION_FIXED_PATHS = (
    "/opt/kunpeng-migration/tools/ai-migration/ai-migration",
)
CLANG_FIXED_PATHS = (
    "/usr/bin/clang",
    "/opt/kunpeng-migration/tools/clang/bin/clang",
    "/opt/kunpeng-migration/llvm-19/bin/clang",
)
OBJDUMP_FIXED_PATHS = (
    "llvm-objdump",
    "objdump",
    "/opt/kunpeng-migration/tools/objdump/objdump",
    "/opt/kunpeng-migration/llvm-19/bin/llvm-objdump",
)


def load_manifest(path: Path = MANIFEST_DEFAULT) -> Dict[str, Any]:
    """容错读取机器级工具登记表；文件缺失或不可解析时返回空字典。"""
    return load_json_dict(path)


def _pick_exe(candidates: List[str]) -> Optional[str]:
    """按候选顺序返回首个可用可执行文件；通过本模块 shutil.which 解析以保留测试接缝。"""
    return pick_executable(candidates, which=shutil.which)


def discover_ai_migration(manifest: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """按「登记表 > 机器固定路径 > PATH」顺序定位 ai-migration 可执行文件。"""
    manifest = manifest if manifest is not None else {}
    val = manifest.get("ai_migration")
    cands: List[str] = []
    if isinstance(val, str) and val:
        cands.append(str(Path(val) / "ai-migration") if os.path.isdir(val) else val)
    cands.extend(AI_MIGRATION_FIXED_PATHS)
    cands.append("ai-migration")
    return _pick_exe(cands)


def discover_clang(manifest: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """按「登记表 > PATH 标准 clang > 固定兜底路径」顺序定位 c2plan9.py 所需的 Clang。"""
    manifest = manifest if manifest is not None else {}
    cands: List[str] = []
    val = manifest.get("clang")
    if isinstance(val, str) and val:
        cands.append(str(Path(val) / "bin" / "clang") if os.path.isdir(val) else val)
    cands.append("clang")
    cands.extend(CLANG_FIXED_PATHS)
    return _pick_exe(cands)


def discover_objdump(manifest: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """定位 c2plan9.py 反汇编校验所需的 llvm-objdump 或 objdump。"""
    manifest = manifest if manifest is not None else {}
    cands: List[str] = []
    val = manifest.get("objdump")
    if isinstance(val, str) and val:
        cands.append(val)
    cands.extend(OBJDUMP_FIXED_PATHS)
    return _pick_exe(cands)


def _main(argv: Optional[List[str]] = None) -> int:
    """命令行入口：以 JSON 格式输出 Clang、objdump 与 ai-migration 的探测结果。"""
    ap = argparse.ArgumentParser(description="Report Clang / objdump / AI Migration Tool discovery results as JSON")
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    args = ap.parse_args(argv)

    manifest = load_manifest(args.manifest)
    out = {
        "clang": discover_clang(manifest),
        "objdump": discover_objdump(manifest),
        "ai_migration": discover_ai_migration(manifest),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
