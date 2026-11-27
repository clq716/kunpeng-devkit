#!/usr/bin/env python3
"""Shared lookup for the host tools used by preflight and Plan 9 compilation.

Both `preflight_scan.py` and `c2plan9.py` share the same lookup conventions for
Clang, objdump, and the AI Migration Tool (ai-migration).

Read-only, stdlib only, Python 3.9+.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Dict, List, Optional

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

# 阶段 1 的 tool_installer.py 把工具装到 /opt/kunpeng-migration/tools/<工具>/，
# 登记表未命中时按这些固定路径兜底。
AI_MIGRATION_FIXED_PATHS = (
    "/opt/kunpeng-migration/tools/ai-migration/ai-migration",
    "/opt/kunpeng-migration/tools/DevKit-AI-Migration-Tool-Linux-Kunpeng/ai-migration",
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
    """Return the machine-level registry, or `{}` when it is missing or unreadable."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _pick_exe(candidates: List[str]) -> Optional[str]:
    """First usable candidate: absolute paths must be executable, bare names go through PATH."""
    for cand in candidates:
        if not cand:
            continue
        if "/" in cand:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def discover_ai_migration(manifest: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Registry > machine-level fixed paths > PATH."""
    manifest = manifest if manifest is not None else {}
    val = manifest.get("ai_migration")
    cands: List[str] = []
    if isinstance(val, str) and val:
        cands.append(str(Path(val) / "ai-migration") if Path(val).is_dir() else val)
    cands.extend(AI_MIGRATION_FIXED_PATHS)
    cands.append("ai-migration")
    return _pick_exe(cands)


def discover_clang(manifest: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Discover system or registered Clang compiler for c2plan9.py."""
    manifest = manifest if manifest is not None else {}
    cands: List[str] = []
    val = manifest.get("clang")
    if isinstance(val, str) and val:
        cands.append(str(Path(val) / "bin" / "clang") if Path(val).is_dir() else val)
    cands.append("clang")
    cands.extend(CLANG_FIXED_PATHS)
    return _pick_exe(cands)


def discover_objdump(manifest: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Discover llvm-objdump / objdump for c2plan9.py ELF inspection."""
    manifest = manifest if manifest is not None else {}
    cands: List[str] = []
    val = manifest.get("objdump")
    if isinstance(val, str) and val:
        cands.append(val)
    cands.extend(OBJDUMP_FIXED_PATHS)
    return _pick_exe(cands)


def _main(argv: Optional[List[str]] = None) -> int:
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
