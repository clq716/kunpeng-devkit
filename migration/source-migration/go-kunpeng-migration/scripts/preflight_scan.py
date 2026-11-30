#!/usr/bin/env python3
"""Fast deterministic preflight scanner for Go -> Kunpeng (arm64) migration.

Replaces manual Stage 1 + Stage 2 LLM shell loops with a single ~3-second
read-only scan producing structured JSON (preflight.json) covering:
  - Target host CPU/HWCAP/SVE-VL, toolchains (Go/Clang/objdump/DevKit/benchstat/qemu), disk
  - Project build system, go.mod constraints, CGO, vendor binaries
  - Generator detection (avo / Sonic Native) without compiling or running probes
  - Plan 9 .s lightweight metadata + rough ISA tags + arm64/pure-Go coverage
  - Build tags & negative fallback tags (!arm64, !amd64, noasmtest/purego)
  - Recommended migration track: lightweight | generator | perf-kernel

Strictly read-only on PROJECT_ROOT; Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from migration_workspace import EXCLUDED_DIRS
except ImportError:
    EXCLUDED_DIRS = frozenset({
        ".git", ".svn", ".hg", ".idea", ".vscode", ".vs", ".zcode", ".opencode",
        ".claude", ".cursor", ".codex", ".continue", ".trae", ".gemini",
        "node_modules", ".venv", "venv", "__pycache__", ".cache",
    })

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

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
FALLBACK_SUFFIXES = ("_generic.go", "_other.go", "_purego.go", "_noasm.go", "_go.go", "_ref.go")
NEGATIVE_TAGS = ("noasmtest", "noasm", "purego", "appengine")


def _parse_go_semver(ver: str) -> Optional[Tuple[int, int, int]]:
    m = re.search(r"\bgo(\d+)\.(\d+)(?:\.(\d+))?", ver or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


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
    if HW_PROBE_RE.search(txt) and line_count <= 80 and not has_vec_or_hw and not has_backward_branch:
        return "hw-probe"
    if line_count <= 60 and isa_tags == ["SCALAR"] and not has_backward_branch:
        return "runtime-stub"
    return "compute-kernel"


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

    sve_vl_bytes: Optional[int] = None
    vl_file = Path("/proc/sys/abi/sve_default_vector_length")
    if vl_file.is_file():
        try:
            sve_vl_bytes = int(vl_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            sve_vl_bytes = None

    def find_tool(manifest_keys: List[str], candidates: List[str]) -> Optional[str]:
        for k in manifest_keys:
            val = manifest.get(k)
            if isinstance(val, str) and val and os.access(val, os.X_OK):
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
    for k in ("go", "go_cpg"):
        if manifest.get(k):
            go_candidates.append(manifest[k])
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

    compat_go: Optional[str] = None
    if len(go_bins) >= 2:
        parsed_bins = []
        primary_ver = _parse_go_semver(go_bins[0]["version"])
        for gb_info in go_bins[1:]:
            sv = _parse_go_semver(gb_info["version"])
            if sv and primary_ver and (sv[0], sv[1]) < (primary_ver[0], primary_ver[1]) and (sv[0], sv[1]) >= (1, 16):
                parsed_bins.append((sv, gb_info["path"]))
        if parsed_bins:
            parsed_bins.sort(key=lambda item: item[0])
            compat_go = parsed_bins[0][1]

    clang_path = find_tool(
        ["sonic_llvm19", "clang", "encoder"],
        ["/opt/kunpeng-migration/llvm-19/bin/clang", "clang"],
    )
    clang_ver = ""
    if clang_path:
        rc, out = run_cmd([clang_path, "--version"])
        if rc == 0 and out:
            clang_ver = out.splitlines()[0]

    objdump_path = find_tool(
        ["objdump"],
        ["/opt/kunpeng-migration/llvm-19/bin/llvm-objdump", "llvm-objdump", "objdump"],
    )
    readelf_path = find_tool(["readelf"], ["readelf", "llvm-readelf"])
    devkit_path = find_tool(["devkit"], ["devkit"])
    benchstat_path = find_tool(
        ["benchstat"],
        ["/opt/kunpeng-migration/benchstat/benchstat", "benchstat"],
    )
    qemu_x86 = shutil.which("qemu-x86_64")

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
        "tools": {
            "go_installations": go_bins,
            "compat_go": compat_go,
            "clang": {"path": clang_path, "version": clang_ver} if clang_path else None,
            "objdump": objdump_path,
            "readelf": readelf_path,
            "devkit": devkit_path,
            "benchstat": benchstat_path,
            "qemu_x86_64": qemu_x86,
            "python": platform.python_version(),
        },
        "disk_free_gb": round(st.free / (1024 ** 3), 2),
    }


def walk_project(project_root: Path) -> List[Path]:
    files: List[Path] = []
    for root, dirs, filenames in os.walk(project_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        root_path = Path(root)
        for fn in sorted(filenames):
            files.append(root_path / fn)
    return files


def detect_build_system(project_root: Path, all_files: List[Path]) -> Dict[str, Any]:
    top_names = {p.name for p in project_root.iterdir() if p.name not in EXCLUDED_DIRS}
    has_gomod = (project_root / "go.mod").is_file()
    has_bazel = (
        ".bazelversion" in top_names
        or (project_root / "WORKSPACE").is_file()
        or (project_root / "MODULE.bazel").is_file()
    )
    has_make = any((project_root / n).is_file() for n in ("Makefile", "makefile", "GNUmakefile"))
    has_blade = (project_root / "BLADE_ROOT").is_file()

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
        m_mod = re.search(r"(?m)^module\s+(\S+)", txt)
        m_go = re.search(r"(?m)^go\s+(\S+)", txt)
        m_tc = re.search(r"(?m)^toolchain\s+(\S+)", txt)
        replaces = re.findall(r"(?m)^replace\s+(.+)$", txt)
        requires = re.findall(r"(?m)^\s*([a-zA-Z0-9._\-/]+\.[a-zA-Z0-9._\-/]+)\s+(v\S+)", txt)
        go_mod_info = {
            "module": m_mod.group(1) if m_mod else "",
            "go_version": m_go.group(1) if m_go else "",
            "toolchain": m_tc.group(1) if m_tc else "",
            "require_count": len(requires),
            "replaces": replaces[:20],
        }

    return {
        "primary": primary,
        "wrappers": wrappers,
        "go_mod": go_mod_info,
        "has_vendor": (project_root / "vendor").is_dir(),
    }


def extract_build_tags(text: str) -> List[str]:
    tags: List[str] = []
    for line in text.splitlines()[:25]:
        s = line.strip()
        if s.startswith("//go:build ") or s.startswith("// +build "):
            tags.append(s)
        elif s.startswith("package "):
            break
    return tags


def scan_asm_file(
    path: Path,
    rel: str,
    pkg_files: List[str],
    pkg_go_info: Optional[List[Tuple[str, List[str]]]] = None,
    pkg_benchmarks: Optional[List[str]] = None,
    pkg_has_avo: bool = False,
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
        for nt in ("noasmtest", "noasm", "purego", "nounsafe"):
            if nt not in seen_neg and re.search(rf"\b{nt}\b", tblob):
                seen_neg.add(nt)
                neg_tags_pkg.append(nt)

    has_go_fallback = bool(go_fallback_files)
    kernel_kind = classify_asm_kernel(txt, len(lines), isa_tags) if arch_hint == "amd64" else "other"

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
        "negative_tags_in_pkg": neg_tags_pkg,
        "is_generated": is_generated,
        "generated_by": generated_by,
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


def is_missing_arm64_accel_file(rel: str, txt: str, tags: List[str]) -> bool:
    """Detect non-test pure-Go fast-path files gating on positive amd64 + other archs while omitting arm64."""
    name = Path(rel).name
    if name.endswith(("_amd64.go", "_asm.go", "_test.go")) or not tags:
        return False
    tag_str = " ".join(tags)
    if "arm64" in tag_str or "!amd64" in tag_str:
        return False
    has_other_arch = any(arch in tag_str for arch in ("ppc64le", "riscv64", "s390x", "386", "wasm"))
    has_accel_neg = ("!nounsafe" in tag_str or "!purego" in tag_str or "nounsafe" in tag_str)
    if re.search(r"(?<![!/])\bamd64\b", tag_str) and (has_other_arch or has_accel_neg):
        return True
    return False


def scan_project(project_root: Path, host: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    all_files = walk_project(project_root)
    total_bytes = sum(p.stat().st_size for p in all_files if p.is_file() and not p.is_symlink())

    build_sys = detect_build_system(project_root, all_files)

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
            avo_mods = sorted(set(re.findall(r"([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/avo)\b", mod_txt)))
            has_replace = bool(re.search(r"(?m)(?:^replace\s+|^\s+)[^\n]*/avo\b[^\n]*=>", mod_txt))
            if avo_mods or has_replace:
                avo_mod_info_by_dir[rel_dir] = {"has_avo_replace": has_replace, "avo_modules": avo_mods}
            continue

        # Native loader heuristic (metadata/path/binding APIs only, never reads generated logic)
        if not sonic_native and (suf in (".go", ".c", ".mk", ".sh") or p.name in ("Makefile", "makefile")):
            if "native_amd64" in rel or "/native/" in rel or "/loader/" in rel:
                if suf == ".go" and not p.name.endswith("_test.go"):
                    head_txt = p.read_text(encoding="utf-8", errors="ignore")[:4096]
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
            for nt in ("noasmtest", "noasm", "purego", "nounsafe"):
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
        if is_missing_arm64_accel_file(rel, txt, tags):
            missing_arm64_accel_files.append({"path": rel, "tags": tags})

    cgo_dirs = {Path(c["path"]).parent.as_posix() for c in cgo_files}
    standalone_cpp_files = [
        rel for rel, rel_dir in raw_c_cpp_files
        if rel_dir not in cgo_dirs
    ]

    for p, rel, rel_dir in pending_asms:
        asm_files.append(
            scan_asm_file(
                p,
                rel,
                by_dir.get(rel_dir, []),
                go_info_by_dir.get(rel_dir, []),
                benchmarks_by_dir.get(rel_dir, []),
                pkg_has_avo=(rel_dir in avo_pkg_dirs),
            )
        )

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

    has_root_gomod = (project_root / "go.mod").is_file()
    has_root_gowork = (project_root / "go.work").is_file()
    business_gomods = [m for m in all_gomods if Path(m).parent.as_posix() not in avo_gen_dirs]

    confirmation_blockers: List[str] = []
    if not has_go_or_asm:
        confirmation_blockers.append("no_go_sources")
    if host:
        host_arch = str(host.get("arch") or "").strip()
        if host_arch and host_arch not in ("aarch64", "arm64"):
            confirmation_blockers.append("non_arm64_host")
        tools = host.get("tools", {})
        if not (tools.get("go_installations") or []):
            confirmation_blockers.append("missing_go")
        if actionable_amd64_asms and not tools.get("clang"):
            confirmation_blockers.append("missing_clang")
    if has_go_or_asm and not has_root_gomod and not has_root_gowork and len(business_gomods) >= 2:
        confirmation_blockers.append("multi_module_ambiguous")
    if has_c_code:
        confirmation_blockers.append("cgo_strategy_needed")
    if actionable_amd64_asms and (sonic_native or bool(avo_generators)):
        confirmation_blockers.append("generator_route_choice")

    arm64_asm_policy = "mandatory-no-go-fallback" if actionable_amd64_asms else "none"

    neg_order = [nt for nt in ("noasmtest", "noasm", "purego", "nounsafe") if nt in detected_neg_tags]

    return {
        "project_root": str(project_root),
        "source_size_mb": round(total_bytes / (1024 * 1024), 2),
        "file_count": len(all_files),
        "go_file_count": go_file_count,
        "build_system": build_sys,
        "cgo": {
            "enabled": bool(cgo_files),
            "files": cgo_files,
            "gnu_asm_files": gnu_asm_files,
            "standalone_cpp_files": standalone_cpp_files,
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
        },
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
            "devkit_required": has_c_code,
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
    lines = [
        "=== Preflight Summary ===",
        f"Host      : {host['arch']} | {host['cpu_model']} ({host['cpu_count']} CPUs) | Disk free: {host['disk_free_gb']} GB",
        f"ISA Caps  : ASIMD={caps['asimd']} SVE={caps['sve']}(VL={caps['sve_vl_bytes']}B) SVE2={caps['sve2']} "
        f"CRC32={caps['crc32']} AES={caps['aes']} PMULL={caps['pmull']} LSE={caps['atomics_lse']} DotProd={caps['asimddp']}",
        f"Tools     : Go={len(host['tools']['go_installations'])} installed | "
        f"Clang={(host['tools']['clang'] or {}).get('path') or 'MISSING'} | "
        f"DevKit={host['tools']['devkit'] or 'none'} | benchstat={host['tools']['benchstat'] or 'none'}",
        f"Project   : {proj['build_system']['primary']} | {proj['source_size_mb']} MB | "
        f"CGO={proj['cgo']['enabled']} | avo={len(proj['generators']['avo'])} "
        f"(arm64_cap={sum(1 for g in proj['generators']['avo'] if g.get('has_arm64_capability'))}) | "
        f"amd64 .s={proj['plan9_asm']['amd64_files']} (missing arm64={proj['plan9_asm']['missing_arm64_count']}, "
        f"actionable={proj['plan9_asm']['actionable_amd64_count']}, SIMD={proj['plan9_asm']['simd_file_count']}, "
        f"lines={proj['plan9_asm']['total_amd64_lines']})",
        f"Track     : {route['recommended_track']} (devkit_required={route['devkit_required']}) | {route['reason']}",
        f"Policy    : {route['arm64_asm_policy']} | requires_user_confirmation={route['requires_user_confirmation']} | blockers={route['confirmation_blockers']}",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project-root", required=True, type=Path)
    ap.add_argument("--work-dir", type=Path)
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    ap.add_argument("--output", type=Path, help="Write JSON report to this path")
    ap.add_argument("--summary", action="store_true", help="Print human-readable summary to stderr")
    args = ap.parse_args()

    project_root = args.project_root.resolve()
    if not project_root.is_dir():
        sys.stderr.write(f"preflight_scan: project root not found: {project_root}\n")
        return 2

    host = probe_host(args.manifest, args.work_dir)
    doc = {
        "schema_version": 2,
        "host": host,
        "project": scan_project(project_root, host=host),
    }

    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)

    if args.summary:
        sys.stderr.write(render_summary(doc) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
