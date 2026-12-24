#!/usr/bin/env python3
"""解析构建辅助模块（如 `plan9-cfg`）与兼容构建所需的 Go 工具链。

阶段 1 会把满足版本要求的 Go 安装到 `/opt/kunpeng-migration/tools/` 并写入 `manifest.json`，
本模块按「显式参数 > 登记表 > preflight.json > PATH」顺序筛选满足最低版本的 Go 启动器，
同时提供项目 Go（`project_go`）与兼容旧版 Go（`compat_go`）的统一选择逻辑。只读，纯标准库，Python 3.9+。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import (  # noqa: E402
    go_version_satisfies,
    load_json_dict,
    parse_go_semver,
    parse_go_ver_pair,
)
from tool_registry import MANIFEST_DEFAULT  # noqa: E402


class GoToolchainError(RuntimeError):
    """未找到满足版本或可执行性要求的 Go 工具链时抛出。"""


def parse_semver(text: str) -> Optional[Tuple[int, int, int]]:
    """将 `go1.23.12`、`1.23` 或 `go version` 输出解析为 `(major, minor, patch)`。"""
    return parse_go_semver(text)


def _min_version_tuple(min_version: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """校验并解析最低版本约束；无法解析时立即抛出 GoToolchainError。"""
    if not min_version:
        return None
    parsed = parse_semver(min_version)
    if parsed is None:
        raise GoToolchainError(f"cannot parse minimum Go version: {min_version!r}")
    return parsed


def _go_exe(value: str) -> str:
    """兼容传入 Go 根目录或 `bin/go` 可执行文件路径，统一返回可执行文件路径。"""
    p = Path(value)
    return str(p / "bin" / "go") if p.is_dir() else value


def probe_go_version(exe: str, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """执行 `go version` 并返回首行文本；命令失败或超时时返回 None。"""
    try:
        proc = subprocess.run(
            [exe, "version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = (proc.stdout or "").splitlines()
    return lines[0].strip() if lines else ""


def select_project_go(go_bins: List[Dict[str, Any]], go_mod_version: str = "") -> Optional[Dict[str, Any]]:
    """按发现顺序选首个满足 go.mod go 行的 Go；都不满足时返回首个，缺版本由 missing_go_version 报告。"""
    usable = [info for info in go_bins if isinstance(info, dict) and info.get("path")]
    for info in usable:
        if go_version_satisfies(go_mod_version, str(info.get("version") or "")):
            return info
    return usable[0] if usable else None


def select_compat_go(
    go_bins: List[Dict[str, Any]],
    go_mod_version: str = "",
    *,
    check_executable: bool = False,
) -> Optional[str]:
    """从已发现的 Go 列表中选取最旧的兼容构建版本（>=1.16、<项目 Go、>=go.mod 要求）。"""
    primary = select_project_go(go_bins, go_mod_version)
    if primary is None:
        return None
    primary_pair = parse_go_ver_pair(str(primary.get("version") or ""))
    primary_real = os.path.realpath(str(primary["path"]))

    cands: List[Tuple[Tuple[int, int, int], str]] = []
    seen: set = set()
    for info in go_bins:
        if not isinstance(info, dict):
            continue
        p = str(info.get("path") or "")
        sv = parse_go_semver(str(info.get("version") or ""))
        if not p or not sv:
            continue
        if check_executable and not os.access(p, os.X_OK):
            continue
        real = os.path.realpath(p)
        if real in seen or real == primary_real:
            continue
        seen.add(real)
        pair = (sv[0], sv[1])
        if pair < (1, 16):
            continue
        if primary_pair and pair >= primary_pair:
            continue
        if not go_version_satisfies(go_mod_version, str(info.get("version") or "")):
            continue
        cands.append((sv, p))
    if not cands:
        return None
    cands.sort(key=lambda item: item[0])
    return cands[0][1]


def _candidates(
    explicit: Optional[str],
    manifest: Dict[str, Any],
    preflight: Dict[str, Any],
    path: Optional[str],
) -> List[Tuple[str, str]]:
    """按优先级汇总 Go 候选路径及来源标签。"""
    cands: List[Tuple[str, str]] = []
    if explicit:
        cands.append((_go_exe(explicit), "explicit"))
    for key in ("go_cpg", "go"):
        val = manifest.get(key)
        if isinstance(val, str) and val:
            cands.append((_go_exe(val), f"manifest:{key}"))
    extra = manifest.get("go_extra")
    if isinstance(extra, list):
        for val in extra:
            if isinstance(val, str) and val:
                cands.append((_go_exe(val), "manifest:go_extra"))
    elif isinstance(extra, str) and extra:
        cands.append((_go_exe(extra), "manifest:go_extra"))

    tools = (preflight.get("host") or {}).get("tools") or {}
    go_cpg = tools.get("go_cpg")
    if isinstance(go_cpg, str) and go_cpg:
        cands.append((_go_exe(go_cpg), "preflight:go_cpg"))
    for inst in tools.get("go_installations") or []:
        if isinstance(inst, dict) and inst.get("path"):
            cands.append((_go_exe(str(inst["path"])), "preflight:go_installations"))

    on_path = shutil.which("go", path=path) if path is not None else shutil.which("go")
    if on_path:
        cands.append((on_path, "PATH"))
    return cands


def resolve_go(
    explicit: Optional[str] = None,
    min_version: Optional[str] = None,
    work_dir: Optional[Path] = None,
    manifest_path: Path = MANIFEST_DEFAULT,
    preflight_path: Optional[Path] = None,
    path: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """返回首个满足最低版本要求的 Go 信息字典 `{"path", "version", "source", "rejected"}`。

    显式传入含 `/` 的路径（支持 Go 根目录或 `bin/go`）若不可执行则直接失败，不做静默回退。
    """
    required = _min_version_tuple(min_version)
    manifest = load_json_dict(manifest_path)
    if preflight_path is None and work_dir is not None:
        preflight_path = Path(work_dir) / "reports" / "preflight.json"
    preflight = load_json_dict(preflight_path) if preflight_path else {}

    # 显式给出的路径（含 Go 根目录展开后的 bin/go）必须可执行，避免静默落回 PATH 里的旧 Go。
    if explicit and "/" in explicit:
        explicit_exe = _go_exe(explicit)
        if not (os.path.isfile(explicit_exe) and os.access(explicit_exe, os.X_OK)):
            raise GoToolchainError(
                f"--build-go 指向的 Go 不可执行: {explicit}。"
                "显式路径不做回退；请修正路径，或不传 --build-go 让脚本按登记表与 preflight.json 查找。"
            )

    seen: set = set()
    rejected: List[str] = []
    for raw, source in _candidates(explicit, manifest, preflight, path):
        exe = raw
        if "/" not in exe:
            found = shutil.which(exe, path=path) if path is not None else shutil.which(exe)
            if not found:
                continue
            exe = found
        if not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
            rejected.append(f"{source}: {exe} (not executable)")
            continue
        try:
            key = str(Path(exe).resolve())
        except OSError:
            key = exe
        if key in seen:
            continue
        seen.add(key)

        version = probe_go_version(exe, env=env)
        if version is None:
            rejected.append(f"{source}: {exe} (`go version` failed)")
            continue
        found_ver = parse_semver(version)
        if required is not None and (found_ver is None or found_ver < required):
            rejected.append(f"{source}: {exe} ({version or 'unknown version'} < {min_version})")
            continue
        return {"path": exe, "version": version, "source": source, "rejected": rejected}

    detail = "; ".join(rejected) if rejected else "no candidate found"
    need = f" >= {min_version}" if min_version else ""
    raise GoToolchainError(
        f"no usable Go launcher{need}: {detail}. Register one with "
        "`tool_registry.py register --key go_cpg --path <go root>` or pass --build-go."
    )


def _main(argv: Optional[List[str]] = None) -> int:
    """命令行入口：解析参数并输出找到的 Go 工具链 JSON（缺失时退出码 2）。"""
    import argparse

    ap = argparse.ArgumentParser(description="Resolve the Go launcher used to build helper modules")
    ap.add_argument("--build-go", dest="explicit", help="Explicit Go root or bin/go")
    ap.add_argument("--min-version", help="Minimum Go version, e.g. go1.23.0")
    ap.add_argument("--work-dir", type=Path, help="Task work dir; reads reports/preflight.json")
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    ap.add_argument("--preflight", type=Path, help="Explicit preflight.json path")
    args = ap.parse_args(argv)

    try:
        res = resolve_go(
            explicit=args.explicit,
            min_version=args.min_version,
            work_dir=args.work_dir,
            manifest_path=args.manifest,
            preflight_path=args.preflight,
        )
    except GoToolchainError as exc:
        print(json.dumps({"status": "tool_missing", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps({"status": "ok", **res}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
