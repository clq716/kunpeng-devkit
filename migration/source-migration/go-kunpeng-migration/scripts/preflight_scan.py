#!/usr/bin/env python3
"""Fast deterministic preflight scanner for Go -> Kunpeng (arm64) migration.

Single ~3-second read-only scan producing structured JSON (preflight.json) that
feeds 阶段 1 (环境检测与准备) and 阶段 2 (依赖分析与静态兼容性评估) reports:
  - Target host CPU/HWCAP/SVE-VL, toolchains (Go/Clang/objdump/AI Migration Tool/benchstat/qemu), disk
  - Project build system, go.mod constraints, CGO, vendor binaries
  - Generator detection (avo / Sonic Native) without compiling or running probes
  - Plan 9 .s lightweight metadata + rough ISA tags + arm64 coverage
  - Build tags & negative fallback tags (!arm64, !amd64, noasmtest/purego)
  - Recommended migration path: lightweight | generator | perf-kernel

`--stage-reports` renders the 阶段 1/2 markdown artifacts (environment report,
pending items, switch list, dependency report) from the same scan result.

Strictly read-only on PROJECT_ROOT; Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from migration_workspace import EXCLUDED_DIRS, list_git_tracked_relpaths
except ImportError:
    EXCLUDED_DIRS = frozenset({
        ".git", ".svn", ".hg", ".idea", ".vscode", ".vs", ".zcode", ".opencode",
        ".claude", ".cursor", ".codex", ".continue", ".trae", ".gemini", ".dsh",
        "node_modules", ".venv", "venv", "__pycache__", ".cache",
    })

    def list_git_tracked_relpaths(root: Path) -> Optional[List[str]]:
        return None

try:
    from upstream_c_sniff import sniff_asm_upstream_c
except ImportError:
    sniff_asm_upstream_c = None

try:
    from asm2arm_build import detect_host_vl as _asm2arm_detect_vl, resolve_toolchain as _asm2arm_resolve_tc
except ImportError:
    _asm2arm_detect_vl = None
    _asm2arm_resolve_tc = None

try:
    from host_tool_discovery import (
        discover_clang as _discover_clang,
        discover_ai_migration as _discover_ai_migration,
        discover_objdump as _discover_objdump,
    )
except ImportError:
    _discover_clang = None
    _discover_ai_migration = None
    _discover_objdump = None

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")
TOOLS_ROOT_DEFAULT = Path("/opt/kunpeng-migration/tools")
INSTALL_REPORT_NAME = "tool_install_report.json"
ROUTE_TOOLS_DEFAULT = Path(__file__).resolve().parent.parent / "environment-prepare" / "assets" / "route-tools.json"

ISA_PATTERNS = {
    "AVX512": re.compile(r"\b(?:Z\d+|K[0-7]|VP[A-Z0-9]+Z|EVEX)\b"),
    "AVX2": re.compile(r"\b(?:Y\d+|V[A-Z]{2,}[A-Z0-9]*)\b"),
    "SSE": re.compile(r"\b(?:X\d+|MOVOU|MOVOA|MOVDQU|MOVDQA|PXOR|PAND|POR|PSHUFB|PMOVMSKB|PCMPEQ|PADD[BWDQ]|PSUB[BWDQ]|MULPS|MULPD|ADDPS|ADDPD)\b"),
    "CRC32": re.compile(r"\bCRC32[BWLQ]\b"),
    "AES_CRYPTO": re.compile(r"\b(?:AESENC|AESDEC|AESKEYGENASSIST|PCLMULQDQ|SHA1|SHA256)\b"),
    "BMI": re.compile(r"\b(?:TZCNT[LQ]|LZCNT[LQ]|POPCNT[LQ]|SHRX[LQ]|SHLX[LQ]|SARX[LQ]|BZHI[LQ]|PEXT[LQ]|PDEP[LQ]|RORX[LQ]|MULX[LQ]|ADCX[LQ]|ADOX[LQ])\b"),
    "ATOMIC_LOCK": re.compile(r"\b(?:LOCK|XCHG[BWLQ]|CMPXCHG|MFENCE|SFENCE|LFENCE)\b"),
}

HW_PROBE_RE = re.compile(r"\b(?:CPUID|XGETBV|RDTSC|RDTSCP)\b")
# hw-probe 的体量上限：只用于排除「大内核里顺带出现一次 CPUID」，不是语义判据。
HW_PROBE_MAX_LINES = 400
FALLBACK_SUFFIXES = ("_generic.go", "_other.go", "_purego.go", "_noasm.go", "_go.go", "_ref.go")
NEGATIVE_TAGS = ("noasmtest", "noasm", "purego", "nounsafe", "appengine")


def _parse_go_semver(ver: str) -> Optional[Tuple[int, int, int]]:
    m = re.search(r"(?:go)?(\d+)\.(\d+)(?:\.(\d+))?", ver or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _parse_go_ver_pair(ver: str) -> Optional[Tuple[int, int]]:
    sv = _parse_go_semver(ver)
    return (sv[0], sv[1]) if sv else None


def select_compat_go(go_bins: List[Dict[str, str]], go_mod_version: str = "") -> Optional[str]:
    """Select oldest Go installation >= 1.16, < primary Go, and >= go.mod version."""
    if len(go_bins) < 2:
        return None
    primary_pair = _parse_go_ver_pair(str(go_bins[0].get("version") or ""))
    primary_real = str(Path(go_bins[0]["path"]).resolve()) if go_bins[0].get("path") else ""
    go_mod_pair = _parse_go_ver_pair(go_mod_version)
    cands: List[Tuple[Tuple[int, int, int], str]] = []
    for gb_info in go_bins[1:]:
        p = str(gb_info.get("path") or "")
        if not p:
            continue
        if primary_real and str(Path(p).resolve()) == primary_real:
            continue
        sv = _parse_go_semver(str(gb_info.get("version") or ""))
        if not sv:
            continue
        pair = (sv[0], sv[1])
        if pair < (1, 16):
            continue
        if primary_pair and pair >= primary_pair:
            continue
        if go_mod_pair and pair < go_mod_pair:
            continue
        cands.append((sv, p))
    if not cands:
        return None
    cands.sort(key=lambda item: item[0])
    return cands[0][1]


def select_go_cpg(
    go_bins: List[Dict[str, str]],
    manifest_go_cpg: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """Select a Go >= 1.23 toolchain suitable for building plan9-cfg."""
    manifest_real: Optional[str] = None
    if manifest_go_cpg:
        try:
            manifest_real = str(Path(manifest_go_cpg).resolve())
        except OSError:
            manifest_real = None

    eligible: List[Tuple[Tuple[int, int, int], int, Dict[str, str]]] = []
    for idx, gb_info in enumerate(go_bins):
        sv = _parse_go_semver(str(gb_info.get("version") or ""))
        if not sv or sv < (1, 23, 0):
            continue
        if manifest_real and gb_info.get("path"):
            try:
                if str(Path(gb_info["path"]).resolve()) == manifest_real:
                    return gb_info
            except OSError:
                pass
        eligible.append((sv, -idx, gb_info))
    if not eligible:
        return None
    eligible.sort(reverse=True)
    return eligible[0][2]


def _check_manifest_missing_keys(manifest: Dict[str, Any]) -> List[str]:
    """Return registry keys whose configured paths do not exist on disk."""
    path_keys = (
        "go", "go_cpg", "go_extra", "clang", "custom_llvm_clang", "asm2arm_tool", "asm2arm_link_ld",
        "ai_migration", "benchstat", "objdump", "readelf",
    )
    missing: List[str] = []
    for k in path_keys:
        if k not in manifest:
            continue
        val = manifest.get(k)
        vals = val if isinstance(val, list) else [val]
        for item in vals:
            if isinstance(item, str) and item.strip():
                if not Path(os.path.expanduser(item.strip())).exists():
                    if k not in missing:
                        missing.append(k)
                    break
    return missing


def classify_asm_kernel(txt: str, line_count: int, isa_tags: List[str]) -> str:
    """Classify an amd64 .s file into hw-probe, runtime-stub, or compute-kernel."""
    seen_labels: set = set()
    has_backward_branch = False
    for raw in txt.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        m_lbl = re.match(r"^([A-Za-z_.$][A-Za-z0-9_.$]*):", line)
        if m_lbl:
            seen_labels.add(m_lbl.group(1))
            continue
        m_jmp = re.match(r"^(?:J[A-Z0-9]+|JMP|LOOP[A-Z]*)\s+([A-Za-z_.$][A-Za-z0-9_.$]*)\b", line)
        if m_jmp and m_jmp.group(1) in seen_labels:
            has_backward_branch = True
            break

    has_vec_or_hw = any(
        t in ("SSE", "AVX2", "AVX512", "CRC32", "AES_CRYPTO", "BMI") for t in isa_tags
    )
    # 语义条件为主（探测指令、无向量/硬件指令、无循环回跳），体量上限只用来排除
    # 「大内核里顺带出现一次 CPUID」的情况，因此放宽到 HW_PROBE_MAX_LINES。
    if (
        HW_PROBE_RE.search(txt)
        and not has_vec_or_hw
        and not has_backward_branch
        and line_count <= HW_PROBE_MAX_LINES
    ):
        return "hw-probe"
    if line_count <= 60 and isa_tags == ["SCALAR"] and not has_backward_branch:
        return "runtime-stub"
    return "compute-kernel"


def _symbol_leaf(sym: str) -> str:
    """`·pkg·func` / `pkg.func` / `·func` -> `func`."""
    return re.split(r"[·.]", str(sym))[-1].strip()


def non_amd64_go_impl(
    project_root: Path,
    rel: str,
    pkg_go_info: Optional[List[Tuple[str, List[str]]]],
    text_syms: List[str],
) -> List[str]:
    """同包内带 `!amd64` 标签且声明了同名函数的 Go 文件，作为 hw-probe 目标 `na` 的证据。"""
    names = {_symbol_leaf(s) for s in text_syms if _symbol_leaf(s)}
    if not names or not pkg_go_info:
        return []
    pkg_dir = (project_root / rel).parent
    found: List[str] = []
    for go_name, go_tags in pkg_go_info:
        if "!amd64" not in " ".join(go_tags):
            continue
        try:
            txt = (pkg_dir / go_name).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(re.search(rf"(?m)^func\s+{re.escape(name)}\s*\(", txt) for name in names):
            found.append(go_name)
    return sorted(set(found))


def run_cmd(argv: List[str], timeout: int = 10) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def load_manifest(path: Path) -> Dict[str, Any]:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return {}


def probe_host(manifest_path: Path, work_dir: Optional[Path]) -> Dict[str, Any]:
    manifest = load_manifest(manifest_path)
    arch = platform.machine()

    features: List[str] = []
    cpu_model = ""
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        txt = cpuinfo.read_text(encoding="utf-8", errors="ignore")
        m_feat = re.search(r"(?m)^Features\s*:\s*(.+)$", txt)
        if m_feat:
            features = sorted(set(m_feat.group(1).split()))
        m_mod = re.search(r"(?m)^(?:Model name|Hardware)\s*:\s*(.+)$", txt)
        if m_mod:
            cpu_model = m_mod.group(1).strip()

    if not cpu_model:
        rc, out = run_cmd(["lscpu"])
        if rc == 0:
            m = re.search(r"(?m)^(?:BIOS )?Model name:\s*(.+)$", out)
            if m:
                cpu_model = m.group(1).strip()

    if _asm2arm_detect_vl is not None:
        vl_info = _asm2arm_detect_vl()
        sve_vl_bytes: Optional[int] = vl_info.get("vl_bytes")
        sve_vl_bits: Optional[int] = vl_info.get("vl_bits")
        sve_vl_source: str = str(vl_info.get("vl_source") or "unknown")
        if vl_info.get("sve_supported") and "sve" not in features:
            features = sorted(set(features + ["sve"]))
    else:
        sve_vl_bytes = None
        vl_file = Path("/proc/sys/abi/sve_default_vector_length")
        sve_vl_source = "unknown"
        if vl_file.is_file():
            try:
                sve_vl_bytes = int(vl_file.read_text(encoding="utf-8").strip())
                sve_vl_source = "procfs"
            except (OSError, ValueError):
                sve_vl_bytes = None
        sve_vl_bits = sve_vl_bytes * 8 if sve_vl_bytes else None

    def find_tool(manifest_keys: List[str], candidates: List[str]) -> Optional[str]:
        for k in manifest_keys:
            val = manifest.get(k)
            # Only accept plain executable paths here.
            if isinstance(val, str) and val and os.path.isfile(val) and os.access(val, os.X_OK):
                return val
        for c in candidates:
            if "/" in c:
                if os.access(c, os.X_OK):
                    return c
            else:
                found = shutil.which(c)
                if found:
                    return found
        return None

    go_bins: List[Dict[str, str]] = []
    seen_go: set = set()
    go_candidates = [shutil.which("go")]

    def _go_entry(val: Any) -> Optional[str]:
        # A manifest value may name the `bin/go` executable or the Go root directory.
        if not isinstance(val, str) or not val:
            return None
        vp = Path(os.path.expanduser(val))
        return str(vp / "bin" / "go") if vp.is_dir() else val

    for k in ("go", "go_cpg"):
        entry = _go_entry(manifest.get(k))
        if entry:
            go_candidates.append(entry)
    registered = manifest.get("go_extra")
    for extra in (registered if isinstance(registered, list) else [registered]):
        entry = _go_entry(extra)
        if entry:
            go_candidates.append(entry)
    for pattern_root in (Path("/usr/local"), Path("/opt"), Path("/opt/kunpeng-migration")):
        if pattern_root.is_dir():
            for child in sorted(pattern_root.glob("go*")):
                gb = child / "bin" / "go"
                if gb.is_file():
                    go_candidates.append(str(gb))
    # Generic sibling toolchain discovery relative to any already-found Go binary
    extra_siblings: List[str] = []
    for g in list(go_candidates):
        if not g or not os.access(g, os.X_OK):
            continue
        parent_tc = Path(g).resolve().parent.parent.parent
        if parent_tc.is_dir():
            for child in sorted(parent_tc.glob("go*/bin/go")):
                if child.is_file():
                    extra_siblings.append(str(child))
    go_candidates.extend(extra_siblings)

    for g in go_candidates:
        if not g or not os.access(g, os.X_OK):
            continue
        real = str(Path(g).resolve())
        if real in seen_go:
            continue
        seen_go.add(real)
        rc, out = run_cmd([g, "version"])
        if rc == 0:
            go_bins.append({"path": g, "version": out.splitlines()[0]})

    go_cpg_info: Optional[Dict[str, str]] = select_go_cpg(go_bins, _go_entry(manifest.get("go_cpg")))
    manifest_missing_keys = _check_manifest_missing_keys(manifest)

    clang_path = (
        _discover_clang(manifest)
        if _discover_clang is not None
        else find_tool(["clang"], ["clang"])
    )
    clang_ver = ""
    if clang_path:
        rc, out = run_cmd([clang_path, "--version"])
        if rc == 0 and out:
            clang_ver = out.splitlines()[0]

    objdump_path = (
        _discover_objdump(manifest)
        if _discover_objdump is not None
        else find_tool(["objdump"], ["llvm-objdump", "objdump"])
    )
    readelf_path = find_tool(["readelf"], ["readelf", "llvm-readelf"])
    ai_migration_path = (
        _discover_ai_migration(manifest)
        if _discover_ai_migration is not None
        else find_tool(["ai_migration"], ["ai-migration"])
    )
    benchstat_path = find_tool(
        ["benchstat"],
        [str(TOOLS_ROOT_DEFAULT / "benchstat" / "benchstat"), "/opt/kunpeng-migration/benchstat/benchstat", "benchstat"],
    )
    file_path = shutil.which("file")
    bazel_path = shutil.which("bazel")
    blade_path = shutil.which("blade")

    cpp_skill = Path(__file__).resolve().parent.parent.parent / "cpp-kunpeng-migration" / "SKILL.md"
    cpp_skill_path = str(cpp_skill) if cpp_skill.is_file() else None

    git_path = shutil.which("git")
    gcc_path = shutil.which("gcc")
    cxx_path = shutil.which("g++") or shutil.which("clang++")
    make_path = shutil.which("make")
    ninja_path = shutil.which("ninja")
    aarch64_gcc_path = shutil.which("aarch64-linux-gnu-gcc")

    reg_check_dir = manifest_path.parent
    while not reg_check_dir.exists() and reg_check_dir != reg_check_dir.parent:
        reg_check_dir = reg_check_dir.parent
    registry_writable = os.access(reg_check_dir, os.W_OK)

    tools_root_dir = TOOLS_ROOT_DEFAULT
    tools_check_dir = tools_root_dir
    while not tools_check_dir.exists() and tools_check_dir != tools_check_dir.parent:
        tools_check_dir = tools_check_dir.parent
    tools_root_writable = os.access(tools_check_dir, os.W_OK)

    asm2arm_tc = (
        _asm2arm_resolve_tc(work_dir=work_dir, manifest_path=manifest_path)
        if _asm2arm_resolve_tc is not None
        else {
            "ready": False,
            "missing": ["asm2arm_build"],
            "custom_clang": None,
            "custom_clang_version": "",
            "supports_go_frame": False,
            "asm2arm_tool": None,
            "link_ld": None,
            "cmake": shutil.which("cmake"),
        }
    )

    disk_target = work_dir if (work_dir and work_dir.exists()) else Path.cwd()
    st = shutil.disk_usage(disk_target)

    os_release = ""
    osr = Path("/etc/os-release")
    if osr.is_file():
        m = re.search(r'(?m)^PRETTY_NAME="?(.*?)"?$', osr.read_text(encoding="utf-8", errors="ignore"))
        if m:
            os_release = m.group(1)

    return {
        "arch": arch,
        "os": os_release or platform.platform(),
        "kernel": platform.release(),
        "cpu_model": cpu_model,
        "cpu_count": os.cpu_count() or 1,
        "features": features,
        "capabilities": {
            "asimd": "asimd" in features,
            "sve": "sve" in features,
            "sve2": "sve2" in features,
            "sve_vl_bytes": sve_vl_bytes,
            "sve_vl_bits": sve_vl_bits,
            "sve_vl_source": sve_vl_source,
            "crc32": "crc32" in features,
            "aes": "aes" in features,
            "pmull": "pmull" in features,
            "sha2": "sha2" in features,
            "sha3": "sha3" in features,
            "sha512": "sha512" in features,
            "atomics_lse": "atomics" in features,
            "asimddp": "asimddp" in features,
            "i8mm": "i8mm" in features,
            "bf16": "bf16" in features,
        },
        "manifest_loaded": bool(manifest),
        "manifest_missing_keys": manifest_missing_keys,
        "tools_root": str(tools_root_dir),
        "tools": {
            "go_installations": go_bins,
            "go_cpg": go_cpg_info["path"] if go_cpg_info else None,
            "go_cpg_version": go_cpg_info["version"] if go_cpg_info else "",
            "compat_go": None,  # scan_project 按 go.mod 要求重算后写回
            "clang": {"path": clang_path, "version": clang_ver} if clang_path else None,
            "clang_ready": bool(clang_path),
            "custom_llvm_clang": asm2arm_tc.get("custom_clang") if asm2arm_tc.get("supports_go_frame") else None,
            "custom_clang_version": asm2arm_tc.get("custom_clang_version", ""),
            "supports_go_frame": bool(asm2arm_tc.get("supports_go_frame")),
            "asm2arm_tool": asm2arm_tc.get("asm2arm_tool"),
            "asm2arm_link_ld": asm2arm_tc.get("link_ld"),
            "asm2arm_ready": bool(asm2arm_tc.get("ready")),
            "asm2arm_missing": list(asm2arm_tc.get("missing") or []),
            "cmake": asm2arm_tc.get("cmake"),
            "git": git_path,
            "gcc": gcc_path,
            "cxx": cxx_path,
            "make": make_path,
            "ninja": ninja_path,
            "aarch64_gcc": aarch64_gcc_path,
            "file": file_path,
            "bazel": bazel_path,
            "blade": blade_path,
            "cpp_migration_skill": cpp_skill_path,
            "registry_writable": registry_writable,
            "tools_root_writable": tools_root_writable,
            "objdump": objdump_path,
            "readelf": readelf_path,
            "ai_migration": ai_migration_path,
            "benchstat": benchstat_path,
            "python": platform.python_version(),
        },
        "disk_free_gb": round(st.free / (1024 ** 3), 2),
    }


def walk_project_with_scope(project_root: Path) -> Tuple[List[Path], str]:
    tracked = list_git_tracked_relpaths(project_root)
    if tracked is not None:
        return [project_root / rel for rel in tracked], "git-tracked"
    files: List[Path] = []
    for root, dirs, filenames in os.walk(project_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        root_path = Path(root)
        for fn in sorted(filenames):
            files.append(root_path / fn)
    return files, "directory-walk"


def _parse_gomod_text(txt: str) -> Dict[str, Any]:
    m_mod = re.search(r"(?m)^module\s+(\S+)", txt)
    m_go = re.search(r"(?m)^go\s+(\S+)", txt)
    m_tc = re.search(r"(?m)^toolchain\s+(\S+)", txt)
    replaces: List[str] = []
    requires: List[List[str]] = []
    block: Optional[str] = None
    for raw_line in txt.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if block is not None:
            if line == ")":
                block = None
                continue
            if block == "require":
                m_req = re.match(r"^([a-zA-Z0-9._\-/]+\.[a-zA-Z0-9._\-/]+)\s+(v\S+)", line)
                if m_req:
                    requires.append([m_req.group(1), m_req.group(2)])
            elif block == "replace" and "=>" in line:
                replaces.append(line)
            continue
        if re.match(r"^require\s*\($", line):
            block = "require"
            continue
        if re.match(r"^replace\s*\($", line):
            block = "replace"
            continue
        m_sreq = re.match(r"^require\s+([a-zA-Z0-9._\-/]+\.[a-zA-Z0-9._\-/]+)\s+(v\S+)$", line)
        if m_sreq:
            requires.append([m_sreq.group(1), m_sreq.group(2)])
            continue
        if line.startswith("replace "):
            rhs_part = line[len("replace "):].strip()
            if "=>" in rhs_part:
                replaces.append(rhs_part)
    return {
        "module": m_mod.group(1) if m_mod else "",
        "go_version": m_go.group(1) if m_go else "",
        "toolchain": m_tc.group(1) if m_tc else "",
        "require_count": len(requires),
        "replaces": replaces[:20],
        "requires": requires,
    }


def _has_ignore_tag_file(path: Path) -> bool:
    try:
        txt = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return any("ignore" in tag for tag in extract_build_tags(txt))


def detect_build_system(
    project_root: Path,
    all_files: List[Path],
    file_scope: str = "directory-walk",
) -> Dict[str, Any]:
    if file_scope == "git-tracked":
        rel_set = {p.relative_to(project_root).as_posix() for p in all_files}

        def has_file(name: str) -> bool:
            return name in rel_set and (project_root / name).is_file()

        has_vendor = any(rel == "vendor" or rel.startswith("vendor/") for rel in rel_set)
    else:
        top_names = {p.name for p in project_root.iterdir() if p.name not in EXCLUDED_DIRS}

        def has_file(name: str) -> bool:
            return name in top_names and (project_root / name).is_file()

        has_vendor = (project_root / "vendor").is_dir()

    has_gomod = has_file("go.mod")
    has_bazel = (
        has_file(".bazelversion")
        or has_file("WORKSPACE")
        or has_file("MODULE.bazel")
    )
    has_make = any(has_file(n) for n in ("Makefile", "makefile", "GNUmakefile"))
    has_blade = has_file("BLADE_ROOT")

    primary = "go_mod"
    if has_bazel:
        primary = "bazel"
    elif has_gomod:
        primary = "go_mod"
    elif has_make:
        primary = "make"
    elif has_blade:
        primary = "blade"

    wrappers = []
    if has_make and primary != "make":
        wrappers.append("make")

    go_mod_info: Dict[str, Any] = {}
    if has_gomod:
        txt = (project_root / "go.mod").read_text(encoding="utf-8", errors="ignore")
        parsed_root = _parse_gomod_text(txt)
        go_mod_info = {
            "module": parsed_root["module"],
            "go_version": parsed_root["go_version"],
            "toolchain": parsed_root["toolchain"],
            "require_count": parsed_root["require_count"],
            "replaces": parsed_root["replaces"],
        }

    return {
        "primary": primary,
        "wrappers": wrappers,
        "go_mod": go_mod_info,
        "has_vendor": has_vendor,
    }


def extract_build_tags(text: str) -> List[str]:
    """`//go:build` / `// +build` 约束行；Go 要求它们出现在 package 子句与任何非注释非空行之前。"""
    tags: List[str] = []
    in_block = False
    for raw in text.splitlines():
        s = raw.strip()
        if in_block:
            in_block = "*/" not in s
            continue
        if s.startswith("/*"):
            in_block = "*/" not in s
            continue
        if s.startswith("//go:build ") or s.startswith("// +build "):
            tags.append(s)
        elif s and not s.startswith("//"):
            break
    # ponytail: 只按行识别块注释起止，约束与 `/*` 或 `*/` 同行时不收集（升级：按 token 解析注释）。
    return tags


def scan_asm_file(
    path: Path,
    rel: str,
    pkg_files: List[str],
    pkg_go_info: Optional[List[Tuple[str, List[str]]]] = None,
    pkg_benchmarks: Optional[List[str]] = None,
    pkg_has_avo: bool = False,
    project_root: Optional[Path] = None,
) -> Dict[str, Any]:
    txt = path.read_text(encoding="utf-8", errors="ignore")
    lines = txt.splitlines()
    text_syms = re.findall(r"(?m)^\s*TEXT\s+([^\s(]+)", txt)
    tags = extract_build_tags(txt)
    isa_tags = [name for name, pat in ISA_PATTERNS.items() if pat.search(txt)]
    if not isa_tags:
        isa_tags = ["SCALAR"]

    name = path.name
    arch_hint = "unknown"
    if "_amd64" in name:
        arch_hint = "amd64"
    elif "_arm64" in name:
        arch_hint = "arm64"
    elif any("amd64" in t and "!amd64" not in t for t in tags):
        arch_hint = "amd64"
    elif any("arm64" in t and "!arm64" not in t for t in tags):
        arch_hint = "arm64"

    sibling_arm64 = False
    if arch_hint == "amd64" and "_amd64" in name:
        arm_name = name.replace("_amd64", "_arm64")
        sibling_arm64 = arm_name in pkg_files

    head_lower = "\n".join(lines[:10]).lower()
    is_generated = any(
        "code generated" in line.lower() or "do not edit" in line.lower()
        for line in lines[:10]
    )
    if "code generated by command: go run" in head_lower or "generated by avo" in head_lower or (is_generated and pkg_has_avo):
        generated_by = "avo"
    elif is_generated:
        generated_by = "unknown"
    else:
        generated_by = ""

    go_fallback_files: List[str] = []
    seen_fb = set()
    for fn in pkg_files:
        if fn.endswith(FALLBACK_SUFFIXES) and fn not in seen_fb:
            seen_fb.add(fn)
            go_fallback_files.append(fn)
    neg_tags_pkg: List[str] = []
    seen_neg = set()
    for go_name, go_tags in pkg_go_info or []:
        if go_name.endswith("_test.go"):
            continue
        tblob = " ".join(go_tags)
        if "!amd64" in tblob or any(nt in tblob for nt in ("noasm", "noasmtest", "purego")):
            if go_name not in seen_fb:
                seen_fb.add(go_name)
                go_fallback_files.append(go_name)
        for nt in NEGATIVE_TAGS:
            if nt not in seen_neg and re.search(rf"\b{nt}\b", tblob):
                seen_neg.add(nt)
                neg_tags_pkg.append(nt)

    has_go_fallback = bool(go_fallback_files)
    kernel_kind = classify_asm_kernel(txt, len(lines), isa_tags) if arch_hint == "amd64" else "other"
    non_amd64_impl: List[str] = []
    if kernel_kind == "hw-probe" and project_root is not None:
        non_amd64_impl = non_amd64_go_impl(project_root, rel, pkg_go_info, text_syms)

    upstream_c: Optional[Dict[str, Any]] = None
    if arch_hint == "amd64" and project_root is not None and sniff_asm_upstream_c is not None:
        try:
            sniff_res = sniff_asm_upstream_c(project_root, rel, text_syms)
            if sniff_res.get("found") or sniff_res.get("generator_tool"):
                upstream_c = {
                    "found": bool(sniff_res.get("found")),
                    "generator_tool": sniff_res.get("generator_tool", ""),
                    "candidates": [
                        {
                            "file": c.get("file"),
                            "kind": c.get("kind"),
                            "explicit_ref": c.get("explicit_ref"),
                            "has_ignore_tag": c.get("has_ignore_tag"),
                        }
                        for c in (sniff_res.get("candidates") or [])
                    ],
                    "symbol_matches": sniff_res.get("symbol_matches") or {},
                }
                if generated_by in ("", "unknown") and sniff_res.get("generator_tool") in ("c2goasm", "asm2plan9s"):
                    generated_by = sniff_res["generator_tool"]
                    is_generated = True
        except (OSError, ValueError):
            upstream_c = None

    return {
        "path": rel,
        "arch": arch_hint,
        "bytes": path.stat().st_size,
        "lines": len(lines),
        "text_symbols": text_syms,
        "text_count": len(text_syms),
        "isa_tags": isa_tags,
        "build_tags": tags,
        "has_sibling_arm64": sibling_arm64,
        "has_go_fallback": has_go_fallback,
        "go_fallback_files": sorted(go_fallback_files),
        "pkg_benchmarks": sorted(set(pkg_benchmarks or [])),
        "kernel_kind": kernel_kind,
        "non_amd64_go_impl": non_amd64_impl,
        "negative_tags_in_pkg": neg_tags_pkg,
        "is_generated": is_generated,
        "generated_by": generated_by,
        "upstream_c_sources": upstream_c,
    }


_GO_COMMENT_OR_STR_RE = re.compile(
    r'`[^`]*`|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/',
)


def strip_go_comments(txt: str) -> str:
    """Remove Go // line comments and /* ... */ block comments for accurate signal detection."""
    return _GO_COMMENT_OR_STR_RE.sub(
        lambda m: "" if m.group(0).startswith(("//", "/*")) else m.group(0),
        txt,
    )


def is_missing_arm64_accel_file(rel: str, tags: List[str]) -> bool:
    """Detect non-test pure-Go fast-path files gating on positive amd64 + other archs while omitting arm64."""
    name = Path(rel).name
    if name.endswith(("_amd64.go", "_asm.go", "_test.go")) or not tags:
        return False
    tag_str = " ".join(tags)
    if "arm64" in tag_str or "!amd64" in tag_str:
        return False
    has_other_arch = any(arch in tag_str for arch in ("ppc64le", "riscv64", "s390x", "386", "wasm"))
    has_accel_neg = ("!nounsafe" in tag_str or "!purego" in tag_str or "nounsafe" in tag_str)
    # `linux/amd64` 是 os/arch 形式的正约束，只排除被否定的 `!amd64`。
    if re.search(r"(?<![!])\bamd64\b", tag_str) and (has_other_arch or has_accel_neg):
        return True
    return False


def in_sonic_native_scope(rel: str) -> bool:
    """路径或文件名表明属于 Sonic Native JIT/SL 生成链，仅凭路径判定，不读内容。"""
    return "native_amd64" in rel or "/native/" in f"/{rel}" or "/loader/" in f"/{rel}"


_X86_C_HEADER_RE = re.compile(
    r"#\s*include\s*[<\"](?:immintrin|xmmintrin|emmintrin|smmintrin|tmmintrin|avxintrin|avx2intrin|wmmintrin|x86/)",
    re.IGNORECASE,
)
_X86_C_INTRINSIC_RE = re.compile(r"\b(?:_mm(?:256|512)?_\w+|__m(?:128|256|512)\b)")
_X86_C_ASM_RE = re.compile(r"\b(?:__asm__|__asm|asm\s+volatile)\b")


def c_needs_arch_adaptation(text: str) -> bool:
    """C/C++ 源码是否含 x86 专属构造（intrinsics 头、intrinsics 类型或内联汇编），需要源码级适配。"""
    return bool(
        _X86_C_HEADER_RE.search(text)
        or _X86_C_INTRINSIC_RE.search(text)
        or _X86_C_ASM_RE.search(text)
    )


def scan_project(
    project_root: Path,
    host: Optional[Dict[str, Any]] = None,
    testdata_dirs: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    all_files, file_scope = walk_project_with_scope(project_root)
    total_bytes = sum(p.stat().st_size for p in all_files if p.is_file() and not p.is_symlink())

    build_sys = detect_build_system(project_root, all_files, file_scope=file_scope)

    by_dir: Dict[str, List[str]] = {}
    go_info_by_dir: Dict[str, List[Tuple[str, List[str]]]] = {}
    benchmarks_by_dir: Dict[str, List[str]] = {}
    detected_neg_tags: set = set()
    pending_asms: List[Tuple[Path, str, str]] = []
    for p in all_files:
        rel_dir = p.parent.relative_to(project_root).as_posix()
        by_dir.setdefault(rel_dir, []).append(p.name)

    cgo_files: List[Dict[str, Any]] = []
    raw_c_cpp_files: List[Tuple[str, str]] = []
    go_file_count = 0
    asm_files: List[Dict[str, Any]] = []
    gnu_asm_files: List[str] = []
    avo_generators: List[Dict[str, Any]] = []
    avo_gen_dirs: set = set()
    avo_pkg_dirs: set = set()
    avo_mod_info_by_dir: Dict[str, Dict[str, Any]] = {}
    all_gomods: List[str] = []
    all_gomod_details: List[Dict[str, Any]] = []
    sonic_native = False
    vendor_bins: List[Dict[str, str]] = []
    negative_tag_files: List[Dict[str, Any]] = []
    not_arm64_files: List[Dict[str, Any]] = []
    not_amd64_fallback_files: List[Dict[str, Any]] = []
    missing_arm64_accel_files: List[Dict[str, Any]] = []

    def _is_non_prod(rel_path: str) -> bool:
        parts = Path(rel_path).parts
        return any(pt in ("vendor", "testdata") for pt in parts)

    def _lookup_avo_mod(file_rel_dir: str) -> Dict[str, Any]:
        cur = Path(file_rel_dir)
        while True:
            key = cur.as_posix()
            if key in avo_mod_info_by_dir:
                return avo_mod_info_by_dir[key]
            if key in (".", ""):
                break
            cur = cur.parent
        return {"has_avo_replace": False, "avo_modules": []}

    for p in all_files:
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(project_root).as_posix()
        rel_dir = p.parent.relative_to(project_root).as_posix()
        suf = p.suffix

        # Vendor binaries
        if rel.startswith("vendor/") and suf in (".so", ".a", ".dylib", ".dll"):
            rc, out = run_cmd(["file", str(p)])
            vendor_bins.append({"path": rel, "file_info": out if rc == 0 else "unknown"})
            continue

        if _is_non_prod(rel):
            continue

        if p.name == "go.mod":
            all_gomods.append(rel)
            mod_txt = p.read_text(encoding="utf-8", errors="ignore")
            parsed_mod = _parse_gomod_text(mod_txt)
            all_gomod_details.append({"path": rel, **parsed_mod})
            avo_mods = sorted(set(re.findall(r"([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/avo)\b", mod_txt)))
            has_replace = bool(re.search(r"(?m)(?:^replace\s+|^\s+)[^\n]*/avo\b[^\n]*=>", mod_txt))
            if avo_mods or has_replace:
                avo_mod_info_by_dir[rel_dir] = {"has_avo_replace": has_replace, "avo_modules": avo_mods}
            continue

        # Native loader heuristic (metadata/path/binding APIs only, never reads generated logic)
        if not sonic_native and (suf in (".go", ".c", ".mk", ".sh") or p.name in ("Makefile", "makefile")):
            if in_sonic_native_scope(rel):
                if suf == ".go" and not p.name.endswith("_test.go"):
                    head_txt = p.read_text(encoding="utf-8", errors="ignore")[:4096]
                    # ponytail: 内容门只认 3 个 loader API 名与前 4 KB，上游改名或调用点后移会静默掉路线；
                    # 升级路径：改这一行正则或按整文件扫描（放宽到纯路径会误判普通 /loader/ 目录）。
                    if re.search(r"\b(?:WrapGoC|loader\.Load|loader\.CFunc)\b|asm2arm|asm2asm", head_txt):
                        sonic_native = True
                elif p.name in ("Makefile", "makefile") or suf in (".mk", ".sh"):
                    cfg_txt = p.read_text(encoding="utf-8", errors="ignore")[:8192]
                    if re.search(r"asm2arm|asm2asm|--goproto", cfg_txt):
                        sonic_native = True

        if suf == ".S":
            gnu_asm_files.append(rel)
            continue

        if suf in (".c", ".cc", ".cpp", ".cxx"):
            raw_c_cpp_files.append((rel, rel_dir))
            continue

        if suf == ".s":
            pending_asms.append((p, rel, rel_dir))
            continue

        if suf != ".go":
            continue

        go_file_count += 1
        txt = p.read_text(encoding="utf-8", errors="ignore")
        tags = extract_build_tags(txt)
        tag_str = " ".join(tags)
        go_info_by_dir.setdefault(rel_dir, []).append((p.name, tags))

        if p.name.endswith("_test.go"):
            benches = re.findall(r"(?m)^func\s+(Benchmark\w+)\s*\(", txt)
            if benches:
                benchmarks_by_dir.setdefault(rel_dir, []).extend(benches)

        if not p.name.endswith("_test.go") and tags:
            for nt in NEGATIVE_TAGS:
                if re.search(rf"\b{nt}\b", tag_str):
                    detected_neg_tags.add(nt)

        # Generic avo generator detection via Go import (not restricted to _generate/ paths)
        code_only = strip_go_comments(txt)
        m_avo = re.search(r'"([^"\s]+/avo)(?:/(?:build|gotypes|operand|reg|attr|ir|x86|arm64))?"', code_only)
        if not p.name.endswith("_test.go") and m_avo:
            avo_module = m_avo.group(1)
            mod_meta = _lookup_avo_mod(rel_dir)
            is_custom_avo_fork = bool(
                (avo_module and avo_module != "github.com/mmcloughlin/avo")
                or mod_meta.get("has_avo_replace")
            )
            mentions_arm64 = bool(re.search(r"\barm64\b", txt, re.I))
            go_generate_mentions_arm64 = bool(re.search(r"(?m)^//go:generate\b[^\n]*\barm64\b", txt))
            has_real_arm64_codegen = bool(
                re.search(r'"[^"]*\barm64\b[^"]*"|\barm64\b', code_only)
                and not re.search(r'\bConstraintExpr\("!arm64"\)', code_only)
            )
            has_arm64_capability = bool(
                has_real_arm64_codegen or is_custom_avo_fork or go_generate_mentions_arm64
            )
            avo_gen_dirs.add(rel_dir)
            avo_pkg_dirs.add(rel_dir)
            dir_name = Path(rel_dir).name.lstrip("_.")
            if dir_name in ("generate", "gen"):
                parent_rel = Path(rel_dir).parent.as_posix()
                avo_pkg_dirs.add(parent_rel)
            avo_generators.append({
                "path": rel,
                "avo_module": avo_module,
                "is_custom_avo_fork": is_custom_avo_fork,
                "mentions_arm64": mentions_arm64,
                "go_generate_mentions_arm64": go_generate_mentions_arm64,
                "has_real_arm64_codegen": has_real_arm64_codegen,
                "has_arm64_capability": has_arm64_capability,
            })

        # CGO detection
        if 'import "C"' in txt or "#cgo " in txt:
            has_x86_intrinsics = bool(re.search(r"\b(?:_mm|_mm256|_mm512|__m128|__m256|__m512)\w*", txt))
            has_inline_asm = bool(re.search(r"\b(?:__asm__|asm\s+volatile)\b", txt))
            cgo_files.append({
                "path": rel,
                "has_x86_intrinsics": has_x86_intrinsics,
                "has_inline_asm": has_inline_asm,
            })

        # Build tag audit
        if any(nt in tag_str for nt in NEGATIVE_TAGS):
            negative_tag_files.append({"path": rel, "tags": tags})
        if "!arm64" in tag_str:
            not_arm64_files.append({"path": rel, "tags": tags})
        if "!amd64" in tag_str and "!arm64" not in tag_str:
            not_amd64_fallback_files.append({"path": rel, "tags": tags})
        if is_missing_arm64_accel_file(rel, tags):
            missing_arm64_accel_files.append({"path": rel, "tags": tags})

    build_sys["go_mods"] = all_gomod_details
    if host is not None:
        tools_ref = host.get("tools") or {}
        go_mod_ver_req = str((build_sys.get("go_mod") or {}).get("go_version") or "")
        if not go_mod_ver_req and all_gomod_details:
            best_pair: Optional[Tuple[int, int]] = None
            for md in all_gomod_details:
                gv = str(md.get("go_version") or "")
                vp = _parse_go_ver_pair(gv)
                if vp and (best_pair is None or vp > best_pair):
                    best_pair = vp
                    go_mod_ver_req = gv
        tools_ref["compat_go"] = select_compat_go(tools_ref.get("go_installations") or [], go_mod_ver_req)

    sonic_native_asm_files: List[Dict[str, Any]] = []
    for p, rel, rel_dir in pending_asms:
        if sonic_native and in_sonic_native_scope(rel):
            # Sonic Native 作用域只登记路径与大小：不读内容，也不进通用 Plan 9 汇编流程
            sonic_native_asm_files.append({"path": rel, "bytes": p.stat().st_size})
            continue
        asm_files.append(
            scan_asm_file(
                p,
                rel,
                by_dir.get(rel_dir, []),
                go_info_by_dir.get(rel_dir, []),
                benchmarks_by_dir.get(rel_dir, []),
                pkg_has_avo=(rel_dir in avo_pkg_dirs),
                project_root=project_root,
            )
        )

    cgo_dirs = {Path(c["path"]).parent.as_posix() for c in cgo_files}
    upstream_c_files: Set[str] = set()
    for a in asm_files:
        uc = a.get("upstream_c_sources") or a.get("upstream_c") or {}
        for cand in (uc.get("candidates") or []):
            if cand.get("file"):
                upstream_c_files.add(str(cand["file"]))
    for rel, _ in raw_c_cpp_files:
        if _has_ignore_tag_file(project_root / rel):
            upstream_c_files.add(rel)

    sonic_native_c_files: Set[str] = set()
    if sonic_native:
        for rel, rel_dir in raw_c_cpp_files:
            if rel_dir not in cgo_dirs and in_sonic_native_scope(rel):
                sonic_native_c_files.add(rel)

    # 含 x86 专属构造的 Sonic Native C 源需要源码级适配，阶段 3 决定是否委托 cpp-kunpeng-migration
    sonic_native_c_adapt_files: List[str] = []
    for rel in sorted(sonic_native_c_files):
        try:
            c_txt = (project_root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if c_needs_arch_adaptation(c_txt):
            sonic_native_c_adapt_files.append(rel)

    standalone_cpp_files = [
        rel for rel, rel_dir in raw_c_cpp_files
        if rel_dir not in cgo_dirs and rel not in upstream_c_files and rel not in sonic_native_c_files
    ]

    amd64_asms = [a for a in asm_files if a["arch"] == "amd64"]
    missing_arm64_asms = [a for a in amd64_asms if not a["has_sibling_arm64"]]
    actionable_amd64_asms = [a for a in missing_arm64_asms if a.get("kernel_kind") != "hw-probe"]
    simd_asms = [
        a for a in amd64_asms
        if any(t in ("SSE", "AVX2", "AVX512", "CRC32", "AES_CRYPTO") for t in a["isa_tags"])
    ]
    total_amd64_lines = sum(a["lines"] for a in amd64_asms)
    actionable_lines = sum(a["lines"] for a in actionable_amd64_asms)
    has_go_or_asm = (go_file_count > 0 or len(asm_files) > 0)
    has_c_code = bool(cgo_files) or bool(gnu_asm_files) or (bool(standalone_cpp_files) and has_go_or_asm)
    # Sonic Native 生成链里的 C 源同样是 C 代码：需要 AI Migration Tool 扫描，但不产生 CGO 策略决策
    ai_migration_required = has_c_code or bool(sonic_native_c_files)
    has_avo_arm64 = any(g.get("has_arm64_capability") for g in avo_generators)

    # Track classification: ANY actionable amd64 Plan 9 asm mandates ARM64 asm migration (no Go fallback)
    if sonic_native or (has_avo_arm64 and len(actionable_amd64_asms) > 0):
        recommended_track = "generator"
        track_reason = "Detected Sonic Native or avo generator with ARM64 codegen/lowering capability"
    elif actionable_amd64_asms:
        recommended_track = "perf-kernel"
        track_reason = (
            f"Detected {len(actionable_amd64_asms)} actionable amd64 Plan 9 asm file(s) "
            f"({actionable_lines} lines, {len(simd_asms)} with SIMD/crypto/CRC); mandatory ARM64 asm migration (no Go fallback)"
        )
    else:
        recommended_track = "lightweight"
        track_reason = (
            f"No actionable amd64 Plan 9 asm missing arm64 "
            f"({len(amd64_asms)} total amd64 asm file(s), {total_amd64_lines} lines)"
        )

    tracked_rels = {p.relative_to(project_root).as_posix() for p in all_files} if file_scope == "git-tracked" else None
    has_root_gomod = ("go.mod" in tracked_rels) if tracked_rels is not None else (project_root / "go.mod").is_file()
    has_root_gowork = ("go.work" in tracked_rels) if tracked_rels is not None else (project_root / "go.work").is_file()
    business_gomods = [m for m in all_gomods if Path(m).parent.as_posix() not in avo_gen_dirs]

    confirmation_blockers: List[str] = []
    if not has_go_or_asm:
        confirmation_blockers.append("no_go_sources")
    if host:
        host_arch = str(host.get("arch") or "").strip()
        if host_arch and host_arch not in ("aarch64", "arm64"):
            confirmation_blockers.append("non_arm64_host")
        tools = host.get("tools", {})
        go_bins = tools.get("go_installations") or []
        if not go_bins:
            confirmation_blockers.append("missing_go")
        else:
            required_go = _required_go_version_from(build_sys)
            if required_go and not any(_go_satisfies(required_go, str(g.get("version", ""))) for g in go_bins):
                confirmation_blockers.append("missing_go_version")
        if actionable_amd64_asms and not tools.get("go_cpg"):
            confirmation_blockers.append("missing_go_cpg")
        if actionable_amd64_asms and not tools.get("clang_ready"):
            confirmation_blockers.append("missing_clang_toolchain")
        if sonic_native and not tools.get("asm2arm_ready"):
            confirmation_blockers.append("missing_asm2arm_toolchain")
        caps = host.get("capabilities") or {}
        if sonic_native and (
            caps.get("sve")
            or (host_arch and host_arch not in ("aarch64", "arm64"))
        ) and not caps.get("sve_vl_bytes"):
            confirmation_blockers.append("missing_sve_vl")
        # 阶段 5 跑 `go test` / `-race` 与 CGO 需要目标架构 C 编译器。
        if has_go_or_asm:
            is_arm_host = (not host_arch) or (host_arch in ("aarch64", "arm64"))
            if (is_arm_host and not tools.get("gcc")) or ((not is_arm_host) and not tools.get("aarch64_gcc")):
                confirmation_blockers.append("missing_c_compiler")
        if ai_migration_required and not tools.get("ai_migration"):
            confirmation_blockers.append("missing_ai_migration")
        primary_build = str(build_sys.get("primary") or "")
        if primary_build in ("bazel", "blade", "make") and not tools.get(primary_build):
            confirmation_blockers.append("missing_build_tool")
        if not tools.get("git"):
            confirmation_blockers.append("missing_git")
        if not tools.get("file"):
            confirmation_blockers.append("missing_file")
    if (standalone_cpp_files or sonic_native_c_adapt_files) and not ((host or {}).get("tools") or {}).get("cpp_migration_skill"):
        confirmation_blockers.append("missing_cpp_skill")
    if sonic_native_c_adapt_files:
        confirmation_blockers.append("native_c_delegation")
    if has_go_or_asm and not has_root_gomod and not has_root_gowork and len(business_gomods) >= 2:
        confirmation_blockers.append("multi_module_ambiguous")
    if has_c_code:
        confirmation_blockers.append("cgo_strategy_needed")
    if sonic_native or (actionable_amd64_asms and bool(avo_generators)):
        confirmation_blockers.append("generator_route_choice")

    arm64_asm_policy = "mandatory-no-go-fallback" if actionable_amd64_asms else "none"

    involved_routes = build_involved_routes(
        load_route_tools(),
        actionable_amd64_asms=actionable_amd64_asms,
        actionable_lines=actionable_lines,
        simd_count=len(simd_asms),
        cgo_files=cgo_files,
        standalone_cpp_files=standalone_cpp_files,
        sonic_native_c_adapt_files=sonic_native_c_adapt_files,
        avo_generators=avo_generators,
        sonic_native=sonic_native,
        blockers=confirmation_blockers,
    )

    neg_order = [nt for nt in NEGATIVE_TAGS if nt in detected_neg_tags]

    return {
        "project_root": str(project_root),
        "file_scope": file_scope,
        "source_size_mb": round(total_bytes / (1024 * 1024), 2),
        "file_count": len(all_files),
        "go_file_count": go_file_count,
        "build_system": build_sys,
        "cgo": {
            "enabled": bool(cgo_files),
            "files": cgo_files,
            "gnu_asm_files": gnu_asm_files,
            "standalone_cpp_files": standalone_cpp_files,
            "upstream_c_files": sorted(upstream_c_files),
            "sonic_native_c_files": sorted(sonic_native_c_files),
            "sonic_native_c_adapt_files": sonic_native_c_adapt_files,
        },
        "generators": {
            "avo": avo_generators,
            "sonic_native": sonic_native,
        },
        "vendor_binaries": vendor_bins,
        "plan9_asm": {
            "total_files": len(asm_files),
            "amd64_files": len(amd64_asms),
            "missing_arm64_count": len(missing_arm64_asms),
            "actionable_amd64_count": len(actionable_amd64_asms),
            "simd_file_count": len(simd_asms),
            "total_amd64_lines": total_amd64_lines,
            "files": asm_files,
            "sonic_native_asm_files": sorted(sonic_native_asm_files, key=lambda x: x["path"]),
        },
        "tests": scan_tests(project_root, testdata_dirs),
        "build_tags": {
            "detected_negative_tags": neg_order,
            "negative_fallback_files": negative_tag_files,
            "not_arm64_files": not_arm64_files,
            "bare_not_amd64_files": not_amd64_fallback_files,
            "missing_arm64_accel_files": missing_arm64_accel_files,
        },
        "routing": {
            "recommended_track": recommended_track,
            "reason": track_reason,
            "involved_routes": involved_routes,
            "ai_migration_required": ai_migration_required,
            "has_actionable_amd64_asm": bool(actionable_amd64_asms),
            "actionable_amd64_asm_count": len(actionable_amd64_asms),
            "arm64_asm_policy": arm64_asm_policy,
            "requires_user_confirmation": bool(confirmation_blockers),
            "confirmation_blockers": confirmation_blockers,
        },
    }


def render_summary(doc: Dict[str, Any]) -> str:
    host = doc["host"]
    proj = doc["project"]
    caps = host["capabilities"]
    route = proj["routing"]
    vl_disp = f"{caps['sve_vl_bytes']}B/{caps.get('sve_vl_bits') or '?'}b({caps.get('sve_vl_source') or '?'})" if caps.get("sve_vl_bytes") else "未知"
    lines = [
        "=== Preflight Summary ===",
        f"Host      : {host['arch']} | {host['cpu_model']} ({host['cpu_count']} CPUs) | Disk free: {host['disk_free_gb']} GB",
        f"ISA Caps  : ASIMD={caps['asimd']} SVE={caps['sve']}(VL={vl_disp}) SVE2={caps['sve2']} "
        f"CRC32={caps['crc32']} AES={caps['aes']} PMULL={caps['pmull']} LSE={caps['atomics_lse']} DotProd={caps['asimddp']}",
        f"Tools     : Go={len(host['tools']['go_installations'])} installed | "
        f"Clang={(host['tools'].get('clang') or {}).get('path') or 'MISSING'} | "
        f"objdump={host['tools'].get('objdump') or 'none'} | "
        f"AI-Migration={host['tools']['ai_migration'] or 'none'} | benchstat={host['tools']['benchstat'] or 'none'}",
        f"Project   : {proj['build_system']['primary']} | {proj['source_size_mb']} MB | "
        f"CGO={proj['cgo']['enabled']} | avo={len(proj['generators']['avo'])} "
        f"(arm64_cap={sum(1 for g in proj['generators']['avo'] if g.get('has_arm64_capability'))}) | "
        f"amd64 .s={proj['plan9_asm']['amd64_files']} (missing arm64={proj['plan9_asm']['missing_arm64_count']}, "
        f"actionable={proj['plan9_asm']['actionable_amd64_count']}, SIMD={proj['plan9_asm']['simd_file_count']}, "
        f"lines={proj['plan9_asm']['total_amd64_lines']})",
        f"Track     : {route['recommended_track']} (ai_migration_required={route['ai_migration_required']}) | {route['reason']}",
        f"Policy    : {route['arm64_asm_policy']} | requires_user_confirmation={route['requires_user_confirmation']} | blockers={route['confirmation_blockers']}",
    ]
    return "\n".join(lines)


def _md_table(headers: List[str], rows: List[List[str]]) -> List[str]:
    out = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        out.append("| " + " | ".join(str(c) for c in row) + " |")
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "item"


def _required_go_version_from(build_sys: Dict[str, Any]) -> str:
    """Lowest Go the project accepts: root `go.mod` first, otherwise the highest module requirement."""
    gomod = build_sys.get("go_mod") or {}
    req = str(gomod.get("toolchain") or gomod.get("go_version") or "")
    if req:
        return req
    best_pair: Optional[Tuple[int, int]] = None
    for md in build_sys.get("go_mods") or []:
        gv = str(md.get("go_version") or "")
        pair = _parse_go_ver_pair(gv)
        if pair and (best_pair is None or pair > best_pair):
            best_pair, req = pair, gv
    return req


def _installed_go_versions(host: Dict[str, Any]) -> List[str]:
    return [str(g.get("version", "")) for g in (host.get("tools", {}).get("go_installations") or [])]


def _go_satisfies(required: str, installed: str) -> bool:
    req = _parse_go_semver(required)
    got = _parse_go_semver(installed)
    if not req or not got:
        return True
    return got >= req


PENDING_BLOCKERS = {
    "env_go_toolchain": "missing_go",
    "env_go_version": "missing_go_version",
    "env_go_cpg": "missing_go_cpg",
    "env_clang_toolchain": "missing_clang_toolchain",
    "env_asm2arm_toolchain": "missing_asm2arm_toolchain",
    "env_sve_vl": "missing_sve_vl",
    "env_c_compiler": "missing_c_compiler",
    "env_ai_migration": "missing_ai_migration",
    "env_build_tool": "missing_build_tool",
    "env_git": "missing_git",
    "env_file": "missing_file",
    "env_cpp_skill": "missing_cpp_skill",
}


def load_route_tools(path: Optional[Path] = None) -> Dict[str, Any]:
    """Read the route -> tools matrix; a missing or broken file means no route binding."""
    target = path or ROUTE_TOOLS_DEFAULT
    if not target.is_file():
        return {}
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def build_involved_routes(
    matrix: Dict[str, Any],
    *,
    actionable_amd64_asms: List[Dict[str, Any]],
    actionable_lines: int,
    simd_count: int,
    cgo_files: List[Dict[str, Any]],
    standalone_cpp_files: List[str],
    sonic_native_c_adapt_files: Optional[List[str]] = None,
    avo_generators: List[Dict[str, Any]],
    sonic_native: bool,
    blockers: List[str],
) -> List[Dict[str, Any]]:
    """Which migration routes this project touches, with the evidence behind each one.

    只做派生，不改变 blocker 判定：blocker 仍由各自的证据条件产生，这里把「涉及哪条路线、
    该路线缺什么工具、还差哪个阶段 3 决策」显式列出来，供安装计划与报告消费。
    """
    routes_spec = (matrix or {}).get("routes") or {}
    if not routes_spec:
        return []
    x86_intrinsics = sum(1 for c in cgo_files if c.get("has_x86_intrinsics"))
    inline_asm = sum(1 for c in cgo_files if c.get("has_inline_asm"))
    avo_arm64 = sum(1 for g in avo_generators if g.get("has_arm64_capability"))
    evidence: Dict[str, str] = {}
    if actionable_amd64_asms:
        evidence["plan9-asm"] = (
            f"{len(actionable_amd64_asms)} 个可迁移 amd64 .s（{actionable_lines} 行，"
            f"SIMD/crypto/CRC {simd_count} 个）"
        )
    if cgo_files:
        evidence["cgo-embedded"] = (
            f"{len(cgo_files)} 个 CGO 文件（x86 intrinsics {x86_intrinsics} 个，内联汇编 {inline_asm} 个）"
        )
    if standalone_cpp_files or sonic_native_c_adapt_files:
        cpp_parts: List[str] = []
        if standalone_cpp_files:
            cpp_parts.append(f"{len(standalone_cpp_files)} 个独立 C/C++ 文件")
        if sonic_native_c_adapt_files:
            cpp_parts.append(f"{len(sonic_native_c_adapt_files)} 个需源码级适配的 Sonic Native C 源")
        evidence["cpp-delegation"] = "、".join(cpp_parts)
    if avo_generators:
        evidence["generator-avo"] = f"{len(avo_generators)} 个 avo 生成器（具备 arm64 能力 {avo_arm64} 个）"
    if sonic_native:
        evidence["generator-sonic-native"] = "检测到 Sonic Native JIT/SL 配置"

    order = ("plan9-asm", "cgo-embedded", "cpp-delegation", "generator-avo", "generator-sonic-native")
    involved = [rid for rid in order if rid in evidence] or ["lightweight-only"]
    out: List[Dict[str, Any]] = []
    for rid in involved:
        spec = routes_spec.get(rid) or {}
        decision_blocker = str(spec.get("decision_blocker") or "")
        decision_blockers = [str(b) for b in (spec.get("decision_blockers") or [])]
        if decision_blocker and decision_blocker not in decision_blockers:
            decision_blockers.append(decision_blocker)
        out.append({
            "id": rid,
            "label": str(spec.get("label") or rid),
            "status": str(spec.get("status") or "candidate"),
            "evidence": evidence.get(rid, "无 Plan 9 可迁移汇编、无 C/C++、无生成器"),
            "tools": list(spec.get("tools") or []),
            "manual": list(spec.get("manual") or []),
            "blockers": [b for b in (spec.get("blockers") or []) if b in blockers],
            "decision": str(spec.get("decision") or ""),
            "decision_pending": any(b in blockers for b in decision_blockers),
        })
    return out


def load_install_report(work_dir: Optional[Path]) -> Dict[str, Any]:
    """Read the 阶段 1 auto-install report; a missing or broken file means no install ran."""
    if not work_dir:
        return {}
    path = work_dir / "reports" / INSTALL_REPORT_NAME
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _install_actions_by_blocker(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for action in report.get("actions") or []:
        if not isinstance(action, dict):
            continue
        for blocker in action.get("blockers") or []:
            out.setdefault(str(blocker), action)
    return out


def _apply_install_report(items: List[Dict[str, Any]], report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fold the auto-install outcome into the pending items that survived the re-scan.

    安装成功却仍被探测为缺失时，context 直接指出登记与 PATH 的排查方向；安装失败时把选项
    收敛为重试、提供路径或中止，阶段 1 不向用户提问。
    """
    by_blocker = _install_actions_by_blocker(report)
    if not by_blocker:
        return items
    for item in items:
        action = by_blocker.get(PENDING_BLOCKERS.get(str(item.get("id")), ""))
        if not action:
            continue
        tool = str(action.get("tool") or "该工具")
        status = str(action.get("status") or "")
        if status == "failed":
            item["options"] = [
                {"id": "retry_install", "label": f"排查后重试自动安装 {tool}"},
                {"id": "provide_path", "label": f"我提供已安装 {tool} 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ]
            item["context"] = (
                f"阶段 1 已自动尝试安装 {tool}（{action.get('method') or '方式未记录'}）但失败："
                f"{action.get('reason') or '未记录原因'}。{item.get('context', '')}"
            )
        elif status in ("installed", "already_ready"):
            item["context"] = (
                f"阶段 1 已把 {tool} 安装到 {action.get('path') or action.get('target') or '未记录路径'}，"
                f"但重跑预检仍未探测到；先核对登记表键、PATH 与架构。{item.get('context', '')}"
            )
    return items


def build_stage1_pending(doc: Dict[str, Any], install_report: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    host = doc.get("host", {})
    proj = doc.get("project", {})
    blockers = proj.get("routing", {}).get("confirmation_blockers", []) or []
    tools = host.get("tools", {}) or {}
    items: List[Dict[str, Any]] = []

    if "non_arm64_host" in blockers:
        items.append({
            "id": "env_host_arch",
            "category": "环境检测",
            "question": f"当前主机架构为 {host.get('arch')}，不是鲲鹏 aarch64，无法做 ARM64 实测与 AI Migration Tool 扫描。如何处理？",
            "options": [
                {"id": "switch_host", "label": "切换到鲲鹏主机执行（推荐）"},
                {"id": "static_only", "label": "仅做静态适配与交叉编译，不做运行验证"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "实测性能与门禁回归必须在 aarch64 目标机完成",
        })

    if "missing_go" in blockers or not (tools.get("go_installations") or []):
        items.append({
            "id": "env_go_toolchain",
            "category": "环境检测",
            "question": "目标机未检测到任何 Go 工具链，项目无法编译。如何处理？",
            "options": [
                {"id": "install_required", "label": "安装项目要求的 Go 版本（推荐）"},
                {"id": "provide_path", "label": "我提供已安装 Go 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "预检未在 PATH、/usr/local、/opt 或 /opt/kunpeng-migration 下发现 go 可执行文件",
        })
    else:
        required = _required_go_version_from(proj.get("build_system", {}) or {})
        installed = _installed_go_versions(host)
        if "missing_go_version" in blockers or (
            required and not any(_go_satisfies(required, v) for v in installed)
        ):
            items.append({
                "id": "env_go_version",
                "category": "环境检测",
                "question": f"项目要求 Go {required}，已安装版本均低于该要求（{', '.join(installed) or '无'}）。如何处理？",
                "options": [
                    {"id": "install_required", "label": f"安装 Go {required}（推荐）"},
                    {"id": "use_installed", "label": "使用已安装版本继续，风险由后续编译暴露"},
                    {"id": "abort", "label": "中止"},
                ],
                "context": "go.mod 的 go/toolchain 指令决定最低版本，低于要求会在编译阶段失败；安装后需重跑预检刷新 PROJECT_GO",
            })

    if "missing_go_cpg" in blockers:
        installed = _installed_go_versions(host)
        items.append({
            "id": "env_go_cpg",
            "category": "环境检测",
            "question": f"plan9-cfg 提取器要求 Go >= 1.23，当前未检测到满足版本的 Go（已发现：{', '.join(installed) or '无'}）。如何处理？",
            "options": [
                {"id": "install_go_cpg", "label": "安装 Go >= 1.23 到 /opt/kunpeng-migration/ 并登记 go_cpg（推荐）"},
                {"id": "provide_path", "label": "我提供本机已安装 Go >= 1.23 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "存在可迁移 amd64 汇编，阶段 4 运行 plan9-cfg/prepare.py 构建 CPG 提取器需要 Go >= 1.23",
        })

    need_gb = max(1.0, float(proj.get("source_size_mb", 0.0)) / 1024.0 * 5.0)
    free_gb = float(host.get("disk_free_gb", 0.0))

    if "missing_clang_toolchain" in blockers:
        items.append({
            "id": "env_clang_toolchain",
            "category": "环境检测",
            "question": "项目含可迁移 Plan 9 汇编，但未检测到 Clang 编译器（`c2plan9.py` 依赖标准 Clang 将 C 编译并转为 ARM64 Plan 9 汇编）。如何处理？",
            "options": [
                {"id": "install_clang", "label": "安装系统 Clang（如 `apt install clang`，推荐）"},
                {"id": "provide_paths", "label": "我提供本机已安装 clang 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "阶段 4 `c2plan9.py` 使用标准系统 Clang `--target=aarch64-linux-gnu` 编译标准算子/合成 C 代码并输出 ARM64 Plan 9 `.s`，不依赖定制 LLVM",
        })

    if "missing_asm2arm_toolchain" in blockers:
        miss = ", ".join(tools.get("asm2arm_missing") or ["custom_llvm_clang", "asm2arm_tool", "link_ld"])
        setup_miss: List[str] = []
        if not tools.get("git"):
            setup_miss.append("git")
        ctx_parts = [
            "项目含 Sonic Native 专有链，需要 asm2arm_tool 与支持 `--go-frame` 的 clang；"
            "两者都由 asm2arm_tool/scripts/build_tool.sh 安装，本 Skill 不自行构建 LLVM"
        ]
        if setup_miss:
            ctx_parts.append(f"setup 还缺少依赖：{', '.join(setup_miss)}")
        if tools.get("registry_writable") is False:
            ctx_parts.append("/opt/kunpeng-migration 当前不可写，安装与登记需提权或改用可写 --tools-root")
        items.append({
            "id": "env_asm2arm_toolchain",
            "category": "环境检测",
            "question": f"项目含 Sonic Native 入口，缺少 Sonic Native 编译工具链（缺失：{miss}）。如何处理？",
            "options": [
                {"id": "run_setup", "label": "执行 asm2arm_build.py setup：克隆 asm2arm_tool 并跑 build_tool.sh 装依赖与 LLVM（推荐）"},
                {"id": "provide_paths", "label": "我提供本机已安装的定制 clang、asm2arm_tool 与 link.ld 绝对路径"},
                {"id": "skip_sonic_native", "label": "改为使用 Skill 内置标准算子 + c2plan9.py 迁移"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "；".join(ctx_parts),
        })

    if "missing_sve_vl" in blockers:
        items.append({
            "id": "env_sve_vl",
            "category": "环境检测",
            "question": "当前环境未读到机器 SVE 向量长度 (VL)，但 Sonic Native SVE 路径需目标 VL。目标鲲鹏机器的 SVE VL 是多少？",
            "options": [
                {"id": "vl_32", "label": "32 字节（256-bit，鲲鹏 920B / 常见 256-bit SVE）"},
                {"id": "vl_16", "label": "16 字节（128-bit）"},
                {"id": "vl_64", "label": "64 字节（512-bit）"},
                {"id": "neon_only", "label": "目标机无 SVE 或仅评估 NEON/标量档"},
            ],
            "context": "Sonic Native `asm2arm_tool` 编译 SVE 候选时需传入 `--vl=<bytes>`",
        })

    if "missing_c_compiler" in blockers:
        host_arch = str(host.get("arch") or "").strip()
        need_cc = "gcc" if (not host_arch or host_arch in ("aarch64", "arm64")) else "aarch64-linux-gnu-gcc"
        items.append({
            "id": "env_c_compiler",
            "category": "环境检测",
            "question": f"未检测到所需 C 编译器（{need_cc}）。如何处理？",
            "options": [
                {"id": "install_gcc", "label": f"安装 {need_cc} 工具链（推荐）"},
                {"id": "provide_path", "label": "我提供编译器绝对路径或指定 CC"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "阶段 5 执行 `go test` / `-race`（Linux 上 `-race` 依赖 CGO 与 C 编译器）需要目标架构 C 编译器",
        })

    if "missing_ai_migration" in blockers or (
        proj.get("routing", {}).get("ai_migration_required") and not tools.get("ai_migration")
    ):
        items.append({
            "id": "env_ai_migration",
            "category": "环境检测",
            "question": "项目含 CGO、独立 C/C++ 或 Sonic Native 生成链 C 源码，需要 AI Migration Tool 扫描，但未检测到 ai-migration。如何处理？",
            "options": [
                {"id": "install_ai_migration", "label": "安装 AI Migration Tool（推荐）"},
                {"id": "skip_ai_migration", "label": "跳过扫描，仅按预检结果适配"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "扫描报告用于定位 CGO intrinsics、内联汇编与生成链 C 源码的架构相关问题；预检已扫登记表、/opt/kunpeng-migration/tools 与 PATH",
        })

    if "missing_build_tool" in blockers:
        primary = str((proj.get("build_system") or {}).get("primary") or "")
        items.append({
            "id": "env_build_tool",
            "category": "环境检测",
            "question": f"项目主构建系统为 {primary}，但未检测到 {primary} 可执行文件。如何处理？",
            "options": [
                {"id": "install_build_tool", "label": f"安装 {primary} 并重跑预检（推荐）"},
                {"id": "provide_path", "label": f"我提供已安装 {primary} 的绝对路径"},
                {"id": "skip_build_tool", "label": f"确认不用 {primary}，仅按 go build 验证"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "构建系统工具缺失时阶段 4 基线构建与阶段 5 回归无法按项目原方式执行",
        })

    if "missing_git" in blockers:
        items.append({
            "id": "env_git",
            "category": "环境检测",
            "question": "未检测到 git，工作副本初始化与包级检查点都依赖它。如何处理？",
            "options": [
                {"id": "install_git", "label": "安装 git（推荐）"},
                {"id": "provide_path", "label": "我提供 git 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "migration_workspace.py init 用 git 建立工作副本，阶段 4 按包提交检查点；缺失时无法继续",
        })

    if "missing_file" in blockers:
        items.append({
            "id": "env_file",
            "category": "环境检测",
            "question": "未检测到 file 命令，vendor 预编译产物的架构识别会静默失效。如何处理？",
            "options": [
                {"id": "install_file", "label": "安装 file（推荐）"},
                {"id": "skip_file", "label": "确认跳过，vendor 架构识别降级为人工核对"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "阶段 2 用 file 判定 vendor 二进制架构，阶段 3 切换依赖时校验产物架构；缺失时相关检查不报错但结果不可信",
        })

    if "missing_cpp_skill" in blockers:
        cpp_count = len((proj.get("cgo") or {}).get("standalone_cpp_files") or [])
        adapt_count = len((proj.get("cgo") or {}).get("sonic_native_c_adapt_files") or [])
        scope = f"{cpp_count} 个独立 C/C++ 文件"
        if adapt_count:
            scope += f"与 {adapt_count} 个需源码级适配的 Sonic Native C 源"
        items.append({
            "id": "env_cpp_skill",
            "category": "环境检测",
            "question": f"项目含 {scope}，但同级目录未安装 cpp-kunpeng-migration Skill。如何处理？",
            "options": [
                {"id": "install_cpp_skill", "label": "安装 cpp-kunpeng-migration 到同级目录（推荐）"},
                {"id": "skip_cpp_skill", "label": "不委托，由本 Skill 自行适配这些文件"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "委托适配要求 $SKILL_DIR/../cpp-kunpeng-migration/SKILL.md 存在；未安装时不得由 Agent 自行替代执行 C/C++ 扫描",
        })

    if free_gb < need_gb:
        items.append({
            "id": "env_disk_space",
            "category": "环境检测",
            "question": f"项目源码 {proj.get('source_size_mb')} MB，估算需要 {need_gb:.1f} GB，工作分区可用 {free_gb} GB。如何处理？",
            "options": [
                {"id": "relocate", "label": "改用空间充足的分区作为工作目录（推荐）"},
                {"id": "continue", "label": "继续执行，空间不足时再中止"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "副本、模块缓存、CGO 依赖与扫描产物合计约为源码体积的 5 倍",
        })

    return _apply_install_report(items, install_report or {})


def _vendor_x86_items(proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for vb in proj.get("vendor_binaries", []) or []:
        info = str(vb.get("file_info", ""))
        if "x86-64" not in info and "x86_64" not in info:
            continue
        path = str(vb.get("path", ""))
        items.append({
            "id": f"dep_vendor_binary_{_slug(path)}",
            "category": "依赖分析",
            "question": f"预编译二进制 {path} 为 x86 架构，在鲲鹏上无法链接。如何处理？",
            "options": [
                {"id": "replace_arm64", "label": "替换为 arm64 版本（推荐）"},
                {"id": "build_from_source", "label": "从源码编译 arm64 版本"},
                {"id": "remove", "label": "移除该预编译产物并改用源码依赖"},
            ],
            "context": f"file 识别结果：{info}",
        })
    return items


def _missing_replace_items(project_root: Path, proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    go_mods = proj.get("build_system", {}).get("go_mods") or []
    mod_entries = (
        [(str(m.get("path") or "go.mod"), list(m.get("replaces") or [])) for m in go_mods]
        if go_mods
        else [("go.mod", list(proj.get("build_system", {}).get("go_mod", {}).get("replaces") or []))]
    )
    for mod_rel, replaces in mod_entries:
        mod_dir = (project_root / mod_rel).parent
        for line in replaces:
            rhs = line.split("=>")[-1].strip() if "=>" in line else ""
            if not rhs or not (rhs.startswith(".") or rhs.startswith("/") or rhs.startswith("..")):
                continue
            target = rhs.split()[0]
            cand = Path(target) if Path(target).is_absolute() else (mod_dir / target)
            if cand.exists():
                continue
            left = line.split("=>")[0].strip()
            item_id = f"dep_replace_missing_{_slug(mod_rel + '_' + left if mod_rel != 'go.mod' else left)}"
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            where = f"{mod_rel} " if mod_rel != "go.mod" else ""
            items.append({
                "id": item_id,
                "category": "依赖分析",
                "question": f"{where}将 {left} 替换到本地路径 {target}，该路径不存在。如何处理？",
                "options": [
                    {"id": "provide_path", "label": "我提供该依赖在本地的实际路径（推荐）"},
                    {"id": "drop_replace", "label": "移除该 replace，改用上游模块"},
                    {"id": "abort", "label": "中止"},
                ],
                "context": "本地 replace 指向缺失路径时编译必然失败，需先确认依赖来源",
            })
    return items


def _testdata_refs(txt: str) -> List[str]:
    """testdata paths a test file refers to, without picking up log messages or URLs.

    Covers plain literals (`"testdata/x"`), `//go:embed testdata/x`, and the split form
    `filepath.Join("testdata", "bench", name)`; the last segment of a split form may be a
    variable, so the reference stops at the last literal.
    """
    refs: List[str] = []
    for lit in re.findall(r'"([^"\n]*testdata[^"\n]*)"', txt):
        refs.append(lit)
    for lit in re.findall(r"(?m)^//go:embed\s+(\S*testdata\S*)", txt):
        refs.append(lit)
    for call in re.findall(r"\b(?:filepath|path)\.Join\(([^)\n]*)\)", txt):
        parts = re.findall(r'"([^"\n]*)"', call)
        if parts and any("testdata" in part for part in parts):
            refs.append("/".join(parts))
    out: List[str] = []
    for ref in refs:
        ref = ref.strip()
        if not ref or "://" in ref or re.search(r"\s", ref):
            continue
        if not re.search(r"(?:^|/)testdata(?:/|$)", ref):
            continue
        out.append(ref.lstrip("./"))
    return out


def scan_tests(project_root: Path, testdata_dirs: Optional[List[Path]] = None) -> Dict[str, Any]:
    """Inventory `*_test.go` cases and check that the testdata they reference is present.

    工作副本只复制受版本控制文件，被忽略或需运行时下载的 testdata 不会进 `$WORK_DIR/source/<源码目录名>`：
    引用它的用例会 SKIP（门禁仍算通过），尝试下载的用例在离线环境会阻塞到 `go test -timeout`，
    表现为所有变体在同一用例超时。`testdata_dirs` 是用户指定的额外查找位置。
    """
    provided = [Path(d).expanduser() for d in (testdata_dirs or [])]
    provided_str = [str(d) for d in provided]
    all_files, _scope = walk_project_with_scope(project_root)

    test_files: List[str] = []
    test_funcs = 0
    bench_funcs = 0
    pkg_dirs: set = set()
    referenced: List[Dict[str, str]] = []
    network_tests: List[str] = []
    seen_refs: set = set()

    for p in all_files:
        if p.is_symlink() or not p.is_file() or not p.name.endswith("_test.go"):
            continue
        rel = p.relative_to(project_root).as_posix()
        if rel.startswith("vendor/") or "/vendor/" in f"/{rel}":
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        test_files.append(rel)
        pkg_dirs.add(p.parent.relative_to(project_root).as_posix())
        test_funcs += len(re.findall(r"(?m)^func\s+Test\w*\s*\(", txt))
        bench_funcs += len(re.findall(r"(?m)^func\s+Benchmark\w*\s*\(", txt))
        if re.search(r'"net/http"|\bhttp\.(?:Get|Post|Head|NewRequest)\s*\(|\bnet\.Dial\b', txt):
            network_tests.append(rel)

        for ref in _testdata_refs(txt):
            if ref in seen_refs:
                continue
            seen_refs.add(ref)
            if ref.rstrip("/").endswith("testdata"):
                kind = "dir"
            elif "%" in ref or "*" in ref:
                kind = "prefix"
            else:
                kind = "path"
            referenced.append({"path": ref, "test_file": rel, "kind": kind})

    def _static_prefix(ref: str) -> str:
        """Drop the variable part of a `testdata/bench/%s` or `testdata/*` reference."""
        for sep in ("%", "*"):
            if sep in ref:
                ref = ref.split(sep, 1)[0]
        return ref.rstrip("/")

    def _resolve(ref: str, test_file: str, kind: str) -> Optional[str]:
        """Return where the reference resolves, or None when it is missing everywhere."""
        probe = _static_prefix(ref) if kind == "prefix" else ref
        if not probe:
            return None
        pkg_dir = (project_root / test_file).parent
        for base in (pkg_dir, project_root):
            cand = base / probe
            if cand.exists():
                return str(cand)
        tail = probe.split("testdata/", 1)[-1] if "testdata/" in probe else probe
        for d in provided:
            for cand in (d / probe, d / tail, d / Path(probe).name):
                if cand.exists():
                    return str(cand)
        return None

    missing: List[Dict[str, str]] = []
    resolved_from_provided: List[Dict[str, str]] = []
    for item in referenced:
        hit = _resolve(item["path"], item["test_file"], item.get("kind", "path"))
        if hit is None:
            missing.append(item)
        elif provided and not hit.startswith(str(project_root)):
            resolved_from_provided.append({"path": item["path"], "found": hit})

    return {
        "test_files": len(test_files),
        "test_funcs": test_funcs,
        "benchmark_funcs": bench_funcs,
        "packages": sorted(pkg_dirs),
        "referenced_testdata": referenced,
        "missing_testdata": missing,
        "provided_dirs": provided_str,
        "resolved_from_provided": resolved_from_provided,
        "network_tests": sorted(network_tests),
    }


def build_stage2_pending(doc: Dict[str, Any], project_root: Path) -> List[Dict[str, Any]]:
    proj = doc.get("project", {})
    blockers = proj.get("routing", {}).get("confirmation_blockers", []) or []
    items: List[Dict[str, Any]] = []

    if "generator_route_choice" in blockers:
        items.append({
            "id": "dep_generator_route",
            "category": "依赖分析",
            "question": "项目含 avo 或 Sonic Native 生成器，且存在可迁移 amd64 汇编。生成器产物走哪条路线？",
            "options": [
                {"id": "avo", "label": "用 avo 重新生成 arm64 产物"},
                {"id": "sonic-native", "label": "保留 Sonic Native 原配置（仅用于 Sonic Native 项目）"},
                {"id": "skill-builtin", "label": "统一由 Skill 匹配算子并与 c2plan9.py 编译为 Plan 9 ARM64（推荐，含标量/NEON/SVE 优化）"},
            ],
            "context": "路线决定生成器产物走原工具还是 Skill 算子优化流程；选定后阶段 4 不得私自切换路径",
        })

    if "cgo_strategy_needed" in blockers:
        items.append({
            "id": "dep_cgo_strategy",
            "category": "依赖分析",
            "question": "项目含 CGO 或独立 C/C++ 源码，其中存在 x86 专属 intrinsics 或内联汇编。ARM 侧如何替代？",
            "options": [
                {"id": "neon", "label": "改写为 NEON intrinsics（推荐）"},
                {"id": "ksl", "label": "改用鲲鹏加速库 KSL"},
                {"id": "delegate", "label": "委托 cpp-kunpeng-migration 处理独立 C/C++"},
                {"id": "disable", "label": "关闭该 CGO SIMD 优化"},
                {"id": "keep", "label": "保持现状，仅修构建配置"},
            ],
            "context": "CGO 侧决策与 Plan 9 汇编路线相互独立",
        })

    if "multi_module_ambiguous" in blockers:
        items.append({
            "id": "dep_multi_module",
            "category": "依赖分析",
            "question": "仓库根目录无 go.mod/go.work，但存在多个业务子模块。本次迁移范围是哪个？",
            "options": [
                {"id": "all_modules", "label": "全部子模块（推荐）"},
                {"id": "single_module", "label": "仅指定子模块（请在回复中给出路径）"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "范围决定工作副本、门禁与补丁覆盖面",
        })

    items.extend(_vendor_x86_items(proj))
    items.extend(_missing_replace_items(project_root, proj))

    if proj.get("cgo", {}).get("standalone_cpp_files"):
        files = proj["cgo"]["standalone_cpp_files"]
        items.append({
            "id": "dep_standalone_cpp",
            "category": "依赖分析",
            "question": f"项目含 {len(files)} 个独立 C/C++ 源文件，需要委托 cpp-kunpeng-migration 适配。是否委托？",
            "options": [
                {"id": "delegate", "label": "委托 cpp-kunpeng-migration（推荐）"},
                {"id": "skip", "label": "本次不迁移这些文件"},
            ],
            "context": "独立 C/C++ 不得由 Go 主流程自行改造",
        })

    adapt_files = (proj.get("cgo") or {}).get("sonic_native_c_adapt_files") or []
    if "native_c_delegation" in blockers and adapt_files:
        items.append({
            "id": "dep_native_c_delegation",
            "category": "依赖分析",
            "question": (
                f"Sonic Native 生成链有 {len(adapt_files)} 个 C 源含 x86 专属 intrinsics、头或内联汇编，"
                "需要先做源码级适配。是否委托 cpp-kunpeng-migration？"
            ),
            "options": [
                {"id": "delegate", "label": "委托 cpp-kunpeng-migration 适配后再喂 asm2arm（推荐）"},
                {"id": "inline", "label": "不委托，由本 Skill 在工作副本内适配"},
                {"id": "skip", "label": "本次不迁移这些 kernel"},
            ],
            "context": (
                "适配产物必须落回项目并满足 asm2arm 输入契约（freestanding 编译旗标、入口签名、栈深、"
                "SVE 档位需配套 SVE 源码），细则见 cpp-delegation.md"
            ),
        })

    tests = proj.get("tests") or {}
    missing_td = tests.get("missing_testdata") or []
    if missing_td:
        sample = ", ".join(sorted({m.get("path", "") for m in missing_td})[:8])
        more = "" if len(missing_td) <= 8 else f" 等 {len(missing_td)} 项"
        items.append({
            "id": "dep_testdata_missing",
            "category": "依赖分析",
            "question": f"测试引用了 {len(missing_td)} 个不存在的 testdata 路径（{sample}{more}）。如何处理？",
            "options": [
                {"id": "provide_path", "label": "我提供 testdata 所在目录（用 --testdata-dir 重跑阶段 2）"},
                {"id": "download_official", "label": "按上游说明预置官方测试数据到工作副本"},
                {"id": "skip_testdata", "label": "确认跳过，接受相关用例 SKIP（覆盖率下降需在交付说明写明）"},
                {"id": "abort", "label": "中止"},
            ],
            "context": (
                "工作副本只复制受版本控制文件，被忽略或需运行时下载的 testdata 不会进来：引用它的用例会 SKIP，"
                "门禁仍算通过；尝试下载的用例在离线环境会阻塞到 go test -timeout，表现为所有变体在同一用例超时。"
                "补齐的数据只能落在工作副本，导出补丁时需排除或说明"
            ),
        })

    net_tests = tests.get("network_tests") or []
    if net_tests:
        items.append({
            "id": "dep_test_network",
            "category": "依赖分析",
            "question": f"{len(net_tests)} 个测试文件会访问网络（如 {net_tests[0]}）。离线环境如何处理？",
            "options": [
                {"id": "preprovision", "label": "预置所需数据或改用 --short 跳过（推荐）"},
                {"id": "allow_network", "label": "允许测试联网，接受离线环境下的超时风险"},
                {"id": "skip_network_tests", "label": "确认跳过这些用例"},
                {"id": "abort", "label": "中止"},
            ],
            "context": "联网用例在离线或弱网环境会阻塞到 go test -timeout，导致同一用例在所有变体上超时，与内核实现无关",
        })

    return items


def render_pending_items(items: List[Dict[str, Any]], stage_label: str) -> str:
    if not items:
        return f"# {stage_label} 待确认项\n\n无待确认项\n"
    lines = [f"# {stage_label} 待确认项", "", "每条待确认项一个 YAML 块，在阶段 3 统一提问。", ""]
    for item in items:
        lines.append("```yaml")
        lines.append(f"- id: {item['id']}")
        lines.append(f"  category: {item['category']}")
        lines.append(f"  question: {json.dumps(item['question'], ensure_ascii=False)}")
        lines.append("  options:")
        for opt in item["options"]:
            lines.append(f"    - id: {opt['id']}")
            lines.append(f"      label: {json.dumps(opt['label'], ensure_ascii=False)}")
        lines.append(f"  context: {json.dumps(item.get('context', ''), ensure_ascii=False)}")
        lines.append("```")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _extract_pending_blocks(text: str) -> List[Tuple[str, str]]:
    """Return `(id, fenced yaml block)` for every pending item block in a rendered file."""
    blocks: List[Tuple[str, str]] = []
    for m in re.finditer(r"```yaml\n(.*?)```", text, re.S):
        mid = re.search(r"(?m)^-\s*id:\s*(\S+)", m.group(1))
        if mid:
            blocks.append((mid.group(1).strip(), m.group(0)))
    return blocks


# 脚本自己会生成的待确认项 id；模型追加项不得与这些 id 重名。
GENERATED_PENDING_IDS = frozenset({
    "env_host_arch", "env_go_toolchain", "env_go_version", "env_go_cpg",
    "env_clang_toolchain", "env_asm2arm_toolchain", "env_sve_vl", "env_c_compiler", "env_ai_migration",
    "env_build_tool", "env_git", "env_file",
    "env_cpp_skill", "env_disk_space",
    "dep_generator_route", "dep_cgo_strategy", "dep_multi_module",
    "dep_standalone_cpp", "dep_native_c_delegation", "dep_testdata_missing", "dep_test_network",
})
GENERATED_PENDING_PREFIXES = ("dep_vendor_binary_", "dep_replace_missing_")


def _is_generated_pending_id(item_id: str) -> bool:
    return item_id in GENERATED_PENDING_IDS or item_id.startswith(GENERATED_PENDING_PREFIXES)


def preserve_appended_pending(path: Path, text: str) -> str:
    """Keep model-appended YAML blocks already in `path` that this render no longer produces.

    阶段 3 允许模型向两份 pending 文件追加同格式 YAML 块；重跑预检时若直接覆盖，
    `state_manager.py gate` 就不再要求这些追加项的决策，记录会静默丢失。

    脚本生成的项不保留：工具装好、testdata 补齐后对应项必须消失，否则阶段 5 仍会
    要求一个已经没有意义的决策。模型追加项的 id 不得与脚本生成项重名。
    """
    if not path.is_file():
        return text
    try:
        old = path.read_text(encoding="utf-8")
    except OSError:
        return text
    new_ids = {bid for bid, _ in _extract_pending_blocks(text)}
    kept = [
        block for bid, block in _extract_pending_blocks(old)
        if bid not in new_ids and not _is_generated_pending_id(bid)
    ]
    if not kept:
        return text
    return text.rstrip("\n") + "\n\n" + "\n\n".join(kept) + "\n"


def parse_confirmed_list(path: Path) -> List[Dict[str, str]]:
    """Parse `## <dep>` blocks of kunpeng_confirmed.md into ARM adaptation records."""
    if not path.is_file():
        return []
    entries: List[Dict[str, str]] = []
    name = ""
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("## "):
            name = line[3:].strip()
            continue
        if not name or name.startswith("已确认依赖记录"):
            continue
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4 or cells[0] in ("ARM 适配分支/commit", "--------", "---"):
            continue
        if set(cells[0]) <= {"-"}:
            continue
        entries.append({
            "dep": name,
            "arm_ref": cells[0],
            "arm_url": cells[1],
            "source_project": cells[2],
            "note": cells[3],
        })
    return entries


def render_switch_list(doc: Dict[str, Any], project_root: Path, confirmed: List[Dict[str, str]]) -> str:
    proj = doc.get("project", {})
    blob_parts: List[str] = []
    go_mods = proj.get("build_system", {}).get("go_mods") or []
    gomod_paths = [project_root / str(m.get("path")) for m in go_mods if m.get("path")]
    if not gomod_paths:
        gomod_paths = [project_root / "go.mod"]
    for gomod in gomod_paths:
        if gomod.is_file():
            blob_parts.append(gomod.read_text(encoding="utf-8", errors="ignore"))
    blob_parts.extend(str(v.get("path", "")) for v in proj.get("vendor_binaries", []) or [])
    for item in (proj.get("cgo", {}).get("files") or [])[:50]:
        rel = item.get("path", "") if isinstance(item, dict) else str(item)
        if not rel:
            continue
        f = project_root / rel
        if f.is_file():
            blob_parts.append(f.read_text(encoding="utf-8", errors="ignore"))
    blob = "\n".join(blob_parts)

    rows: List[List[str]] = []
    for entry in confirmed:
        if entry["dep"] not in blob:
            continue
        current = "-"
        m = re.search(rf"(?m)^\s*{re.escape(entry['dep'])}\s+(\S+)", blob)
        if m:
            current = m.group(1)
        kind = "replace" if entry["arm_ref"] not in ("", "-", "—") else "path"
        rows.append([entry["dep"], entry["arm_ref"], entry["arm_url"], current, kind, entry["source_project"]])

    lines = [
        "# 阶段 2 待切换依赖清单",
        "",
        "命中免检清单的依赖不生成待确认项，在阶段 3 逐项向用户确认后切换。",
        "",
    ]
    if rows:
        lines += _md_table(["依赖", "ARM 适配分支/commit", "ARM URL/路径", "当前引用", "切换方式", "来源项目"], rows)
    else:
        lines.append("无命中免检清单的依赖")
    lines.append("")
    return "\n".join(lines)


def render_env_report(doc: Dict[str, Any], install_report: Optional[Dict[str, Any]] = None) -> str:
    host = doc.get("host", {})
    proj = doc.get("project", {})
    tools = host.get("tools", {}) or {}
    caps = host.get("capabilities", {}) or {}
    build = proj.get("build_system", {}) or {}

    lines = ["# 阶段 1 环境检测报告", "", f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", ""]
    lines += ["## 表一 环境基础信息", ""]
    scope = str(proj.get("file_scope") or "")
    scope_label = "Git 受控文件 (git-tracked)" if scope == "git-tracked" else ("目录遍历 (directory-walk)" if scope else "-")
    env_rows = [
        ["架构", host.get("arch", "")],
        ["CPU 型号", host.get("cpu_model", "")],
        ["CPU 核数", host.get("cpu_count", "")],
        ["操作系统", host.get("os", "")],
        ["内核", host.get("kernel", "")],
        ["工作分区可用空间 (GB)", host.get("disk_free_gb", "")],
        ["源码体积 (MB)", proj.get("source_size_mb", "")],
        ["源码扫描范围", scope_label],
    ]
    missing_reg = host.get("manifest_missing_keys") or []
    if missing_reg:
        env_rows.append(["登记表失效键", ", ".join(missing_reg)])
    lines += _md_table(["项", "值"], env_rows)
    lines += ["", "## 表二 Go 工具链", ""]
    go_rows = [[g.get("path", ""), g.get("version", "")] for g in (tools.get("go_installations") or [])]
    lines += _md_table(["Go 路径", "版本"], go_rows or [["-", "未检测到 Go"]])
    go_cpg_disp = f"{tools.get('go_cpg')} ({tools.get('go_cpg_version')})" if tools.get("go_cpg") else "缺失（存在可迁移 .s 时需安装并登记 go_cpg）"
    lines += [
        "",
        f"- 项目要求版本：{_required_go_version_from(proj.get('build_system', {}) or {}) or '未声明'}",
        f"- CPG 提取器 Go (>= 1.23)：{go_cpg_disp}",
        f"- 兼容旧版 Go（满足 go.mod 的最旧版本）：{tools.get('compat_go') or '未检测到（将跳过旧版兼容构建校验）'}",
        "",
        "## 表三 编译依赖状态",
        "",
    ]
    make_ninja = ", ".join(p for p in (tools.get("make"), tools.get("ninja")) if p) or "缺失"
    routes = (proj.get("routing", {}) or {}).get("involved_routes") or []
    matrix = load_route_tools()
    relevant: Set[str] = set((matrix.get("baseline") or {}).get("tools") or [])
    for route in routes:
        relevant.update(route.get("tools") or [])
        relevant.update(route.get("manual") or [])
    primary_build = str(build.get("primary") or "")

    def _need(key: str) -> str:
        return "" if (not relevant or key in relevant) else "（本路线不需要）"

    def _need_build(name: str) -> str:
        return "" if (not primary_build or name == primary_build) else "（本路线不需要）"

    def _state(value: str, key: str) -> str:
        return f"{value}{_need(key)}"

    clang_disp = (
        f"{tools['clang']['path']} ({tools['clang'].get('version') or ''})"
        if isinstance(tools.get("clang"), dict) and tools["clang"].get("path")
        else "缺失"
    )
    gcc_disp = tools.get("gcc") or ("交叉编译器: " + tools["aarch64_gcc"] if tools.get("aarch64_gcc") else "缺失")
    lines += _md_table(
        ["工具", "状态"],
        [
            ["系统 Clang (c2plan9.py 用)", _state(clang_disp, "clang")],
            ["git", _state(tools.get("git") or "缺失", "git")],
            ["CMake (>=3.16)", tools.get("cmake") or "缺失"],
            ["C++ 编译器 (g++/clang++)", tools.get("cxx") or "缺失"],
            ["Make / Ninja", make_ninja],
            ["/opt/kunpeng-migration 写权限", "可写" if tools.get("registry_writable") else "只读（安装/登记需提权或换目录）"],
            ["GCC (CGO 编译用)", _state(gcc_disp, "c_compiler")],
            ["objdump / llvm-objdump", _state(tools.get("objdump") or "缺失", "objdump")],
            ["readelf", tools.get("readelf") or "缺失"],
            ["file", _state(tools.get("file") or "缺失（vendor 架构识别会失效）", "file")],
            ["bazel", f"{tools.get('bazel') or '缺失'}{_need_build('bazel')}"],
            ["blade", f"{tools.get('blade') or '缺失'}{_need_build('blade')}"],
            ["AI Migration Tool (ai-migration)", _state(tools.get("ai_migration") or "缺失", "ai_migration")],
            ["benchstat", f"{tools.get('benchstat') or '缺失'}（可选，--with-optional）"],
            ["Sonic Native 工具链 (asm2arm_tool)", _state(tools.get("asm2arm_tool") or "未配置", "asm2arm_toolchain")],
            ["同级 cpp-kunpeng-migration Skill", _state(tools.get("cpp_migration_skill") or "缺失", "cpp_skill")],
            ["Python", tools.get("python", "")],
        ],
    )
    lines += ["", "## 表四 目标机指令集能力", ""]
    vl_str = f"{caps.get('sve_vl_bytes')} 字节 ({caps.get('sve_vl_bits') or '?'} bits, 来源: {caps.get('sve_vl_source') or 'unknown'})" if caps.get("sve_vl_bytes") else "未知"
    lines += _md_table(
        ["能力", "可用"],
        [[k, "是" if v else "否"] for k, v in caps.items() if k not in ("sve_vl_bytes", "sve_vl_bits", "sve_vl_source")]
        + [["SVE 向量长度 (VL)", vl_str]],
    )
    lines += ["", "## 表五 构建系统判定", ""]
    lines += _md_table(
        ["项", "值"],
        [
            ["主构建系统", build.get("primary", "")],
            ["封装层", ", ".join(build.get("wrappers", []) or []) or "-"],
            ["go.mod 模块", (build.get("go_mod") or {}).get("module", "")],
            ["require 数量", (build.get("go_mod") or {}).get("require_count", 0)],
            ["replace 数量", len((build.get("go_mod") or {}).get("replaces", []) or [])],
            ["vendor 目录", "有" if build.get("has_vendor") else "无"],
        ],
    )
    if routes:
        lines += ["", "## 表六 本次涉及的迁移路线", ""]
        route_rows = []
        for route in routes:
            decision = str(route.get("decision") or "-")
            if route.get("decision_pending"):
                decision = f"{decision}（阶段 3 待确认）"
            route_rows.append([
                str(route.get("id") or ""),
                str(route.get("label") or ""),
                str(route.get("status") or ""),
                str(route.get("evidence") or ""),
                "、".join(route.get("tools") or []) or "-",
                "、".join(route.get("manual") or []) or "-",
                "、".join(route.get("blockers") or []) or "-",
                decision,
            ])
        lines += _md_table(
            ["路线", "说明", "状态", "依据", "自动安装工具", "需用户提供", "当前缺失", "待决策"],
            route_rows,
        )
    lines += ["", "环境就绪结论与待确认项见 `stage_1_pending_items.md`。", ""]
    actions = (install_report or {}).get("actions") or []
    if actions:
        lines += ["## 表七 阶段 1 自动安装记录", ""]
        rows = []
        for action in actions:
            if not isinstance(action, dict):
                continue
            reg = action.get("registry") or {}
            rows.append([
                str(action.get("tool") or ""),
                str(action.get("status") or ""),
                str(action.get("method") or "-"),
                str(action.get("path") or action.get("target") or "-"),
                str(action.get("version") or action.get("version_pinned") or "-"),
                "已登记" if reg.get("registered") else str(reg.get("reason") or "-"),
                str(action.get("reason") or "-"),
            ])
        lines += _md_table(["工具", "状态", "安装方式", "安装路径", "版本", "登记", "失败原因"], rows)
        lines += [""]
    return "\n".join(lines)


def render_dep_report(doc: Dict[str, Any], project_root: Path, analysis: Optional[Dict[str, Any]]) -> str:
    proj = doc.get("project", {})
    name = project_root.name
    lines = [f"# 阶段 2 依赖分析报告：{name}", "", "本报告仅基于静态证据，未执行任何编译、链接、代码生成或运行探针。", ""]

    lines += ["## 一、go.mod 依赖", ""]
    mod_rows: List[List[str]] = []
    for mod in (analysis or {}).get("modules", []) or []:
        mod_rows.append([
            mod.get("name", ""),
            mod.get("version", "-"),
            mod.get("verdict", "未知待验证"),
            mod.get("evidence", ""),
            mod.get("priority", "-"),
        ])
    if not mod_rows:
        go_mods = proj.get("build_system", {}).get("go_mods") or []
        if go_mods:
            for mod in go_mods:
                mpath = str(mod.get("path") or "go.mod")
                ev = f"仅读取 {mpath} 声明" if mpath != "go.mod" else "仅读取 go.mod 声明"
                for req_name, req_ver in (mod.get("requires") or []):
                    mod_rows.append([req_name, req_ver, "未知待验证", ev, "-"])
        else:
            gomod = project_root / "go.mod"
            if gomod.is_file():
                txt = gomod.read_text(encoding="utf-8", errors="ignore")
                for req_name, req_ver in _parse_gomod_text(txt)["requires"]:
                    mod_rows.append([req_name, req_ver, "未知待验证", "仅读取 go.mod 声明", "-"])
    lines += _md_table(["模块", "版本", "静态结论", "证据", "优先级"], mod_rows or [["-", "-", "无外部模块依赖", "-", "-"]])
    for note in (analysis or {}).get("notes", []) or []:
        lines.append(f"- {note}")

    lines += ["", "## 二、CGO 依赖与 x86 专属代码", ""]
    cgo = proj.get("cgo", {}) or {}
    cgo_paths = [c.get("path", "") if isinstance(c, dict) else str(c) for c in (cgo.get("files") or [])[:8]]
    lines += _md_table(
        ["项", "数量", "明细"],
        [
            ["CGO 文件", len(cgo.get("files") or []), ", ".join(p for p in cgo_paths if p) or "-"],
            ["GNU 汇编 (.S)", len(cgo.get("gnu_asm_files") or []), ", ".join((cgo.get("gnu_asm_files") or [])[:8]) or "-"],
            ["独立 C/C++", len(cgo.get("standalone_cpp_files") or []), ", ".join((cgo.get("standalone_cpp_files") or [])[:8]) or "-"],
        ],
    )
    if cgo.get("upstream_c_files") or cgo.get("sonic_native_c_files"):
        adapt_n = len(cgo.get("sonic_native_c_adapt_files") or [])
        note = (
            f"- 已排除 Plan 9 上游 C 生成源（{len(cgo.get('upstream_c_files') or [])}）与 "
            f"Sonic Native C（{len(cgo.get('sonic_native_c_files') or [])}），两者不计入独立 C/C++ 委托。"
        )
        if adapt_n:
            note += f"其中 {adapt_n} 个 Sonic Native C 源含 x86 专属构造，需先做源码级适配，见待确认项 `dep_native_c_delegation`。"
        lines.append(note)

    lines += ["", "## 三、Plan 9 汇编清单", ""]
    asm_rows = []
    need_synth = 0
    for f in proj.get("plan9_asm", {}).get("files", []) or []:
        if f.get("arch") != "amd64":
            continue
        uc = f.get("upstream_c_sources") or f.get("upstream_c") or {}
        uc_files = [str(c.get("file")) for c in (uc.get("candidates") or []) if c.get("file")]
        uc_cell = ", ".join(uc_files[:2]) if uc_files else "-"
        if not f.get("has_sibling_arm64") and f.get("kernel_kind") != "hw-probe" and not f.get("has_go_fallback") and not uc_files:
            need_synth += 1
        asm_rows.append([
            f.get("path", ""),
            f.get("lines", 0),
            ", ".join(f.get("isa_tags") or []),
            "有" if f.get("has_sibling_arm64") else "缺",
            "有" if f.get("has_go_fallback") else "无",
            uc_cell,
            f.get("kernel_kind", ""),
            f.get("generated_by") or "-",
        ])
    lines += _md_table(
        ["文件", "行数", "ISA", "arm64 对应物", "纯 Go 回退", "上游 C 线索", "内核类型", "生成来源"],
        asm_rows or [["-", 0, "-", "-", "-", "-", "无 amd64 Plan 9 汇编", "-"]],
    )
    if need_synth:
        lines.append(
            f"- 其中 {need_synth} 个可迁移 `.s` 既无纯 Go 回退也无上游 C 线索，阶段 4 将结合三库资产与 briefs 合成 C 并经 `c2plan9.py` 编译。"
        )
    sn_asm = proj.get("plan9_asm", {}).get("sonic_native_asm_files") or []
    if sn_asm:
        lines.append(
            f"- 另有 {len(sn_asm)} 个 Sonic Native 作用域汇编只登记路径与大小（未读取内容），"
            "由阶段 4 `asm2arm_tool` 路线处理，不进三库算子与 `c2plan9.py` 流程。"
        )

    lines += ["", "## 四、vendor 预编译二进制", ""]
    vb_rows = [[v.get("path", ""), v.get("file_info", "")] for v in proj.get("vendor_binaries", []) or []]
    lines += _md_table(["路径", "file 识别"], vb_rows or [["-", "无预编译二进制"]])

    lines += ["", "## 五、构建标签", ""]
    bt = proj.get("build_tags", {}) or {}
    lines += _md_table(
        ["类别", "数量", "示例"],
        [
            ["负向回退标签", len(bt.get("negative_fallback_files") or []), ", ".join(x.get("path", "") for x in (bt.get("negative_fallback_files") or [])[:5]) or "-"],
            ["!arm64 排除文件", len(bt.get("not_arm64_files") or []), ", ".join(x.get("path", "") for x in (bt.get("not_arm64_files") or [])[:5]) or "-"],
            ["裸 !amd64 兜底", len(bt.get("bare_not_amd64_files") or []), ", ".join(x.get("path", "") for x in (bt.get("bare_not_amd64_files") or [])[:5]) or "-"],
            ["缺 arm64 的加速开关", len(bt.get("missing_arm64_accel_files") or []), ", ".join(x.get("path", "") for x in (bt.get("missing_arm64_accel_files") or [])[:5]) or "-"],
        ],
    )

    lines += ["", "## 六、汇编生成器", ""]
    gens = proj.get("generators", {}) or {}
    gen_rows = [
        [g.get("path", ""), "有" if g.get("has_arm64_capability") else "无", g.get("note", "")]
        for g in (gens.get("avo") or [])
    ]
    if gens.get("sonic_native"):
        gen_rows.append(["Sonic Native", "未知", "Sonic Native 专属链"])
    lines += _md_table(["生成器", "arm64 生成能力", "备注"], gen_rows or [["-", "-", "未检测到生成器"]])

    tests = proj.get("tests") or {}
    lines += ["", "## 七、测试用例与 testdata", ""]
    lines += _md_table(
        ["项", "值"],
        [
            ["测试文件 (*_test.go)", tests.get("test_files", 0)],
            ["Test 函数", tests.get("test_funcs", 0)],
            ["Benchmark 函数", tests.get("benchmark_funcs", 0)],
            ["引用 testdata 的路径", len(tests.get("referenced_testdata") or [])],
            ["缺失的 testdata 路径", len(tests.get("missing_testdata") or [])],
            ["用户指定的 testdata 目录", ", ".join(tests.get("provided_dirs") or []) or "-"],
            ["会访问网络的测试文件", len(tests.get("network_tests") or [])],
        ],
    )
    missing_td = tests.get("missing_testdata") or []
    if missing_td:
        lines += ["", "缺失的 testdata（引用它的用例会 SKIP，或在离线环境阻塞到超时）：", ""]
        for m in missing_td[:20]:
            lines.append(f"- `{m.get('path')}`（{m.get('test_file')}）")
        if len(missing_td) > 20:
            lines.append(f"- 其余 {len(missing_td) - 20} 项见 `preflight.json` 的 `project.tests.missing_testdata`")
    resolved = tests.get("resolved_from_provided") or []
    if resolved:
        lines += ["", "已从用户指定目录解析：", ""]
        for r in resolved[:20]:
            lines.append(f"- `{r.get('path')}` → `{r.get('found')}`")
    net_tests = tests.get("network_tests") or []
    if net_tests:
        lines += ["", "会访问网络的测试文件（离线环境可能阻塞到 `go test -timeout`）：", ""]
        for rel in net_tests[:20]:
            lines.append(f"- `{rel}`")

    lines += ["", "## 八、待用户手动确认清单", "", "见 `stage_2_pending_items.md`；命中免检清单的依赖见 `stage_2_switch_list.md`。", ""]
    return "\n".join(lines)


def write_stage_reports(
    doc: Dict[str, Any],
    project_root: Path,
    work_dir: Path,
    stage: str,
    confirmed_path: Optional[Path],
    analysis_path: Optional[Path],
) -> List[str]:
    reports = work_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    analysis: Optional[Dict[str, Any]] = None
    if analysis_path and analysis_path.is_file():
        try:
            analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            analysis = None
    confirmed = parse_confirmed_list(confirmed_path) if confirmed_path else []

    artifacts: Dict[Path, str] = {}
    install_report = load_install_report(work_dir)
    if stage in ("1", "all"):
        artifacts[reports / "environment_check_report.md"] = render_env_report(doc, install_report)
        artifacts[reports / "stage_1_pending_items.md"] = render_pending_items(
            build_stage1_pending(doc, install_report), "阶段 1"
        )
    if stage in ("2", "all"):
        artifacts[reports / "stage_2_pending_items.md"] = render_pending_items(
            build_stage2_pending(doc, project_root), "阶段 2"
        )
        artifacts[reports / "stage_2_switch_list.md"] = render_switch_list(doc, project_root, confirmed)
        artifacts[reports / f"dependency_analysis_{project_root.name}.md"] = render_dep_report(doc, project_root, analysis)

    written: List[str] = []
    pending_paths = {
        reports / "stage_1_pending_items.md",
        reports / "stage_2_pending_items.md",
    }
    for path, text in artifacts.items():
        if path in pending_paths:
            text = preserve_appended_pending(path, text)
        path.write_text(text, encoding="utf-8")
        written.append(str(path))
    return written


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project-root", required=True, type=Path)
    ap.add_argument("--work-dir", type=Path)
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    ap.add_argument("--output", type=Path, help="Write JSON report to this path")
    ap.add_argument("--summary", action="store_true", help="Print human-readable summary to stderr")
    ap.add_argument("--from-json", type=Path, help="Reuse an existing preflight.json instead of rescanning")
    ap.add_argument("--stage-reports", choices=["1", "2", "all"], help="Render 阶段 1 / 阶段 2 markdown artifacts into <work-dir>/reports")
    ap.add_argument("--confirmed", type=Path, help="kunpeng_confirmed.md used to build stage_2_switch_list.md")
    ap.add_argument("--dep-analysis", type=Path, help="Optional JSON with per-module static verdicts for the 阶段 2 report")
    ap.add_argument(
        "--testdata-dir",
        type=Path,
        action="append",
        default=[],
        help="Extra directory to search for testdata referenced by tests (repeatable)",
    )
    args = ap.parse_args()

    project_root = args.project_root.resolve()
    if not project_root.is_dir():
        sys.stderr.write(f"preflight_scan: project root not found: {project_root}\n")
        return 2

    if args.stage_reports and not args.work_dir:
        sys.stderr.write("preflight_scan: --stage-reports requires --work-dir\n")
        return 2

    if args.from_json:
        try:
            doc = json.loads(args.from_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"preflight_scan: cannot read --from-json {args.from_json}: {exc}\n")
            return 2
        if not isinstance(doc, dict) or not isinstance(doc.get("host"), dict) or not isinstance(doc.get("project"), dict):
            sys.stderr.write(f"preflight_scan: --from-json {args.from_json} 不是 preflight 文档（缺 host/project 对象）\n")
            return 2
    else:
        host = probe_host(args.manifest, args.work_dir)
        doc = {
            "schema_version": 2,
            "host": host,
            "project": scan_project(project_root, host=host, testdata_dirs=args.testdata_dir),
        }

    if args.from_json and args.testdata_dir:
        # 阶段 2 用 --from-json 复用阶段 1 结果；用户补了 testdata 位置时只重算测试用例这一段。
        doc.setdefault("project", {})["tests"] = scan_tests(project_root, args.testdata_dir)

    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    elif args.from_json and args.testdata_dir:
        # 重算后的测试用例结论要落盘，否则下一轮读到的还是旧结论。
        args.from_json.write_text(text, encoding="utf-8")
        sys.stderr.write(f"preflight_scan: updated tests section in {args.from_json}\n")
    elif not args.from_json:
        sys.stdout.write(text)

    if args.summary:
        sys.stderr.write(render_summary(doc) + "\n")

    if args.stage_reports:
        if args.stage_reports in ("2", "all") and not (args.confirmed and args.dep_analysis):
            reports_dir = args.work_dir / "reports"
            existing = [
                name for name in ("stage_2_switch_list.md", f"dependency_analysis_{project_root.name}.md")
                if (reports_dir / name).is_file()
            ]
            if existing:
                sys.stderr.write(
                    "preflight_scan: WARNING: 阶段 2 产物已存在，本次缺少 --confirmed/--dep-analysis，"
                    f"将覆盖 {', '.join(existing)}；阶段 3 刷新预检请改用 --stage-reports 1\n"
                )
        written = write_stage_reports(
            doc, project_root, args.work_dir, args.stage_reports, args.confirmed, args.dep_analysis
        )
        for path in written:
            sys.stderr.write(f"preflight_scan: wrote {path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
