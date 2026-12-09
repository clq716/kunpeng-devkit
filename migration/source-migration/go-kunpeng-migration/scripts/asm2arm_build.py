#!/usr/bin/env python3
"""Unified Custom LLVM19 (--go-frame) + asm2arm_tool driver for ARM64 Plan 9 (.s) & JIT.

Unifies C -> ARM64 Plan 9 assembly (`--mode SL`) and Sonic Native code generation
(`--mode JIT` / `--mode SL`), enforces host SVE vector-length (VL) detection and
propagation (`--vl=<bytes>`), checks `-mllvm=--go-frame` support, parses stack
usage / LLVM vectorization remarks, ensures Go 1.16+ dual build tags on SL
outputs, and verifies generated `.s` with `go tool asm`.

Python 3.9+ compatible, stdlib only.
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
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

try:
    import tool_registry as _tool_registry
except ImportError:
    _tool_registry = None

PR_SVE_GET_VL = 51
PR_SVE_VL_LEN_MASK = 0xFFFF
MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")
TOOLS_ROOT_DEFAULT = Path("/opt/kunpeng-migration/tools")
ASM2ARM_REPO_DEFAULT = "https://gitcode.com/clq716/sonic.git"
ASM2ARM_BRANCH_DEFAULT = "main"
ASM2ARM_TOOL_SUBPATH = "tools/asm2arm_tool"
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

_VEC_REMARK_RE = re.compile(
    r"^(?P<file>[^:\n]+):(?P<line>\d+):\d+:\s+remark:\s+(?P<msg>.+?)\s+\[-Rpass(?P<kind>-missed|-analysis)?=loop-vectorize\]$"
)


class Asm2ArmError(RuntimeError):
    pass


def to_legacy_build_tags(build_tags: str) -> str:
    """Convert Go 1.17+ `//go:build` expression into Go 1.16 `// +build` line."""
    s = " ".join(build_tags.strip().split())
    if "||" not in s and "(" not in s:
        return s.replace(" && ", ",")
    return s.replace(" && ", ",").replace(" || ", " ")


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "kernel"


def _load_json_dict(path: Optional[Path]) -> Dict[str, Any]:
    if path and path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
    return {}


def _validate_vl_bytes(raw_vl: Any, source: str) -> int:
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
    cpuinfo = Path("/proc/cpuinfo")
    if not cpuinfo.is_file():
        return False
    txt = cpuinfo.read_text(encoding="utf-8", errors="ignore")
    for m in re.finditer(r"(?m)^Features\s*:\s*(.+)$", txt):
        if "sve" in m.group(1).split():
            return True
    return False


def _parse_state_vl_choice(choice: str) -> Tuple[Optional[int], bool]:
    s = (choice or "").strip().lower()
    if not s:
        return None, False
    if s == "neon_only":
        return None, True
    m = re.fullmatch(r"(?:vl_)?(\d+)(?:b)?", s)
    if m:
        val = int(m.group(1))
        if 16 <= val <= 256 and (val % 16) == 0:
            return val, False
    return None, False


def _load_state_vl_decision(work_dir: Optional[Path], preflight_path: Optional[Path]) -> Optional[str]:
    wd = work_dir
    if wd is None and preflight_path is not None:
        try:
            pf_parent = preflight_path.resolve().parent
        except OSError:
            pf_parent = preflight_path.parent
        if pf_parent.name == "reports":
            wd = pf_parent.parent
    if wd is None:
        return None
    st = _load_json_dict(wd / "reports" / "migration_state.json")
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
    """Resolve host SVE VL in bytes: --vl > preflight.json > migration_state > prctl > procfs."""
    pf_doc = _load_json_dict(preflight_path)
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
        st_vl, neon_only = _parse_state_vl_choice(st_choice)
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
        return {
            "vl_bytes": proc_vl,
            "vl_bits": proc_vl * 8,
            "vl_source": "procfs",
            "sve_supported": sve_supported or True,
        }

    return {
        "vl_bytes": None,
        "vl_bits": None,
        "vl_source": "unknown",
        "sve_supported": sve_supported,
    }


def _pick_exe(candidates: List[str]) -> Optional[str]:
    for cand in candidates:
        if not cand:
            continue
        if "/" in cand:
            if os.access(cand, os.X_OK) and Path(cand).is_file():
                return str(Path(cand).resolve())
        else:
            found = shutil.which(cand)
            if found:
                return str(Path(found).resolve())
    return None


def _git_head(repo: Path) -> str:
    """`HEAD` commit of a cloned source tree, or "" when it is absent or unreadable."""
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


def _cmake_version(cmake_bin: str) -> Optional[Tuple[int, int]]:
    """`(major, minor)` from `cmake --version`, or None when it cannot be parsed."""
    try:
        proc = subprocess.run(
            [cmake_bin, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"cmake version (\d+)\.(\d+)", proc.stdout or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def _pick_file(candidates: List[str]) -> Optional[str]:
    for cand in candidates:
        if not cand:
            continue
        p = Path(cand)
        if p.is_file():
            return str(p.resolve())
    return None


def probe_custom_clang(clang_path: Optional[str]) -> Tuple[bool, str, str]:
    """Verify whether clang exists and supports `-mllvm=--go-frame` (rejects stock LLVM)."""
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


def resolve_toolchain(
    work_dir: Optional[Path] = None,
    manifest_path: Path = MANIFEST_DEFAULT,
    explicit_clang: Optional[str] = None,
    explicit_tool: Optional[str] = None,
    explicit_link_ld: Optional[str] = None,
) -> Dict[str, Any]:
    """Discover Custom LLVM19 (--go-frame), asm2arm_tool, link.ld, and cmake."""
    tc_cache_path = (work_dir / "build" / "asm2arm_toolchain.json") if work_dir else None
    tc_cache = _load_json_dict(tc_cache_path)
    manifest = _load_json_dict(manifest_path)

    clang_cands: List[str] = []
    if explicit_clang:
        ep = Path(explicit_clang)
        clang_cands.append(str(ep / "bin" / "clang") if ep.is_dir() else explicit_clang)
    if tc_cache.get("custom_clang"):
        clang_cands.append(str(tc_cache["custom_clang"]))
    for k in ("custom_llvm_clang",):
        val = manifest.get(k)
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
    clang_cands.append("clang")

    # Prefer a clang binary that actually supports `--go-frame` if multiple candidates exist.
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

    tool_cands: List[str] = []
    if explicit_tool:
        tool_cands.append(explicit_tool)
    if tc_cache.get("asm2arm_tool"):
        tool_cands.append(str(tc_cache["asm2arm_tool"]))
    for k in ("asm2arm_tool",):
        val = manifest.get(k)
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
    asm2arm_tool = _pick_exe(tool_cands)

    link_cands: List[str] = []
    if explicit_link_ld:
        link_cands.append(explicit_link_ld)
    if tc_cache.get("link_ld"):
        link_cands.append(str(tc_cache["link_ld"]))
    for k in ("asm2arm_link_ld",):
        val = manifest.get(k)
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
    link_ld = _pick_file(link_cands)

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

    return {
        "ready": len(missing) == 0,
        "missing": missing,
        "custom_clang": custom_clang,
        "custom_clang_version": clang_ver,
        "supports_go_frame": supports_go_frame,
        "go_frame_probe_detail": probe_detail,
        "asm2arm_tool": asm2arm_tool,
        "link_ld": link_ld,
        "cmake": cmake_bin,
        "toolchain_cache": str(tc_cache_path) if (tc_cache_path and tc_cache_path.is_file()) else None,
        "setup_hint": (
            "Run `asm2arm_build.py setup --work-dir <WORK_DIR>` once per machine (asm2arm_tool is cloned from "
            f"{ASM2ARM_REPO_DEFAULT} into /opt/kunpeng-migration/tools/asm2arm_tool and its dependencies are "
            "installed by scripts/build_tool.sh; add --custom-llvm-url for Custom LLVM19), or register "
            "`custom_llvm_clang`, `asm2arm_tool`, and `asm2arm_link_ld` in /opt/kunpeng-migration/manifest.json."
        ),
    }


def _run_checked(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 3600) -> str:
    with subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise Asm2ArmError(f"Command timed out after {timeout}s: {' '.join(cmd)}") from exc
    if proc.returncode != 0:
        raise Asm2ArmError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{(out or '').strip()[-1500:]}")
    return out or ""


def _atomic_write_manifest(manifest_path: Path, manifest: Dict[str, Any]) -> None:
    """Backup the current registry, then replace it atomically.

    `/opt/kunpeng-migration/manifest.json` is shared by every task on the machine, so a crash in
    the middle of a plain `write_text` would leave every task with a truncated registry.
    """
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    if manifest_path.is_file():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = manifest_path.with_name(f"{manifest_path.name}.bak-{stamp}")
        nth = 2
        while backup.exists():
            backup = manifest_path.with_name(f"{manifest_path.name}.bak-{stamp}-{nth}")
            nth += 1
        shutil.copy2(manifest_path, backup)
    tmp = manifest_path.with_name(f"{manifest_path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, manifest_path)


_REGISTRY_WRITE_ERRORS: Tuple[type, ...] = (OSError, ValueError)
if _tool_registry is not None:
    _REGISTRY_WRITE_ERRORS = (OSError, ValueError, _tool_registry.RegistryError)


def _register_toolchain(manifest_path: Path, cache_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Merge the toolchain into the machine-level manifest; every other key is kept as is."""
    manifest = _load_json_dict(manifest_path)
    before = json.dumps(manifest, sort_keys=True, ensure_ascii=False)
    for key in (
        "custom_llvm_clang", "asm2arm_tool", "asm2arm_link_ld", "asm2arm_repo", "asm2arm_branch",
        "custom_llvm_url", "custom_llvm_branch", "custom_llvm_commit", "asm2arm_commit",
    ):
        value = cache_doc.get(key)
        if value:
            manifest[key] = value
    manifest.setdefault("schema_version", 1)
    try:
        if _tool_registry is not None:
            _tool_registry.save_manifest(manifest_path, manifest)
        else:
            _atomic_write_manifest(manifest_path, manifest)
    except _REGISTRY_WRITE_ERRORS as exc:
        return {"registered": False, "manifest": str(manifest_path), "reason": str(exc)}
    return {
        "registered": True,
        "manifest": str(manifest_path),
        "changed": before != json.dumps(manifest, sort_keys=True, ensure_ascii=False),
    }


def _remove_tree(path: Path, work_dir: Path) -> bool:
    """Remove a build intermediate only when it is a real directory inside WORK_DIR."""
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        path.resolve().relative_to(work_dir)
        shutil.rmtree(path)
        return True
    except (OSError, ValueError):
        return False


def _find_tool_binary(root: Path, name: str = "asm2arm_tool", maxdepth: int = 6) -> Optional[Path]:
    """First executable named `name` under `root`; the clone layout decides where it lands."""
    if not root.is_dir():
        return None
    for path in sorted(root.rglob(name)):
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        if len(path.relative_to(root).parts) <= maxdepth:
            return path
    return None


def cmd_setup(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    manifest = _load_json_dict(args.manifest)
    # 统一工具目录：/opt/kunpeng-migration/tools；--prefix 是旧参数，保留兼容。
    tools_root = (args.tools_root or args.prefix or TOOLS_ROOT_DEFAULT).resolve()
    repo_url = args.asm2arm_repo or str(manifest.get("asm2arm_repo") or "") or ASM2ARM_REPO_DEFAULT
    repo_branch = args.asm2arm_branch or str(manifest.get("asm2arm_branch") or "") or ASM2ARM_BRANCH_DEFAULT
    llvm_url = args.custom_llvm_url or str(manifest.get("custom_llvm_url") or "")
    llvm_branch = args.custom_llvm_branch or str(manifest.get("custom_llvm_branch") or "") or "hw_dev"

    downloads = work_dir / "downloads"
    builds = work_dir / "build"
    tool_dir = tools_root / "asm2arm_tool"
    tool_src = tool_dir / ASM2ARM_TOOL_SUBPATH
    llvm_src = downloads / "custom-llvm"
    llvm_build = builds / "custom-llvm"
    tool_build = builds / "asm2arm_tool"
    llvm_install = tools_root / "custom-llvm-install"
    clang_bin = llvm_install / "bin" / "clang"
    source_link_ld = tool_src / "scripts" / "link.ld"
    build_script = tool_src / BUILD_TOOL_SCRIPT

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
        _run_checked([git_bin, "-C", str(tool_dir), "sparse-checkout", "set", ASM2ARM_TOOL_SUBPATH])
    if not tool_src.is_dir():
        raise Asm2ArmError(f"Expected {ASM2ARM_TOOL_SUBPATH} under {tool_dir} after cloning {repo_url}")
    if not source_link_ld.is_file():
        raise Asm2ArmError(f"Expected scripts/link.ld under {tool_src}")

    # 2) 装依赖：只执行 build_tool.sh。严禁读取或解析该脚本的内容来推断安装步骤。
    script_ran = False
    if not args.skip_build_tool_script:
        if not build_script.is_file():
            raise Asm2ArmError(
                f"Missing {build_script}; pass --skip-build-tool-script when its dependencies are already installed"
            )
        _run_checked(["bash", str(build_script)], cwd=tool_src, timeout=args.script_timeout)
        script_ran = True

    # 3) Custom LLVM19（可选）：给了仓库地址且本机还没有支持 --go-frame 的 clang 时才构建。
    need_llvm = bool(llvm_url) and (args.force or not probe_custom_clang(str(clang_bin))[0])
    if need_llvm:
        cmake_bin = _pick_exe(["cmake"])
        if not cmake_bin:
            raise Asm2ArmError("`cmake` (>=3.16) is required to build Custom LLVM19")
        if args.force and llvm_src.exists():
            shutil.rmtree(llvm_src)
        if not llvm_src.exists():
            downloads.mkdir(parents=True, exist_ok=True)
            _run_checked([git_bin, "clone", "--depth=1", "--branch", llvm_branch, llvm_url, str(llvm_src)])
        if args.force and llvm_build.exists():
            shutil.rmtree(llvm_build)
        builds.mkdir(parents=True, exist_ok=True)
        _run_checked([
            cmake_bin, "-S", str(llvm_src / "llvm"), "-B", str(llvm_build),
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_INSTALL_PREFIX={llvm_install}",
            "-DLLVM_ENABLE_PROJECTS=clang;lld",
            "-DLLVM_ABI_BREAKING_CHECKS=FORCE_OFF",
        ])
        _run_checked([cmake_bin, "--build", str(llvm_build), "--parallel", str(args.jobs)])
        _run_checked([cmake_bin, "--install", str(llvm_build)])

    # 4) 定位 asm2arm_tool：优先用源码树里 build_tool.sh 产出的可执行文件，
    #    找不到再按原路径用 cmake 基于 Custom LLVM19 构建。
    tool_bin = _find_tool_binary(tool_src)
    built_with_cmake = False
    if tool_bin is None:
        cmake_bin = _pick_exe(["cmake"])
        if not cmake_bin:
            raise Asm2ArmError("asm2arm_tool 二进制不在源码树中，且缺少 `cmake` (>=3.16) 无法构建")
        missing_build_deps: List[str] = []
        cmake_ver = _cmake_version(cmake_bin)
        if cmake_ver is not None and cmake_ver < (3, 16):
            missing_build_deps.append(f"cmake >= 3.16 (found {'.'.join(str(n) for n in cmake_ver)})")
        if not _pick_exe(["g++", "clang++"]):
            missing_build_deps.append("g++ or clang++")
        if not (_pick_exe(["make"]) or _pick_exe(["ninja"])):
            missing_build_deps.append("make or ninja")
        if not probe_custom_clang(str(clang_bin))[0]:
            missing_build_deps.append("Custom LLVM19 with --go-frame (pass --custom-llvm-url)")
        if missing_build_deps:
            raise Asm2ArmError(
                "asm2arm_tool 二进制不在源码树中，cmake 构建还缺少: " + ", ".join(missing_build_deps)
            )
        if args.force and tool_build.exists():
            shutil.rmtree(tool_build)
        _run_checked([
            cmake_bin, "-S", str(tool_src / "src"), "-B", str(tool_build),
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DLLVM_DIR={llvm_install / 'lib' / 'cmake' / 'llvm'}",
        ])
        _run_checked([cmake_bin, "--build", str(tool_build), "--parallel", str(args.jobs)])
        tool_bin = tool_dir / "asm2arm_tool"
        shutil.copy2(tool_build / "asm2arm_tool", tool_bin)
        os.chmod(tool_bin, 0o755)
        built_with_cmake = True

    # 5) 校验：跑真实命令，不只看文件存在。
    _run_checked([str(tool_bin), "--help"], timeout=30)

    ok_gf, clang_ver, det = probe_custom_clang(str(clang_bin))
    cache_doc = {
        "custom_clang": str(clang_bin.resolve()) if ok_gf else None,
        "custom_clang_version": clang_ver if ok_gf else "",
        "asm2arm_tool": str(tool_bin.resolve()),
        "link_ld": str(source_link_ld.resolve()),
        "asm2arm_repo": repo_url,
        "asm2arm_branch": repo_branch,
        "custom_llvm_url": llvm_url,
        "custom_llvm_branch": llvm_branch if llvm_url else "",
        # 分支会移动，同一分支两次构建可能编出不同的 clang；把实际 commit 记下来才能复现。
        "custom_llvm_commit": _git_head(llvm_src) if llvm_src.is_dir() else "",
        "asm2arm_commit": _git_head(tool_dir),
        "build_tool_script": str(build_script),
        "build_tool_script_ran": script_ran,
        "built_with_cmake": built_with_cmake,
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
    prefix_cache = tools_root / "asm2arm_toolchain.json"
    try:
        prefix_cache.write_text(cache_text, encoding="utf-8")
        result["toolchain_cache"] = str(prefix_cache)
    except OSError as exc:
        result["prefix_cache_error"] = str(exc)
    if not args.no_register:
        result["registration"] = _register_toolchain(args.manifest, cache_doc)
    if not args.keep_build:
        cleaned = [str(tree) for tree in (llvm_build, llvm_src, tool_build) if _remove_tree(tree, work_dir)]
        if downloads.is_dir() and not downloads.is_symlink() and not any(downloads.iterdir()):
            try:
                downloads.rmdir()
                cleaned.append(str(downloads))
            except OSError:
                pass
        if cleaned:
            result["cleaned"] = cleaned
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


def _extract_c_return_type(fn_qual_type: str) -> str:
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
    """Classify a C parameter/return type by Go ABI0 trampoline slot & register class."""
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
    cmd = [
        clang_path, "--target=aarch64-linux-gnu", "-ffreestanding", "-fsyntax-only",
        "-Xclang", "-ast-dump=json", *extra_cflags, str(c_path),
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60, check=False)
        if proc.returncode == 0:
            ast = json.loads(proc.stdout)
            target_res = c_path.resolve()
            cur_file: Optional[str] = None
            defs: List[Dict[str, Any]] = []
            for node in ast.get("inner", []):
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


def _validate_c_entry_ast(c_ast: Optional[Dict[str, Any]], kernel: Dict[str, Any]) -> None:
    """Validate C entry signature against the Go ABI0 kernel declaration before compiling."""
    if not c_ast:
        return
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


def _validate_clang_asm(
    asm_path: Path,
    stack_usage: List[Dict[str, Any]],
    allow_large_stack: bool = False,
) -> None:
    """Catch external libc/runtime calls and oversized frames before invoking asm2arm_tool."""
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


def _parse_clang_vec_remarks(diag_text: str) -> List[Dict[str, Any]]:
    by_loc: Dict[Tuple[str, int], Dict[str, Any]] = {}
    ordered: List[Tuple[str, int]] = []
    for raw in (diag_text or "").splitlines():
        m = _VEC_REMARK_RE.match(raw.strip())
        if not m:
            continue
        loc = (m.group("file"), int(m.group("line")))
        kind = m.group("kind") or ""
        msg = m.group("msg").strip()
        if loc not in by_loc:
            by_loc[loc] = {
                "file": Path(loc[0]).name,
                "line": loc[1],
                "status": "vectorized" if kind == "" else "missed",
                "message": msg,
            }
            ordered.append(loc)
        rec = by_loc[loc]
        if kind == "":
            rec["status"] = "vectorized"
            rec["message"] = msg
        elif kind == "-missed":
            rec["status"] = "missed"
            if not rec.get("analysis"):
                rec["message"] = msg
        elif kind == "-analysis":
            rec["status"] = "missed"
            rec["analysis"] = msg
            rec["message"] = msg
    return [by_loc[k] for k in ordered]


def _parse_stack_usage(su_path: Path) -> List[Dict[str, Any]]:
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
# Static-link Go glue
# ---------------------------------------------------------------------------
# `asm2arm_tool --mode SL` builds the Go-callable trampoline from the bodyless function named
# `__<c_func>` in the goproto file. The trampoline moves each argument from the caller's frame
# (an assembly-implemented function always uses the stack-based ABI0) into the C registers
# x0..x7 / d0..d7 and stores the first result back. It treats every slot as 8 bytes, so the
# kernel declaration derived below keeps one 8-byte slot per argument: slices and strings
# become (unsafe.Pointer, int), narrow integers become int64, and the Go wrapper converts.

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
    """Split a parameter list on commas that are not nested in brackets or parentheses."""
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
    """Parse `a, b int, c string`: names ahead of a typed item share its type."""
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
    """Classify one Go type by how it crosses the trampoline."""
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


def _derive_kernel(sig: Dict[str, Any], entry_name: str) -> Dict[str, Any]:
    """Turn the public Go signature into the `__<entry_name>` kernel declaration and its wrapper."""
    symbol = f"__{entry_name}"
    direct = sig["name"] == symbol
    params: List[Dict[str, Any]] = []
    sources: List[str] = []
    args: List[str] = []
    prelude: List[str] = []
    needs_unsafe = False
    int_regs = float_regs = 0

    for idx, (pname, ptype) in enumerate(sig["params"]):
        where = f"parameter #{idx + 1} ({pname})"
        info = _type_info(ptype, where)
        needs_unsafe = needs_unsafe or info["unsafe"]
        last = idx == len(sig["params"]) - 1

        def _add(name: str, ktype: str, arg: str, is_float: bool, source: str) -> None:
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
            _add(k_ptr, "unsafe.Pointer", k_ptr, False, pname)
            _add(k_len, "int", f"len({pname})", False, pname)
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
                _add(f"{pname}_val", "int64", f"{pname}_val", False, pname)
                continue
            else:
                if direct:
                    raise Asm2ArmError(f"SIG_KERNEL_NARROW_INT: {where} must be declared int64 on {symbol}()")
                _add(pname, "int64", f"int64({pname})", False, pname)
                continue
        _add(pname, ptype, pname, info["float"], pname)

    names = [p["name"] for p in params]
    dup = sorted({name for name in names if names.count(name) > 1})
    if dup:
        raise Asm2ArmError(f"SIG_NAME_COLLISION: kernel parameters clash after expansion: {', '.join(dup)}")
    if _KERNEL_RESULT in names and sig["results"]:
        raise Asm2ArmError(f"SIG_NAME_COLLISION: parameter {_KERNEL_RESULT!r} clashes with the result name")

    result: Optional[Dict[str, Any]] = None
    conv: Optional[str] = None
    if sig["results"]:
        _, rtype = sig["results"][0]
        info = _type_info(rtype, "result")
        needs_unsafe = needs_unsafe or info["unsafe"]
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
            result = {"type": "int64", "float": False}
        else:
            result = {"type": rtype, "float": info["float"]}

    plist = ", ".join(f"{p['name']} {p['type']}" for p in params)
    ksig = f"func {symbol}({plist})"
    if result:
        ksig += f" ({_KERNEL_RESULT} {result['type']})"

    wrapper: List[str] = []
    if not direct:
        wrapper.append(f"// {sig['name']} is the Go entry of the arm64 kernel {entry_name}; generated by asm2arm_build.py.")
        rlist = f" {sig['results'][0][1]}" if sig["results"] else ""
        call = f"{symbol}({', '.join(args)})"
        body = list(prelude)
        if result:
            # The kernel result keeps one 8-byte slot; narrow it to the public type here.
            ret = "kr" if "kr" not in dict(sig["params"]) else "_kr"
            body.append(f"\t{ret} := {call}")
            body.append(f"\treturn {(conv or '{r}').format(r=ret)}")
        else:
            body.append(f"\t{call}")
        wrapper.append(f"func {sig['name']}({', '.join(f'{n} {t}' for n, t in sig['params'])}){rlist} {{")
        wrapper.extend(body)
        wrapper.append("}")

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
    """Return the signature text of a bodyless `func` starting at `start`, else None."""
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
    """Take the Go signature from --go-sig, or from the bodyless funcs of the --goproto file."""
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
    return _parse_go_sig(decls[0][1])


def _write_goproto(kernel: Dict[str, Any], pkg_name: str, out_path: Path) -> None:
    lines = [f"package {pkg_name}", ""]
    if kernel["needs_unsafe"]:
        lines.extend(['import "unsafe"', ""])
    lines.extend(["//go:noescape", kernel["sig"]])
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _expected_trampoline(kernel: Dict[str, Any]) -> List[str]:
    """Exact instructions the tool must emit for the kernel declaration, normalized to single spaces."""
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
    """Fail unless the `.s` carries exactly the argument moves implied by the kernel declaration.

    The tool exits 0 and still writes files when the goproto has no `__<c_func>` declaration
    (it then emits an argument-less stub), so assemblability alone proves nothing.
    """
    norm = [" ".join(line.split()) for line in asm_path.read_text(encoding="utf-8", errors="ignore").splitlines()]
    missing = [line for line in _expected_trampoline(kernel) if line not in norm]
    if missing:
        raise Asm2ArmError(
            "TRAMPOLINE_MISMATCH: generated .s lacks the Go-to-C argument moves for "
            f"{kernel['sig']}; lines not found:\n  " + "\n  ".join(missing)
        )


def _normalize_sl_asm(asm_path: Path) -> None:
    """Write the entry's result store with an explicit offset, the form cmd/vet accepts."""
    text = asm_path.read_text(encoding="utf-8", errors="ignore")
    fixed = re.sub(r"(?m)^(\s*MOVD\s+R0,\s*)ret\(FP\)[ \t]*$", r"\1ret+0(FP)", text)
    if fixed != text:
        asm_path.write_text(fixed, encoding="utf-8")


_ADR_LABEL_RE = re.compile(r"^ADR\s+([A-Za-z_.$][\w.$]*)\s*,\s*R(\d+)$")
_ASM_LABEL_RE = re.compile(r"^([A-Za-z_.$][\w.$]*):$")
_BRANCH_LABEL_RE = re.compile(r"^(?:B[A-Z]*|CBZ|CBNZ|TBZ|TBNZ)\s+[A-Za-z_.$][\w.$]*$")
_ASM_OP_RE = re.compile(r"^([A-Z][A-Z0-9.]*)\s+(.+)$")
# A register-only operand never makes cmd/asm expand one line into several instructions; an
# immediate, a memory operand or a pseudo-register (FP, SB, g, PC) can, so those stay unknown.
_REG_OPERAND_RE = re.compile(r"^(?:R\d+|F\d+|V\d+|ZR|RSP)(?:\.(?:\d+[BHDQ]|[BHDQ]\d+))?Z?(?:<<\d+)?$")
_ADR_RANGE = 1 << 20


def _asm_line_kind(code: str) -> str:
    """Classify a code line as a zero-size `label`, a fixed 4-byte `ins4`, or size-`other`."""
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
    """Rewrite `ADR <label>, Rn` into the equivalent single `WORD`.

    cmd/asm of Go 1.16 rejects `ADR` with a label operand, so a NEON kernel that reaches its
    constant pool through ADR assembles with the project toolchain but fails in the compat
    build. The displacement is static: labels take no space and every instruction line between
    the two points is 4 bytes, whatever prologue the assembler inserts elsewhere. Lines whose
    size is not guaranteed (immediates, memory operands, pseudo-registers) leave the ADR
    untouched and are reported, so the compat build fails at assemble time instead of loading
    a wrong address.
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
    """Append the kernel declaration (and its public Go wrapper) to the companion Go file.

    The tool indents with spaces and leaves a trailing blank line; both are normalized here
    so the file stays gofmt-clean for repositories that check generated code.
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
    legacy = to_legacy_build_tags(build_tags)

    def _patch_file(p: Path, is_go: bool) -> None:
        txt = p.read_text(encoding="utf-8", errors="ignore")
        lines = txt.splitlines()
        head = "\n".join(lines[:25])
        has_provenance = "Code generated by asm2arm_tool" in head
        has_go_build = bool(re.search(r"(?m)^//go:build\s+", head))
        has_legacy = bool(re.search(r"(?m)^//\s*\+build\s+", head))

        prefix: List[str] = []
        if not has_provenance:
            prefix.append(f"// {header_comment}")
        if not has_go_build or not has_legacy:
            # Strip partial single tag line if only one form was emitted by tool
            cleaned: List[str] = []
            for idx, ln in enumerate(lines):
                if idx < 15 and (re.match(r"^//go:build\s+", ln) or re.match(r"^//\s*\+build\s+", ln)):
                    continue
                cleaned.append(ln)
            lines = cleaned
            prefix.extend([f"//go:build {build_tags}", f"// +build {legacy}", ""])
        if prefix:
            # Keep blank separator cleanly before `#include` or `package`
            if is_go and lines and lines[0] == "":
                lines = lines[1:]
            p.write_text("\n".join(prefix + lines) + "\n", encoding="utf-8")

    if asm_path.is_file():
        _patch_file(asm_path, is_go=False)
    if go_path and go_path.is_file():
        _patch_file(go_path, is_go=True)


def _assemble_with_go(asm_path: Path, go_bin: str) -> Tuple[bool, str, Optional[bytes]]:
    """Assemble a .s the way `go build` does; returns (ok, output, object bytes).

    `go_asm.h` is not shipped in GOROOT: cmd/go generates it per package (an empty file for
    asm-only packages) in the object dir, which it passes as the first `-I`. Mirror that, then
    add src/runtime (older releases keep go_asm.h there) and pkg/include (funcdata.h, textflag.h).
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
        gr = subprocess.run(
            [go_bin, "env", "GOROOT"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, check=False,
        )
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
    ok, output, _ = _assemble_with_go(asm_path, go_bin)
    if not ok:
        raise Asm2ArmError(f"Go assembler ({go_bin}) rejected generated .s:\n{output}")
    return True


def _check_adr_reencode(
    asm_path: Path, orig_text: str, final_text: str, go_bin: str, reencoded: int,
) -> str:
    """Prove the WORD spelling assembles to the same object as the tool's `ADR <label>` lines.

    A toolchain that accepts `ADR <label>` assembles both spellings from the same path and the
    objects must be byte-identical. Older toolchains cannot spell the original form; there the
    re-encoded file is the only assemblable one, so there is nothing to compare against.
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
    """The older Go used for compat builds: --compat-go, else host.tools.compat_go of --preflight."""
    explicit = getattr(args, "compat_go", None)
    if explicit:
        return explicit
    preflight = getattr(args, "preflight", None)
    doc = _load_json_dict(Path(preflight)) if preflight else {}
    path = ((doc.get("host") or {}).get("tools") or {}).get("compat_go")
    return path if isinstance(path, str) and path else None


def _build_single(
    args: argparse.Namespace,
    tc: Dict[str, Any],
    vl_info: Dict[str, Any],
) -> Dict[str, Any]:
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

    clang_path = tc["custom_clang"]
    tool_path = tc["asm2arm_tool"]
    link_ld = tc["link_ld"]

    extra_cflags: List[str] = list(args.cflag or [])
    for inc in args.include_dir or []:
        extra_cflags.append(f"-I{inc.resolve()}")

    if args.march:
        march = args.march
        if uses_sve and "+sve" not in march.lower():
            march = f"{march}+sve"
    elif tier == "scalar":
        march = "armv8-a"
    elif tier == "sve":
        march = "armv8-a+sve"
    else:
        march = "armv8-a+simd"

    with tempfile.TemporaryDirectory(prefix="asm2arm-work-") as td_str:
        td = Path(td_str)
        kernel: Optional[Dict[str, Any]] = None
        if args.input:
            in_c = args.input.resolve()
            if not in_c.is_file():
                raise Asm2ArmError(f"Input C file not found: {in_c}")
            c_ast = _inspect_c_entry_ast(in_c, clang_path, extra_cflags, c_func=args.c_func)
            entry_stem = args.c_func or (c_ast["name"] if c_ast else None) or in_c.stem
            if mode == "SL":
                kernel = _derive_kernel(_load_public_sig(args, entry_stem), entry_stem)
                _validate_c_entry_ast(c_ast, kernel)
            asm_file = td / f"{entry_stem}.s"

            clang_cmd = [clang_path, *BASE_CLANG_FLAGS, f"-march={march}"]
            if tier == "scalar":
                clang_cmd.extend(["-fno-vectorize", "-fno-slp-vectorize", "-mllvm=--enable-shrink-wrap=0"])
            elif uses_sve:
                clang_cmd.extend(["-mllvm", "-disable-constant-hoisting", "-fno-addrsig", "-no-integrated-as"])
            else:
                clang_cmd.append("-mllvm=--enable-shrink-wrap=0")

            want_remarks = bool(args.remarks and tier != "scalar")
            if want_remarks:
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
            vec_remarks = _parse_clang_vec_remarks(c_proc.stdout or "")
            su_path = td / f"{entry_stem}.su"
            stack_usage = _parse_stack_usage(su_path)
            _validate_clang_asm(asm_file, stack_usage, allow_large_stack=bool(getattr(args, "allow_large_stack", False)))
        else:
            in_s = args.asm_input.resolve()
            if not in_s.is_file():
                raise Asm2ArmError(f"Input .s file not found: {in_s}")
            entry_stem = args.c_func or in_s.stem
            asm_file = td / f"{entry_stem}.s"
            shutil.copy2(in_s, asm_file)
            clang_cmd = []
            vec_remarks = []
            stack_usage = []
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

        if args.output_dir:
            stage_out = args.output_dir.resolve()
            stage_out.mkdir(parents=True, exist_ok=True)
        else:
            stage_out = td / "out"
            stage_out.mkdir(parents=True, exist_ok=True)

        tool_cmd = [tool_path, "--mode", mode]
        if mode == "SL":
            # The tool builds the trampoline from the bodyless `__<c_func>` declaration.
            if kernel is None:
                kernel = _derive_kernel(_load_public_sig(args, entry_stem), entry_stem)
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
            "--link-ld", str(link_ld),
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

        out_s: Optional[Path] = None
        out_go: Optional[Path] = None
        go_asm_verified = False
        word_count = 0
        adr_report: Dict[str, Any] = {"reencoded": 0, "kept": []}
        adr_equivalence: Optional[str] = None
        compat_go: Optional[str] = None
        compat_go_asm_verified: Optional[bool] = None

        if mode == "SL":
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
            if kernel is None:
                raise Asm2ArmError("internal error: SL build derived no kernel declaration")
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

            if args.go_bin:
                _verify_go_asm(src_s, args.go_bin)
                go_asm_verified = True
                adr_equivalence = _check_adr_reencode(src_s, orig_text, final_text, args.go_bin, adr_report["reencoded"])

            # The compat toolchain is older than the project one; a kernel it cannot assemble
            # must be known here rather than in the phase 5 compat build.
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

            if args.out_s:
                out_s = args.out_s.resolve()
                out_s.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_s, out_s)
            else:
                out_s = src_s

            if src_go:
                if args.out_go:
                    out_go = args.out_go.resolve()
                    out_go.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_go, out_go)
                else:
                    out_go = src_go

            word_count = len(re.findall(r"(?m)^\s*WORD\s+\$", final_text))
        else:
            # Also enforce dual build tags on generated JIT *_text_arm64.go if missing
            for gp in generated_files:
                if gp.name.endswith("_arm64.go"):
                    _ensure_sl_headers(
                        Path("/nonexistent"),
                        gp,
                        args.build_tags,
                        f"Code generated by asm2arm_tool via asm2arm_build.py (mode=JIT, tier={tier}); DO NOT EDIT.",
                    )

        return {
            "status": "ok",
            "mode": mode,
            "tier": tier,
            "entry_stem": entry_stem,
            "go_name": kernel["public_name"] if kernel else None,
            "kernel_symbol": kernel["symbol"] if kernel else None,
            "kernel_sig": kernel["sig"] if kernel else None,
            "kernel_params": [
                {"name": p["name"], "type": p["type"], "source": src}
                for p, src in zip(kernel["params"], kernel["sources"])
            ] if kernel else None,
            "wrapper_generated": bool(kernel and kernel["wrapper"] and not args.no_go_wrapper),
            "trampoline_verified": mode == "SL",
            "adr_labels_reencoded": adr_report["reencoded"] if mode == "SL" else None,
            "adr_equivalence": adr_equivalence,
            "compat_go": compat_go,
            "compat_go_asm_verified": compat_go_asm_verified,
            "march": march,
            "vl_bytes": vl_bytes if uses_sve else vl_info.get("vl_bytes"),
            "vl_bits": (vl_bytes * 8) if (uses_sve and vl_bytes) else vl_info.get("vl_bits"),
            "vl_source": vl_info.get("vl_source"),
            "custom_clang": clang_path,
            "clang_cmd": clang_cmd,
            "asm2arm_tool": tool_path,
            "asm2arm_cmd": tool_cmd,
            "output_dir": str(stage_out) if args.output_dir else None,
            "output_s": str(out_s) if out_s else None,
            "output_go": str(out_go) if out_go else None,
            "output_files": [str(p) for p in generated_files] if args.output_dir else [str(p) for p in (out_s, out_go) if p],
            "word_count": word_count,
            "go_asm_verified": go_asm_verified,
            "stack_usage": stack_usage,
            "vectorize_remarks": vec_remarks,
            "warnings": warnings,
        }


def cmd_check_env(args: argparse.Namespace) -> int:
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
    if not args.input and not args.asm_input:
        raise Asm2ArmError("One of `--input` (.c) or `--asm-input` (.s) is required")
    if args.mode.upper() == "SL" and not args.output_dir and not args.out_s:
        raise Asm2ArmError("`--mode SL` requires `--output-dir` or `--out-s`")
    if args.mode.upper() == "JIT" and not args.output_dir:
        raise Asm2ArmError("`--mode JIT` requires `--output-dir`")

    work_dir = args.work_dir.resolve() if getattr(args, "work_dir", None) else None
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


def _generate_c_selftest_source(
    sig: Dict[str, Any],
    c_entry_name: str,
    lengths: List[int],
) -> Tuple[Optional[str], str]:
    """Build a self-contained guard-paged C differential harness for supported Go signatures."""
    c_params: List[Tuple[str, str]] = []
    bindings: List[Dict[str, Any]] = []
    for idx, (pname, ptype) in enumerate(sig["params"]):
        if ptype.startswith("[]"):
            et = ptype[2:]
            if et not in _SELFTEST_ELEM_TYPES:
                return None, f"unsupported slice element type {ptype!r}"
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
            return None, f"unsupported parameter type {ptype!r} ({pname})"

    has_slice_or_ptr = any(b["kind"] in ("slice", "ptr_elem") for b in bindings)
    if not has_slice_or_ptr and not sig["results"]:
        return None, "signature has neither buffer parameters nor return value"

    ret_kind = "void"
    ret_ctype = "void"
    if sig["results"]:
        _, rtype = sig["results"][0]
        if rtype == "bool":
            ret_kind, ret_ctype = "bool", "uint8_t"
        elif rtype == "float64":
            ret_kind, ret_ctype = "float64", "double"
        elif rtype in ("uint64", "uint", "uintptr"):
            ret_kind, ret_ctype = "u64", "uint64_t"
        elif rtype in _SIG_SCALARS and rtype != "float32":
            ret_kind, ret_ctype = "i64", "int64_t"
        else:
            return None, f"unsupported return type {rtype!r}"

    fn_proto = ", ".join(f"{ct} {vn}" for ct, vn in c_params) or "void"
    lens_init = ", ".join(str(x) for x in lengths)

    lines = [
        "#define _GNU_SOURCE",
        "#include <dlfcn.h>",
        "#include <math.h>",
        "#include <stdint.h>",
        "#include <stdio.h>",
        "#include <stdlib.h>",
        "#include <string.h>",
        "#include <sys/mman.h>",
        "#include <unistd.h>",
        "",
        f"typedef {ret_ctype} (*kp_fn_t)({fn_proto});",
        "",
        "static uint64_t xorshift64(uint64_t *s) {",
        "    uint64_t x = *s;",
        "    x ^= x << 13; x ^= x >> 7; x ^= x << 17;",
        "    *s = x ? x : 0x9e3779b97f4a7c15ULL;",
        "    return *s;",
        "}",
        "",
        "static int alloc_guarded(size_t n_bytes, size_t page_sz, void **map_base, size_t *map_len, uint8_t **tail_ptr) {",
        "    if (n_bytes == 0) { *map_base = NULL; *map_len = 0; *tail_ptr = NULL; return 0; }",
        "    size_t data_pages = (n_bytes + page_sz - 1) / page_sz;",
        "    size_t total = (data_pages + 1) * page_sz;",
        "    void *m = mmap(NULL, total, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);",
        "    if (m == MAP_FAILED) return -1;",
        "    if (mprotect((uint8_t *)m + data_pages * page_sz, page_sz, PROT_NONE) != 0) { munmap(m, total); return -1; }",
        "    *map_base = m; *map_len = total; *tail_ptr = (uint8_t *)m + data_pages * page_sz - n_bytes;",
        "    return 0;",
        "}",
        "",
        "static void fill_pattern(uint8_t *buf, size_t n_bytes, int pat, int is_float32, int is_float64, uint64_t seed) {",
        "    if (!buf || n_bytes == 0) return;",
        "    if (is_float32) {",
        "        size_t cnt = n_bytes / 4; float *p = (float *)buf; uint64_t rng = seed ? seed : 1;",
        "        for (size_t i = 0; i < cnt; i++) p[i] = pat == 0 ? 0.0f : (pat == 1 ? 1.5f : (float)((int32_t)(xorshift64(&rng) & 0xff) - 128) * 0.25f);",
        "        return;",
        "    }",
        "    if (is_float64) {",
        "        size_t cnt = n_bytes / 8; double *p = (double *)buf; uint64_t rng = seed ? seed : 1;",
        "        for (size_t i = 0; i < cnt; i++) p[i] = pat == 0 ? 0.0 : (pat == 1 ? 1.5 : (double)((int32_t)(xorshift64(&rng) & 0xff) - 128) * 0.25);",
        "        return;",
        "    }",
        "    if (pat == 0) { memset(buf, 0, n_bytes); return; }",
        "    if (pat == 1) { memset(buf, 0xff, n_bytes); return; }",
        "    uint64_t rng = seed ? seed : 1;",
        "    for (size_t i = 0; i < n_bytes; i++) buf[i] = (uint8_t)(xorshift64(&rng) & 0xff);",
        "}",
        "",
        "int main(int argc, char **argv) {",
        "    if (argc < 3) return 2;",
        "    void *h_ref = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);",
        "    void *h_cand = dlopen(argv[2], RTLD_NOW | RTLD_LOCAL);",
        "    if (!h_ref || !h_cand) { fprintf(stderr, \"SELFTEST_DLOPEN: %s\\n\", dlerror()); return 2; }",
        f"    kp_fn_t fn_ref = (kp_fn_t)dlsym(h_ref, \"{c_entry_name}\");",
        f"    kp_fn_t fn_cand = (kp_fn_t)dlsym(h_cand, \"{c_entry_name}\");",
        "    if (!fn_ref || !fn_cand) { fprintf(stderr, \"SELFTEST_DLSYM: missing entry\\n\"); return 2; }",
        f"    const int64_t lens[] = {{ {lens_init} }};",
        "    size_t n_lens = sizeof(lens) / sizeof(lens[0]);",
        "    size_t page_sz = (size_t)sysconf(_SC_PAGESIZE);",
        "    long cases_run = 0;",
        "    for (size_t li = 0; li < n_lens; li++) {",
        "        int64_t cur_len = lens[li];",
        "        for (int pat = 0; pat < 3; pat++) {",
        "            uint64_t seed_base = (uint64_t)(li + 1) * 1315423911ULL + (uint64_t)(pat + 1) * 2654435761ULL;",
    ]

    ref_call_args: List[str] = []
    cand_call_args: List[str] = []
    cleanup_stmts: List[str] = []
    compare_stmts: List[str] = []

    for idx, b in enumerate(bindings):
        if b["kind"] == "slice":
            lines.extend([
                f"            size_t b_{idx}_bytes = (size_t)cur_len * (size_t){b['elem_size']};",
                f"            void *mr_{idx} = NULL, *mc_{idx} = NULL; size_t lr_{idx} = 0, lc_{idx} = 0;",
                f"            uint8_t *pr_{idx} = NULL, *pc_{idx} = NULL;",
                f"            if (alloc_guarded(b_{idx}_bytes, page_sz, &mr_{idx}, &lr_{idx}, &pr_{idx}) != 0) return 2;",
                f"            if (alloc_guarded(b_{idx}_bytes, page_sz, &mc_{idx}, &lc_{idx}, &pc_{idx}) != 0) return 2;",
                f"            fill_pattern(pr_{idx}, b_{idx}_bytes, pat, {1 if b['ctype']=='float' else 0}, {1 if b['ctype']=='double' else 0}, seed_base + {idx * 17 + 1});",
                f"            if (b_{idx}_bytes > 0) memcpy(pc_{idx}, pr_{idx}, b_{idx}_bytes);",
            ])
            ref_call_args.extend([f"({b['ctype']} *)pr_{idx}", "cur_len"])
            cand_call_args.extend([f"({b['ctype']} *)pc_{idx}", "cur_len"])
            if b["writable"]:
                compare_stmts.append(
                    f"            if (b_{idx}_bytes > 0 && memcmp(pr_{idx}, pc_{idx}, b_{idx}_bytes) != 0) {{"
                    f" fprintf(stderr, \"{{\\\"status\\\":\\\"failed\\\",\\\"reason\\\":\\\"buffer_mismatch\\\",\\\"param\\\":\\\"{b['pname']}\\\",\\\"length\\\":%lld,\\\"pattern\\\":%d}}\\n\", (long long)cur_len, pat); return 1; }}"
                )
            cleanup_stmts.append(f"            if (mr_{idx}) munmap(mr_{idx}, lr_{idx}); if (mc_{idx}) munmap(mc_{idx}, lc_{idx});")
        elif b["kind"] == "ptr_elem":
            lines.extend([
                f"            void *mr_{idx} = NULL, *mc_{idx} = NULL; size_t lr_{idx} = 0, lc_{idx} = 0;",
                f"            uint8_t *pr_{idx} = NULL, *pc_{idx} = NULL;",
                f"            if (alloc_guarded({b['elem_size']}, page_sz, &mr_{idx}, &lr_{idx}, &pr_{idx}) != 0) return 2;",
                f"            if (alloc_guarded({b['elem_size']}, page_sz, &mc_{idx}, &lc_{idx}, &pc_{idx}) != 0) return 2;",
                f"            fill_pattern(pr_{idx}, {b['elem_size']}, pat, {1 if b['ctype']=='float' else 0}, {1 if b['ctype']=='double' else 0}, seed_base + {idx * 17 + 3});",
                f"            memcpy(pc_{idx}, pr_{idx}, {b['elem_size']});",
            ])
            ref_call_args.append(f"({b['ctype']} *)pr_{idx}")
            cand_call_args.append(f"({b['ctype']} *)pc_{idx}")
            compare_stmts.append(
                f"            if (memcmp(pr_{idx}, pc_{idx}, {b['elem_size']}) != 0) {{"
                f" fprintf(stderr, \"{{\\\"status\\\":\\\"failed\\\",\\\"reason\\\":\\\"ptr_mismatch\\\",\\\"param\\\":\\\"{b['pname']}\\\",\\\"length\\\":%lld,\\\"pattern\\\":%d}}\\n\", (long long)cur_len, pat); return 1; }}"
            )
            cleanup_stmts.append(f"            if (mr_{idx}) munmap(mr_{idx}, lr_{idx}); if (mc_{idx}) munmap(mc_{idx}, lc_{idx});")
        else:
            gt = b["gotype"]
            if gt == "bool":
                lines.append(f"            int64_t s_{idx} = (pat & 1) ? 1 : 0;")
            elif gt in ("float32", "float64"):
                lines.append(f"            {b['ctype']} s_{idx} = ({b['ctype']})(pat == 0 ? 0.0 : (pat == 1 ? 1.5 : (double)(cur_len & 0xff) * 0.125));")
            elif gt in ("uint8", "byte"):
                lines.append(f"            {b['ctype']} s_{idx} = ({b['ctype']})(pat == 0 ? 0 : (pat == 1 ? 0xff : (uint8_t)(cur_len ^ seed_base)));")
            else:
                lines.append(f"            {b['ctype']} s_{idx} = ({b['ctype']})(pat == 0 ? 0 : (cur_len + pat));")
            ref_call_args.append(f"s_{idx}")
            cand_call_args.append(f"s_{idx}")

    rc_args_ref = ", ".join(ref_call_args)
    rc_args_cand = ", ".join(cand_call_args)
    if ret_kind == "void":
        lines.append(f"            fn_ref({rc_args_ref});")
        lines.append(f"            fn_cand({rc_args_cand});")
    else:
        lines.append(f"            {ret_ctype} r_ref = fn_ref({rc_args_ref});")
        lines.append(f"            {ret_ctype} r_cand = fn_cand({rc_args_cand});")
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
    lines.extend(compare_stmts)
    lines.extend(cleanup_stmts)
    lines.extend([
        "            cases_run++;",
        "        }",
        "    }",
        '    printf("{\\"cases_run\\":%ld}\\n", cases_run);',
        "    return 0;",
        "}",
    ])
    return "\n".join(lines) + "\n", ""


def cmd_c_selftest(args: argparse.Namespace) -> int:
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
    if cc_clang:
        _validate_c_entry_ast(ref_ast, kernel)
        cand_ast = _inspect_c_entry_ast(cand_c, cc_clang, extra_cflags, c_func=entry_stem)
        _validate_c_entry_ast(cand_ast, kernel)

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

    march = args.march or ("armv8-a+sve" if uses_sve else ("armv8-a+simd" if args.tier == "neon" else "armv8-a"))
    if uses_sve and "+sve" not in march.lower():
        march = f"{march}+sve"

    import time as _time
    t0 = _time.monotonic()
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
                out = {
                    "status": "compile_failed",
                    "target": label,
                    "error": (c_proc.stdout or "").strip()[-1500:],
                }
                sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
                return 1

        link_proc = subprocess.run(
            [cc, "-O2", str(main_c), "-ldl", "-lm", "-o", str(bin_path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, check=False,
        )
        if link_proc.returncode != 0 or not bin_path.is_file():
            out = {"status": "harness_compile_failed", "error": (link_proc.stdout or "").strip()[-1500:]}
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 1

        try:
            run_proc = subprocess.run(
                [str(bin_path), str(ref_so), str(cand_so)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30, check=False,
            )
        except subprocess.TimeoutExpired:
            out = {"status": "failed", "reason": "timeout"}
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 1

        elapsed_s = round(_time.monotonic() - t0, 3)
        if run_proc.returncode != 0:
            err_detail: Dict[str, Any] = {"status": "failed", "returncode": run_proc.returncode, "elapsed_s": elapsed_s}
            if run_proc.returncode < 0:
                err_detail["reason"] = f"signal {-run_proc.returncode} (guard-page over-read/write or crash)"
            else:
                try:
                    err_detail.update(json.loads(run_proc.stderr.strip().splitlines()[-1]))
                except (ValueError, IndexError):
                    err_detail["reason"] = (run_proc.stderr or run_proc.stdout or "").strip()[-800:]
            sys.stdout.write(json.dumps(err_detail, ensure_ascii=False, indent=2) + "\n")
            return 1

        try:
            info = json.loads((run_proc.stdout or "{}").strip().splitlines()[-1])
        except (ValueError, IndexError):
            info = {}
        out = {
            "status": "passed",
            "tier": args.tier,
            "march": march,
            "vl_bytes": vl_b or None,
            "cases_run": info.get("cases_run", len(sorted_lens) * 3),
            "elapsed_s": elapsed_s,
            "cc": cc,
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0


def cmd_batch(args: argparse.Namespace) -> int:
    manifest_path = args.manifest.resolve()
    manifest = _load_json_dict(manifest_path)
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

        def _res(p: Optional[str]) -> Optional[Path]:
            if not p:
                return None
            pp = Path(p)
            return pp if pp.is_absolute() else (base_dir / pp).resolve()

        v_args = argparse.Namespace(
            mode=v.get("mode") or manifest.get("mode") or "SL",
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
        try:
            res = _build_single(v_args, tc, vl_info)
        except Asm2ArmError as exc:
            if not best_effort:
                raise
            results.append({"tier": tier, "status": "failed", "error": str(exc)})
            continue

        if drop_unvec and tier in ("neon", "sve") and not v.get("keep_if_unvectorized"):
            has_missed = any(w.get("code") == "VECTORIZATION_MISSED" for w in (res.get("warnings") or []))
            if has_missed:
                for p_str in (res.get("output_s"), res.get("output_go")):
                    if p_str:
                        try:
                            Path(p_str).unlink(missing_ok=True)
                        except OSError:
                            pass
                res["status"] = "filtered_unvectorized"
                res["reason"] = "Vector tier missed loop vectorization; dropped to avoid duplicate scalar benchmark"
        results.append(res)

    passed_count = sum(1 for r in results if r.get("status") == "ok")
    out = {
        "status": "ok",
        "vl_bytes": vl_info.get("vl_bytes"),
        "vl_bits": vl_info.get("vl_bits"),
        "vl_source": vl_info.get("vl_source"),
        "passed_count": passed_count,
        "variants": results,
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0


def _add_common_tool_flags(p: argparse.ArgumentParser) -> None:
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_env = sub.add_parser("check-env", help="Probe host SVE VL, Custom LLVM19 (--go-frame), and asm2arm_tool")
    _add_common_tool_flags(p_env)
    p_env.add_argument("--strict", action="store_true", help="Exit 2 when toolchain is not ready")

    p_setup = sub.add_parser(
        "setup",
        help="Install asm2arm_tool into the unified tools root (clone + scripts/build_tool.sh) and optionally build Custom LLVM19",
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
        "--skip-build-tool-script",
        action="store_true",
        help="Skip running scripts/build_tool.sh (its dependencies are already installed)",
    )
    p_setup.add_argument("--script-timeout", type=int, default=3600, help="Timeout in seconds for scripts/build_tool.sh (default: 3600)")
    p_setup.add_argument("--custom-llvm-url", help="Git URL of Custom LLVM19 with --go-frame (default: manifest custom_llvm_url)")
    p_setup.add_argument("--custom-llvm-branch", help="Branch for Custom LLVM19 (default: manifest custom_llvm_branch, else hw_dev)")
    p_setup.add_argument("--jobs", type=int, default=2, help="Parallel cmake build jobs (default: 2)")
    p_setup.add_argument("--force", action="store_true", help="Rebuild even if outputs already exist")
    p_setup.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help="Registry read for source URLs and updated with the result")
    p_setup.add_argument("--no-register", action="store_true", help="Do not write the toolchain into --manifest")
    p_setup.add_argument("--keep-build", action="store_true", help="Keep task-local sources and build trees after a --prefix install")

    p_bld = sub.add_parser("build", help="Compile C/.s and generate ARM64 Plan 9 (.s) or JIT code via asm2arm_tool")
    _add_common_tool_flags(p_bld)
    p_bld.add_argument("--mode", choices=["SL", "JIT"], default="SL", help="asm2arm_tool mode: SL (Plan 9 .s) or JIT")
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

    args = ap.parse_args()
    try:
        if args.cmd == "check-env":
            return cmd_check_env(args)
        if args.cmd == "setup":
            return cmd_setup(args)
        if args.cmd == "build":
            return cmd_build(args)
        if args.cmd == "c-selftest":
            return cmd_c_selftest(args)
        if args.cmd == "batch":
            return cmd_batch(args)
        raise Asm2ArmError(f"Unknown command: {args.cmd}")
    except (Asm2ArmError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if "VL_MISSING" in str(exc) or "TOOL_MISSING" in str(exc):
            status = "vl_missing" if "VL_MISSING" in str(exc) else "tool_missing"
            sys.stdout.write(json.dumps({"status": status, "error": str(exc)}, ensure_ascii=False, indent=2) + "\n")
            sys.stderr.write(f"asm2arm_build: {exc}\n")
            return 2
        sys.stderr.write(f"asm2arm_build: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
