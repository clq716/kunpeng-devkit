#!/usr/bin/env python3
"""asm2arm 构建驱动：把 C/.s 经自定义 Clang 与 asm2arm_tool 生成 ARM64 Plan 9 汇编或 JIT 代码。

统一承担：Sonic Native 两种产物形态的生成（`--mode SL` 为 Plan 9 汇编静态链接，`--mode JIT` 为机器码文本
加 loader 运行时装载；Sonic Native 项目的模式以阶段 3 确认的 dep_sonic_native_mode 为准）、
宿主 SVE 向量长度（VL）探测与传递（`--vl=<字节>`）、`-mllvm=--go-frame` 支持校验、
栈用量与 LLVM 向量化 remark 解析、SL 产物 Go 1.16+ 双构建标签保证，
以及用 `go tool asm` 验证生成的 `.s`。

用法（子命令）：
  asm2arm_build.py check-env   探测宿主 SVE VL、自定义 Clang 与 asm2arm_tool
  asm2arm_build.py setup       稀疏克隆 asm2arm 仓库并执行 scripts/build_tool.sh
  asm2arm_build.py build       编译 C/.s 并产出 Plan 9 .s 或 JIT 代码
  asm2arm_build.py c-selftest  生成前先跑 C 参考实现与候选实现的差分测试
  asm2arm_build.py batch       按清单 JSON 批量构建 scalar/neon/sve 变体

Python 3.9+，仅用标准库。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from string import Template
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import (  # noqa: E402
    load_json_dict,
    load_tool_sources,
    parse_clang_vec_remarks,
    parse_sve_vl_choice,
    pick_executable,
    run_process_group,
    scan_header_comments,
    sonic_mode_choice,
    sonic_mode_decision_problem,
    sonic_mode_mismatch,
    sonic_mode_note,
    to_legacy_build_tags,
)
import clang_ast  # noqa: E402
from tool_registry import MANIFEST_DEFAULT, RegistryError, save_manifest  # noqa: E402

PR_SVE_GET_VL = 51
PR_SVE_VL_LEN_MASK = 0xFFFF
TOOLS_ROOT_DEFAULT = Path("/opt/kunpeng-migration/tools")
ASM2ARM_REPO_DEFAULT = "https://gitcode.com/clq716/sonic.git"
ASM2ARM_BRANCH_DEFAULT = "main"
ASM2ARM_TOOL_SUBPATH = "tools/asm2arm_tool"
ASM2ARM_LOADER_SUBPATH = "loader"
BUILD_TOOL_SCRIPT = "scripts/build_tool.sh"

BASE_CLANG_FLAGS = [
    "--target=aarch64-linux-gnu",
    "-g0",
    "-fverbose-asm",
    "-fstack-usage",
    "-fsigned-char",
    "-Wa,--no-size-directive",
    "-fno-ident",
    "-fno-jump-tables",
    "-ffixed-x27",
    "-ffixed-x28",
    "-ffixed-x9",
    "-mllvm=--go-frame",
    "-mno-red-zone",
    "-fno-stack-protector",
    "-nostdlib",
    "-O3",
    "-fno-asynchronous-unwind-tables",
    "-fno-builtin",
    "-fno-exceptions",
]


class Asm2ArmError(RuntimeError):
    pass


def _validate_vl_bytes(raw_vl: Any, source: str) -> int:
    """校验 SVE 向量长度字节数必须落在 [16, 256] 且为 16 的倍数，否则报可诊断错误。"""
    try:
        vl = int(raw_vl)
    except (TypeError, ValueError) as exc:
        raise Asm2ArmError(f"Invalid SVE VL value {raw_vl!r} from {source}") from exc
    if vl < 16 or vl > 256 or (vl % 16) != 0:
        raise Asm2ArmError(
            f"Invalid SVE VL {vl} bytes from {source}; expected a multiple of 16 in [16, 256]"
        )
    return vl


def _probe_live_sve_prctl() -> Optional[int]:
    """通过 prctl(PR_SVE_GET_VL) 探测当前进程可用的 SVE 向量长度；非 Linux/arm64 返回 None。"""
    if platform.system().lower() != "linux" or platform.machine().lower() not in ("aarch64", "arm64"):
        return None
    try:
        libc = ctypes.CDLL(None)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        ret = int(prctl(PR_SVE_GET_VL, 0, 0, 0, 0))
        if ret > 0:
            vl = ret & PR_SVE_VL_LEN_MASK
            if 16 <= vl <= 256 and (vl % 16) == 0:
                return vl
    except (OSError, AttributeError, ValueError):
        return None
    return None


def _probe_procfs_sve_vl() -> Optional[int]:
    """读取 procfs 暴露的 SVE 默认向量长度；文件缺失或取值非法时返回 None。"""
    vl_file = Path("/proc/sys/abi/sve_default_vector_length")
    if not vl_file.is_file():
        return None
    try:
        vl = int(vl_file.read_text(encoding="utf-8").strip())
        if 16 <= vl <= 256 and (vl % 16) == 0:
            return vl
    except (OSError, ValueError):
        return None
    return None


def _cpuinfo_has_sve() -> bool:
    """检查 /proc/cpuinfo 的 Features 里是否列出 sve，作为宿主 SVE 能力的旁证。"""
    cpuinfo = Path("/proc/cpuinfo")
    if not cpuinfo.is_file():
        return False
    txt = cpuinfo.read_text(encoding="utf-8", errors="ignore")
    for m in re.finditer(r"(?m)^Features\s*:\s*(.+)$", txt):
        if "sve" in m.group(1).split():
            return True
    return False


def _state_work_dir(work_dir: Optional[Path], preflight_path: Optional[Path]) -> Optional[Path]:
    """定位任务 WORK_DIR：显式传入优先，否则由 `reports/preflight.json` 的位置反推；都没有返回 None。"""
    if work_dir is not None:
        return work_dir
    if preflight_path is None:
        return None
    try:
        pf_parent = preflight_path.resolve().parent
    except OSError:
        pf_parent = preflight_path.parent
    return pf_parent.parent if pf_parent.name == "reports" else None


def resolve_build_mode(requested: Optional[str], work_dir: Optional[Path], preflight_path: Optional[Path]) -> str:
    """解析构建模式：走 Sonic Native 路线的项目以阶段 3 确认的 dep_sonic_native_mode 为准，其余场景缺省为 SL。

    预检判定了原模式而阶段 3 尚未确认时拒绝构建；`--mode` 与确认结果不一致时拒绝构建，
    不在这里改用另一种模式。
    """
    mode = str(requested or "").upper()
    wd = _state_work_dir(work_dir, preflight_path)
    pf_path = preflight_path or (wd / "reports" / "preflight.json" if wd else None)
    gens = ((load_json_dict(pf_path).get("project") or {}).get("generators") or {}) if pf_path else {}
    info = gens.get("sonic_native_mode")
    if not (gens.get("sonic_native") and isinstance(info, dict)):
        return mode or "SL"
    decisions = (load_json_dict(wd / "reports" / "migration_state.json").get("decisions") or {}) if wd else {}

    def _choice(key: str) -> str:
        raw = decisions.get(key)
        return str((raw.get("choice") if isinstance(raw, dict) else raw) or "").strip().lower()

    route = _choice("dep_generator_route") or _choice("generator_route")
    if route and route != "sonic-native":
        return mode or "SL"
    original = str(info.get("original_mode") or "unknown")
    choice = sonic_mode_choice(decisions)
    problem = sonic_mode_decision_problem(original, choice, sonic_mode_note(decisions, choice))
    if problem:
        raise Asm2ArmError(f"MODE_UNCONFIRMED: {problem}")
    if choice == "per_entry":
        if not mode:
            raise Asm2ArmError(
                "MODE_REQUIRED: dep_sonic_native_mode=per_entry，须显式传 --mode SL|JIT，取该入口在源架构上的模式"
            )
        return mode
    mismatch = sonic_mode_mismatch(choice, mode) if mode else None
    if mismatch:
        raise Asm2ArmError(f"MODE_MISMATCH: {mismatch}")
    return choice.upper()


def _load_state_vl_decision(work_dir: Optional[Path], preflight_path: Optional[Path]) -> Optional[str]:
    """从 WORK_DIR 的 migration_state.json 读出阶段 3 的 env_sve_vl 决策项；读不到返回 None。"""
    wd = _state_work_dir(work_dir, preflight_path)
    if wd is None:
        return None
    st = load_json_dict(wd / "reports" / "migration_state.json")
    decs = st.get("decisions") or {}
    ev = decs.get("env_sve_vl") or {}
    if isinstance(ev, dict) and ev.get("choice"):
        return str(ev["choice"]).strip()
    return None


def detect_host_vl(
    explicit_vl: Optional[int] = None,
    preflight_path: Optional[Path] = None,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """解析宿主 SVE 向量长度（字节）：--vl > preflight.json > migration_state > prctl > procfs。"""
    pf_doc = load_json_dict(preflight_path)
    pf_host = pf_doc.get("host") or {}
    pf_caps = pf_host.get("capabilities") or pf_host.get("isa_caps") or {}

    sve_supported = bool(pf_caps.get("sve")) or _cpuinfo_has_sve()
    live_vl = _probe_live_sve_prctl()
    if live_vl is not None:
        sve_supported = True

    if explicit_vl is not None:
        vl = _validate_vl_bytes(explicit_vl, "--vl")
        return {
            "vl_bytes": vl,
            "vl_bits": vl * 8,
            "vl_source": "cli",
            "sve_supported": True,
        }

    pf_src = str(pf_caps.get("sve_vl_source") or "")
    if pf_src == "user_decision(neon_only)":
        return {
            "vl_bytes": None,
            "vl_bits": None,
            "vl_source": pf_src,
            "sve_supported": False,
        }

    pf_vl = pf_caps.get("sve_vl_bytes")
    if pf_vl is not None:
        vl = _validate_vl_bytes(pf_vl, "preflight")
        pf_src = pf_src or "preflight"
        return {
            "vl_bytes": vl,
            "vl_bits": vl * 8,
            "vl_source": f"preflight({pf_src})" if pf_src != "preflight" else "preflight",
            "sve_supported": True,
        }

    st_choice = _load_state_vl_decision(work_dir, preflight_path)
    if st_choice:
        st_vl, neon_only = parse_sve_vl_choice(st_choice)
        if neon_only:
            return {
                "vl_bytes": None,
                "vl_bits": None,
                "vl_source": "state_decision(neon_only)",
                "sve_supported": False,
            }
        if st_vl is not None:
            return {
                "vl_bytes": st_vl,
                "vl_bits": st_vl * 8,
                "vl_source": "state_decision",
                "sve_supported": True,
            }

    if live_vl is not None:
        return {
            "vl_bytes": live_vl,
            "vl_bits": live_vl * 8,
            "vl_source": "prctl",
            "sve_supported": True,
        }

    proc_vl = _probe_procfs_sve_vl()
    if proc_vl is not None:
        # procfs 能读到合法默认向量长度本身就说明宿主支持 SVE。
        return {
            "vl_bytes": proc_vl,
            "vl_bits": proc_vl * 8,
            "vl_source": "procfs",
            "sve_supported": True,
        }

    return {
        "vl_bytes": None,
        "vl_bits": None,
        "vl_source": "unknown",
        "sve_supported": sve_supported,
    }


def _pick_exe(candidates: List[str]) -> Optional[str]:
    """按候选顺序返回首个可执行文件的绝对路径；带 `/` 的按路径校验，裸名经 PATH 查找。"""
    return pick_executable(candidates, which=shutil.which, resolve=True)


def _git_head(repo: Path) -> str:
    """返回克隆源码树的 HEAD 提交号；目录缺失或 git 不可用时返回空串。"""
    if not repo.is_dir():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _pick_file(candidates: List[str]) -> Optional[str]:
    """按候选顺序返回首个存在的文件路径（绝对路径），都不存在时返回 None。"""
    for cand in candidates:
        if not cand:
            continue
        p = Path(cand)
        if p.is_file():
            return str(p.resolve())
    return None


def _load_sonic_loader_source() -> Dict[str, str]:
    """读取 tool-sources.json 的 `unofficial_go_deps.sonic_loader`；缺失时回退既有默认常量。"""
    raw = load_tool_sources().get("unofficial_go_deps")
    src = raw.get("sonic_loader") if isinstance(raw, dict) else None
    src = src if isinstance(src, dict) else {}

    def text(key: str, default: str = "") -> str:
        value = src.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else default

    return {
        "upstream_module": text("upstream_module"),
        "repo": text("repo", ASM2ARM_REPO_DEFAULT),
        "branch": text("branch", ASM2ARM_BRANCH_DEFAULT),
        "pinned_ref": text("pinned_ref"),
        "subpath": text("subpath", ASM2ARM_LOADER_SUBPATH),
        "remote_replace_module": text("remote_replace_module"),
        "remote_replace_version": text("remote_replace_version"),
    }


# `arm64` 作为生效标签出现（前面不是 `!` 也不是单词字符），`!arm64` 不算 arm64 证据。
_ARM64_TAG_RE = re.compile(r"(?<![!\w])arm64\b")


def _inspect_loader_dir(loader_dir: Path) -> Dict[str, Any]:
    """只读核对 loader 目录：是否存在、是否含 go.mod、是否含 arm64 证据文件。

    arm64 证据 = 文件名含 `_arm64.` 或头部构建约束行含生效的 `arm64` 标签的非测试 `.go` 文件。
    """
    exists = loader_dir.is_dir()
    arm64_files: List[str] = []
    if exists:
        for path in sorted(loader_dir.rglob("*.go")):
            if path.name.endswith("_test.go"):
                continue
            if "_arm64." in path.name:
                arm64_files.append(path.relative_to(loader_dir).as_posix())
                continue
            try:
                head = path.read_text(encoding="utf-8", errors="replace")[:65536]
            except OSError:
                continue
            _head_lines, tag_lines = scan_header_comments(head)
            if any(_ARM64_TAG_RE.search(line) for line in tag_lines):
                arm64_files.append(path.relative_to(loader_dir).as_posix())
    return {
        "exists": exists,
        "has_gomod": exists and (loader_dir / "go.mod").is_file(),
        "has_arm64": bool(arm64_files),
        "arm64_files": arm64_files,
    }


def probe_custom_clang(clang_path: Optional[str]) -> Tuple[bool, str, str]:
    """验证 clang 存在且支持 `-mllvm=--go-frame`（拒绝未定制的原生 LLVM）。"""
    if not clang_path:
        return False, "", ""
    ver = ""
    try:
        vp = subprocess.run(
            [clang_path, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
            check=False,
        )
        if vp.stdout.strip():
            ver = vp.stdout.strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        proc = subprocess.run(
            [clang_path, "--target=aarch64-linux-gnu", "-mllvm=--go-frame", "-S", "-x", "c", "-", "-o", os.devnull],
            input="int _kp_go_frame_probe(void) { return 0; }\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
            check=False,
        )
        out_l = (proc.stdout or "").lower()
        ok = (proc.returncode == 0) and ("unknown command line argument" not in out_l)
        return ok, ver, (proc.stdout or "").strip()[-400:]
    except (OSError, subprocess.SubprocessError) as exc:
        return False, ver, str(exc)


def _clang_candidates_under(root: Path, maxdepth: int = 6) -> List[str]:
    """`bin/clang` paths under `root`; scripts/build_tool.sh 决定 LLVM 落在哪里，这里只负责找。"""
    out: List[str] = []
    if not root.is_dir():
        return out
    for current, dirs, files in os.walk(root):
        cur = Path(current)
        if len(cur.relative_to(root).parts) >= maxdepth:
            dirs[:] = []
            continue
        if cur.name == "bin" and "clang" in files:
            out.append(str(cur / "clang"))
    return out


def _clang_candidate_paths(
    explicit_clang: Optional[str],
    tc_cache: Dict[str, Any],
    manifest: Dict[str, Any],
    work_dir: Optional[Path],
) -> List[str]:
    """按优先级组装 custom clang 候选：显式指定、工具链缓存、登记表、环境变量与约定安装位置。"""
    clang_cands: List[str] = []
    if explicit_clang:
        ep = Path(explicit_clang)
        clang_cands.append(str(ep / "bin" / "clang") if ep.is_dir() else explicit_clang)
    if tc_cache.get("custom_clang"):
        clang_cands.append(str(tc_cache["custom_clang"]))
    val = manifest.get("custom_llvm_clang")
    if isinstance(val, str) and val:
        vp = Path(val)
        clang_cands.append(str(vp / "bin" / "clang") if vp.is_dir() else val)
    if os.environ.get("CUSTOM_LLVM_DIR"):
        clang_cands.append(str(Path(os.environ["CUSTOM_LLVM_DIR"]) / "bin" / "clang"))
    if work_dir:
        clang_cands.append(str(work_dir / "build" / "custom-llvm-install" / "bin" / "clang"))
    for p in (
        "/opt/kunpeng-migration/tools/custom-llvm-install/bin/clang",
        "/opt/kunpeng-migration/custom-llvm-install/bin/clang",
        "/opt/kunpeng-migration/custom-llvm/bin/clang",
    ):
        clang_cands.append(p)
    clang_cands.extend(_clang_candidates_under(TOOLS_ROOT_DEFAULT))
    clang_cands.append("clang")
    return clang_cands


def _asm2arm_tool_candidates(
    explicit_tool: Optional[str],
    tc_cache: Dict[str, Any],
    manifest: Dict[str, Any],
    work_dir: Optional[Path],
) -> List[str]:
    """按优先级组装 asm2arm_tool 候选路径，末尾附带 PATH 上的裸名兜底。"""
    tool_cands: List[str] = []
    if explicit_tool:
        tool_cands.append(explicit_tool)
    if tc_cache.get("asm2arm_tool"):
        tool_cands.append(str(tc_cache["asm2arm_tool"]))
    val = manifest.get("asm2arm_tool")
    if isinstance(val, str) and val:
        vp = Path(val)
        tool_cands.append(str(vp / "asm2arm_tool") if vp.is_dir() else val)
    if os.environ.get("ASM2ARM_TOOL"):
        tool_cands.append(os.environ["ASM2ARM_TOOL"])
    if work_dir:
        tool_cands.append(str(work_dir / "build" / "asm2arm_tool" / "asm2arm_tool"))
    for p in (
        "/opt/kunpeng-migration/tools/asm2arm_tool/asm2arm_tool",
        "/opt/kunpeng-migration/asm2arm_tool/asm2arm_tool",
        "/opt/kunpeng-migration/bin/asm2arm_tool",
    ):
        tool_cands.append(p)
    tool_cands.append("asm2arm_tool")
    return tool_cands


def _link_ld_candidates(
    explicit_link_ld: Optional[str],
    tc_cache: Dict[str, Any],
    manifest: Dict[str, Any],
    work_dir: Optional[Path],
    asm2arm_tool: Optional[str],
) -> List[str]:
    """按优先级组装 link.ld 候选：显式指定、缓存、登记表、环境变量与工具同目录约定位置。"""
    link_cands: List[str] = []
    if explicit_link_ld:
        link_cands.append(explicit_link_ld)
    if tc_cache.get("link_ld"):
        link_cands.append(str(tc_cache["link_ld"]))
    val = manifest.get("asm2arm_link_ld")
    if isinstance(val, str) and val:
        link_cands.append(val)
    if os.environ.get("ASM2ARM_LINK_LD"):
        link_cands.append(os.environ["ASM2ARM_LINK_LD"])
    if work_dir:
        link_cands.append(str(work_dir / "downloads" / "asm2arm-repo" / "tools" / "asm2arm_tool" / "scripts" / "link.ld"))
    if asm2arm_tool:
        tp = Path(asm2arm_tool).resolve().parent
        link_cands.extend([
            str(tp / "link.ld"),
            str(tp / "scripts" / "link.ld"),
            str(tp.parent / "scripts" / "link.ld"),
        ])
    link_cands.extend([
        "/opt/kunpeng-migration/tools/asm2arm_tool/tools/asm2arm_tool/scripts/link.ld",
        "/opt/kunpeng-migration/asm2arm_tool/scripts/link.ld",
        "/opt/kunpeng-migration/scripts/link.ld",
    ])
    return link_cands


def _probe_clang_candidates(clang_cands: List[str]) -> Dict[str, Any]:
    """逐个探测 clang 候选，优先返回支持 `--go-frame` 的那一个；全部不支持时退回首个可用者。"""
    first_clang: Optional[str] = None
    first_ver = ""
    custom_clang: Optional[str] = None
    supports_go_frame = False
    clang_ver = ""
    probe_detail = ""
    seen_clangs = set()
    for cand in clang_cands:
        exe = _pick_exe([cand])
        if not exe or exe in seen_clangs:
            continue
        seen_clangs.add(exe)
        ok, ver, det = probe_custom_clang(exe)
        if first_clang is None:
            first_clang, first_ver = exe, ver
            probe_detail = det
        if ok:
            custom_clang = exe
            clang_ver = ver
            supports_go_frame = True
            probe_detail = ""
            break
    if custom_clang is None and first_clang is not None:
        custom_clang = first_clang
        clang_ver = first_ver
    return {
        "custom_clang": custom_clang,
        "custom_clang_version": clang_ver,
        "supports_go_frame": supports_go_frame,
        "go_frame_probe_detail": probe_detail,
    }


def resolve_toolchain(
    work_dir: Optional[Path] = None,
    manifest_path: Path = MANIFEST_DEFAULT,
    explicit_clang: Optional[str] = None,
    explicit_tool: Optional[str] = None,
    explicit_link_ld: Optional[str] = None,
) -> Dict[str, Any]:
    """发现自定义 Clang（--go-frame）、asm2arm_tool、link.ld 与 cmake，返回就绪状态与缺失项。"""
    tc_cache_path = (work_dir / "build" / "asm2arm_toolchain.json") if work_dir else None
    tc_cache = load_json_dict(tc_cache_path)
    manifest = load_json_dict(manifest_path)

    clang_cands = _clang_candidate_paths(explicit_clang, tc_cache, manifest, work_dir)
    probe = _probe_clang_candidates(clang_cands)
    custom_clang = probe["custom_clang"]
    supports_go_frame = probe["supports_go_frame"]

    asm2arm_tool = _pick_exe(_asm2arm_tool_candidates(explicit_tool, tc_cache, manifest, work_dir))
    link_ld = _pick_file(_link_ld_candidates(explicit_link_ld, tc_cache, manifest, work_dir, asm2arm_tool))

    cmake_bin = _pick_exe(["cmake"])
    missing: List[str] = []
    if not custom_clang:
        missing.append("custom_llvm_clang")
    elif not supports_go_frame:
        missing.append("custom_clang_missing_go_frame")
    if not asm2arm_tool:
        missing.append("asm2arm_tool")
    if not link_ld:
        missing.append("link_ld")

    # loader 只读核对：只补充字段，不参与 ready / missing，缺 loader/ 不使纯 SL 模式校验失败。
    loader_value = tc_cache.get("sonic_loader_dir") or manifest.get("sonic_loader_dir") or ""
    loader_dir = loader_value.strip() if isinstance(loader_value, str) else ""
    loader_info = _inspect_loader_dir(Path(loader_dir)) if loader_dir else {
        "exists": False, "has_gomod": False, "has_arm64": False, "arm64_files": [],
    }

    return {
        "ready": len(missing) == 0,
        "missing": missing,
        "custom_clang": custom_clang,
        "custom_clang_version": probe["custom_clang_version"],
        "supports_go_frame": supports_go_frame,
        "go_frame_probe_detail": probe["go_frame_probe_detail"],
        "asm2arm_tool": asm2arm_tool,
        "link_ld": link_ld,
        "cmake": cmake_bin,
        "sonic_loader_dir": loader_dir,
        "sonic_loader_ready": bool(loader_info["has_gomod"] and loader_info["has_arm64"]),
        "asm2arm_pinned": bool(tc_cache.get("asm2arm_pinned")),
        "toolchain_cache": str(tc_cache_path) if (tc_cache_path and tc_cache_path.is_file()) else None,
        "setup_hint": (
            "Run `asm2arm_build.py setup --work-dir <WORK_DIR>` once per machine: it clones "
            f"{ASM2ARM_REPO_DEFAULT} into /opt/kunpeng-migration/tools/asm2arm_tool and runs "
            "scripts/build_tool.sh, which installs asm2arm_tool's dependencies and LLVM. "
            "This driver never builds LLVM itself."
        ),
    }


def _run_checked(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 3600) -> str:
    """在独立进程组里执行命令并合并 stderr；超时先杀整组再抛 Asm2ArmError，避免孙进程挂死管道。"""
    rc, out, _err, timed_out = run_process_group(cmd, cwd=cwd, timeout=timeout)
    if timed_out:
        raise Asm2ArmError(f"Command timed out after {timeout}s: {' '.join(cmd)}")
    if rc != 0:
        raise Asm2ArmError(f"Command failed ({rc}): {' '.join(cmd)}\n{(out or '').strip()[-1500:]}")
    return out or ""


_REGISTRY_WRITE_ERRORS: Tuple[type, ...] = (OSError, ValueError, RegistryError)


def _register_toolchain(manifest_path: Path, cache_doc: Dict[str, Any]) -> Dict[str, Any]:
    """把工具链合并进机器级登记表并原子落盘（先备份）；其余键保持不动。"""
    manifest = load_json_dict(manifest_path)
    before = json.dumps(manifest, sort_keys=True, ensure_ascii=False)
    # cmd_setup 写的是 custom_clang / link_ld；登记表键名为 custom_llvm_clang / asm2arm_link_ld。
    cache_keys = {"custom_llvm_clang": "custom_clang", "asm2arm_link_ld": "link_ld"}
    for key in (
        "custom_llvm_clang", "asm2arm_tool", "asm2arm_link_ld", "asm2arm_repo", "asm2arm_branch", "asm2arm_commit",
    ):
        value = cache_doc.get(cache_keys.get(key, key))
        if value:
            manifest[key] = value
    loader_dir = cache_doc.get("sonic_loader_dir")
    if isinstance(loader_dir, str) and loader_dir and Path(loader_dir).is_dir():
        if _inspect_loader_dir(Path(loader_dir))["has_gomod"]:
            manifest["sonic_loader_dir"] = loader_dir
    manifest.setdefault("schema_version", 1)
    try:
        save_manifest(manifest_path, manifest)
    except _REGISTRY_WRITE_ERRORS as exc:
        return {"registered": False, "manifest": str(manifest_path), "reason": str(exc)}
    return {
        "registered": True,
        "manifest": str(manifest_path),
        "changed": before != json.dumps(manifest, sort_keys=True, ensure_ascii=False),
    }


def _find_tool_binary(root: Path, name: str = "asm2arm_tool", maxdepth: int = 6) -> Optional[Path]:
    """First executable named `name` under `root`; build_tool.sh 决定它落在哪里。"""
    if not root.is_dir():
        return None
    for path in sorted(root.rglob(name)):
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        if len(path.relative_to(root).parts) <= maxdepth:
            return path
    return None


def cmd_setup(args: argparse.Namespace) -> int:
    """安装 asm2arm_tool 到统一工具目录并写入工具链缓存；可选登记到机器级 manifest。"""
    work_dir = args.work_dir.resolve()
    manifest = load_json_dict(args.manifest)
    # 统一工具目录：/opt/kunpeng-migration/tools；--prefix 是旧参数，保留兼容。
    tools_root = (args.tools_root or args.prefix or TOOLS_ROOT_DEFAULT).resolve()
    loader_source = _load_sonic_loader_source()
    repo_url = args.asm2arm_repo or str(manifest.get("asm2arm_repo") or "") or loader_source["repo"]
    repo_branch = args.asm2arm_branch or str(manifest.get("asm2arm_branch") or "") or loader_source["branch"]
    pinned_ref = (getattr(args, "asm2arm_ref", "") or "").strip() or loader_source["pinned_ref"]

    builds = work_dir / "build"
    tool_dir = tools_root / "asm2arm_tool"
    tool_src = tool_dir / ASM2ARM_TOOL_SUBPATH
    loader_src = tool_dir / ASM2ARM_LOADER_SUBPATH
    source_link_ld = tool_src / "scripts" / "link.ld"
    build_script = tool_src / BUILD_TOOL_SCRIPT
    warnings: List[str] = []

    git_bin = _pick_exe(["git"])
    if not git_bin:
        raise Asm2ArmError("`git` is required for setup")

    # 1) 取源码：稀疏克隆到统一工具目录，一台机器一次、后续任务复用。
    if args.force and tool_dir.is_dir():
        shutil.rmtree(tool_dir)
    if not tool_src.is_dir():
        tools_root.mkdir(parents=True, exist_ok=True)
        _run_checked([
            git_bin, "clone", "--depth=1", "--branch", repo_branch,
            "--filter=blob:none", "--sparse", repo_url, str(tool_dir),
        ])
        _run_checked([
            git_bin, "-C", str(tool_dir), "sparse-checkout", "set",
            ASM2ARM_TOOL_SUBPATH, ASM2ARM_LOADER_SUBPATH,
        ])
        if pinned_ref:
            _run_checked([git_bin, "-C", str(tool_dir), "fetch", "--depth=1", "origin", pinned_ref])
            _run_checked([git_bin, "-C", str(tool_dir), "checkout", "--detach", "FETCH_HEAD"])
    elif (tool_dir / ".git").exists() and not loader_src.is_dir():
        # 旧克隆只检出了 tools/asm2arm_tool：补检 loader/，失败仅告警，不阻断纯 SL 模式。
        try:
            _run_checked([git_bin, "-C", str(tool_dir), "sparse-checkout", "add", ASM2ARM_LOADER_SUBPATH])
        except Asm2ArmError as exc:
            warnings.append(f"sparse-checkout add {ASM2ARM_LOADER_SUBPATH} failed: {exc}")
            sys.stderr.write(f"asm2arm_build: WARNING: {warnings[-1]}\n")
    if not tool_src.is_dir():
        raise Asm2ArmError(f"Expected {ASM2ARM_TOOL_SUBPATH} under {tool_dir} after cloning {repo_url}")
    if not source_link_ld.is_file():
        raise Asm2ArmError(f"Expected scripts/link.ld under {tool_src}")

    # 2) 装依赖与 LLVM：只执行 build_tool.sh。严禁读取或解析该脚本的内容，
    #    也不得由本驱动自行构建 LLVM 或拼装等价安装命令。
    script_ran = False
    if not args.skip_build_tool_script:
        if not build_script.is_file():
            raise Asm2ArmError(
                f"Missing {build_script}; pass --skip-build-tool-script when its dependencies are already installed"
            )
        _run_checked(["bash", str(build_script)], cwd=tool_src, timeout=args.script_timeout)
        script_ran = True

    # 3) 定位 asm2arm_tool；找不到就报错，不自行构建。
    tool_bin = _find_tool_binary(tool_src)
    if tool_bin is None:
        raise Asm2ArmError(
            f"scripts/build_tool.sh 之后仍未在 {tool_src} 下找到可执行的 asm2arm_tool；"
            "本驱动不自行构建该工具，请检查脚本输出后重试（--force 可重新克隆）"
        )

    # 4) 校验：跑真实命令，不只看文件存在。
    _run_checked([str(tool_bin), "--help"], timeout=30)

    # 5) 记录 build_tool.sh 装出来的 --go-frame clang（只发现，不安装）。
    custom_clang: Optional[str] = None
    clang_ver = ""
    for cand in [*_clang_candidates_under(tools_root), "clang"]:
        exe = cand if os.path.isabs(cand) else shutil.which(cand)
        if not exe:
            continue
        ok, ver, _ = probe_custom_clang(exe)
        if ok:
            custom_clang, clang_ver = exe, ver
            break

    loader_info = _inspect_loader_dir(loader_src)
    cache_doc = {
        "custom_clang": custom_clang,
        "custom_clang_version": clang_ver,
        "asm2arm_tool": str(tool_bin.resolve()),
        "link_ld": str(source_link_ld.resolve()),
        "asm2arm_repo": repo_url,
        "asm2arm_branch": repo_branch,
        "asm2arm_commit": _git_head(tool_dir),
        "build_tool_script": str(build_script),
        "build_tool_script_ran": script_ran,
        "sonic_loader_dir": str(loader_src.resolve()) if loader_info["exists"] else "",
        "sonic_loader_has_arm64": loader_info["has_arm64"],
        "asm2arm_pinned": bool(pinned_ref),
        "asm2arm_pinned_ref": pinned_ref,
    }
    cache_text = json.dumps(cache_doc, ensure_ascii=False, indent=2) + "\n"
    cache_path = builds / "asm2arm_toolchain.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(cache_text, encoding="utf-8")

    result: Dict[str, Any] = {
        "status": "ok",
        "tools_root": str(tools_root),
        "toolchain_cache": str(cache_path),
        **cache_doc,
    }
    if warnings:
        result["warnings"] = warnings
    if not args.no_register:
        result["registration"] = _register_toolchain(args.manifest, cache_doc)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


def _extract_c_return_type(fn_qual_type: str) -> str:
    """从 Clang AST 的函数 qualType 中剥出返回类型（截掉最外层参数括号之前的部分）。"""
    s = (fn_qual_type or "").strip()
    end = s.rfind(")")
    if end < 0:
        return ""
    depth = 0
    for idx in range(end, -1, -1):
        ch = s[idx]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                return s[:idx].strip()
    return ""


def _classify_c_type(qual_type: str, desugared: str = "") -> Dict[str, Any]:
    """按 Go ABI0 跳板的槽位与寄存器类别给 C 参数/返回类型分类（ptr/int/float32/float64/struct/void）。"""
    raw = (desugared or qual_type or "").strip()
    low = " ".join(re.sub(r"\b(?:const|volatile|restrict|__restrict__|__restrict|_Atomic)\b", "", raw).split())
    if "*" in low or "[" in low:
        return {"kind": "ptr", "float": False}
    if low == "void":
        return {"kind": "void", "float": False}
    if re.search(r"\b(?:struct|union|__SV\w*|sv[a-z0-9_]+|float\d+x\d+_t|u?int\d+x\d+_t)\b", low):
        return {"kind": "struct", "float": False}
    if "double" in low and "long double" not in low:
        return {"kind": "float64", "float": True}
    if "float" in low:
        return {"kind": "float32", "float": True}
    return {"kind": "int", "float": False}


def _inspect_c_entry_ast(
    c_path: Path,
    clang_path: str,
    extra_cflags: List[str],
    c_func: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """用 clang -ast-dump 提取 C 入口函数的签名（参数与返回类型的原始/去糖形式）。

    只认源文件里定义的非 static 函数；指定 c_func 时按名匹配，找不到或 clang 失败返回 None。
    AST 由 clang_ast 通过管道按顶层声明消费到 EOF，编译失败时丢弃解析结果。
    """
    cmd = [
        clang_path, "--target=aarch64-linux-gnu", "-ffreestanding", "-fsyntax-only",
        "-Xclang", "-ast-dump=json", *extra_cflags, str(c_path),
    ]
    try:
        with clang_ast.captured_ast_dump(cmd, subprocess.run, timeout=60) as stream:
            target_res = c_path.resolve()
            cur_file: Optional[str] = None
            defs: List[Dict[str, Any]] = []
            for node in stream:
                loc = node.get("loc") or {}
                if "file" in loc:
                    cur_file = loc["file"]
                elif isinstance(loc.get("expansionLoc"), dict) and "file" in loc["expansionLoc"]:
                    cur_file = loc["expansionLoc"]["file"]
                if node.get("kind") != "FunctionDecl":
                    continue
                if not any(ch.get("kind") == "CompoundStmt" for ch in (node.get("inner") or [])):
                    continue
                if cur_file:
                    try:
                        if Path(cur_file).resolve() != target_res:
                            continue
                    except OSError:
                        continue
                if node.get("storageClass") == "static" or not node.get("name"):
                    continue
                tinfo = node.get("type") or {}
                ret_q = _extract_c_return_type(str(tinfo.get("qualType") or ""))
                ret_d = _extract_c_return_type(str(tinfo.get("desugaredQualType") or ""))
                params = []
                for ch in (node.get("inner") or []):
                    if ch.get("kind") == "ParmVarDecl":
                        pt = ch.get("type") or {}
                        params.append({
                            "name": str(ch.get("name") or ""),
                            "type": str(pt.get("qualType") or ""),
                            "desugared": str(pt.get("desugaredQualType") or ""),
                        })
                defs.append({
                    "name": str(node["name"]),
                    "return_type": ret_q,
                    "return_desugared": ret_d,
                    "params": params,
                })
            if c_func:
                for d in defs:
                    if d["name"] == c_func:
                        return d
                return None
            if len(defs) == 1:
                return defs[0]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _validate_c_entry_ast(c_ast: Optional[Dict[str, Any]], kernel: Dict[str, Any]) -> Optional[str]:
    """编译前校验 C 入口签名与 Go ABI0 内核声明一致；签名不匹配直接抛错。

    没有 AST 可查时返回不能执行校验的原因字符串，通过时返回 None。
    """
    if not c_ast:
        return (
            "clang AST probe returned no entry (clang failed, --c-func not found, "
            "or the file defines several functions); the C/Go ABI gate did not run"
        )
    c_params = c_ast.get("params") or []
    k_params = kernel.get("params") or []
    if len(c_params) != len(k_params):
        raise Asm2ArmError(
            f"C_SIG_ARITY_MISMATCH: C function {c_ast['name']}() takes {len(c_params)} parameter(s), "
            f"but derived Go kernel `{kernel['sig']}` expects {len(k_params)} slot(s)"
        )
    for idx, (cp, kp) in enumerate(zip(c_params, k_params), start=1):
        ck = _classify_c_type(cp.get("type", ""), cp.get("desugared", ""))
        if ck["kind"] == "struct":
            raise Asm2ArmError(
                f"C_SIG_STRUCT_VALUE: C parameter #{idx} ({cp.get('type')}) passes struct/vector by value; "
                "pass a pointer or scalars instead"
            )
        if ck["float"] != bool(kp.get("float")):
            c_cls = "FP/SIMD (d0..d7)" if ck["float"] else "GPR (x0..x7)"
            g_cls = "FP" if kp.get("float") else "GPR"
            raise Asm2ArmError(
                f"C_SIG_REGCLASS_MISMATCH: C parameter #{idx} ({cp.get('type')}) uses {c_cls}, "
                f"but Go slot `{kp['name']} {kp['type']}` expects {g_cls}"
            )
        if kp.get("float") and kp.get("type") == "float64" and ck["kind"] == "float32":
            raise Asm2ArmError(
                f"C_SIG_FLOAT_WIDTH: C parameter #{idx} is `float` (32-bit), "
                f"but Go slot `{kp['name']}` is `float64`"
            )
        if kp.get("float") and kp.get("type") == "float32" and ck["kind"] == "float64":
            raise Asm2ArmError(
                f"C_SIG_FLOAT_WIDTH: C parameter #{idx} is `double` (64-bit), "
                f"but Go slot `{kp['name']}` is `float32`"
            )
    rk = _classify_c_type(c_ast.get("return_type", ""), c_ast.get("return_desugared", ""))
    k_res = kernel.get("result")
    if rk["kind"] == "struct":
        raise Asm2ArmError(
            f"C_SIG_STRUCT_VALUE: C return type `{c_ast.get('return_type')}` returns struct/vector by value"
        )
    if k_res is None and rk["kind"] != "void":
        raise Asm2ArmError(
            f"C_SIG_RETURN_MISMATCH: C function {c_ast['name']}() returns `{c_ast.get('return_type')}`, "
            "but Go signature has no return value"
        )
    if k_res is not None and rk["kind"] == "void":
        raise Asm2ArmError(
            f"C_SIG_RETURN_MISMATCH: C function {c_ast['name']}() returns `void`, "
            f"but Go signature expects `{k_res['type']}`"
        )
    if k_res is not None and rk["float"] != bool(k_res.get("float")):
        raise Asm2ArmError(
            f"C_SIG_RETURN_MISMATCH: C return type `{c_ast.get('return_type')}` register class "
            f"mismatches Go result `{k_res['type']}`"
        )
    return None


def _validate_clang_asm(
    asm_path: Path,
    stack_usage: List[Dict[str, Any]],
    allow_large_stack: bool = False,
) -> None:
    """在调用 asm2arm_tool 前拦截外部 libc/运行时调用与超限栈帧。"""
    txt = asm_path.read_text(encoding="utf-8", errors="ignore")
    defined: set = set()
    for line in txt.splitlines():
        m_lbl = re.match(r"^\s*([A-Za-z_.$][A-Za-z0-9_.$]*):", line)
        if m_lbl:
            defined.add(m_lbl.group(1))
    ext_calls: set = set()
    for line in txt.splitlines():
        stripped = line.split("//", 1)[0].strip()
        if not stripped:
            continue
        m_call = re.match(r"^(?:bl|b)\s+([A-Za-z_.$][A-Za-z0-9_.$]*)(?:\s|$)", stripped)
        if not m_call:
            continue
        sym = m_call.group(1)
        if sym.startswith(".L") or sym in defined:
            continue
        ext_calls.add(sym)
    if ext_calls:
        raise Asm2ArmError(
            f"C_EXTERNAL_CALL: Custom Clang emitted undefined external call(s) {sorted(ext_calls)}; "
            "replace memcpy/memset/builtin loops with kp_memcpy_inline / kp_memset_inline from atoms/primitives/mem_ops.h"
        )
    max_stack = max((int(row.get("stack_bytes", 0)) for row in stack_usage), default=0)
    if max_stack > 700 and not allow_large_stack:
        raise Asm2ArmError(
            f"C_STACK_OVERFLOW: stack frame {max_stack}B exceeds safe Go NOSPLIT budget (700B); "
            "reduce local arrays/spills or hoist scratch storage to caller (or pass --allow-large-stack)"
        )


def _parse_stack_usage(su_path: Path) -> List[Dict[str, Any]]:
    """解析 Clang -fstack-usage 生成的 .su 文件为函数栈用量列表；文件缺失返回空列表。"""
    if not su_path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    for line in su_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.strip().split("\t")
        if len(parts) >= 3:
            fn = parts[0].split(":")[-1]
            try:
                sz = int(parts[1])
            except ValueError:
                sz = 0
            rows.append({"function": fn, "stack_bytes": sz, "qualifier": parts[2]})
    return rows


# ---------------------------------------------------------------------------
# SL 模式的 Go 胶水
# ---------------------------------------------------------------------------
# `asm2arm_tool --mode SL` 以 goproto 文件里名为 `__<c_func>` 的无函数体声明为蓝本生成
# Go 可调用的跳板。跳板把每个实参从调用方栈帧（汇编实现的函数走基于栈的 ABI0）搬进
# C 寄存器 x0..x7 / d0..d7，并把首个返回值写回。它把每个槽位都当 8 字节处理，所以下面
# 推导的内核声明保持一个参数一个 8 字节槽：切片与字符串变成 (unsafe.Pointer, int)，
# 窄整型升位为 int64，由 Go 包装器负责收窄。

_SIG_SCALARS: Dict[str, Tuple[int, bool]] = {
    "int": (8, False), "uint": (8, False), "uintptr": (8, False),
    "int64": (8, False), "uint64": (8, False),
    "int32": (4, False), "uint32": (4, False), "rune": (4, False),
    "int16": (2, False), "uint16": (2, False),
    "int8": (1, False), "uint8": (1, False), "byte": (1, False), "bool": (1, False),
    "float32": (4, True), "float64": (8, True),
}
_SIG_IDENT = r"[A-Za-z_]\w*"
_KERNEL_RESULT = "r0"
_MAX_REG_ARGS = 8
_SIG_TYPE_HINT = (
    "use slices, strings, pointers or the scalars "
    "int/uint/uintptr/intN/uintN/byte/rune/bool/float32/float64"
)


def _split_sig_list(text: str) -> List[str]:
    """按不在方括号/圆括号嵌套内的逗号切分参数列表。"""
    items: List[str] = []
    depth = 0
    cur: List[str] = []
    for ch in text:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    items.append("".join(cur))
    return [item.strip() for item in items if item.strip()]


def _parse_sig_list(text: str, what: str, sig_src: str) -> List[Tuple[str, str]]:
    """解析 `a, b int, c string` 形式的列表：排在带类型项前面的名字共享其类型。"""
    pairs: List[Tuple[str, str]] = []
    pending: List[str] = []
    unnamed = (
        f"SIG_UNNAMED: every {what} in the Go signature needs a name and a type "
        f"(write `(r int64)` for a single unnamed result) in {sig_src!r}"
    )
    for item in _split_sig_list(text):
        parts = item.split()
        if not all(re.fullmatch(_SIG_IDENT, part) for part in parts[:-1]):
            raise Asm2ArmError(f"{unnamed}; got {item!r}")
        if len(parts) == 1:
            if not re.fullmatch(_SIG_IDENT, parts[0]):
                raise Asm2ArmError(f"{unnamed}; got {item!r}")
            pending.append(parts[0])
            continue
        for name in pending + parts[:-1]:
            pairs.append((name, parts[-1]))
        pending = []
    if pending:
        raise Asm2ArmError(f"{unnamed}; {', '.join(pending)} has no type")
    return pairs


def _parse_results(text: str, sig_src: str) -> List[Tuple[str, str]]:
    """解析签名的结果段；单个匿名结果与带括号列表都支持，语法非法时报错。"""
    text = text.strip()
    if not text:
        return []
    if text.startswith("("):
        if not text.endswith(")"):
            raise Asm2ArmError(f"SIG_SYNTAX: cannot parse results in {sig_src!r}")
        return _parse_sig_list(text[1:-1], "result", sig_src)
    if not re.fullmatch(r"[\w.\[\]\*]+", text):
        raise Asm2ArmError(f"SIG_SYNTAX: cannot parse results in {sig_src!r}")
    return [("", text)]


def _parse_go_sig(sig: str) -> Dict[str, Any]:
    """解析公开 Go 签名 `func Name(args) results`；允许多结果以外的写法，跳板只能返回一个值。"""
    src = " ".join(sig.split())
    head = re.match(rf"^func\s+({_SIG_IDENT})\s*\(", src)
    if not head:
        raise Asm2ArmError(f"SIG_SYNTAX: expected `func Name(args) results`, got {sig!r}")
    depth, close = 1, None
    for idx in range(head.end(), len(src)):
        if src[idx] == "(":
            depth += 1
        elif src[idx] == ")":
            depth -= 1
            if depth == 0:
                close = idx
                break
    if close is None:
        raise Asm2ArmError(f"SIG_SYNTAX: unbalanced parentheses in {sig!r}")
    params = _parse_sig_list(src[head.end():close], "parameter", sig)
    results = _parse_results(src[close + 1:], sig)
    if len(results) > 1:
        raise Asm2ArmError(
            f"SIG_MULTI_RESULT: {len(results)} results in {sig!r}; the trampoline returns one value, "
            "so merge them in the Go wrapper or take the needs-wrapper route"
        )
    return {"name": head.group(1), "params": params, "results": results}


def _type_info(typ: str, where: str) -> Dict[str, Any]:
    """按类型如何跨越跳板分类（指针/切片/字符串/标量），无法跨越时报 SIG_UNSUPPORTED_TYPE。"""
    if typ.startswith("*") or typ == "unsafe.Pointer":
        return {"kind": "ptr", "size": 8, "float": False, "unsafe": typ == "unsafe.Pointer"}
    if typ.startswith("[]"):
        return {"kind": "slice", "size": 0, "float": False, "unsafe": True}
    if typ == "string":
        return {"kind": "string", "size": 0, "float": False, "unsafe": True}
    if typ in _SIG_SCALARS:
        size, is_float = _SIG_SCALARS[typ]
        return {"kind": "scalar", "size": size, "float": is_float, "unsafe": False}
    raise Asm2ArmError(f"SIG_UNSUPPORTED_TYPE: {typ!r} at {where} cannot cross the trampoline; {_SIG_TYPE_HINT}")


def _expand_kernel_params(
    sig: Dict[str, Any],
    symbol: str,
    direct: bool,
) -> Tuple[List[Dict[str, Any]], List[str], List[str], List[str], bool]:
    """把公开签名参数逐个展开为内核的 8 字节槽位参数。

    切片/字符串拆成 (指针, 长度) 两个槽，bool/窄整型升位为 int64，float32 必须是最后一个参数；
    返回 (参数表, 取值来源, 调用实参, 包装器前奏语句, 是否需要 unsafe)。
    """
    params: List[Dict[str, Any]] = []
    sources: List[str] = []
    args: List[str] = []
    prelude: List[str] = []
    needs_unsafe = False
    int_regs = float_regs = 0

    def _add(name: str, ktype: str, arg: str, is_float: bool, source: str, where: str) -> None:
        """登记一个内核参数槽位；整型或浮点寄存器超过 8 个时报错。"""
        nonlocal int_regs, float_regs
        if is_float:
            float_regs += 1
        else:
            int_regs += 1
        if int_regs > _MAX_REG_ARGS or float_regs > _MAX_REG_ARGS:
            raise Asm2ArmError(
                f"SIG_TOO_MANY_ARGS: more than {_MAX_REG_ARGS} integer or {_MAX_REG_ARGS} float arguments "
                f"at {where}; merge them in the Go wrapper"
            )
        params.append({"name": name, "type": ktype, "float": is_float})
        args.append(arg)
        sources.append(source)

    for idx, (pname, ptype) in enumerate(sig["params"]):
        where = f"parameter #{idx + 1} ({pname})"
        info = _type_info(ptype, where)
        needs_unsafe = needs_unsafe or info["unsafe"]
        last = idx == len(sig["params"]) - 1

        if info["kind"] in ("slice", "string"):
            if direct:
                raise Asm2ArmError(
                    f"SIG_KERNEL_SLICE: {ptype!r} at {where} cannot be declared on the kernel entry {symbol}(); "
                    "declare it on a public wrapper instead"
                )
            k_ptr, k_len = f"{pname}_ptr", f"{pname}_len"
            prelude.extend([f"\tvar {k_ptr} unsafe.Pointer", f"\tif len({pname}) > 0 {{"])
            if info["kind"] == "slice":
                prelude.append(f"\t\t{k_ptr} = unsafe.Pointer(&{pname}[0])")
            else:
                prelude.append(f"\t\t{k_ptr} = *(*unsafe.Pointer)(unsafe.Pointer(&{pname}))")
            prelude.append("\t}")
            _add(k_ptr, "unsafe.Pointer", k_ptr, False, pname, where)
            _add(k_len, "int", f"len({pname})", False, pname, where)
            continue
        if info["kind"] == "scalar" and info["size"] < 8:
            if info["float"]:
                if not last:
                    raise Asm2ArmError(
                        f"SIG_FLOAT32_POSITION: float32 {where} must be the last parameter "
                        "(the trampoline reads 8-byte slots); move it last or take double in C"
                    )
            elif ptype == "bool":
                if direct:
                    raise Asm2ArmError(f"SIG_KERNEL_BOOL: {where} must be declared int64 on {symbol}()")
                prelude.append(f"\tvar {pname}_val int64")
                prelude.append(f"\tif {pname} {{")
                prelude.append(f"\t\t{pname}_val = 1")
                prelude.append("\t}")
                _add(f"{pname}_val", "int64", f"{pname}_val", False, pname, where)
                continue
            else:
                if direct:
                    raise Asm2ArmError(f"SIG_KERNEL_NARROW_INT: {where} must be declared int64 on {symbol}()")
                _add(pname, "int64", f"int64({pname})", False, pname, where)
                continue
        _add(pname, ptype, pname, info["float"], pname, where)

    return params, sources, args, prelude, needs_unsafe


def _kernel_result_slot(sig: Dict[str, Any], symbol: str, direct: bool) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
    """推导内核返回槽：窄标量结果升位为 int64 并给出包装器收窄表达式。

    返回 (结果槽描述或 None, 收窄格式串或 None, 是否需要 unsafe)；切片/字符串/float32 结果不支持。
    """
    if not sig["results"]:
        return None, None, False
    _, rtype = sig["results"][0]
    info = _type_info(rtype, "result")
    if info["kind"] in ("slice", "string"):
        raise Asm2ArmError(f"SIG_UNSUPPORTED_TYPE: {rtype!r} result cannot cross the trampoline; {_SIG_TYPE_HINT}")
    if info["kind"] == "scalar" and info["size"] < 8:
        if info["float"]:
            raise Asm2ArmError(
                "SIG_FLOAT32_RESULT: a float32 result cannot cross the trampoline (it writes an 8-byte slot); "
                "return double from C and keep float32 on the public wrapper"
            )
        if direct:
            raise Asm2ArmError(f"SIG_KERNEL_NARROW_INT: result {rtype!r} must be declared int64 on {symbol}()")
        conv = "{r}&0xff != 0" if rtype == "bool" else f"{rtype}({{r}})"
        return {"type": "int64", "float": False}, conv, info["unsafe"]
    return {"type": rtype, "float": info["float"]}, None, info["unsafe"]


def _kernel_wrapper_lines(
    sig: Dict[str, Any],
    symbol: str,
    entry_name: str,
    call_args: List[str],
    prelude: List[str],
    result: Optional[Dict[str, Any]],
    conv: Optional[str],
) -> List[str]:
    """生成公开 Go 包装器源码行：准备内核实参、调用内核并把 8 字节结果槽收窄为公开类型。"""
    wrapper: List[str] = []
    wrapper.append(f"// {sig['name']} is the Go entry of the arm64 kernel {entry_name}; generated by asm2arm_build.py.")
    rlist = f" {sig['results'][0][1]}" if sig["results"] else ""
    call = f"{symbol}({', '.join(call_args)})"
    body = list(prelude)
    if result:
        # 内核结果保持一个 8 字节槽位，在这里收窄为公开类型。
        ret = "kr" if "kr" not in dict(sig["params"]) else "_kr"
        body.append(f"\t{ret} := {call}")
        body.append(f"\treturn {(conv or '{r}').format(r=ret)}")
    else:
        body.append(f"\t{call}")
    wrapper.append(f"func {sig['name']}({', '.join(f'{n} {t}' for n, t in sig['params'])}){rlist} {{")
    wrapper.extend(body)
    wrapper.append("}")
    return wrapper


def _derive_kernel(sig: Dict[str, Any], entry_name: str) -> Dict[str, Any]:
    """把公开 Go 签名变成 `__<entry_name>` 内核声明及其公开包装器的描述字典。"""
    symbol = f"__{entry_name}"
    direct = sig["name"] == symbol
    params, sources, args, prelude, needs_unsafe = _expand_kernel_params(sig, symbol, direct)

    names = [p["name"] for p in params]
    dup = sorted({name for name in names if names.count(name) > 1})
    if dup:
        raise Asm2ArmError(f"SIG_NAME_COLLISION: kernel parameters clash after expansion: {', '.join(dup)}")
    if _KERNEL_RESULT in names and sig["results"]:
        raise Asm2ArmError(f"SIG_NAME_COLLISION: parameter {_KERNEL_RESULT!r} clashes with the result name")

    result, conv, res_unsafe = _kernel_result_slot(sig, symbol, direct)
    needs_unsafe = needs_unsafe or res_unsafe

    plist = ", ".join(f"{p['name']} {p['type']}" for p in params)
    ksig = f"func {symbol}({plist})"
    if result:
        ksig += f" ({_KERNEL_RESULT} {result['type']})"

    wrapper = _kernel_wrapper_lines(sig, symbol, entry_name, args, prelude, result, conv) if not direct else []

    return {
        "symbol": symbol,
        "sig": ksig,
        "params": params,
        "sources": sources,
        "result": result,
        "needs_unsafe": needs_unsafe,
        "direct": direct,
        "wrapper": wrapper,
        "public_name": sig["name"],
    }


_FUNC_DECL_RE = re.compile(rf"(?m)^func\s+({_SIG_IDENT})\s*\(")


def _sig_statement(text: str, start: int) -> Optional[str]:
    """提取从 start 开始的无函数体 `func` 声明的签名文本；带函数体或括号不配对时返回 None。"""
    head = re.match(rf"func\s+({_SIG_IDENT})\s*\(", text[start:])
    if not head:
        return None
    base = start + head.end()
    depth, close = 1, None
    for idx in range(base, len(text)):
        if text[idx] == "(":
            depth += 1
        elif text[idx] == ")":
            depth -= 1
            if depth == 0:
                close = idx
                break
    if close is None:
        return None
    # Results must sit on the line that closes the parameter list; a `{` there means a body.
    line_end = text.find("\n", close + 1)
    tail = text[close + 1:] if line_end < 0 else text[close + 1:line_end]
    res = re.match(r"\s*(\([^()]*\)|[\w.\[\]\*]+)?\s*$", tail)
    if not res:
        return None
    return f"{text[start:close + 1]}{res.group(1) or ''}".strip()


def _load_public_sig(args: argparse.Namespace, entry_name: str) -> Dict[str, Any]:
    """从 --go-sig 或 --goproto 文件的无函数体声明取公开 Go 签名。

    goproto 里没有 `__<entry_name>` 声明时回退用第一个声明，并在 stderr 留警告。
    """
    if not args.goproto:
        if not args.go_sig:
            raise Asm2ArmError("`--mode SL` requires `--goproto <file>` or `--go-sig <sig>`")
        return _parse_go_sig(args.go_sig)

    path = args.goproto.resolve()
    if not path.is_file():
        raise Asm2ArmError(f"goproto file not found: {path}")
    text = path.read_text(encoding="utf-8", errors="ignore")
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = "\n".join(line.split("//", 1)[0] for line in text.splitlines())
    decls: List[Tuple[str, str]] = []
    for match in _FUNC_DECL_RE.finditer(text):
        stmt = _sig_statement(text, match.start())
        if stmt:
            decls.append((match.group(1), stmt))
    if not decls:
        raise Asm2ArmError(f"SIG_NOT_FOUND: no bodyless `func` declaration in goproto {path}")
    want = f"__{entry_name}"
    for name, stmt in decls:
        if name == want:
            return _parse_go_sig(stmt)
    sys.stderr.write(
        f"asm2arm_build: WARNING: {path} declares no {want}; using {decls[0][0]} as the public signature\n"
    )
    return _parse_go_sig(decls[0][1])


def _write_goproto(kernel: Dict[str, Any], pkg_name: str, out_path: Path) -> None:
    """写一份只含内核声明的临时 goproto 文件，供 asm2arm_tool 生成跳板。"""
    lines = [f"package {pkg_name}", ""]
    if kernel["needs_unsafe"]:
        lines.extend(['import "unsafe"', ""])
    lines.extend(["//go:noescape", kernel["sig"]])
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _expected_trampoline(kernel: Dict[str, Any]) -> List[str]:
    """内核声明对应的跳板必须出现的指令行（规范化为单空格），用于逐行核对工具产物。"""
    int_idx = float_idx = offset = 0
    lines: List[str] = []
    for param in kernel["params"]:
        if param["float"]:
            lines.append(f"FMOVD {param['name']}+{offset}(FP), F{float_idx}")
            float_idx += 1
        else:
            lines.append(f"MOVD {param['name']}+{offset}(FP), R{int_idx}")
            int_idx += 1
        offset += 8
    if kernel["result"]:
        op, reg = ("FMOVD", "F0") if kernel["result"]["float"] else ("MOVD", "R0")
        lines.append(f"{op} {reg}, {_KERNEL_RESULT}+{offset}(FP)")
        offset += 8
    return [f"TEXT ·{kernel['symbol']}(SB), NOSPLIT, $0-{offset}", *lines]


def _verify_trampoline(asm_path: Path, kernel: Dict[str, Any]) -> None:
    """核对 `.s` 确实包含内核声明隐含的全部 Go 到 C 实参搬移指令，缺失即报错。

    goproto 没有 `__<c_func>` 声明时工具照样退出 0 并写文件（生成无参空跳板），
    所以仅凭能否通过汇编验证说明不了问题。
    """
    norm = [" ".join(line.split()) for line in asm_path.read_text(encoding="utf-8", errors="ignore").splitlines()]
    missing = [line for line in _expected_trampoline(kernel) if line not in norm]
    if missing:
        raise Asm2ArmError(
            "TRAMPOLINE_MISMATCH: generated .s lacks the Go-to-C argument moves for "
            f"{kernel['sig']}; lines not found:\n  " + "\n  ".join(missing)
        )


def _normalize_sl_asm(asm_path: Path) -> None:
    """把入口结果的回写改写成带显式偏移的 `ret+0(FP)` 形式，这是 cmd/vet 接受的写法。"""
    text = asm_path.read_text(encoding="utf-8", errors="ignore")
    fixed = re.sub(r"(?m)^(\s*MOVD\s+R0,\s*)ret\(FP\)[ \t]*$", r"\1ret+0(FP)", text)
    if fixed != text:
        asm_path.write_text(fixed, encoding="utf-8")


_ADR_LABEL_RE = re.compile(r"^ADR\s+([A-Za-z_.$][\w.$]*)\s*,\s*R(\d+)$")
_ASM_LABEL_RE = re.compile(r"^([A-Za-z_.$][\w.$]*):$")
_BRANCH_LABEL_RE = re.compile(r"^(?:B[A-Z]*|CBZ|CBNZ|TBZ|TBNZ)\s+[A-Za-z_.$][\w.$]*$")
_ASM_OP_RE = re.compile(r"^([A-Z][A-Z0-9.]*)\s+(.+)$")
# 仅寄存器操作数不会让 cmd/asm 把一行展开成多条指令；立即数、内存操作数或伪寄存器
# （FP、SB、g、PC）可能展开，因此按 unknown 大小处理。
_REG_OPERAND_RE = re.compile(r"^(?:R\d+|F\d+|V\d+|ZR|RSP)(?:\.(?:\d+[BHDQ]|[BHDQ]\d+))?Z?(?:<<\d+)?$")
_ADR_RANGE = 1 << 20


def _asm_line_kind(code: str) -> str:
    """把一行代码分为零尺寸的 `label`、固定 4 字节的 `ins4` 或尺寸未知的 `other`。"""
    if _ASM_LABEL_RE.match(code):
        return "label"
    if code.startswith("WORD"):
        return "ins4"
    if _BRANCH_LABEL_RE.match(code) or _ADR_LABEL_RE.match(code):
        return "ins4"
    match = _ASM_OP_RE.match(code)
    if match:
        operands = [part.strip() for part in match.group(2).split(",")]
        if operands and all(_REG_OPERAND_RE.match(part) for part in operands):
            return "ins4"
    return "other"


def _reencode_adr_labels(text: str) -> Tuple[str, Dict[str, Any]]:
    """把 `ADR <label>, Rn` 重写成等价的单条 `WORD` 指令。

    Go 1.16 的 cmd/asm 拒绝带 label 操作数的 `ADR`，经 ADR 取常量池的 NEON 内核能在项目
    工具链下汇编，却过不了 compat 构建。位移是静态可算的：label 不占空间，两点之间每条
    指令行都是 4 字节，与汇编器在别处插入的序言无关。尺寸没有保证的行（立即数、内存操作
    数、伪寄存器）保持 ADR 原样并上报，让 compat 构建在汇编期失败，而不是装载错误地址。
    """
    lines = text.split("\n")
    items: List[Tuple[int, str, str]] = []  # (line index, kind, text)
    for idx, line in enumerate(lines):
        code = line.split("//", 1)[0].strip()
        if not code:
            continue
        items.append((idx, _asm_line_kind(code), code))

    label_pos: Dict[str, Tuple[int, int]] = {}  # name -> (item index, word position)
    word_pos: List[int] = []
    seen = 0
    for k, (_, kind, value) in enumerate(items):
        word_pos.append(seen)
        if kind == "label":
            label_pos[value[:-1]] = (k, seen)
        elif kind == "ins4":
            seen += 1

    report: Dict[str, Any] = {"reencoded": 0, "kept": []}
    for k, (idx, kind, code) in enumerate(items):
        if kind != "ins4":
            continue
        match = _ADR_LABEL_RE.match(code)
        if not match:
            continue
        target = label_pos.get(match.group(1))
        if target is None:
            report["kept"].append(f"line {idx + 1}: label {match.group(1)} not found")
            continue
        lo, hi = min(k, target[0]), max(k, target[0])
        if any(item[1] == "other" for item in items[lo + 1:hi]):
            report["kept"].append(f"line {idx + 1}: {match.group(1)} is behind a directive of unknown size")
            continue
        imm = 4 * (target[1] - word_pos[k])
        if not -_ADR_RANGE <= imm < _ADR_RANGE:
            report["kept"].append(f"line {idx + 1}: displacement {imm} is outside the ADR range")
            continue
        rd = int(match.group(2))
        enc = 0x10000000 | ((imm & 3) << 29) | (((imm >> 2) & 0x7FFFF) << 5) | rd
        indent = lines[idx][: len(lines[idx]) - len(lines[idx].lstrip())]
        lines[idx] = f"{indent}WORD $0x{enc:08x} // adr x{rd}, {match.group(1)} (imm {imm}; re-encoded from `ADR {match.group(1)}`)"
        report["reencoded"] += 1
    return ("\n".join(lines) if report["reencoded"] else text), report


def _finalize_sl_go(go_path: Path, kernel: Dict[str, Any], with_wrapper: bool) -> None:
    """把内核声明（及公开 Go 包装器）追加到配套 Go 文件末尾。

    工具用空格缩进并留下末尾空行，这里统一规范化，保证检查生成代码的仓库看到 gofmt 干净的文件。
    """
    text = go_path.read_text(encoding="utf-8", errors="ignore")
    lines = [f"\t{line[4:]}" if line.startswith("    ") else line for line in text.rstrip("\n").splitlines()]
    pkg_idx = next((i for i, line in enumerate(lines) if line.startswith("package ")), None)
    if pkg_idx is None:
        raise Asm2ArmError(f"generated companion file {go_path} has no package clause")
    if kernel["needs_unsafe"] and not re.search(r'(?m)^\s*"unsafe"\s*$', text):
        lines[pkg_idx + 1:pkg_idx + 1] = ["", 'import "unsafe"']
    extra = ["", "//go:noescape", kernel["sig"]]
    if with_wrapper and kernel["wrapper"]:
        extra.append("")
        extra.extend(kernel["wrapper"])
    lines.extend(extra)
    go_path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


def _tier_uses_sve(tier: str, march: Optional[str], features: Optional[str]) -> bool:
    """判断当前档位是否走 SVE：tier 为 sve，或 march/features 里显式带了 sve。"""
    if tier == "sve":
        return True
    if march and "+sve" in march.lower():
        return True
    if features and "sve" in features.lower():
        return True
    return False


def _ensure_sl_headers(
    asm_path: Path,
    go_path: Optional[Path],
    build_tags: str,
    header_comment: str,
) -> None:
    """给 SL 产物补齐生成器头注释与 Go 1.16+ 双构建标签（`//go:build` 与 `// +build`）。

    用完整头部扫描识别已有标记，长许可头把生成器注释挤到 25 行之外时也不会误判缺失。
    """
    legacy = to_legacy_build_tags(build_tags)

    def _patch_file(p: Path, is_go: bool) -> None:
        """补齐单个产物的头部：缺生成器注释就加，缺任一形式的构建标签就重写标签区。"""
        txt = p.read_text(encoding="utf-8", errors="ignore")
        lines = txt.splitlines()
        head_lines, tag_lines = scan_header_comments(txt)
        head = "\n".join(head_lines)
        has_provenance = "Code generated by asm2arm_tool" in head
        has_go_build = any(t.startswith("//go:build") for t in tag_lines)
        has_legacy = any(re.match(r"^//\s*\+build\s+", t) for t in tag_lines)

        prefix: List[str] = []
        if not has_provenance:
            prefix.append(f"// {header_comment}")
        if not has_go_build or not has_legacy:
            # 工具只产出了一种形式的标签行时，把头部里的旧标签行删干净再重写两种形式。
            head_len = len(head_lines)
            lines = [
                ln
                for idx, ln in enumerate(lines)
                if not (idx < head_len and re.match(r"^(?://go:build\s+|//\s*\+build\s+)", ln.strip()))
            ]
            prefix.extend([f"//go:build {build_tags}", f"// +build {legacy}", ""])
        if prefix:
            # Go 文件里标签行前不留空行，注释块与 `package`/`#include` 之间保持一个空行。
            if is_go and lines and lines[0] == "":
                lines = lines[1:]
            p.write_text("\n".join(prefix + lines) + "\n", encoding="utf-8")

    if asm_path.is_file():
        _patch_file(asm_path, is_go=False)
    if go_path and go_path.is_file():
        _patch_file(go_path, is_go=True)


def _assemble_with_go(asm_path: Path, go_bin: str) -> Tuple[bool, str, Optional[bytes]]:
    """按 `go build` 的方式汇编 .s，返回 (是否成功, 输出, 目标文件字节)。

    GOROOT 里不带 go_asm.h：cmd/go 会在每个包的对象目录（纯汇编包为空文件）生成它并作为
    第一个 -I 传入。这里照做，再补 src/runtime（旧版本放这里）与 pkg/include（funcdata.h、textflag.h）。
    """
    with tempfile.TemporaryDirectory(prefix="asm2arm-goasm-") as td:
        td_path = Path(td)
        test_o = td_path / "verify.o"
        shim_dir = td_path / "shim"
        shim_dir.mkdir()
        (shim_dir / "go_asm.h").write_text("", encoding="utf-8")
        env = dict(os.environ)
        env.pop("GOROOT", None)
        env["GOOS"] = "linux"
        env["GOARCH"] = "arm64"
        try:
            gr = subprocess.run(
                [go_bin, "env", "GOROOT"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=env, check=False, timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc), None
        goroot = Path((gr.stdout or "").strip())
        include_dirs = [shim_dir]
        if (goroot / "src" / "runtime" / "go_asm.h").is_file():
            include_dirs.append(goroot / "src" / "runtime")
        if (goroot / "pkg" / "include").is_dir():
            include_dirs.append(goroot / "pkg" / "include")
        cmd: List[Any] = [go_bin, "tool", "asm"]
        for inc in include_dirs:
            cmd.extend(["-I", str(inc)])
        cmd.extend(["-D", "GOOS_linux", "-D", "GOARCH_arm64", "-o", str(test_o), str(asm_path)])
        try:
            vp = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
                check=False,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc), None
        obj = test_o.read_bytes() if vp.returncode == 0 and test_o.is_file() else None
        return vp.returncode == 0, vp.stdout or "", obj


def _verify_go_asm(asm_path: Path, go_bin: str) -> bool:
    """用 `go tool asm` 汇编校验生成的 .s，被拒绝时抛出带输出的 Asm2ArmError。"""
    ok, output, _ = _assemble_with_go(asm_path, go_bin)
    if not ok:
        raise Asm2ArmError(f"Go assembler ({go_bin}) rejected generated .s:\n{output}")
    return True


def _check_adr_reencode(
    asm_path: Path, orig_text: str, final_text: str, go_bin: str, reencoded: int,
) -> str:
    """证明 `WORD` 写法与工具的 `ADR <label>` 行汇编出相同的目标文件。

    接受 `ADR <label>` 的工具链会从同一路径汇编两种写法，目标文件必须逐字节一致。更老的
    工具链拼不出原始形式，此时重编码后的文件是唯一可汇编的版本，没有可比对象。
    """
    if not reencoded:
        return "not_needed"
    try:
        asm_path.write_text(orig_text, encoding="utf-8")
        ok, _output, obj_orig = _assemble_with_go(asm_path, go_bin)
    finally:
        asm_path.write_text(final_text, encoding="utf-8")
    if not ok:
        return "unavailable"
    ok, output, obj_new = _assemble_with_go(asm_path, go_bin)
    if not ok:
        raise Asm2ArmError(f"Go assembler ({go_bin}) rejected the re-encoded .s:\n{output}")
    if obj_orig != obj_new:
        raise Asm2ArmError("ADR_REENCODE_MISMATCH: rewriting `ADR <label>` to `WORD` changed the assembled object")
    return "identical"


def _compat_go_bin(args: argparse.Namespace) -> Optional[str]:
    """取 compat 构建用的旧版 Go：优先 --compat-go，否则读 --preflight 的 host.tools.compat_go。"""
    explicit = getattr(args, "compat_go", None)
    if explicit:
        return explicit
    preflight = getattr(args, "preflight", None)
    doc = load_json_dict(Path(preflight)) if preflight else {}
    path = ((doc.get("host") or {}).get("tools") or {}).get("compat_go")
    return path if isinstance(path, str) and path else None


def _require_persistent_output(args: argparse.Namespace, mode: str) -> None:
    """拒绝产物只会落在临时工作目录里的构建（临时目录随进程退出销毁）。"""
    if mode == "JIT" and not args.output_dir:
        raise Asm2ArmError("`--mode JIT` requires `--output-dir`")
    if mode == "SL" and not (args.output_dir or (args.out_s and args.out_go)):
        raise Asm2ArmError("`--mode SL` requires `--output-dir`, or both `--out-s` and `--out-go`")


def _march_for(args: argparse.Namespace, tier: str, uses_sve: bool) -> str:
    """决定传给 Clang 的 -march：显式 --march 优先，SVE 档自动补 +sve，否则按 tier 给默认值。"""
    if args.march:
        march = args.march
        if uses_sve and "+sve" not in march.lower():
            march = f"{march}+sve"
        return march
    if tier == "scalar":
        return "armv8-a"
    if tier == "sve":
        return "armv8-a+sve"
    return "armv8-a+simd"


def _prepare_clang_asm(
    args: argparse.Namespace,
    tc: Dict[str, Any],
    td: Path,
    mode: str,
    tier: str,
    uses_sve: bool,
    march: str,
    extra_cflags: List[str],
    warnings: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """准备中间汇编：C 输入经自定义 Clang 编译（含 remark 与栈用量门禁），.s 输入直接复制。

    SL 模式在这里派生内核声明并做 C/Go ABI 校验；返回入口名、汇编文件、内核、
    Clang 命令、向量化 remark 与栈用量。
    """
    clang_path = tc["custom_clang"]
    kernel: Optional[Dict[str, Any]] = None
    if args.input:
        in_c = args.input.resolve()
        if not in_c.is_file():
            raise Asm2ArmError(f"Input C file not found: {in_c}")
        c_ast = _inspect_c_entry_ast(in_c, clang_path, extra_cflags, c_func=args.c_func)
        entry_stem = args.c_func or (c_ast["name"] if c_ast else None) or in_c.stem
        if mode == "SL":
            kernel = _derive_kernel(_load_public_sig(args, entry_stem), entry_stem)
            skipped = _validate_c_entry_ast(c_ast, kernel)
            if skipped:
                warnings.append({"code": "C_SIG_CHECK_SKIPPED", "detail": skipped})
        asm_file = td / f"{entry_stem}.s"

        clang_cmd = [clang_path, *BASE_CLANG_FLAGS, f"-march={march}"]
        if tier == "scalar":
            clang_cmd.extend(["-fno-vectorize", "-fno-slp-vectorize", "-mllvm=--enable-shrink-wrap=0"])
        elif uses_sve:
            clang_cmd.extend(["-mllvm", "-disable-constant-hoisting", "-fno-addrsig", "-no-integrated-as"])
        else:
            clang_cmd.append("-mllvm=--enable-shrink-wrap=0")

        if args.remarks and tier != "scalar":
            clang_cmd.extend([
                "-Rpass=loop-vectorize",
                "-Rpass-missed=loop-vectorize",
                "-Rpass-analysis=loop-vectorize",
            ])
        clang_cmd.extend(extra_cflags)
        clang_cmd.extend(["-S", "-o", str(asm_file), str(in_c)])

        c_proc = subprocess.run(
            clang_cmd,
            cwd=str(td),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=300,
            check=False,
        )
        if c_proc.returncode != 0 or not asm_file.is_file():
            raise Asm2ArmError(f"Custom Clang failed ({c_proc.returncode}):\n{(c_proc.stdout or '').strip()[-1500:]}")
        vec_remarks = parse_clang_vec_remarks(c_proc.stdout or "")
        stack_usage = _parse_stack_usage(td / f"{entry_stem}.su")
        _validate_clang_asm(asm_file, stack_usage, allow_large_stack=bool(getattr(args, "allow_large_stack", False)))
    else:
        in_s = args.asm_input.resolve()
        if not in_s.is_file():
            raise Asm2ArmError(f"Input .s file not found: {in_s}")
        entry_stem = args.c_func or in_s.stem
        asm_file = td / f"{entry_stem}.s"
        shutil.copy2(in_s, asm_file)
        clang_cmd: List[str] = []
        vec_remarks: List[Dict[str, Any]] = []
        stack_usage: List[Dict[str, Any]] = []
        if mode == "SL":
            kernel = _derive_kernel(_load_public_sig(args, entry_stem), entry_stem)
            _validate_clang_asm(asm_file, stack_usage, allow_large_stack=bool(getattr(args, "allow_large_stack", False)))

    if tier in ("neon", "sve"):
        missed = [r for r in vec_remarks if r.get("status") == "missed"]
        vectorized = [r for r in vec_remarks if r.get("status") == "vectorized"]
        if missed and not vectorized:
            warnings.append({
                "code": "VECTORIZATION_MISSED",
                "detail": "; ".join(f"line {r['line']}: {r['message']}" for r in missed[:3]),
            })

    return {
        "entry_stem": entry_stem,
        "asm_file": asm_file,
        "kernel": kernel,
        "clang_cmd": clang_cmd,
        "vec_remarks": vec_remarks,
        "stack_usage": stack_usage,
    }


def _run_asm2arm_tool(
    args: argparse.Namespace,
    tc: Dict[str, Any],
    td: Path,
    mode: str,
    tier: str,
    uses_sve: bool,
    vl_bytes: Optional[int],
    kernel: Optional[Dict[str, Any]],
    entry_stem: str,
    asm_file: Path,
    stage_out: Path,
) -> Tuple[List[str], List[Path]]:
    """组装并执行 asm2arm_tool 命令，返回 (命令, 产物列表)。

    SL 模式先把内核声明写成临时 goproto；工具失败、内核未分配寄存器或零产物都直接抛错。
    """
    tool_cmd = [tc["asm2arm_tool"], "--mode", mode]
    if mode == "SL":
        # 工具以 goproto 里的无函数体 `__<c_func>` 声明为蓝本生成跳板。
        goproto_path = td / "goproto.go"
        _write_goproto(kernel, args.package, goproto_path)
        tool_cmd.extend(["--goproto", str(goproto_path)])
    else:
        tmpl_path = args.tmpl.resolve()
        if not tmpl_path.is_file():
            raise Asm2ArmError(f"Template file not found: {tmpl_path}")
        tool_cmd.extend(["--tmpl", str(tmpl_path)])

    tool_cmd.extend([
        "--source", str(asm_file),
        "--output", str(stage_out),
        "--link-ld", str(tc["link_ld"]),
        "--package", args.package,
    ])

    feat_parts: List[str] = []
    if args.features:
        for item in args.features.split(","):
            item = item.strip()
            if item:
                feat_parts.append(item if item.startswith("+") else f"+{item}")
    if uses_sve and "+sve" not in [f.lower() for f in feat_parts]:
        feat_parts.insert(0, "+sve")
    if feat_parts:
        tool_cmd.append(f"--features={','.join(feat_parts)}")
    if uses_sve:
        tool_cmd.append(f"--vl={vl_bytes}")

    t_proc = subprocess.run(
        tool_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=300,
        check=False,
    )
    if t_proc.returncode != 0:
        raise Asm2ArmError(f"asm2arm_tool failed ({t_proc.returncode}):\n{(t_proc.stdout or '').strip()[-1500:]}")
    if kernel is not None and "IsAllocated(): false" in (t_proc.stdout or ""):
        raise Asm2ArmError(
            f"SIG_UNSUPPORTED_TYPE: asm2arm_tool allocated no C register for {kernel['sig']}; {_SIG_TYPE_HINT}"
        )

    generated_files = sorted(p for p in stage_out.rglob("*") if p.is_file())
    if not generated_files:
        raise Asm2ArmError(f"asm2arm_tool exited 0 but produced no files in {stage_out}")
    return tool_cmd, generated_files


def _finalize_sl_outputs(
    args: argparse.Namespace,
    generated_files: List[Path],
    stage_out: Path,
    kernel: Dict[str, Any],
    tier: str,
    march: str,
    uses_sve: bool,
    vl_bytes: Optional[int],
    warnings: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """SL 产物的落盘与校验：补头注释与双标签、重编码 ADR、核对跳板、Go/compat 汇编验证。

    返回 out_s/out_go 路径、ADR 重编码数与等价结论、compat Go 及其汇编结论、WORD 指令数。
    """
    s_cands = [p for p in generated_files if p.suffix == ".s"]
    go_cands = [p for p in generated_files if p.suffix == ".go"]
    if not s_cands:
        raise Asm2ArmError(f"asm2arm_tool --mode SL produced no `.s` file in {stage_out}")
    src_s = s_cands[0]
    src_go = go_cands[0] if go_cands else None
    vl_tag = f"vl={vl_bytes}B" if uses_sve else "vl=na"
    prov = (
        f"Code generated by asm2arm_tool via asm2arm_build.py "
        f"(mode=SL, tier={tier}, march={march}, {vl_tag}); DO NOT EDIT."
    )
    _ensure_sl_headers(src_s, src_go, args.build_tags, prov)
    _normalize_sl_asm(src_s)
    orig_text = src_s.read_text(encoding="utf-8", errors="ignore")
    final_text, adr_report = _reencode_adr_labels(orig_text)
    for reason in adr_report["kept"]:
        warnings.append({"code": "ADR_LABEL_KEPT", "detail": reason})
    if adr_report["reencoded"]:
        src_s.write_text(final_text, encoding="utf-8")
    _verify_trampoline(src_s, kernel)
    if src_go:
        _finalize_sl_go(src_go, kernel, with_wrapper=not args.no_go_wrapper)

    go_asm_verified = False
    adr_equivalence: Optional[str] = None
    if args.go_bin:
        _verify_go_asm(src_s, args.go_bin)
        go_asm_verified = True
        adr_equivalence = _check_adr_reencode(src_s, orig_text, final_text, args.go_bin, adr_report["reencoded"])

    # compat 工具链比项目工具链更老；它汇编不了的内核要在这里暴露，而不是拖到阶段 5 的 compat 构建。
    compat_go: Optional[str] = None
    compat_go_asm_verified: Optional[bool] = None
    compat_bin = _compat_go_bin(args)
    if compat_bin:
        compat_go = compat_bin
        if compat_bin == args.go_bin:
            compat_go_asm_verified = go_asm_verified or _assemble_with_go(src_s, compat_bin)[0]
        else:
            compat_ok, compat_out, _ = _assemble_with_go(src_s, compat_bin)
            compat_go_asm_verified = compat_ok
            if not compat_ok:
                reason = next((ln.strip() for ln in compat_out.splitlines() if ".s:" in ln), compat_out.strip()[-200:])
                warnings.append({"code": "GOASM_COMPAT_REJECTED", "detail": f"{compat_bin}: {reason}"})

    out_s: Optional[Path] = None
    if args.out_s:
        out_s = args.out_s.resolve()
        out_s.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_s, out_s)
    else:
        out_s = src_s

    out_go: Optional[Path] = None
    if src_go:
        if args.out_go:
            out_go = args.out_go.resolve()
            out_go.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_go, out_go)
        else:
            out_go = src_go

    return {
        "out_s": out_s,
        "out_go": out_go,
        "go_asm_verified": go_asm_verified,
        "adr_reencoded": adr_report["reencoded"],
        "adr_equivalence": adr_equivalence,
        "compat_go": compat_go,
        "compat_go_asm_verified": compat_go_asm_verified,
        "word_count": len(re.findall(r"(?m)^\s*WORD\s+\$", final_text)),
    }


def _ensure_jit_headers(generated_files: List[Path], args: argparse.Namespace, tier: str) -> None:
    """JIT 产物中的 *_arm64.go 同样补齐生成器头注释与双构建标签。"""
    for gp in generated_files:
        if gp.name.endswith("_arm64.go"):
            _ensure_sl_headers(
                Path("/nonexistent"),
                gp,
                args.build_tags,
                f"Code generated by asm2arm_tool via asm2arm_build.py (mode=JIT, tier={tier}); DO NOT EDIT.",
            )


def _kernel_receipt_fields(kernel: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """生成回执中的入口签名四字段；无内核（JIT 模式）时全部为 None。"""
    if kernel is None:
        return {"go_name": None, "kernel_symbol": None, "kernel_sig": None, "kernel_params": None}
    return {
        "go_name": kernel["public_name"],
        "kernel_symbol": kernel["symbol"],
        "kernel_sig": kernel["sig"],
        "kernel_params": [
            {"name": p["name"], "type": p["type"], "source": src}
            for p, src in zip(kernel["params"], kernel["sources"])
        ],
    }


def _build_single(
    args: argparse.Namespace,
    tc: Dict[str, Any],
    vl_info: Dict[str, Any],
) -> Dict[str, Any]:
    """构建单个变体并返回 JSON 回执；测试会整体替换本函数，拆出的辅助函数只应由它调用。"""
    tier = args.tier
    uses_sve = _tier_uses_sve(tier, args.march, args.features)
    vl_bytes = vl_info.get("vl_bytes")
    warnings: List[Dict[str, Any]] = []

    if uses_sve and not vl_bytes:
        raise Asm2ArmError(
            "VL_MISSING: SVE build requested without detectable host SVE VL; pass --vl <16|32|64> or --preflight <preflight.json>",
        )
    if uses_sve and vl_bytes == 16:
        warnings.append({
            "code": "SVE_VL_128BIT",
            "detail": "Host SVE vector length is 16 bytes (128-bit); measure carefully against unrolled NEON.",
        })

    if not tc["ready"]:
        raise Asm2ArmError(f"TOOL_MISSING: {tc['missing']} ({tc['setup_hint']})")

    mode = args.mode.upper()
    if mode == "SL" and not args.goproto and not args.go_sig:
        raise Asm2ArmError("`--mode SL` requires `--goproto <file>` or `--go-sig <sig>`")
    if mode == "JIT" and not args.tmpl:
        raise Asm2ArmError("`--mode JIT` requires `--tmpl <file>`")

    extra_cflags: List[str] = list(args.cflag or [])
    for inc in args.include_dir or []:
        extra_cflags.append(f"-I{inc.resolve()}")
    march = _march_for(args, tier, uses_sve)

    with tempfile.TemporaryDirectory(prefix="asm2arm-work-") as td_str:
        td = Path(td_str)
        prep = _prepare_clang_asm(args, tc, td, mode, tier, uses_sve, march, extra_cflags, warnings)

        if args.output_dir:
            stage_out = args.output_dir.resolve()
            stage_out.mkdir(parents=True, exist_ok=True)
        else:
            stage_out = td / "out"
            stage_out.mkdir(parents=True, exist_ok=True)

        tool_cmd, generated_files = _run_asm2arm_tool(
            args, tc, td, mode, tier, uses_sve, vl_bytes,
            prep["kernel"], prep["entry_stem"], prep["asm_file"], stage_out,
        )

        sl: Dict[str, Any] = {
            "out_s": None, "out_go": None, "go_asm_verified": False, "word_count": 0,
            "adr_reencoded": 0, "adr_equivalence": None, "compat_go": None, "compat_go_asm_verified": None,
        }
        if mode == "SL":
            sl = _finalize_sl_outputs(
                args, generated_files, stage_out, prep["kernel"], tier, march, uses_sve, vl_bytes, warnings,
            )
        else:
            _ensure_jit_headers(generated_files, args, tier)

        return {
            "status": "ok",
            "mode": mode,
            "tier": tier,
            "entry_stem": prep["entry_stem"],
            **_kernel_receipt_fields(prep["kernel"]),
            "wrapper_generated": bool(prep["kernel"] and prep["kernel"]["wrapper"] and not args.no_go_wrapper),
            "trampoline_verified": mode == "SL",
            "adr_labels_reencoded": sl["adr_reencoded"] if mode == "SL" else None,
            "adr_equivalence": sl["adr_equivalence"],
            "compat_go": sl["compat_go"],
            "compat_go_asm_verified": sl["compat_go_asm_verified"],
            "march": march,
            "vl_bytes": vl_bytes if uses_sve else vl_info.get("vl_bytes"),
            "vl_bits": (vl_bytes * 8) if (uses_sve and vl_bytes) else vl_info.get("vl_bits"),
            "vl_source": vl_info.get("vl_source"),
            "custom_clang": tc["custom_clang"],
            "clang_cmd": prep["clang_cmd"],
            "asm2arm_tool": tc["asm2arm_tool"],
            "asm2arm_cmd": tool_cmd,
            "output_dir": str(stage_out) if args.output_dir else None,
            "output_s": str(sl["out_s"]) if sl["out_s"] else None,
            "output_go": str(sl["out_go"]) if sl["out_go"] else None,
            "output_files": (
                [str(p) for p in generated_files] if args.output_dir
                else [str(p) for p in (sl["out_s"], sl["out_go"]) if p]
            ),
            "word_count": sl["word_count"],
            "go_asm_verified": sl["go_asm_verified"],
            "stack_usage": prep["stack_usage"],
            "vectorize_remarks": prep["vec_remarks"],
            "warnings": warnings,
        }


def cmd_check_env(args: argparse.Namespace) -> int:
    """探测宿主 SVE VL 与工具链就绪状态，输出 JSON；--strict 时未就绪以 2 退出。"""
    work_dir = args.work_dir.resolve() if getattr(args, "work_dir", None) else None
    vl_info = detect_host_vl(args.vl, args.preflight, work_dir=work_dir)
    tc = resolve_toolchain(
        work_dir=work_dir,
        explicit_clang=args.custom_clang,
        explicit_tool=args.asm2arm_tool,
        explicit_link_ld=args.link_ld,
    )
    out = {
        "status": "ok" if tc["ready"] else "tool_missing",
        "arch": platform.machine(),
        **tc,
        **vl_info,
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0 if not args.strict or tc["ready"] else 2


def cmd_build(args: argparse.Namespace) -> int:
    """单次构建入口：先探测 VL 与工具链，再调用 _build_single 并输出 JSON 回执。"""
    if not args.input and not args.asm_input:
        raise Asm2ArmError("One of `--input` (.c) or `--asm-input` (.s) is required")
    work_dir = args.work_dir.resolve() if getattr(args, "work_dir", None) else None
    args.mode = resolve_build_mode(args.mode, work_dir, args.preflight)
    _require_persistent_output(args, args.mode)

    vl_info = detect_host_vl(args.vl, args.preflight, work_dir=work_dir)
    uses_sve = _tier_uses_sve(args.tier, args.march, args.features)
    if uses_sve and not vl_info.get("vl_bytes"):
        out = {
            "status": "vl_missing",
            "reason": "SVE target requested, but host SVE vector length (VL) could not be detected.",
            "hint": "Pass `--vl <16|32|64>` or `--preflight <preflight.json>` with host.capabilities.sve_vl_bytes.",
            **vl_info,
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        sys.stderr.write("asm2arm_build: SVE VL unknown; pass --vl or --preflight\n")
        return 2

    tc = resolve_toolchain(
        work_dir=args.work_dir.resolve() if args.work_dir else None,
        explicit_clang=args.custom_clang,
        explicit_tool=args.asm2arm_tool,
        explicit_link_ld=args.link_ld,
    )
    if not tc["ready"]:
        out = {
            "status": "tool_missing",
            "missing": tc["missing"],
            "setup_hint": tc["setup_hint"],
            **tc,
            **vl_info,
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        sys.stderr.write(f"asm2arm_build: missing toolchain {tc['missing']}\n")
        return 2

    res = _build_single(args, tc, vl_info)
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0


_SELFTEST_ELEM_TYPES: Dict[str, Tuple[str, int, bool]] = {
    "byte": ("uint8_t", 1, False),
    "uint8": ("uint8_t", 1, False),
    "int8": ("int8_t", 1, False),
    "uint16": ("uint16_t", 2, False),
    "int16": ("int16_t", 2, False),
    "uint32": ("uint32_t", 4, False),
    "int32": ("int32_t", 4, False),
    "rune": ("int32_t", 4, False),
    "uint64": ("uint64_t", 8, False),
    "int64": ("int64_t", 8, False),
    "int": ("int64_t", 8, False),
    "uint": ("uint64_t", 8, False),
    "uintptr": ("uintptr_t", 8, False),
    "float32": ("float", 4, True),
    "float64": ("double", 8, True),
}
_SELFTEST_DEFAULT_LENGTHS = (0, 1, 2, 3, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 255, 257, 4095, 4096)

# C 差分测试程序的固定骨架：占位符 ret_ctype/fn_proto/c_entry_name/lens_init 按签名填入。
_C_SELFTEST_TMPL = Template("""\
#define _GNU_SOURCE
#include <dlfcn.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

typedef $ret_ctype (*kp_fn_t)($fn_proto);

static uint64_t xorshift64(uint64_t *s) {
    uint64_t x = *s;
    x ^= x << 13; x ^= x >> 7; x ^= x << 17;
    *s = x ? x : 0x9e3779b97f4a7c15ULL;
    return *s;
}

static int alloc_guarded(size_t n_bytes, size_t page_sz, void **map_base, size_t *map_len, uint8_t **tail_ptr) {
    if (n_bytes == 0) { *map_base = NULL; *map_len = 0; *tail_ptr = NULL; return 0; }
    size_t data_pages = (n_bytes + page_sz - 1) / page_sz;
    size_t total = (data_pages + 1) * page_sz;
    void *m = mmap(NULL, total, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (m == MAP_FAILED) return -1;
    if (mprotect((uint8_t *)m + data_pages * page_sz, page_sz, PROT_NONE) != 0) { munmap(m, total); return -1; }
    *map_base = m; *map_len = total; *tail_ptr = (uint8_t *)m + data_pages * page_sz - n_bytes;
    return 0;
}

static void fill_pattern(uint8_t *buf, size_t n_bytes, int pat, int is_float32, int is_float64, uint64_t seed) {
    if (!buf || n_bytes == 0) return;
    if (is_float32) {
        size_t cnt = n_bytes / 4; float *p = (float *)buf; uint64_t rng = seed ? seed : 1;
        for (size_t i = 0; i < cnt; i++) p[i] = pat == 0 ? 0.0f : (pat == 1 ? 1.5f : (float)((int32_t)(xorshift64(&rng) & 0xff) - 128) * 0.25f);
        return;
    }
    if (is_float64) {
        size_t cnt = n_bytes / 8; double *p = (double *)buf; uint64_t rng = seed ? seed : 1;
        for (size_t i = 0; i < cnt; i++) p[i] = pat == 0 ? 0.0 : (pat == 1 ? 1.5 : (double)((int32_t)(xorshift64(&rng) & 0xff) - 128) * 0.25);
        return;
    }
    if (pat == 0) { memset(buf, 0, n_bytes); return; }
    if (pat == 1) { memset(buf, 0xff, n_bytes); return; }
    uint64_t rng = seed ? seed : 1;
    for (size_t i = 0; i < n_bytes; i++) buf[i] = (uint8_t)(xorshift64(&rng) & 0xff);
}

int main(int argc, char **argv) {
    if (argc < 3) return 2;
    void *h_ref = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    void *h_cand = dlopen(argv[2], RTLD_NOW | RTLD_LOCAL);
    if (!h_ref || !h_cand) { fprintf(stderr, "SELFTEST_DLOPEN: %s\\n", dlerror()); return 2; }
    kp_fn_t fn_ref = (kp_fn_t)dlsym(h_ref, "$c_entry_name");
    kp_fn_t fn_cand = (kp_fn_t)dlsym(h_cand, "$c_entry_name");
    if (!fn_ref || !fn_cand) { fprintf(stderr, "SELFTEST_DLSYM: missing entry\\n"); return 2; }
    const int64_t lens[] = { $lens_init };
    size_t n_lens = sizeof(lens) / sizeof(lens[0]);
    size_t page_sz = (size_t)sysconf(_SC_PAGESIZE);
    long cases_run = 0;
    for (size_t li = 0; li < n_lens; li++) {
        int64_t cur_len = lens[li];
        for (int pat = 0; pat < 3; pat++) {
            uint64_t seed_base = (uint64_t)(li + 1) * 1315423911ULL + (uint64_t)(pat + 1) * 2654435761ULL;
""")


def _selftest_param_bindings(sig: Dict[str, Any]) -> Tuple[Optional[List[Tuple[str, str]]], Optional[List[Dict[str, Any]]], str]:
    """把 Go 签名参数映射为差分程序的 C 形参与绑定描述；遇到不支持的类型返回原因。"""
    c_params: List[Tuple[str, str]] = []
    bindings: List[Dict[str, Any]] = []
    for idx, (pname, ptype) in enumerate(sig["params"]):
        if ptype.startswith("[]"):
            et = ptype[2:]
            if et not in _SELFTEST_ELEM_TYPES:
                return None, None, f"unsupported slice element type {ptype!r}"
            ct, esz, is_flt = _SELFTEST_ELEM_TYPES[et]
            ptr_name, len_name = f"a_{idx}_ptr", f"a_{idx}_len"
            c_params.extend([(f"{ct} *", ptr_name), ("int64_t", len_name)])
            bindings.append({"kind": "slice", "pname": pname, "ctype": ct, "elem_size": esz, "float": is_flt, "writable": True, "ptr": ptr_name, "len": len_name})
        elif ptype == "string":
            ptr_name, len_name = f"a_{idx}_ptr", f"a_{idx}_len"
            c_params.extend([("const uint8_t *", ptr_name), ("int64_t", len_name)])
            bindings.append({"kind": "slice", "pname": pname, "ctype": "uint8_t", "elem_size": 1, "float": False, "writable": False, "ptr": ptr_name, "len": len_name})
        elif ptype.startswith("*") and ptype[1:] in _SELFTEST_ELEM_TYPES:
            ct, esz, is_flt = _SELFTEST_ELEM_TYPES[ptype[1:]]
            ptr_name = f"a_{idx}_ptr"
            c_params.append((f"{ct} *", ptr_name))
            bindings.append({"kind": "ptr_elem", "pname": pname, "ctype": ct, "elem_size": esz, "float": is_flt, "ptr": ptr_name})
        elif ptype in _SIG_SCALARS:
            _, is_flt = _SIG_SCALARS[ptype]
            if ptype == "float64":
                ct = "double"
            elif ptype == "float32":
                ct = "float"
            elif ptype in ("uint", "uint64", "uintptr"):
                ct = "uint64_t"
            else:
                ct = "int64_t"
            sname = f"a_{idx}_val"
            c_params.append((ct, sname))
            bindings.append({"kind": "scalar", "pname": pname, "gotype": ptype, "ctype": ct, "float": is_flt, "var": sname})
        else:
            return None, None, f"unsupported parameter type {ptype!r} ({pname})"
    return c_params, bindings, ""


def _selftest_return_kind(sig: Dict[str, Any]) -> Tuple[str, str, str]:
    """把 Go 签名返回值映射为差分程序的 C 返回类别与类型；不支持时第三个元素给出原因。"""
    if not sig["results"]:
        return "void", "void", ""
    _, rtype = sig["results"][0]
    if rtype == "bool":
        return "bool", "uint8_t", ""
    if rtype == "float64":
        return "float64", "double", ""
    if rtype in ("uint64", "uint", "uintptr"):
        return "u64", "uint64_t", ""
    if rtype in _SIG_SCALARS and rtype != "float32":
        return "i64", "int64_t", ""
    return "", "", f"unsupported return type {rtype!r}"


def _selftest_binding_case_lines(
    idx: int,
    b: Dict[str, Any],
) -> Tuple[List[str], List[str], List[str], List[str], List[str]]:
    """生成一个参数绑定在单次用例中的 C 语句。

    返回 (准备语句, 参考调用实参, 候选调用实参, 缓冲比对语句, 释放语句)。
    """
    if b["kind"] == "slice":
        lines = [
            f"            size_t b_{idx}_bytes = (size_t)cur_len * (size_t){b['elem_size']};",
            f"            void *mr_{idx} = NULL, *mc_{idx} = NULL; size_t lr_{idx} = 0, lc_{idx} = 0;",
            f"            uint8_t *pr_{idx} = NULL, *pc_{idx} = NULL;",
            f"            if (alloc_guarded(b_{idx}_bytes, page_sz, &mr_{idx}, &lr_{idx}, &pr_{idx}) != 0) return 2;",
            f"            if (alloc_guarded(b_{idx}_bytes, page_sz, &mc_{idx}, &lc_{idx}, &pc_{idx}) != 0) return 2;",
            f"            fill_pattern(pr_{idx}, b_{idx}_bytes, pat, {1 if b['ctype']=='float' else 0}, {1 if b['ctype']=='double' else 0}, seed_base + {idx * 17 + 1});",
            f"            if (b_{idx}_bytes > 0) memcpy(pc_{idx}, pr_{idx}, b_{idx}_bytes);",
        ]
        compare: List[str] = []
        if b["writable"]:
            compare.append(
                f"            if (b_{idx}_bytes > 0 && memcmp(pr_{idx}, pc_{idx}, b_{idx}_bytes) != 0) {{"
                f" fprintf(stderr, \"{{\\\"status\\\":\\\"failed\\\",\\\"reason\\\":\\\"buffer_mismatch\\\",\\\"param\\\":\\\"{b['pname']}\\\",\\\"length\\\":%lld,\\\"pattern\\\":%d}}\\n\", (long long)cur_len, pat); return 1; }}"
            )
        cleanup = [f"            if (mr_{idx}) munmap(mr_{idx}, lr_{idx}); if (mc_{idx}) munmap(mc_{idx}, lc_{idx});"]
        return lines, [f"({b['ctype']} *)pr_{idx}", "cur_len"], [f"({b['ctype']} *)pc_{idx}", "cur_len"], compare, cleanup
    if b["kind"] == "ptr_elem":
        lines = [
            f"            void *mr_{idx} = NULL, *mc_{idx} = NULL; size_t lr_{idx} = 0, lc_{idx} = 0;",
            f"            uint8_t *pr_{idx} = NULL, *pc_{idx} = NULL;",
            f"            if (alloc_guarded({b['elem_size']}, page_sz, &mr_{idx}, &lr_{idx}, &pr_{idx}) != 0) return 2;",
            f"            if (alloc_guarded({b['elem_size']}, page_sz, &mc_{idx}, &lc_{idx}, &pc_{idx}) != 0) return 2;",
            f"            fill_pattern(pr_{idx}, {b['elem_size']}, pat, {1 if b['ctype']=='float' else 0}, {1 if b['ctype']=='double' else 0}, seed_base + {idx * 17 + 3});",
            f"            memcpy(pc_{idx}, pr_{idx}, {b['elem_size']});",
        ]
        compare = [
            f"            if (memcmp(pr_{idx}, pc_{idx}, {b['elem_size']}) != 0) {{"
            f" fprintf(stderr, \"{{\\\"status\\\":\\\"failed\\\",\\\"reason\\\":\\\"ptr_mismatch\\\",\\\"param\\\":\\\"{b['pname']}\\\",\\\"length\\\":%lld,\\\"pattern\\\":%d}}\\n\", (long long)cur_len, pat); return 1; }}"
        ]
        cleanup = [f"            if (mr_{idx}) munmap(mr_{idx}, lr_{idx}); if (mc_{idx}) munmap(mc_{idx}, lc_{idx});"]
        return lines, [f"({b['ctype']} *)pr_{idx}"], [f"({b['ctype']} *)pc_{idx}"], compare, cleanup
    gt = b["gotype"]
    if gt == "bool":
        line = f"            int64_t s_{idx} = (pat & 1) ? 1 : 0;"
    elif gt in ("float32", "float64"):
        line = f"            {b['ctype']} s_{idx} = ({b['ctype']})(pat == 0 ? 0.0 : (pat == 1 ? 1.5 : (double)(cur_len & 0xff) * 0.125));"
    elif gt in ("uint8", "byte"):
        line = f"            {b['ctype']} s_{idx} = ({b['ctype']})(pat == 0 ? 0 : (pat == 1 ? 0xff : (uint8_t)(cur_len ^ seed_base)));"
    else:
        line = f"            {b['ctype']} s_{idx} = ({b['ctype']})(pat == 0 ? 0 : (cur_len + pat));"
    return [line], [f"s_{idx}"], [f"s_{idx}"], [], []


def _selftest_return_compare_lines(
    ret_kind: str,
    ret_ctype: str,
    ref_args: List[str],
    cand_args: List[str],
) -> List[str]:
    """生成双方调用与返回值比对语句；void 返回只调用不比对。"""
    rc_args_ref = ", ".join(ref_args)
    rc_args_cand = ", ".join(cand_args)
    if ret_kind == "void":
        return [
            f"            fn_ref({rc_args_ref});",
            f"            fn_cand({rc_args_cand});",
        ]
    lines = [
        f"            {ret_ctype} r_ref = fn_ref({rc_args_ref});",
        f"            {ret_ctype} r_cand = fn_cand({rc_args_cand});",
    ]
    if ret_kind == "bool":
        lines.append(
            '            if ((r_ref != 0) != (r_cand != 0)) { fprintf(stderr, "{\\"status\\":\\"failed\\",\\"reason\\":\\"return_mismatch\\",\\"length\\":%lld,\\"pattern\\":%d,\\"ref\\":%d,\\"cand\\":%d}\\n", (long long)cur_len, pat, (int)(r_ref != 0), (int)(r_cand != 0)); return 1; }'
        )
    elif ret_kind == "float64":
        lines.append(
            '            if (!((isnan(r_ref) && isnan(r_cand)) || r_ref == r_cand || fabs(r_ref - r_cand) <= 1e-9 * fmax(1.0, fabs(r_ref)))) { fprintf(stderr, "{\\"status\\":\\"failed\\",\\"reason\\":\\"return_mismatch\\",\\"length\\":%lld,\\"pattern\\":%d,\\"ref\\":%g,\\"cand\\":%g}\\n", (long long)cur_len, pat, r_ref, r_cand); return 1; }'
        )
    elif ret_kind == "u64":
        lines.append(
            '            if (r_ref != r_cand) { fprintf(stderr, "{\\"status\\":\\"failed\\",\\"reason\\":\\"return_mismatch\\",\\"length\\":%lld,\\"pattern\\":%d,\\"ref\\":%llu,\\"cand\\":%llu}\\n", (long long)cur_len, pat, (unsigned long long)r_ref, (unsigned long long)r_cand); return 1; }'
        )
    else:
        lines.append(
            '            if (r_ref != r_cand) { fprintf(stderr, "{\\"status\\":\\"failed\\",\\"reason\\":\\"return_mismatch\\",\\"length\\":%lld,\\"pattern\\":%d,\\"ref\\":%lld,\\"cand\\":%lld}\\n", (long long)cur_len, pat, (long long)r_ref, (long long)r_cand); return 1; }'
        )
    return lines


def _selftest_case_body(bindings: List[Dict[str, Any]], ret_kind: str, ret_ctype: str) -> List[str]:
    """拼接单次 (长度, 图案) 用例的完整 C 语句：分配填充、双方调用、比对、释放。"""
    setup: List[str] = []
    ref_args: List[str] = []
    cand_args: List[str] = []
    compare: List[str] = []
    cleanup: List[str] = []
    for idx, b in enumerate(bindings):
        lines, ref_arg, cand_arg, cmp_lines, clup_lines = _selftest_binding_case_lines(idx, b)
        setup.extend(lines)
        ref_args.extend(ref_arg)
        cand_args.extend(cand_arg)
        compare.extend(cmp_lines)
        cleanup.extend(clup_lines)
    return setup + _selftest_return_compare_lines(ret_kind, ret_ctype, ref_args, cand_args) + compare + cleanup


def _generate_c_selftest_source(
    sig: Dict[str, Any],
    c_entry_name: str,
    lengths: List[int],
) -> Tuple[Optional[str], str]:
    """为支持的 Go 签名构建自包含的守护页 C 差分测试源码；不支持时返回 (None, 原因)。"""
    c_params, bindings, reason = _selftest_param_bindings(sig)
    if reason or c_params is None or bindings is None:
        return None, reason
    has_slice_or_ptr = any(b["kind"] in ("slice", "ptr_elem") for b in bindings)
    if not has_slice_or_ptr and not sig["results"]:
        return None, "signature has neither buffer parameters nor return value"

    ret_kind, ret_ctype, reason = _selftest_return_kind(sig)
    if reason:
        return None, reason

    fn_proto = ", ".join(f"{ct} {vn}" for ct, vn in c_params) or "void"
    lens_init = ", ".join(str(x) for x in lengths)
    src = _C_SELFTEST_TMPL.substitute(
        ret_ctype=ret_ctype, fn_proto=fn_proto, c_entry_name=c_entry_name, lens_init=lens_init,
    )
    body = _selftest_case_body(bindings, ret_kind, ret_ctype)
    tail = [
        "            cases_run++;",
        "        }",
        "    }",
        '    printf("{\\"cases_run\\":%ld}\\n", cases_run);',
        "    return 0;",
        "}",
    ]
    return src + "\n".join(body + tail) + "\n", ""


def _run_c_differential(
    cc: str,
    ref_c: Path,
    cand_c: Path,
    harness_src: str,
    extra_cflags: List[str],
    tier: str,
    march: str,
    vl_b: int,
    sorted_lens: List[int],
    warnings: List[Dict[str, Any]],
) -> Tuple[int, Dict[str, Any]]:
    """编译参考/候选共享库与差分测试程序并运行，返回 (退出码, 结果 JSON 字典)。"""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="asm2arm-cselftest-") as td_str:
        td = Path(td_str)
        ref_so = td / "libref.so"
        cand_so = td / "libcand.so"
        main_c = td / "selftest_main.c"
        bin_path = td / "selftest_bin"
        main_c.write_text(harness_src, encoding="utf-8")

        base_so_flags = ["-shared", "-fPIC", "-ffreestanding", "-fno-builtin", "-Wl,--no-undefined", *extra_cflags]
        for label, src_p, out_so, opt_flags in (
            ("ref", ref_c, ref_so, ["-O2", "-march=armv8-a"]),
            ("cand", cand_c, cand_so, ["-O3", f"-march={march}"]),
        ):
            c_proc = subprocess.run(
                [cc, *base_so_flags, *opt_flags, str(src_p), "-o", str(out_so)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, check=False,
            )
            if c_proc.returncode != 0 or not out_so.is_file():
                return 1, {
                    "status": "compile_failed",
                    "target": label,
                    "error": (c_proc.stdout or "").strip()[-1500:],
                }

        link_proc = subprocess.run(
            [cc, "-O2", str(main_c), "-ldl", "-lm", "-o", str(bin_path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, check=False,
        )
        if link_proc.returncode != 0 or not bin_path.is_file():
            return 1, {"status": "harness_compile_failed", "error": (link_proc.stdout or "").strip()[-1500:]}

        try:
            run_proc = subprocess.run(
                [str(bin_path), str(ref_so), str(cand_so)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30, check=False,
            )
        except subprocess.TimeoutExpired:
            return 1, {"status": "failed", "reason": "timeout"}

        elapsed_s = round(time.monotonic() - t0, 3)
        if run_proc.returncode != 0:
            err_detail: Dict[str, Any] = {
                "status": "failed", "returncode": run_proc.returncode,
                "elapsed_s": elapsed_s, "warnings": warnings,
            }
            if run_proc.returncode < 0:
                err_detail["reason"] = f"signal {-run_proc.returncode} (guard-page over-read/write or crash)"
            else:
                try:
                    err_detail.update(json.loads(run_proc.stderr.strip().splitlines()[-1]))
                except (ValueError, IndexError):
                    err_detail["reason"] = (run_proc.stderr or run_proc.stdout or "").strip()[-800:]
            return 1, err_detail

        try:
            info = json.loads((run_proc.stdout or "{}").strip().splitlines()[-1])
        except (ValueError, IndexError):
            info = {}
        return 0, {
            "status": "passed",
            "tier": tier,
            "march": march,
            "vl_bytes": vl_b or None,
            "cases_run": info.get("cases_run", len(sorted_lens) * 3),
            "elapsed_s": elapsed_s,
            "cc": cc,
            "warnings": warnings,
        }


def cmd_c_selftest(args: argparse.Namespace) -> int:
    """在生成 Plan 9 之前跑 C 参考与候选实现的守护页差分测试，输出 JSON 结果。"""
    arch = platform.machine().lower()
    if arch not in ("aarch64", "arm64"):
        out = {
            "status": "skipped_cross_host",
            "arch": arch,
            "reason": "c-selftest executes native aarch64 binaries and requires an arm64 host",
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0

    ref_c = args.ref.resolve()
    cand_c = args.cand.resolve()
    if not ref_c.is_file():
        raise Asm2ArmError(f"Reference C file not found: {ref_c}")
    if not cand_c.is_file():
        raise Asm2ArmError(f"Candidate C file not found: {cand_c}")

    work_dir = args.work_dir.resolve() if getattr(args, "work_dir", None) else None
    vl_info = detect_host_vl(args.vl, args.preflight, work_dir=work_dir)
    uses_sve = _tier_uses_sve(args.tier, args.march, args.features)
    if uses_sve and not vl_info.get("vl_bytes"):
        out = {"status": "vl_missing", "reason": "SVE selftest requires detectable VL or --vl", **vl_info}
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 2

    tc = resolve_toolchain(work_dir=work_dir, explicit_clang=args.custom_clang)
    cc_clang = tc.get("custom_clang") or shutil.which("clang")
    cc = cc_clang or shutil.which("gcc")
    if not cc:
        out = {"status": "tool_missing", "missing": ["clang/gcc"]}
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 2

    extra_cflags: List[str] = list(args.cflag or [])
    for inc in args.include_dir or []:
        extra_cflags.append(f"-I{inc.resolve()}")

    sig = _parse_go_sig(args.go_sig)
    ref_ast = _inspect_c_entry_ast(ref_c, cc_clang, extra_cflags, c_func=args.c_func) if cc_clang else None
    entry_stem = args.c_func or (ref_ast["name"] if ref_ast else None) or sig["name"]
    kernel = _derive_kernel(sig, entry_stem)
    warnings: List[Dict[str, Any]] = []
    if cc_clang:
        ref_skipped = _validate_c_entry_ast(ref_ast, kernel)
        cand_ast = _inspect_c_entry_ast(cand_c, cc_clang, extra_cflags, c_func=entry_stem)
        cand_skipped = _validate_c_entry_ast(cand_ast, kernel)
        for skipped in (ref_skipped, cand_skipped):
            if skipped:
                warnings.append({"code": "C_SIG_CHECK_SKIPPED", "detail": skipped})

    vl_b = int(vl_info.get("vl_bytes") or 0)
    lengths = set(_SELFTEST_DEFAULT_LENGTHS)
    if vl_b:
        lengths.update({vl_b - 1, vl_b, vl_b + 1, 2 * vl_b - 1, 2 * vl_b, 2 * vl_b + 1, 3 * vl_b})
    sorted_lens = sorted(x for x in lengths if x >= 0)

    harness_src, unsup_reason = _generate_c_selftest_source(sig, entry_stem, sorted_lens)
    if harness_src is None:
        out = {"status": "unsupported_sig", "reason": unsup_reason}
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0

    march = _march_for(args, args.tier, uses_sve)
    rc, out = _run_c_differential(
        cc, ref_c, cand_c, harness_src, extra_cflags, args.tier, march, vl_b, sorted_lens, warnings,
    )
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return rc


def _batch_variant_args(
    args: argparse.Namespace,
    manifest: Dict[str, Any],
    v: Dict[str, Any],
    tier: str,
    base_dir: Path,
) -> argparse.Namespace:
    """把清单里的单个变体条目展开成 _build_single 的参数；相对路径相对清单所在目录解析。"""

    def _res(p: Optional[str]) -> Optional[Path]:
        """把清单路径解析为绝对路径；空值保持 None。"""
        if not p:
            return None
        pp = Path(p)
        return pp if pp.is_absolute() else (base_dir / pp).resolve()

    return argparse.Namespace(
        mode=resolve_build_mode(
            v.get("mode") or manifest.get("mode"),
            args.work_dir.resolve() if getattr(args, "work_dir", None) else None,
            args.preflight,
        ),
        tier=tier,
        input=_res(v.get("input")),
        asm_input=_res(v.get("asm_input")),
        c_func=v.get("c_func"),
        go_sig=v.get("go_sig"),
        goproto=_res(v.get("goproto") or manifest.get("goproto")),
        tmpl=_res(v.get("tmpl") or manifest.get("tmpl")),
        package=v.get("package") or manifest.get("package") or args.package,
        output_dir=_res(v.get("output_dir")),
        out_s=_res(v.get("out_s")),
        out_go=_res(v.get("out_go")),
        march=v.get("march"),
        features=v.get("features"),
        include_dir=[Path(p) if Path(p).is_absolute() else (base_dir / p).resolve() for p in (manifest.get("include_dirs") or []) + (v.get("include_dirs") or [])],
        cflag=list(manifest.get("cflags") or []) + list(v.get("cflags") or []),
        build_tags=v.get("build_tags") or manifest.get("build_tags") or args.build_tags,
        go_bin=args.go_bin,
        no_go_wrapper=bool(v.get("no_go_wrapper") or manifest.get("no_go_wrapper")),
        compat_go=v.get("compat_go") or getattr(args, "compat_go", None),
        preflight=args.preflight,
        remarks=not bool(v.get("no_remarks")),
        allow_large_stack=bool(v.get("allow_large_stack")),
    )


def _drop_unvectorized_output(res: Dict[str, Any]) -> None:
    """未向量化过滤：删除该变体已写出的产物，删不掉时把错误记进回执的 unlink_errors。"""
    for p_str in (res.get("output_s"), res.get("output_go")):
        if p_str:
            try:
                Path(p_str).unlink(missing_ok=True)
            except OSError as exc:
                res.setdefault("unlink_errors", []).append(f"{p_str}: {exc}")
    res["status"] = "filtered_unvectorized"
    res["reason"] = "Vector tier missed loop vectorization; dropped to avoid duplicate scalar benchmark"


def cmd_batch(args: argparse.Namespace) -> int:
    """按清单批量构建各档位变体；best-effort 下单变体失败不中断，汇总输出 JSON。"""
    manifest_path = args.manifest.resolve()
    manifest = load_json_dict(manifest_path)
    if not manifest or not isinstance(manifest.get("variants"), list):
        raise Asm2ArmError(f"Batch manifest missing `variants` list: {manifest_path}")

    base_dir = manifest_path.parent
    work_dir = args.work_dir.resolve() if getattr(args, "work_dir", None) else None
    vl_info = detect_host_vl(args.vl or manifest.get("vl"), args.preflight, work_dir=work_dir)
    tc = resolve_toolchain(
        work_dir=work_dir,
        explicit_clang=args.custom_clang,
        explicit_tool=args.asm2arm_tool,
        explicit_link_ld=args.link_ld,
    )
    if not tc["ready"]:
        out = {"status": "tool_missing", "missing": tc["missing"], "setup_hint": tc["setup_hint"], **tc, **vl_info}
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 2

    best_effort = bool(getattr(args, "best_effort", False))
    drop_unvec = bool(getattr(args, "drop_unvectorized", False))
    results: List[Dict[str, Any]] = []
    for idx, v in enumerate(manifest["variants"]):
        tier = str(v.get("tier") or "neon")
        uses_sve = _tier_uses_sve(tier, v.get("march"), v.get("features"))
        if uses_sve and not vl_info.get("sve_supported") and args.skip_unavailable_sve:
            results.append({"tier": tier, "status": "skipped", "reason": "host_has_no_sve"})
            continue
        if uses_sve and not vl_info.get("vl_bytes"):
            if best_effort:
                results.append({"tier": tier, "status": "skipped", "reason": "vl_missing"})
                continue
            out = {"status": "vl_missing", "variant_index": idx, "tier": tier, **vl_info}
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 2

        v_args = _batch_variant_args(args, manifest, v, tier, base_dir)
        try:
            _require_persistent_output(v_args, str(v_args.mode).upper())
            res = _build_single(v_args, tc, vl_info)
        except Asm2ArmError as exc:
            if not best_effort:
                raise
            results.append({"tier": tier, "status": "failed", "error": str(exc)})
            continue

        if drop_unvec and tier in ("neon", "sve") and not v.get("keep_if_unvectorized"):
            has_missed = any(w.get("code") == "VECTORIZATION_MISSED" for w in (res.get("warnings") or []))
            if has_missed:
                _drop_unvectorized_output(res)
        results.append(res)

    passed_count = sum(1 for r in results if r.get("status") == "ok")
    failed_count = sum(1 for r in results if r.get("status") == "failed")
    out = {
        "status": "ok" if not failed_count else "partial",
        "vl_bytes": vl_info.get("vl_bytes"),
        "vl_bits": vl_info.get("vl_bits"),
        "vl_source": vl_info.get("vl_source"),
        "passed_count": passed_count,
        "failed_count": failed_count,
        "variants": results,
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0 if not failed_count else 1


def _add_common_tool_flags(p: argparse.ArgumentParser) -> None:
    """给子命令挂载公共工具参数：工作目录、preflight、VL 与工具路径覆盖。"""
    p.add_argument("--work-dir", type=Path, help="Task WORK_DIR for toolchain cache lookup")
    p.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes")
    p.add_argument("--vl", type=int, help="Explicit SVE vector length in bytes (16, 32, 64, ...)")
    p.add_argument("--custom-clang", help="Override Custom LLVM19 clang binary path")
    p.add_argument("--asm2arm-tool", help="Override asm2arm_tool binary path")
    p.add_argument("--link-ld", help="Override asm2arm_tool scripts/link.ld path")
    p.add_argument(
        "--compat-go",
        help="Older Go binary of the compat build: the .s is additionally assembled with it "
             "(default: host.tools.compat_go from --preflight); rejection is reported as GOASM_COMPAT_REJECTED",
    )


def _build_parser() -> argparse.ArgumentParser:
    """注册 check-env/setup/build/c-selftest/batch 子命令及其全部参数。"""
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_env = sub.add_parser("check-env", help="Probe host SVE VL, Custom LLVM19 (--go-frame), and asm2arm_tool")
    _add_common_tool_flags(p_env)
    p_env.add_argument("--strict", action="store_true", help="Exit 2 when toolchain is not ready")

    p_setup = sub.add_parser(
        "setup",
        help="Install asm2arm_tool into the unified tools root: sparse clone + scripts/build_tool.sh (LLVM 由该脚本安装)",
    )
    p_setup.add_argument("--work-dir", required=True, type=Path)
    p_setup.add_argument(
        "--tools-root", type=Path,
        help=f"统一工具目录（默认 {TOOLS_ROOT_DEFAULT}）：asm2arm_tool/ 与 custom-llvm-install/ 都装在这里，"
             "结果登记到 --manifest",
    )
    p_setup.add_argument("--prefix", type=Path, help="旧参数，等价于 --tools-root")
    p_setup.add_argument(
        "--asm2arm-repo",
        help=f"Git URL of repository holding {ASM2ARM_TOOL_SUBPATH} (default: manifest asm2arm_repo, else {ASM2ARM_REPO_DEFAULT})",
    )
    p_setup.add_argument(
        "--asm2arm-branch",
        help=f"Branch of the asm2arm repository (default: manifest asm2arm_branch, else {ASM2ARM_BRANCH_DEFAULT})",
    )
    p_setup.add_argument(
        "--asm2arm-ref",
        default="",
        help="Lock asm2arm_tool + loader/ to this tag or commit (default: tool-sources.json "
             "unofficial_go_deps.sonic_loader.pinned_ref; empty means unpinned)",
    )
    p_setup.add_argument(
        "--skip-build-tool-script",
        action="store_true",
        help="Skip running scripts/build_tool.sh (its dependencies are already installed)",
    )
    p_setup.add_argument("--script-timeout", type=int, default=3600, help="Timeout in seconds for scripts/build_tool.sh (default: 3600)")
    p_setup.add_argument("--force", action="store_true", help="Rebuild even if outputs already exist")
    p_setup.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help="Registry read for source URLs and updated with the result")
    p_setup.add_argument("--no-register", action="store_true", help="Do not write the toolchain into --manifest")

    p_bld = sub.add_parser("build", help="Compile C/.s and generate ARM64 Plan 9 (.s) or JIT code via asm2arm_tool")
    _add_common_tool_flags(p_bld)
    p_bld.add_argument(
        "--mode", choices=["SL", "JIT"], default=None,
        help="asm2arm_tool mode: SL (Plan 9 .s) or JIT. In a Sonic Native project it defaults to the mode "
             "confirmed as dep_sonic_native_mode and must not differ from it; elsewhere it defaults to SL",
    )
    p_bld.add_argument("--tier", choices=["scalar", "neon", "sve"], default="neon", help="Target ISA tier")
    p_bld.add_argument("--input", type=Path, help="Freestanding C input file")
    p_bld.add_argument("--asm-input", type=Path, help="Pre-compiled Custom Clang ARM64 .s input file")
    p_bld.add_argument("--c-func", help="Exported C symbol name (used to match .s file stem)")
    p_bld.add_argument("--package", default="pkg", help="Target Go package name")
    p_bld.add_argument(
        "--goproto", type=Path,
        help="--mode SL: Go file holding the public signature (its bodyless func is read as --go-sig)",
    )
    p_bld.add_argument(
        "--go-sig",
        help="--mode SL: public Go signature, e.g. 'func Sum(p []byte) int64'; the script derives the "
             "`__<c_func>` kernel declaration and the wrapper that calls it",
    )
    p_bld.add_argument(
        "--no-go-wrapper", dest="no_go_wrapper", action="store_true",
        help="--mode SL: emit only the kernel declaration, write the public Go wrapper by hand",
    )
    p_bld.add_argument("--tmpl", type=Path, help="Template .go.tmpl file for --mode JIT")
    p_bld.add_argument("--output-dir", type=Path, help="Directory for asm2arm_tool outputs")
    p_bld.add_argument("--out-s", type=Path, help="Copy generated SL *_arm64.s to this exact path")
    p_bld.add_argument("--out-go", type=Path, help="Copy generated SL *_subr_arm64.go to this exact path")
    p_bld.add_argument("--march", help="Override -march (default depends on --tier)")
    p_bld.add_argument("--features", help="Extra asm2arm_tool --features string (e.g. +sve,+dotprod)")
    p_bld.add_argument("-I", "--include-dir", action="append", type=Path, help="C header include dir (repeatable)")
    p_bld.add_argument("--cflag", action="append", help="Extra Custom Clang flag (repeatable)")
    p_bld.add_argument("--build-tags", default="arm64 && !noasmtest", help="Go build tag guard for SL outputs")
    p_bld.add_argument("--go", dest="go_bin", help="Verify generated SL .s with `go tool asm`")
    p_bld.add_argument("--no-remarks", dest="remarks", action="store_false", default=True, help="Disable -Rpass remarks")
    p_bld.add_argument("--allow-large-stack", action="store_true", help="Allow stack usage > 700B without failing pre-tool gate")

    p_st = sub.add_parser("c-selftest", help="Run fast C-vs-C differential + guard-page test before generating Plan 9")
    _add_common_tool_flags(p_st)
    p_st.add_argument("--ref", required=True, type=Path, help="Reference scalar C implementation")
    p_st.add_argument("--cand", required=True, type=Path, help="Candidate optimized C implementation")
    p_st.add_argument("--go-sig", required=True, help="Public Go signature to derive C test inputs/outputs")
    p_st.add_argument("--c-func", help="Exported C entry function name (auto-detected if omitted)")
    p_st.add_argument("--tier", choices=["scalar", "neon", "sve"], default="neon", help="Target ISA tier for candidate")
    p_st.add_argument("--march", help="Override -march for candidate")
    p_st.add_argument("--features", help="Extra target features (used to detect SVE requirement)")
    p_st.add_argument("-I", "--include-dir", action="append", type=Path, help="C header include dir (repeatable)")
    p_st.add_argument("--cflag", action="append", help="Extra C compiler flag (repeatable)")

    p_bat = sub.add_parser("batch", help="Build multiple scalar/neon/sve variants from a manifest JSON")
    _add_common_tool_flags(p_bat)
    p_bat.add_argument("--manifest", required=True, type=Path, help="Batch manifest JSON path")
    p_bat.add_argument("--package", default="pkg", help="Default Go package name")
    p_bat.add_argument("--build-tags", default="arm64 && !noasmtest", help="Default SL build tags")
    p_bat.add_argument("--go", dest="go_bin", help="Verify generated SL .s with `go tool asm`")
    p_bat.add_argument("--skip-unavailable-sve", action="store_true", help="Skip SVE variants if host lacks SVE")
    p_bat.add_argument("--best-effort", action="store_true", help="Continue building other variants when one fails static gates")
    p_bat.add_argument("--drop-unvectorized", action="store_true", help="Remove neon/sve outputs when Clang reports VECTORIZATION_MISSED")
    return ap


# 错误前缀到 JSON status 的映射；命中时退出码为 2，其余错误为 1。
_STATUS_ERRORS = (
    ("VL_MISSING", "vl_missing"), ("TOOL_MISSING", "tool_missing"),
    ("MODE_UNCONFIRMED", "mode_unconfirmed"), ("MODE_MISMATCH", "mode_mismatch"), ("MODE_REQUIRED", "mode_required"),
)


def main() -> int:
    """解析命令行并分发到子命令；把已知异常转换为 JSON 状态输出与对应退出码。"""
    args = _build_parser().parse_args()
    handlers = {
        "check-env": cmd_check_env,
        "setup": cmd_setup,
        "build": cmd_build,
        "c-selftest": cmd_c_selftest,
        "batch": cmd_batch,
    }
    try:
        handler = handlers.get(args.cmd)
        if handler is None:
            raise Asm2ArmError(f"Unknown command: {args.cmd}")
        return handler(args)
    except (Asm2ArmError, OSError, ValueError, subprocess.SubprocessError) as exc:
        status = next((name for key, name in _STATUS_ERRORS if key in str(exc)), None)
        if status:
            sys.stdout.write(json.dumps({"status": status, "error": str(exc)}, ensure_ascii=False, indent=2) + "\n")
            sys.stderr.write(f"asm2arm_build: {exc}\n")
            return 2
        sys.stderr.write(f"asm2arm_build: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
