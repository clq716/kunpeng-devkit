#!/usr/bin/env python3
"""Orthogonal tiered Go verification gate and guard-page test generator.

Replaces ad-hoc multi-tag `-race` loops and unused spec renderers with deterministic
commands:
  - `pkg`: 阶段 4 single-package gate (`arm64`/`amd64` build+vet, `-short` pkg,
    negative-tag build+vet, and `.abi0` nm).
  - `repo`: 阶段 5 once-per-migration full-repo orthogonal regression with
    memory-tiered `-p` concurrency, OOM `-p 1` auto-recovery, and optional Go 1.16 compat build.
  - `render-guard`: Zero-friction `PROT_NONE` guard-page test generator.
  - `render-bench`: multi-size micro-benchmark generator.
  - `render-diff`: cases.json-driven integer differential test rows with size-ladder self-check.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

sys.dont_write_bytecode = True

try:
    from migration_workspace import EXCLUDED_DIRS
except ImportError:  # standalone use without the workspace helper on sys.path
    EXCLUDED_DIRS = frozenset({".git", ".dsh", "__pycache__", "node_modules", ".venv", "venv"})

SKILL_DIR = Path(__file__).resolve().parent.parent
GUARD_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "guard_page_test.go.tmpl"
BENCH_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "benchmark_test.go.tmpl"
FLOAT_DIFF_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "differential_float_test.go.tmpl"
DIFF_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "differential_test.go.tmpl"
WRITABLE_STATES_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "writable_states.go.tmpl"
WRITABLE_CALLS_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "writable_calls.go.tmpl"
CASES_JSON = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "cases.json"
GUARD_DEFAULT_LENGTHS = (0, 1, 2, 3, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 255, 257, 4095, 4096)
PAGE_BOUNDARY_LENGTHS = (4095, 4096, 4097)
DEFAULT_DIFF_SIZES = (16, 64, 1024, 65536, 262144, 1048576)
# ponytail: 逃出进程组的孙进程最多再等 KILL_GRACE_SEC，其输出被丢弃；需要完整输出时改为写临时文件再读回。
KILL_GRACE_SEC = 5
RECOGNIZED_NEG_TAGS = ("noasmtest", "noasm", "purego", "nounsafe")
VALID_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PLACEHOLDER_RE = re.compile(r"{{\s*([A-Z0-9_]+)\s*}}")
DIGEST_SUFFIXES = (".go", ".s", ".S", ".h", ".c", ".cc", ".cpp", ".cxx")
DIGEST_NAMES = ("go.mod", "go.sum")
DIGEST_SKIP_DIRS = frozenset({"testdata", "vendor"})
TOKEN_STOPWORDS = frozenset({
    "amd64", "arm64", "asm", "avx", "avx2", "avx512", "sse", "sse2", "sse4",
    "bmi", "bmi2", "scalar", "neon", "sve", "generic", "other", "purego",
    "noasm", "noasmtest", "go", "func", "main", "loop", "test", "benchmark",
    "internal", "fast", "safe",
})
TOKEN_SYNONYMS = {
    "dec": ("dec", "decode", "decompress", "uncompress"),
    "decode": ("dec", "decode", "decompress", "uncompress"),
    "decompress": ("dec", "decode", "decompress", "uncompress"),
    "enc": ("enc", "encode", "compress"),
    "encode": ("enc", "encode", "compress"),
    "compress": ("enc", "encode", "compress"),
    "sum": ("sum", "sum64", "hash", "digest"),
    "hash": ("hash", "sum", "sum64", "digest"),
    "match": ("match", "matchlen", "prefix", "diff"),
    "crc": ("crc", "crc32", "crc32c"),
    "utf": ("utf", "utf8", "ascii", "valid"),
    "copy": ("copy", "move", "memcpy"),
    "xor": ("xor", "mask"),
}


def normalize_pkg_spec(pkg: str) -> str:
    raw = (pkg or "").strip()
    if "..." in raw:
        raise ValueError(
            "Single-package gate `pkg` forbids ./... wildcard; pass a single package path like `.` or `pkg/sub`"
        )
    if raw in ("", ".", "./"):
        return "."
    cleaned = raw.lstrip("/")
    return cleaned if cleaned.startswith("./") else f"./{cleaned}"


def slugify(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    return s or "root"


def package_source_digest(project_root: Path, pkg_spec: str) -> Dict[str, Any]:
    """Digest of a package's production sources (tests excluded) for receipt freshness checks.

    Test files are skipped on purpose: probe and benchmark tests are added during 阶段 4 and
    removed before 阶段 5, which must not invalidate an otherwise current receipt.
    """
    root = Path(project_root).resolve()
    rel = normalize_pkg_spec(pkg_spec).lstrip("./") or "."
    pkg_dir = root if rel == "." else (root / rel).resolve()
    if not pkg_dir.is_dir():
        raise ValueError(f"Package directory not found for source digest: {pkg_spec}")
    rows: List[Tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(pkg_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and d not in DIGEST_SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith("_test.go"):
                continue
            if not (name.endswith(DIGEST_SUFFIXES) or name in DIGEST_NAMES):
                continue
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            rows.append((path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()))
    digest = hashlib.sha256()
    for rel_path, file_hash in sorted(rows):
        digest.update(rel_path.encode("utf-8") + b"\0" + file_hash.encode("ascii") + b"\n")
    return {"digest": digest.hexdigest(), "files": len(rows)}


def compute_safe_parallel(max_cap: int = 4, gb_per_worker: int = 4) -> int:
    """Compute OOM-safe go test -p concurrency from CPU count and available memory."""
    cpus = os.cpu_count() or 1
    mem_gb = 8
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        txt = meminfo.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"(?m)^MemAvailable:\s+(\d+)\s+kB", txt) or re.search(r"(?m)^MemTotal:\s+(\d+)\s+kB", txt)
        if m:
            mem_gb = max(1, int(m.group(1)) // (1024 * 1024))
    return max(1, min(max_cap, cpus, max(1, mem_gb // max(1, gb_per_worker))))


def compute_repo_parallelism(override: Optional[int] = None) -> Tuple[int, int]:
    """Return (full_parallel, short_parallel) for 阶段 5 full-repo `go test` steps."""
    if override is not None and override > 0:
        val = int(override)
        return val, val
    return (
        compute_safe_parallel(max_cap=4, gb_per_worker=6),
        compute_safe_parallel(max_cap=4, gb_per_worker=3),
    )


def detect_oom_killed_packages(output: str) -> List[str]:
    """Identify Go packages terminated purely by OS OOM killer (`signal: killed`)."""
    text = output or ""
    low = text.lower()
    if "signal: killed" not in low:
        return []
    if "--- FAIL:" in text or "[build failed]" in low or "[setup failed]" in low:
        return []
    pkgs: List[str] = []
    seen = set()
    for m in re.finditer(r"(?m)^FAIL\t([^\s]+)", text):
        pkg = m.group(1).strip()
        if pkg and pkg not in seen:
            seen.add(pkg)
            pkgs.append(pkg)
    return pkgs


def _build_oom_retry_cmd(cmd: List[str], killed_pkgs: List[str]) -> Optional[List[str]]:
    """Convert a `-p > 1 ./...` test command into a sequential `-p 1` retry over OOM packages."""
    if not killed_pkgs or "test" not in cmd or not cmd or cmd[-1] != "./...":
        return None
    if "-p" not in cmd:
        return None
    p_idx = cmd.index("-p")
    if p_idx + 1 >= len(cmd):
        return None
    try:
        if int(cmd[p_idx + 1]) <= 1:
            return None
    except ValueError:
        return None
    retry = list(cmd)
    retry[p_idx + 1] = "1"
    return retry[:-1] + list(killed_pkgs)


def _parse_go_ver_pair(ver_str: str) -> Optional[Tuple[int, int]]:
    m = re.search(r"(\d+)\.(\d+)", ver_str or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def resolve_auto_compat_go(preflight_path: Optional[Path]) -> Optional[str]:
    """Oldest registered Go that is >= 1.16, below the primary Go and not older than go.mod."""
    if not preflight_path or not preflight_path.is_file():
        return None
    try:
        doc = json.loads(preflight_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    installs = [i for i in (doc.get("host", {}).get("tools", {}).get("go_installations") or []) if isinstance(i, dict)]
    if not installs:
        return None
    primary_path = str(installs[0].get("path") or "")
    primary = _parse_go_ver_pair(str(installs[0].get("version") or ""))
    go_mod_ver = _parse_go_ver_pair(
        doc.get("project", {}).get("build_system", {}).get("go_mod", {}).get("go_version", "")
    )
    cands: List[Tuple[Tuple[int, int], str]] = []
    seen: set = set()
    for item in installs[1:]:
        path = str(item.get("path") or "")
        ver = _parse_go_ver_pair(str(item.get("version") or ""))
        if not path or not ver or not os.access(path, os.X_OK):
            continue
        real = os.path.realpath(path)
        if real in seen or (primary_path and real == os.path.realpath(primary_path)):
            continue
        seen.add(real)
        if ver < (1, 16) or (primary and ver >= primary) or (go_mod_ver and ver < go_mod_ver):
            continue
        cands.append((ver, path))
    if not cands:
        return None
    cands.sort()
    return cands[0][1]


def extract_semantic_tokens(name: str) -> List[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    raw_parts = re.split(r"[^A-Za-z0-9]+", spaced.lower())
    out: List[str] = []
    seen = set()
    for p in raw_parts:
        if len(p) < 2 or p in TOKEN_STOPWORDS or p.isdigit():
            continue
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _expand_tokens(tokens: List[str]) -> set:
    expanded = set(tokens)
    for t in tokens:
        if t in TOKEN_SYNONYMS:
            expanded.update(TOKEN_SYNONYMS[t])
        for stem, syns in TOKEN_SYNONYMS.items():
            if len(stem) >= 3 and (t.startswith(stem) or t.endswith(stem) or stem.startswith(t)):
                expanded.add(stem)
                expanded.update(syns)
    return expanded


def select_covering_benchmarks(
    targets_in_pkg: List[Dict[str, Any]],
    all_benchmarks: List[str],
    max_per_pkg: int = 8,
) -> Tuple[List[str], Dict[str, List[str]]]:
    """Choose a compact, functional-surface-covering benchmark subset for all targets in one pkg."""
    if not all_benchmarks:
        return [], {str(t.get("path", "")): [] for t in targets_in_pkg}

    bench_tokens = {b: _expand_tokens(extract_semantic_tokens(b)) for b in all_benchmarks}
    selected: List[str] = []
    selected_set = set()
    per_target: Dict[str, List[str]] = {}

    def add_bench(bname: str) -> bool:
        if bname in selected_set or len(selected) >= max_per_pkg:
            return False
        selected_set.add(bname)
        selected.append(bname)
        return True

    for t in targets_in_pkg:
        tid = str(t.get("path") or t.get("id") or "")
        raw_sources = [Path(tid).stem] + [str(s).lstrip("·") for s in (t.get("text_symbols") or [])]
        t_toks = _expand_tokens([tok for s in raw_sources for tok in extract_semantic_tokens(s)])
        scored: List[Tuple[int, int, str]] = []
        for b in all_benchmarks:
            bt = bench_tokens[b]
            overlap = len(t_toks & bt)
            substr_hits = sum(
                1 for tt in t_toks for btok in bt
                if len(tt) >= 4 and len(btok) >= 4 and (tt in btok or btok in tt)
            )
            score = overlap * 3 + substr_hits
            if score > 0:
                # Prefer top-level succinct benchmark names slightly when tied
                scored.append((score, -len(b), b))
        scored.sort(reverse=True)
        chosen: List[str] = []
        for _, _, bname in scored:
            chosen.append(bname)
            add_bench(bname)
            if len(chosen) >= 2:
                break
        if not chosen:
            for bname in all_benchmarks[:2]:
                chosen.append(bname)
                add_bench(bname)
        per_target[tid] = chosen

    return selected, per_target


def parse_coverprofile(cov_text: str) -> Dict[str, Tuple[int, int]]:
    stats: Dict[str, List[int]] = {}
    for raw in (cov_text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("mode:"):
            continue
        parts = line.split()
        if len(parts) < 3 or ":" not in parts[0]:
            continue
        file_part = parts[0].split(":", 1)[0]
        try:
            stmts = int(parts[1])
            count = int(parts[2])
        except ValueError:
            continue
        entry = stats.setdefault(file_part, [0, 0])
        entry[1] += stmts
        if count > 0:
            entry[0] += stmts
    return {k: (v[0], v[1]) for k, v in stats.items()}


def parse_pprof_top(pprof_text: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    pat = re.compile(
        r"^\s*\S+\s+([0-9.]+)%\s+[0-9.]+%\s+\S+\s+([0-9.]+)%\s+(\S+)"
    )
    for raw in (pprof_text or "").splitlines():
        m = pat.match(raw)
        if not m:
            continue
        try:
            rows.append({
                "flat_pct": float(m.group(1)),
                "cum_pct": float(m.group(2)),
                "func": m.group(3),
            })
        except ValueError:
            continue
    return rows


def detect_negative_tags(preflight_path: Optional[Path], extra_tags: Optional[List[str]] = None) -> List[str]:
    ordered: List[str] = []
    seen = set()

    def add_tag(tag: str) -> None:
        t = tag.strip()
        if not t or t in seen:
            return
        if not VALID_TAG_RE.fullmatch(t):
            raise ValueError(f"Invalid build tag: {t!r}")
        seen.add(t)
        ordered.append(t)

    if preflight_path and preflight_path.is_file():
        doc = json.loads(preflight_path.read_text(encoding="utf-8"))
        btags = doc.get("project", {}).get("build_tags", {})
        detected = btags.get("detected_negative_tags")
        if isinstance(detected, list) and detected:
            for t in detected:
                if isinstance(t, str) and t != "appengine":
                    add_tag(t)
        else:
            for group_key in ("negative_fallback_files", "missing_arm64_accel_files"):
                for item in btags.get(group_key, []):
                    blob = " ".join(item.get("tags") or [])
                    for nt in RECOGNIZED_NEG_TAGS:
                        if re.search(rf"\b{re.escape(nt)}\b", blob):
                            add_tag(nt)

    for t in extra_tags or []:
        add_tag(t)
    return ordered


def build_go_env(work_dir: Path, goos: str, goarch: str, strip_goroot: bool = False) -> Dict[str, str]:
    env = dict(os.environ)
    if strip_goroot:
        env.pop("GOROOT", None)
    env["GOOS"] = goos
    env["GOARCH"] = goarch
    gocache = work_dir / "build" / "gocache"
    gomodcache = work_dir / "build" / "gomodcache"
    gocache.mkdir(parents=True, exist_ok=True)
    env["GOCACHE"] = str(gocache)
    if "GOMODCACHE" not in env:
        gomodcache.mkdir(parents=True, exist_ok=True)
        env["GOMODCACHE"] = str(gomodcache)
    return env


def _step_result(
    name: str,
    cmd: List[str],
    env: Dict[str, str],
    rc: int,
    elapsed: float,
    out: str,
    timed_out: bool,
    tail_chars: int = 1500,
) -> Dict[str, Any]:
    return {
        "name": name,
        "cmd": cmd,
        "goos": env.get("GOOS", ""),
        "goarch": env.get("GOARCH", ""),
        "rc": rc,
        "elapsed_s": elapsed,
        "passed": (rc == 0) and not timed_out,
        "timed_out": timed_out,
        "output_tail": (out or "").strip()[-tail_chars:],
    }


def run_step(
    name: str,
    cmd: List[str],
    cwd: Path,
    env: Dict[str, str],
    timeout_sec: int,
    tail_chars: int = 1500,
) -> Dict[str, Any]:
    started = time.monotonic()
    timed_out = False
    with subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        try:
            out, _ = proc.communicate(timeout=timeout_sec)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                out, _ = proc.communicate(timeout=KILL_GRACE_SEC)
            except subprocess.TimeoutExpired as exc:
                # A grandchild outside the process group still holds the pipe.
                out = exc.output or ""
            rc = -9
    elapsed = round(time.monotonic() - started, 3)
    full_out = out or ""
    step = _step_result(name, cmd, env, rc, elapsed, full_out, timed_out, tail_chars)
    if not step["passed"] and not timed_out:
        oom_pkgs = detect_oom_killed_packages(full_out)
        if oom_pkgs:
            step["oom_killed_pkgs"] = oom_pkgs
    return step


def _inspect_asm_headers(asm_path: Path) -> Tuple[bool, bool, bool, List[str]]:
    txt = asm_path.read_text(encoding="utf-8", errors="ignore")
    head = "\n".join(txt.splitlines()[:25])
    head_l = head.lower()
    c2plan9_gen = ("code generated by c2plan9" in head_l) or ("c2plan9.py" in head_l)
    asm2arm_gen = ("code generated by asm2arm" in head_l) or ("asm2arm_tool" in head_l)
    has_go_build = bool(re.search(r"(?m)^//go:build\s+", head))
    has_legacy = bool(re.search(r"(?m)^//\s*\+build\s+", head))
    syms: List[str] = []
    for raw in re.findall(r"(?m)^\s*TEXT\s+([^\s(]+)", txt):
        clean = raw.split("·")[-1].strip()
        if clean and clean not in syms:
            syms.append(clean)
    return (has_go_build and has_legacy), c2plan9_gen, asm2arm_gen, syms


def verify_asm_and_nm(
    go_bin: str,
    project_root: Path,
    work_dir: Path,
    pkg_spec: str,
    asm_file: Union[None, Path, Sequence[Path]],
    expect_symbols: List[str],
    timeout_sec: int,
) -> Dict[str, Any]:
    if asm_file is None:
        asm_list: List[Path] = []
    elif isinstance(asm_file, (str, Path)):
        asm_list = [Path(asm_file)]
    else:
        asm_list = [Path(p) for p in asm_file if p]

    asm_meta: List[Tuple[str, bool, bool, bool, List[str]]] = []
    for raw_p in asm_list:
        ap = raw_p if raw_p.is_absolute() else (project_root / raw_p)
        if not ap.is_file():
            return {
                "step": {
                    "name": "nm_abi0",
                    "cmd": [go_bin, "tool", "nm"],
                    "rc": 1,
                    "elapsed_s": 0.0,
                    "passed": False,
                    "timed_out": False,
                    "output_tail": f"Missing asm file: {ap}",
                },
                "abi0_verified": False,
                "dual_tags_ok": False,
                "c2plan9_generated": False,
                "asm2arm_generated": False,
                "asm_results": {},
            }
        rel_key = _asm_rel_key(raw_p, project_root)
        d_ok, c2p_ok, a2a_ok, parsed_syms = _inspect_asm_headers(ap)
        asm_meta.append((rel_key, d_ok, c2p_ok, a2a_ok, parsed_syms))

    dual_tags_ok = bool(asm_meta) and all(d for _, d, _, _, _ in asm_meta)
    c2plan9_generated = bool(asm_meta) and all(c for _, _, c, _, _ in asm_meta)
    asm2arm_generated = bool(asm_meta) and all(a for _, _, _, a, _ in asm_meta)
    if len(asm_meta) == 1 and expect_symbols:
        symbols = list(dict.fromkeys(expect_symbols))
    else:
        symbols = list(dict.fromkeys(list(expect_symbols) + [s for _, _, _, _, psyms in asm_meta for s in psyms]))

    env = build_go_env(work_dir, "linux", "arm64")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="nm-gate-", dir=work_dir / "build" if (work_dir / "build").is_dir() else None) as td:
        out_bin = Path(td) / "pkg.test"
        compile_step = run_step(
            "nm_compile_testbin",
            [go_bin, "test", "-c", "-o", str(out_bin), pkg_spec],
            project_root,
            env,
            timeout_sec,
        )
        if not compile_step["passed"]:
            return {
                "step": compile_step,
                "abi0_verified": False,
                "dual_tags_ok": dual_tags_ok,
                "c2plan9_generated": c2plan9_generated,
                "asm2arm_generated": asm2arm_generated,
                "asm_results": {},
            }

        target_obj: Optional[Path] = out_bin if out_bin.is_file() else None
        if target_obj is None:
            list_step = run_step(
                "nm_list_export",
                [go_bin, "list", "-export", "-f", "{{.Export}}", pkg_spec],
                project_root,
                env,
                timeout_sec,
            )
            exp = list_step["output_tail"].strip().splitlines()[-1] if list_step["output_tail"].strip() else ""
            if exp and Path(exp).is_file():
                target_obj = Path(exp)

        if target_obj is None:
            return {
                "step": {
                    "name": "nm_abi0",
                    "cmd": [go_bin, "tool", "nm"],
                    "rc": 1,
                    "elapsed_s": round(time.monotonic() - started, 3),
                    "passed": False,
                    "timed_out": False,
                    "output_tail": "Neither test binary nor package export archive was produced for nm inspection",
                },
                "abi0_verified": False,
                "dual_tags_ok": dual_tags_ok,
                "c2plan9_generated": c2plan9_generated,
                "asm2arm_generated": asm2arm_generated,
                "asm_results": {},
            }

        nm_cmd = [go_bin, "tool", "nm", str(target_obj)]
        nm_started = time.monotonic()
        nm_timed_out = False
        try:
            nm_proc = subprocess.run(
                nm_cmd,
                cwd=str(project_root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            full_nm, nm_rc = nm_proc.stdout or "", nm_proc.returncode
            nm_out = full_nm + (nm_proc.stderr or "")
        except subprocess.TimeoutExpired:
            full_nm, nm_out, nm_rc, nm_timed_out = "", "", -9, True
        # One nm call only: stdout drives the symbol search, the step keeps the tail of both streams.
        nm_step = _step_result(
            "nm_abi0", nm_cmd, env, nm_rc, round(time.monotonic() - nm_started, 3), nm_out, nm_timed_out
        )
        if not nm_step["passed"]:
            return {
                "step": nm_step,
                "abi0_verified": False,
                "dual_tags_ok": dual_tags_ok,
                "c2plan9_generated": c2plan9_generated,
                "asm2arm_generated": asm2arm_generated,
                "asm_results": {},
            }

        def _sym_present(sym: str) -> bool:
            return bool(re.search(rf"(?m)\s[Tt]\s+(?:[^\s]*[./·])?{re.escape(sym)}(?:\.abi0)?$", full_nm))

        asm_results: Dict[str, Dict[str, Any]] = {}
        for key, d_ok, c2p_ok, a2a_ok, psyms in asm_meta:
            f_check = list(dict.fromkeys(expect_symbols)) if (len(asm_meta) == 1 and expect_symbols) else list(psyms)
            f_missing = [sym for sym in f_check if not _sym_present(sym)]
            asm_results[key] = {
                "abi0_verified": bool(f_check) and not f_missing,
                "dual_tags_ok": d_ok,
                "c2plan9_generated": c2p_ok,
                "asm2arm_generated": a2a_ok,
                "checked_symbols": f_check,
                "missing_symbols": f_missing,
            }

        missing = [sym for sym in symbols if not _sym_present(sym)]
        # An asm file without TEXT symbols verifies nothing: never report it as abi0-verified.
        passed = bool(symbols) and not missing and all(v["abi0_verified"] for v in asm_results.values())
        nm_step["passed"] = passed
        if not passed:
            nm_step["rc"] = 1
            nm_step["output_tail"] = (
                f"Missing symbols in go tool nm: {missing}" if missing else "no TEXT symbols to verify"
            )
        return {
            "step": nm_step,
            "abi0_verified": passed,
            "dual_tags_ok": dual_tags_ok,
            "c2plan9_generated": c2plan9_generated,
            "asm2arm_generated": asm2arm_generated,
            "checked_symbols": symbols,
            "missing_symbols": missing,
            "asm_results": asm_results,
        }


def build_pkg_plan(
    go_bin: str,
    pkg_spec: str,
    neg_tags: List[str],
    timeout_sec: int,
    stage: str = "quick",
    test_run: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if stage == "quick":
        short_to = min(60, timeout_sec)
        q_cmd = [go_bin, "test"]
        if test_run:
            q_cmd.extend(["-run", test_run])
        else:
            q_cmd.append("-short")
        q_cmd.extend(["-count=1", "-timeout", f"{short_to}s", pkg_spec])
        return [
            {"name": "arm64_build", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", pkg_spec], "timeout": timeout_sec},
            {"name": "amd64_build", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "build", pkg_spec], "timeout": timeout_sec},
            {"name": "arm64_test_short", "goos": "linux", "goarch": "arm64", "cmd": q_cmd, "timeout": short_to + 15},
        ]

    plan: List[Dict[str, Any]] = [
        {"name": "arm64_build", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", pkg_spec], "timeout": timeout_sec},
        {"name": "arm64_vet", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", pkg_spec], "timeout": timeout_sec},
        {"name": "amd64_build", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "build", pkg_spec], "timeout": timeout_sec},
        {"name": "amd64_vet", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "vet", pkg_spec], "timeout": timeout_sec},
    ]
    if stage == "fast":
        fast_to = min(60, timeout_sec)
        fast_cmd = [go_bin, "test"]
        if test_run:
            fast_cmd.extend(["-run", test_run])
        else:
            fast_cmd.append("-short")
        fast_cmd.extend(["-count=1", "-timeout", f"{fast_to}s", pkg_spec])
        plan.append({"name": "arm64_test_fast", "goos": "linux", "goarch": "arm64", "cmd": fast_cmd, "timeout": fast_to + 10})
        return plan

    # The stage-5 repo gate re-runs the full suite, `-short -race`, and
    # negative-tag tests once over ./...; the package gate keeps only the
    # -short suite and compile guards to avoid running them per package.
    short_to = min(300, timeout_sec)
    plan.append({
        "name": "arm64_test_short",
        "goos": "linux",
        "goarch": "arm64",
        "cmd": [go_bin, "test", "-short", "-count=1", "-timeout", f"{short_to}s", pkg_spec],
        "timeout": short_to + 15,
    })
    neg_to = min(90, timeout_sec)
    for tag in neg_tags:
        plan.extend([
            {"name": f"neg_{tag}_build", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "-tags", tag, pkg_spec], "timeout": neg_to},
            {"name": f"neg_{tag}_vet", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "-tags", tag, pkg_spec], "timeout": neg_to},
        ])
    return plan


def build_repo_plan(
    go_bin: str,
    neg_tags: List[str],
    parallel: int,
    timeout_sec: int,
    compat_go: Optional[str] = None,
    full_parallel: Optional[int] = None,
    all_neg_tests: bool = False,
) -> List[Dict[str, Any]]:
    fp = full_parallel if (full_parallel and full_parallel > 0) else parallel
    race_to = timeout_sec
    neg_to = min(600 if parallel == 1 else 300, timeout_sec)
    plan: List[Dict[str, Any]] = [
        {"name": "arm64_build_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "./..."], "timeout": 180},
        {"name": "arm64_vet_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "./..."], "timeout": 180},
        {"name": "amd64_build_all", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "build", "./..."], "timeout": 180},
        {"name": "amd64_vet_all", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "vet", "./..."], "timeout": 180},
        {
            "name": "arm64_test_full_norace",
            "goos": "linux",
            "goarch": "arm64",
            "cmd": [go_bin, "test", "-count=1", "-p", str(fp), "-timeout", f"{timeout_sec}s", "./..."],
            "timeout": timeout_sec + 30,
        },
        {
            "name": "arm64_test_short_race",
            "goos": "linux",
            "goarch": "arm64",
            "cmd": [go_bin, "test", "-short", "-race", "-count=1", "-p", str(parallel), "-timeout", f"{race_to}s", "./..."],
            "timeout": race_to + 30,
        },
    ]
    for idx, tag in enumerate(neg_tags):
        plan.extend([
            {"name": f"neg_{tag}_build_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "-tags", tag, "./..."], "timeout": 180},
            {"name": f"neg_{tag}_vet_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "-tags", tag, "./..."], "timeout": 180},
        ])
        if idx == 0 or all_neg_tests:
            plan.append({
                "name": f"neg_{tag}_test_short_all",
                "goos": "linux",
                "goarch": "arm64",
                "cmd": [go_bin, "test", "-short", "-count=1", "-p", str(parallel), "-timeout", f"{neg_to}s", "-tags", tag, "./..."],
                "timeout": neg_to + 30,
            })
    if compat_go:
        plan.append({
            "name": "compat_go_build_all",
            "goos": "linux",
            "goarch": "arm64",
            "strip_goroot": True,
            "cmd": [compat_go, "build", "./..."],
            "timeout": 180,
        })
    return plan


def _asm_rel_key(p: Path, project_root: Path) -> str:
    """Normalize an asm file path to the same key verify_asm_and_nm uses."""
    ap = p if p.is_absolute() else project_root / p
    if not p.is_absolute():
        return p.as_posix().lstrip("./")
    try:
        return ap.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        return ap.as_posix()


def vl_lengths(vl: Optional[int]) -> List[int]:
    """Lengths around the host SVE vector length so VL-specific paths are exercised."""
    if not vl or vl <= 0:
        return []
    return sorted({n for n in (vl - 1, vl, vl + 1, 2 * vl - 1, 2 * vl, 2 * vl + 1, 3 * vl) if n >= 0})


def resolve_vl(vl: Optional[int], preflight: Optional[Path]) -> Optional[int]:
    """Explicit --vl wins; otherwise check preflight.json, then live prctl/procfs VL."""
    if vl:
        return int(vl)
    if preflight:
        doc = json.loads(Path(preflight).read_text(encoding="utf-8"))
        host = doc.get("host") or {}
        caps = host.get("capabilities") or host.get("isa_caps") or {}
        value = caps.get("sve_vl_bytes")
        if value:
            return int(value)
    vl_proc = Path("/proc/sys/abi/sve_default_vector_length")
    if vl_proc.is_file():
        try:
            v = int(vl_proc.read_text(encoding="utf-8").strip())
            if v > 0:
                return v
        except (OSError, ValueError):
            pass
    return None


def validate_diff_manifest(path: Path, diff_mode: str = "stream") -> Dict[str, Any]:
    """Validate the differential size-ladder manifest for one target.

    The differential test template writes this manifest (sizes actually run +
    pass/fail) when KP_DIFF_MANIFEST is set. In `stream` mode (default), the
    ladder must span <=64B, a mid-range tier [64KB, 1MiB), and >=1MiB so size-
    dependent bugs (such as truncated hash-table positions) are caught. In
    `fixed-size` mode (for non-streaming fixed-block stubs), requires >=8
    passing cases without imposing the >=1MiB tier.
    """
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"name": "diff_ladder", "mode": diff_mode, "passed": False, "elapsed_s": 0.0, "detail": f"unreadable diff manifest: {exc}"}
    ok, detail = check_diff_manifest_doc(doc, diff_mode)
    return {"name": "diff_ladder", "mode": diff_mode, "passed": ok, "elapsed_s": 0.0, "detail": detail}


def check_diff_manifest_doc(doc: Dict[str, Any], diff_mode: str = "stream") -> Tuple[bool, str]:
    """Apply the per-mode ladder rules to an already loaded diff manifest."""
    sizes = doc.get("sizes") or []
    cases_passed = int(doc.get("cases_passed") or 0)
    has_sizes = isinstance(sizes, list) and bool(sizes) and all(isinstance(s, int) and s > 0 for s in sizes)
    ladder = (
        has_sizes
        and len(sizes) >= 5
        and min(sizes) <= 64
        and any(65536 <= s < 1048576 for s in sizes)
        and max(sizes) >= 1048576
    )
    base_ok = bool(doc.get("passed")) and int(doc.get("cases_failed") or 0) == 0
    shown = sorted(sizes)[:12] if isinstance(sizes, list) else []
    if diff_mode == "fixed-size":
        ok = base_ok and cases_passed >= 8 and has_sizes
        detail = f"fixed-size mode cases passed/failed: {cases_passed}/{doc.get('cases_failed')}, sizes: {shown}"
        if not ok:
            detail += " | fixed-size mode requires passed=true, cases_failed=0, and cases_passed>=8"
        return ok, detail
    if diff_mode == "float-ulp":
        ulp_tol = doc.get("ulp_tolerance")
        max_ulp = doc.get("max_observed_ulp")
        has_ulp = isinstance(ulp_tol, int) and ulp_tol >= 0 and isinstance(max_ulp, int) and max_ulp >= 0
        ok = base_ok and has_ulp and max_ulp <= ulp_tol and ladder
        detail = (
            f"float-ulp cases passed/failed: {cases_passed}/{doc.get('cases_failed')}, "
            f"ulp={max_ulp}/{ulp_tol}, sizes: {shown}"
        )
        if not ok:
            detail += " | float-ulp requires passed=true, max_observed_ulp<=ulp_tolerance, and full size ladder"
        return ok, detail
    ok = base_ok and ladder
    detail = f"cases passed/failed: {cases_passed}/{doc.get('cases_failed')}, sizes: {shown}"
    if not ok:
        detail += " | stream ladder must cover >=5 sizes with min<=64B, mid [64KB,1MiB), max>=1MiB, and passed=true"
    return ok, detail


def cmd_pkg(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    pkg_spec = normalize_pkg_spec(args.pkg)
    stage = getattr(args, "stage", "quick") or "quick"
    test_run = getattr(args, "test_run", None)
    neg_tags = detect_negative_tags(args.preflight, args.neg_tag)
    plan = build_pkg_plan(
        args.go,
        pkg_spec,
        neg_tags,
        args.timeout_sec,
        stage=stage,
        test_run=test_run,
    )

    out_path = args.out or (work_dir / "build" / "verify" / f"pkg_{slugify(pkg_spec)}_gate.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = package_source_digest(project_root, pkg_spec)
    except ValueError:
        # Missing package directory: the build steps below report the real failure.
        source = {"digest": None, "files": 0}

    if args.dry_run:
        receipt = {
            "schema_version": 1,
            "mode": "pkg",
            "stage": stage,
            "dry_run": True,
            "pkg": pkg_spec,
            "neg_tags": neg_tags,
            "passed": False,
            "abi0_verified": False,
            "dual_tags_ok": False,
            "c2plan9_generated": False,
            "asm2arm_generated": False,
            "asm_files": [p.as_posix() for p in (args.asm_file or [])],
            "asm_results": {},
            "source_digest": source["digest"],
            "source_files": source["files"],
            "planned_steps": plan,
        }
        # A dry run proves nothing: never emit a passing receipt and never write one.
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    started = time.monotonic()
    diff_step: Optional[Dict[str, Any]] = None
    diff_mode = getattr(args, "diff_mode", "stream") or "stream"
    if getattr(args, "diff_manifest", None) is not None:
        diff_step = validate_diff_manifest(args.diff_manifest, diff_mode=diff_mode)
        if not diff_step["passed"]:
            receipt = {
                "schema_version": 1,
                "mode": "pkg",
                "stage": stage,
                "pkg": pkg_spec,
                "passed": False,
                "total_elapsed_s": 0.0,
                "abi0_verified": False,
                "dual_tags_ok": False,
                "c2plan9_generated": False,
                "asm2arm_generated": False,
                "asm_files": [p.as_posix() for p in (args.asm_file or [])],
                "asm_results": {},
                "source_digest": source["digest"],
                "source_files": source["files"],
                "diff_ladder": diff_step,
                "receipt_path": str(out_path),
                "steps": [diff_step],
            }
            out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            return 1

    reuse_from = getattr(args, "reuse_receipt", None)
    if reuse_from:
        reuse_p = Path(reuse_from)
        old: Optional[Dict[str, Any]] = None
        reuse_mtime: Optional[float] = None
        try:
            loaded = json.loads(reuse_p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                old = loaded
                reuse_mtime = reuse_p.stat().st_mtime
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"go_verify_gate: cannot read --reuse-receipt ({exc}); running the plan\n")
        if old and old.get("dry_run"):
            sys.stderr.write("go_verify_gate: dry_run receipt cannot be reused; running the plan\n")
        elif old and old.get("passed") and old.get("stage") == stage:
            same_pkg = (old.get("pkg") == pkg_spec)
            current_keys = {_asm_rel_key(p, project_root) for p in (args.asm_file or [])}
            old_keys = {str(k).lstrip("./") for k in (old.get("asm_results") or {})}
            stale_asm = False
            if reuse_mtime is not None:
                for p in (args.asm_file or []):
                    ap = p if p.is_absolute() else (project_root / p)
                    if ap.is_file() and ap.stat().st_mtime > reuse_mtime:
                        stale_asm = True
                        break
            digest_changed = old.get("source_digest") != source["digest"]
            same_tags = old.get("neg_tags") == neg_tags
            old_symbols = {
                s for v in (old.get("asm_results") or {}).values() if isinstance(v, dict)
                for s in (v.get("checked_symbols") or [])
            }
            unchecked = sorted(set(args.expect_symbol or []) - old_symbols)
            reason = ""
            if not same_pkg:
                reason = "pkg mismatch"
            elif digest_changed:
                reason = "package sources changed since the receipt"
            elif stale_asm:
                reason = "asm file newer than receipt"
            elif not same_tags:
                reason = "negative tags differ from the receipt"
            elif unchecked:
                reason = f"symbols not checked by the receipt: {unchecked}"
            elif not (current_keys and current_keys <= old_keys):
                reason = "missing --asm-file coverage"
            if not reason:
                receipt = dict(old)
                receipt.update({
                    "receipt_path": str(out_path),
                    "reused": True,
                    "reused_from": str(reuse_p),
                    "total_elapsed_s": 0.0,
                    "source_digest": source["digest"],
                    "source_files": source["files"],
                })
                if diff_step is not None:
                    receipt["diff_ladder"] = diff_step
                    receipt["steps"] = list(old.get("steps", [])) + [diff_step]
                out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(json.dumps(receipt, ensure_ascii=False, indent=2))
                return 0
            sys.stderr.write(
                f"go_verify_gate: reuse receipt skipped ({reason}); running the plan\n"
            )

    steps: List[Dict[str, Any]] = []
    if diff_step is not None:
        steps.append(diff_step)
    all_ok = True
    for item in plan:
        env = build_go_env(work_dir, item["goos"], item["goarch"])
        res = run_step(item["name"], item["cmd"], project_root, env, item["timeout"])
        steps.append(res)
        if not res["passed"]:
            all_ok = False
            break

    abi0_verified = False
    dual_tags_ok = False
    c2plan9_generated = False
    asm2arm_generated = False
    asm_results: Dict[str, Any] = {}
    if all_ok and (args.asm_file or args.expect_symbol):
        nm_info = verify_asm_and_nm(
            args.go,
            project_root,
            work_dir,
            pkg_spec,
            args.asm_file,
            args.expect_symbol or [],
            args.timeout_sec,
        )
        steps.append(nm_info["step"])
        abi0_verified = bool(nm_info["abi0_verified"])
        dual_tags_ok = bool(nm_info["dual_tags_ok"])
        c2plan9_generated = bool(nm_info.get("c2plan9_generated", False))
        asm2arm_generated = bool(nm_info["asm2arm_generated"])
        asm_results = dict(nm_info.get("asm_results") or {})
        if not nm_info["step"]["passed"]:
            all_ok = False

    receipt = {
        "schema_version": 1,
        "mode": "pkg",
        "stage": stage,
        "pkg": pkg_spec,
        "passed": all_ok,
        "total_elapsed_s": round(time.monotonic() - started, 3),
        "abi0_verified": abi0_verified,
        "dual_tags_ok": dual_tags_ok,
        "c2plan9_generated": c2plan9_generated,
        "asm2arm_generated": asm2arm_generated,
        "asm_results": asm_results,
        "neg_tags": neg_tags,
        "source_digest": source["digest"],
        "source_files": source["files"],
        "diff_ladder": diff_step,
        "receipt_path": str(out_path),
        "steps": steps,
    }
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def cmd_repo(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    neg_tags = detect_negative_tags(args.preflight, args.neg_tag)
    full_parallel, short_parallel = compute_repo_parallelism(args.parallel)
    if args.compat_go:
        compat_go: Optional[str] = str(args.compat_go)
    elif getattr(args, "no_compat_go", False):
        compat_go = None
    else:
        compat_go = resolve_auto_compat_go(args.preflight)
    plan = build_repo_plan(
        args.go,
        neg_tags,
        short_parallel,
        args.timeout_sec,
        compat_go=compat_go,
        full_parallel=full_parallel,
        all_neg_tests=bool(getattr(args, "all_neg_tests", False)),
    )

    out_path = args.out or (work_dir / "reports" / "repo_gate_receipt.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        receipt = {
            "schema_version": 1,
            "mode": "repo",
            "dry_run": True,
            "parallel": short_parallel,
            "full_parallel": full_parallel,
            "short_parallel": short_parallel,
            "compat_go": compat_go,
            "neg_tags": neg_tags,
            "passed": False,
            "planned_steps": plan,
        }
        # A dry run proves nothing: never emit a passing receipt and never write one.
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    started = time.monotonic()
    steps: List[Dict[str, Any]] = []
    all_ok = True
    oom_recovered = False
    for item in plan:
        env = build_go_env(
            work_dir,
            item["goos"],
            item["goarch"],
            strip_goroot=bool(item.get("strip_goroot")),
        )
        res = run_step(item["name"], item["cmd"], project_root, env, item["timeout"])
        steps.append(res)
        if not res["passed"]:
            oom_pkgs = res.get("oom_killed_pkgs") or []
            retry_cmd = _build_oom_retry_cmd(item["cmd"], oom_pkgs) if (not res["timed_out"] and oom_pkgs) else None
            if retry_cmd is not None:
                retry_res = run_step(f"oom_retry_{item['name']}", retry_cmd, project_root, env, item["timeout"])
                steps.append(retry_res)
                if retry_res["passed"]:
                    res["oom_recovered"] = True
                    res["passed"] = True
                    oom_recovered = True
                    continue
            all_ok = False
            break

    finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    receipt = {
        "schema_version": 1,
        "mode": "repo",
        "started_at": started_at,
        "finished_at": finished_at,
        "parallel": short_parallel,
        "full_parallel": full_parallel,
        "short_parallel": short_parallel,
        "compat_go": compat_go,
        "oom_recovered": oom_recovered,
        "neg_tags": neg_tags,
        "passed": all_ok,
        "total_elapsed_s": round(time.monotonic() - started, 3),
        "receipt_path": str(out_path),
        "steps": steps,
    }
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def render_guard_source(package: str, test_name: str, call_guarded: str, lengths: Optional[Sequence[int]] = None) -> str:
    if not GUARD_TEMPLATE.is_file():
        raise FileNotFoundError(f"Guard template not found: {GUARD_TEMPLATE}")
    raw = GUARD_TEMPLATE.read_text(encoding="utf-8")
    values = {
        "PACKAGE": package.strip(),
        "TEST_NAME": test_name.strip(),
        "CALL_GUARDED": call_guarded.strip(),
        "LENGTHS": "{" + ", ".join(str(n) for n in (GUARD_DEFAULT_LENGTHS if lengths is None else lengths)) + "}",
    }
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], raw)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered


def cmd_render_guard(args: argparse.Namespace) -> int:
    vl = resolve_vl(args.vl, args.preflight)
    lengths = list(GUARD_DEFAULT_LENGTHS)
    if vl:
        lengths = sorted(set(lengths) | set(vl_lengths(vl)) | set(PAGE_BOUNDARY_LENGTHS))
    sys.stderr.write(f"go_verify_gate: guard lengths ({len(lengths)}): {lengths}\n")
    rendered = render_guard_source(args.package, args.test_name, args.call, lengths)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
        print(str(args.out))
    else:
        sys.stdout.write(rendered)
    return 0


def render_bench_source(package: str, bench_name: str, prepare_expr: str, sizes: List[int]) -> str:
    if not BENCH_TEMPLATE.is_file():
        raise FileNotFoundError(f"Benchmark template not found: {BENCH_TEMPLATE}")
    raw = BENCH_TEMPLATE.read_text(encoding="utf-8")
    workload_lines: List[str] = []
    for idx, sz in enumerate(sizes, 1):
        label = f"{sz // 1024}KB" if sz >= 1024 and sz % 1024 == 0 else f"{sz}B"
        workload_lines.append(f'\t\t{{name: "{label}", length: {sz}, seed: {idx}}},')
    values = {
        "PACKAGE": package.strip(),
        "BENCH_NAME": bench_name.strip(),
        "PREPARE": prepare_expr.strip(),
        "WORKLOADS": "\n".join(workload_lines),
    }
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], raw)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered


def cmd_render_bench(args: argparse.Namespace) -> int:
    sizes = [int(x.strip()) for x in args.sizes.split(",") if x.strip()]
    if not sizes:
        raise ValueError("At least one benchmark size is required")
    vl = resolve_vl(args.vl, args.preflight)
    if vl:
        sizes = list(dict.fromkeys(sizes + vl_lengths(vl)))
    sys.stderr.write(f"go_verify_gate: benchmark sizes ({len(sizes)}): {sizes}\n")
    rendered = render_bench_source(args.package, args.bench_name, args.prepare, sizes)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
        print(str(args.out))
    else:
        sys.stdout.write(rendered)
    return 0


def render_float_diff_source(
    package: str,
    test_name: str,
    cases_code: str,
    calls_code: str,
    ulp_tolerance: int = 8,
    storage_imports: str = "",
    pass_marker: str = "",
) -> str:
    if not FLOAT_DIFF_TEMPLATE.is_file():
        raise FileNotFoundError(f"Float differential template not found: {FLOAT_DIFF_TEMPLATE}")
    if ulp_tolerance < 0:
        raise ValueError("ulp_tolerance must be non-negative")
    raw = FLOAT_DIFF_TEMPLATE.read_text(encoding="utf-8")
    values = {
        "PACKAGE": package.strip(),
        "STORAGE_IMPORTS": storage_imports,
        "TEST_NAME": test_name.strip(),
        "ULP_TOLERANCE": str(int(ulp_tolerance)),
        "CASES": cases_code,
        "CALLS": calls_code,
        "PASS_MARKER": pass_marker,
    }
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], raw)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered


def _trailing_newline(text: Optional[str]) -> str:
    """{{PASS_MARKER}} and {{STORAGE_IMPORTS}} sit at column 0 before literal text."""
    value = text or ""
    return value if (not value or value.endswith("\n")) else value + "\n"


def cmd_render_float_diff(args: argparse.Namespace) -> int:
    rendered = render_float_diff_source(
        package=args.package,
        test_name=args.test_name,
        cases_code=args.cases,
        calls_code=args.calls,
        ulp_tolerance=args.ulp_tolerance,
        storage_imports=_trailing_newline(args.storage_imports),
        pass_marker=_trailing_newline(args.pass_marker),
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
        print(str(args.out))
    else:
        sys.stdout.write(rendered)
    return 0


def diff_case_rows(
    suite: Dict[str, Any],
    sizes: Sequence[int],
    vl: Optional[int] = None,
    seeds: int = 1,
) -> List[Tuple[str, str, int, int]]:
    """Expand a cases.json suite into concrete (name, scenario, length, seed) rows.

    `lengths` categories become numbers: empty -> 0, single -> one element,
    nonempty / at-least-two -> the size ladder plus VL-derived and page-boundary lengths.
    """
    element_bytes = max(1, int((suite.get("selectors") or {}).get("element_bits") or 8) // 8)
    ladder = sorted({int(s) for s in sizes} | set(vl_lengths(vl)) | set(PAGE_BOUNDARY_LENGTHS))
    rows: List[Tuple[str, str, int, int]] = []
    seed = 0
    for case in suite.get("cases") or []:
        category = str(case.get("lengths") or "")
        if category == "empty":
            lengths = [0]
        elif category == "single":
            lengths = [element_bytes]
        elif category == "at-least-two":
            lengths = [n for n in ladder if n >= 2]
        elif category == "nonempty":
            lengths = [n for n in ladder if n >= 1]
        else:
            raise ValueError(f"Unknown lengths category {category!r} in case {case.get('id')!r}")
        for length in lengths:
            for _ in range(max(1, int(seeds))):
                seed += 1
                rows.append((str(case.get("id")), str(case.get("scenario")), length, seed))
    if not rows:
        raise ValueError(f"Suite {suite.get('family')!r} produced no rows")
    return rows


def writable_fragment(mode: str, reference: str, actual: str, nan_class: bool = False) -> str:
    """Fill a writable_states / writable_calls fragment for the {{CALLS}} slot."""
    path = WRITABLE_STATES_TEMPLATE if mode == "states" else WRITABLE_CALLS_TEMPLATE
    if not path.is_file():
        raise FileNotFoundError(f"Writable fragment not found: {path}")
    values = {
        "REFERENCE": reference.strip(),
        "ACTUAL": actual.strip(),
        "NAN_CLASS": "true" if nan_class else "false",
    }
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], path.read_text(encoding="utf-8"))
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered.rstrip("\n") + "\n"


def render_diff_source(
    package: str,
    test_name: str,
    rows: Sequence[Tuple[str, str, int, int]],
    calls_code: str,
    storage_imports: str = "",
    pass_marker: str = "",
    seeds: int = 1,
) -> str:
    if not DIFF_TEMPLATE.is_file():
        raise FileNotFoundError(f"Differential template not found: {DIFF_TEMPLATE}")
    raw = DIFF_TEMPLATE.read_text(encoding="utf-8")
    case_lines = []
    for case_id, scenario, length, seed in rows:
        name = f"{case_id}-{length}B" if seeds <= 1 else f"{case_id}-{length}B-s{seed}"
        case_lines.append(f'\t\t{{name: "{name}", scenario: "{scenario}", length: {length}, seed: {seed}}},')
    values = {
        "PACKAGE": package.strip(),
        "STORAGE_IMPORTS": storage_imports,
        "TEST_NAME": test_name.strip(),
        "CASES": "\n".join(case_lines),
        "CALLS": calls_code,
        "PASS_MARKER": pass_marker,
    }
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], raw)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered


def cmd_render_diff(args: argparse.Namespace) -> int:
    cases_doc = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    suites = {str(s.get("family")): s for s in cases_doc.get("suites") or []}
    if args.family not in suites:
        raise ValueError(f"Unknown family {args.family!r}; cases.json has: {', '.join(sorted(suites))}")
    sizes = [int(x.strip()) for x in args.sizes.split(",") if x.strip()]
    if not sizes:
        raise ValueError("At least one differential size is required")
    vl = resolve_vl(args.vl, args.preflight)
    rows = diff_case_rows(suites[args.family], sizes, vl, args.seeds)
    recorded = sorted({length for _, _, length, _ in rows if length > 0})
    ok, detail = check_diff_manifest_doc(
        {"passed": True, "cases_failed": 0, "cases_passed": len(rows), "sizes": recorded},
        args.diff_mode,
    )
    if not ok:
        raise ValueError(
            f"Generated cases would not satisfy --diff-mode {args.diff_mode}: {detail}; "
            "adjust --sizes / --seeds or pick the other mode"
        )
    if args.reference or args.actual:
        if not (args.reference and args.actual and args.storage_mode):
            raise ValueError("--reference and --actual need --storage-mode states|calls")
        calls_code = writable_fragment(args.storage_mode, args.reference, args.actual, args.nan_class)
        storage_imports = '\t"math"\n' if args.storage_imports is None else _trailing_newline(args.storage_imports)
    elif args.calls:
        calls_code = args.calls
        storage_imports = _trailing_newline(args.storage_imports) if args.storage_imports else ""
    else:
        raise ValueError("Pass --reference and --actual with --storage-mode, or pass --calls")
    rendered = render_diff_source(
        args.package,
        args.test_name,
        rows,
        calls_code,
        storage_imports,
        _trailing_newline(args.pass_marker),
        args.seeds,
    )
    manifest = f"$WORK_DIR/build/verify/{args.test_name}_diff_manifest.json"
    sys.stderr.write(f"go_verify_gate: diff rows {len(rows)}, sizes {recorded}\n")
    sys.stderr.write(
        f"go_verify_gate: run KP_DIFF_MANIFEST={manifest} go test -run '^{args.test_name}$' -count=1, then pass "
        f"--diff-manifest {manifest} --diff-mode {args.diff_mode} to pkg --stage full\n"
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
        print(str(args.out))
    else:
        sys.stdout.write(rendered)
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    preflight = json.loads(args.preflight.read_text(encoding="utf-8"))
    asm_files = preflight.get("project", {}).get("plan9_asm", {}).get("files", [])
    pkg_filter = {normalize_pkg_spec(p) for p in (args.pkg or [])}

    by_pkg: Dict[str, List[Dict[str, Any]]] = {}
    for f in asm_files:
        if f.get("arch") != "amd64" or f.get("has_sibling_arm64"):
            continue
        if f.get("kernel_kind") == "hw-probe":
            continue
        rel = str(f.get("path", ""))
        pkg_rel = Path(rel).parent.as_posix() if "/" in rel else "."
        pkg_spec = normalize_pkg_spec(pkg_rel)
        if pkg_filter and pkg_spec not in pkg_filter:
            continue
        by_pkg.setdefault(pkg_spec, []).append(f)

    out_path = args.out or (work_dir / "reports" / "profile_coverage.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    prof_dir = work_dir / "build" / "profile"
    prof_dir.mkdir(parents=True, exist_ok=True)
    env = build_go_env(work_dir, "linux", "arm64")

    pkg_reports: Dict[str, Any] = {}
    target_reports: Dict[str, Any] = {}
    total_actionable = sum(len(v) for v in by_pkg.values())
    min_targets = max(1, int(getattr(args, "min_targets", 4)))
    max_benches = max(0, int(getattr(args, "max_benches", 6)))
    force_prof = bool(getattr(args, "force", False))
    skip_small = (not force_prof) and (not args.dry_run) and (total_actionable < min_targets or len(by_pkg) <= 1)

    if skip_small:
        skip_reason = f"total_actionable={total_actionable} (< {min_targets}) or packages={len(by_pkg)} (<= 1); skipped bench sampling (pass --force to run)"
        for pkg_spec, pkg_targets in sorted(by_pkg.items()):
            all_benches = sorted({b for t in pkg_targets for b in (t.get("pkg_benchmarks") or [])})
            sel, per_t = select_covering_benchmarks(pkg_targets, all_benches)
            if max_benches > 0 and len(sel) > max_benches:
                sel = sel[:max_benches]
            pkg_reports[pkg_spec] = {
                "status": "static-rank-skipped",
                "benchmarks_total": len(all_benches),
                "selected_benchmarks": sel,
            }
            for t in pkg_targets:
                tid = str(t.get("path", ""))
                cand_benches = list(per_t.get(tid, []))
                if max_benches > 0 and len(cand_benches) > max_benches:
                    cand_benches = cand_benches[:max_benches]
                target_reports[tid] = {
                    "target_id": tid,
                    "pkg": pkg_spec,
                    "has_benchmarks": bool(all_benches),
                    "covered": False,
                    "profile_status": "static-rank-skipped",
                    "cpu_pct": 0.0,
                    "candidate_benchmarks": cand_benches,
                    "covering_benchmarks": cand_benches,
                }
        report = {
            "schema_version": 1,
            "dry_run": False,
            "profile_skipped": True,
            "skip_reason": skip_reason,
            "packages": pkg_reports,
            "targets": target_reports,
        }
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    for pkg_spec, pkg_targets in sorted(by_pkg.items()):
        if args.dry_run:
            all_benches = sorted({b for t in pkg_targets for b in (t.get("pkg_benchmarks") or [])})
            sel, per_t = select_covering_benchmarks(pkg_targets, all_benches)
            pkg_reports[pkg_spec] = {
                "dry_run": True,
                "benchmarks_total": len(all_benches),
                "selected_benchmarks": sel,
            }
            for t in pkg_targets:
                tid = str(t.get("path", ""))
                target_reports[tid] = {
                    "target_id": tid,
                    "pkg": pkg_spec,
                    "has_benchmarks": bool(all_benches),
                    "covered": False,
                    "profile_status": "dry-run" if all_benches else "unprofiled-no-benchmarks",
                    "cpu_pct": 0.0,
                    "candidate_benchmarks": per_t.get(tid, []),
                    "covering_benchmarks": [],
                }
            continue

        list_step = run_step(
            f"list_bench_{slugify(pkg_spec)}",
            [args.go, "test", "-list", "^Benchmark", pkg_spec],
            project_root,
            env,
            min(60, args.timeout_sec),
            tail_chars=10**9,  # keep the whole benchmark list instead of re-running the command
        )
        all_benches = [
            ln.strip() for ln in list_step.get("output_tail", "").splitlines()
            if ln.strip().startswith("Benchmark")
        ]
        if not list_step["passed"]:
            pkg_reports[pkg_spec] = {
                "benchmarks_total": 0,
                "selected_benchmarks": [],
                "status": "error-list-failed",
                "error_tail": list_step.get("output_tail", ""),
            }
            for t in pkg_targets:
                tid = str(t.get("path", ""))
                target_reports[tid] = {
                    "target_id": tid,
                    "pkg": pkg_spec,
                    "has_benchmarks": False,
                    "covered": False,
                    "profile_status": "error-list-failed",
                    "cpu_pct": 0.0,
                    "covering_benchmarks": [],
                    "covered_fallback_files": [],
                    "matched_pprof_funcs": [],
                }
            continue

        if not all_benches:
            pkg_reports[pkg_spec] = {
                "benchmarks_total": 0,
                "selected_benchmarks": [],
                "status": "unprofiled-no-benchmarks",
            }
            for t in pkg_targets:
                tid = str(t.get("path", ""))
                target_reports[tid] = {
                    "target_id": tid,
                    "pkg": pkg_spec,
                    "has_benchmarks": False,
                    "covered": False,
                    "profile_status": "unprofiled-no-benchmarks",
                    "cpu_pct": 0.0,
                    "covering_benchmarks": [],
                    "covered_fallback_files": [],
                    "matched_pprof_funcs": [],
                }
            continue

        selected_benches, per_t = select_covering_benchmarks(pkg_targets, all_benches)
        if max_benches > 0 and len(selected_benches) > max_benches:
            selected_benches = selected_benches[:max_benches]
        bench_regex = "^(?:" + "|".join(re.escape(b) for b in selected_benches) + ")$"
        cov_file = prof_dir / f"{slugify(pkg_spec)}.cover"
        cpu_file = prof_dir / f"{slugify(pkg_spec)}.cpu.pprof"
        prof_step = run_step(
            f"profile_{slugify(pkg_spec)}",
            [
                args.go, "test", "-run", "^$", "-bench", bench_regex,
                "-benchtime", args.benchtime, "-count=1",
                "-coverprofile", str(cov_file), "-cpuprofile", str(cpu_file),
                pkg_spec,
            ],
            project_root,
            env,
            args.timeout_sec,
        )

        cov_stats = parse_coverprofile(cov_file.read_text(encoding="utf-8", errors="ignore")) if cov_file.is_file() else {}
        pprof_rows: List[Dict[str, Any]] = []
        if cpu_file.is_file():
            try:
                pp = subprocess.run(
                    [args.go, "tool", "pprof", "-top", "-nodecount=120", str(cpu_file)],
                    cwd=str(project_root), env=env, capture_output=True, text=True, check=False, timeout=60,
                )
                if pp.returncode == 0:
                    pprof_rows = parse_pprof_top(pp.stdout)
            except subprocess.TimeoutExpired:
                pass

        pkg_reports[pkg_spec] = {
            "benchmarks_total": len(all_benches),
            "selected_benchmarks": selected_benches,
            "bench_passed": prof_step["passed"],
            "elapsed_s": prof_step["elapsed_s"],
            "pprof_samples": len(pprof_rows),
        }

        pkg_norm = pkg_spec.lstrip("./")
        for t in pkg_targets:
            tid = str(t.get("path", ""))
            fb_files = list(t.get("go_fallback_files") or [])
            stem = Path(tid).stem
            base_stem = re.sub(r"_(?:amd64|asm)$", "", stem)

            covered_fbs: List[str] = []
            for cov_path, (hit_stmts, _) in cov_stats.items():
                if hit_stmts <= 0:
                    continue
                bname = Path(cov_path).name
                if bname in fb_files or (base_stem and base_stem in bname and not bname.endswith("_test.go")):
                    covered_fbs.append(bname)

            raw_sources = [base_stem] + [str(s).lstrip("·") for s in (t.get("text_symbols") or [])]
            t_toks = _expand_tokens([tok for s in raw_sources for tok in extract_semantic_tokens(s)])
            matched_funcs: List[Dict[str, Any]] = []
            for row in pprof_rows:
                fn_full = row["func"]
                if pkg_norm and pkg_norm != "." and pkg_norm not in fn_full:
                    continue
                fn_short = fn_full.rsplit("/", 1)[-1]
                fn_toks = _expand_tokens(extract_semantic_tokens(fn_short))
                if t_toks & fn_toks:
                    matched_funcs.append(row)

            cpu_pct = round(
                min(100.0, max((r["cum_pct"] for r in matched_funcs), default=0.0)),
                2,
            )
            is_covered = bool(prof_step["passed"] and (covered_fbs or matched_funcs))
            target_reports[tid] = {
                "target_id": tid,
                "pkg": pkg_spec,
                "has_benchmarks": True,
                "covered": is_covered,
                "profile_status": "covered" if is_covered else "unprofiled-zero-coverage",
                "cpu_pct": cpu_pct,
                "covering_benchmarks": selected_benches if is_covered else per_t.get(tid, []),
                "covered_fallback_files": sorted(set(covered_fbs)),
                "matched_pprof_funcs": matched_funcs[:10],
            }

    report = {
        "schema_version": 1,
        "dry_run": bool(args.dry_run),
        "packages": pkg_reports,
        "targets": target_reports,
    }
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pkg = sub.add_parser("pkg", help="阶段 4 single-package orthogonal verification gate")
    p_pkg.add_argument("--project-root", required=True, type=Path)
    p_pkg.add_argument("--work-dir", required=True, type=Path)
    p_pkg.add_argument("--pkg", required=True, help="Relative single Go package path (no ./...)")
    p_pkg.add_argument("--stage", choices=["quick", "fast", "full"], default="quick", help="quick: build/nm/-short sanity (default); fast: build/vet/nm/-short; full: full orthogonal gate")
    p_pkg.add_argument("--test-run", help="Optional -run regex for Go test step")
    p_pkg.add_argument("--preflight", type=Path, help="Optional preflight.json to auto-detect negative tags")
    p_pkg.add_argument("--neg-tag", action="append", default=[], help="Additional negative fallback tag (repeatable)")
    p_pkg.add_argument(
        "--asm-file",
        action="append",
        default=[],
        type=Path,
        help="Generated *_arm64.s to inspect dual build tags & nm symbols (repeatable)",
    )
    p_pkg.add_argument("--expect-symbol", action="append", default=[], help="Expected symbol in go tool nm (repeatable)")
    p_pkg.add_argument("--go", default="go")
    p_pkg.add_argument("--timeout-sec", type=int, default=180)
    p_pkg.add_argument(
        "--diff-manifest",
        type=Path,
        help="Optional differential size-ladder manifest (written via KP_DIFF_MANIFEST)",
    )
    p_pkg.add_argument(
        "--diff-mode",
        choices=["stream", "fixed-size", "float-ulp"],
        default="stream",
        help="stream requires <=64B, [64KB,1MiB), >=1MiB; fixed-size allows non-streaming kernels with >=8 passed cases; float-ulp verifies ULP tolerance",
    )
    p_pkg.add_argument(
        "--reuse-receipt",
        type=Path,
        help="Reuse a passed same-package gate receipt when it matches pkg, freshness, and covers all --asm-file entries",
    )
    p_pkg.add_argument("--out", type=Path, help="Receipt JSON output path")
    p_pkg.add_argument("--dry-run", action="store_true", help="Emit planned commands without running go")

    p_repo = sub.add_parser("repo", help="阶段 5 full-repo once-per-migration orthogonal regression gate")
    p_repo.add_argument("--project-root", required=True, type=Path)
    p_repo.add_argument("--work-dir", required=True, type=Path)
    p_repo.add_argument("--preflight", type=Path)
    p_repo.add_argument("--neg-tag", action="append", default=[])
    p_repo.add_argument("--all-neg-tests", action="store_true", help="Run full-repo -short tests on all neg tags instead of primary tag + build/vet on all")
    p_repo.add_argument("--go", default="go")
    p_repo.add_argument("--compat-go", type=Path, help="Optional older Go binary (auto-detected from preflight if omitted)")
    p_repo.add_argument("--no-compat-go", action="store_true", help="Disable auto-detected compat_go step")
    p_repo.add_argument("--parallel", type=int, help="Override memory-safe go test -p concurrency")
    p_repo.add_argument("--timeout-sec", type=int, default=900)
    p_repo.add_argument("--out", type=Path, help="Receipt JSON output path")
    p_repo.add_argument("--dry-run", action="store_true")

    p_prof = sub.add_parser("profile", help="阶段 4 functional-surface-covering benchmark profiler with coverage guard")
    p_prof.add_argument("--project-root", required=True, type=Path)
    p_prof.add_argument("--work-dir", required=True, type=Path)
    p_prof.add_argument("--preflight", required=True, type=Path)
    p_prof.add_argument("--pkg", action="append", default=[], help="Optional relative package filter (repeatable)")
    p_prof.add_argument("--go", default="go")
    p_prof.add_argument("--benchtime", default="100ms")
    p_prof.add_argument("--min-targets", type=int, default=4, help="Skip benchmark profiling below this actionable target count unless --force")
    p_prof.add_argument("--max-benches", type=int, default=6, help="Max benchmarks executed per package during profile (0 disables cap)")
    p_prof.add_argument("--force", action="store_true", help="Always execute benchmark profiling regardless of target/package count")
    p_prof.add_argument("--timeout-sec", type=int, default=120)
    p_prof.add_argument("--out", type=Path)
    p_prof.add_argument("--dry-run", action="store_true")

    p_guard = sub.add_parser("render-guard", help="Render PROT_NONE trailing guard-page Go test from asset template")
    p_guard.add_argument("--package", required=True)
    p_guard.add_argument("--test-name", required=True)
    p_guard.add_argument("--call", required=True, help="Go expression(s) using `guarded` slice, e.g. `_ = SumU64(guarded)`")
    p_guard.add_argument("--vl", type=int, help="Host SVE vector length in bytes; adds VL-derived and page-boundary lengths")
    p_guard.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes from")
    p_guard.add_argument("--out", type=Path)

    p_bench = sub.add_parser("render-bench", help="Render standard multi-size micro-benchmark Go test from asset template")
    p_bench.add_argument("--package", required=True)
    p_bench.add_argument("--bench-name", default="BenchmarkKernelSizes")
    p_bench.add_argument("--prepare", required=True, help="Go helper expression accepting (length int, seed int64) returning (run, reset)")
    p_bench.add_argument("--sizes", default="16,64,256,1024,16384,262144")
    p_bench.add_argument("--vl", type=int, help="Host SVE vector length in bytes; appends VL-derived sizes")
    p_bench.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes from")
    p_bench.add_argument("--out", type=Path)

    p_fdiff = sub.add_parser("render-float-diff", help="Render ULP-tolerant floating-point differential Go test")
    p_fdiff.add_argument("--package", required=True)
    p_fdiff.add_argument("--test-name", default="TestFloatULPDiff")
    p_fdiff.add_argument("--ulp-tolerance", type=int, default=8)
    p_fdiff.add_argument("--cases", default='\t\t{name: "default", scenario: "values", length: 64, seed: 1},')
    p_fdiff.add_argument("--calls", default="\t\t\tcaseULP, ok = kpWithinULP32(0, 0, ulpTol)")
    p_fdiff.add_argument("--storage-imports", help='Extra import lines before the fixed block, e.g. \'\\t"reflect"\\n\'')
    p_fdiff.add_argument("--pass-marker", help="Go statements appended after a passing case (must end with a newline)")
    p_fdiff.add_argument("--out", type=Path)

    p_diff = sub.add_parser("render-diff", help="Render integer differential Go test rows from a cases.json suite")
    p_diff.add_argument("--family", required=True, help="Suite family in cases.json, e.g. byte-xor")
    p_diff.add_argument("--cases", default=str(CASES_JSON), help="cases.json path (default: bundled asset)")
    p_diff.add_argument("--package", required=True)
    p_diff.add_argument("--test-name", required=True)
    p_diff.add_argument("--sizes", default=",".join(str(n) for n in DEFAULT_DIFF_SIZES))
    p_diff.add_argument("--vl", type=int, help="Host SVE vector length in bytes; adds VL-derived lengths")
    p_diff.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes from")
    p_diff.add_argument("--seeds", type=int, default=1, help="Rows per (case, length); raise it to reach >=8 rows in fixed-size mode")
    p_diff.add_argument("--reference", help="Adapter expression for the reference implementation")
    p_diff.add_argument("--actual", help="Adapter expression for the candidate implementation")
    p_diff.add_argument("--storage-mode", choices=["states", "calls"], help="Writable fragment: states (slices/maps/pointers) or calls (slices)")
    p_diff.add_argument("--nan-class", action="store_true", help="Treat NaN == NaN as equal for float64 state fields")
    p_diff.add_argument("--calls", help="Raw {{CALLS}} block when no writable fragment applies")
    p_diff.add_argument("--storage-imports", help='Import lines before the fixed block (default: math for writable fragments)')
    p_diff.add_argument("--pass-marker", help="Go statements appended after a passing case")
    p_diff.add_argument("--diff-mode", choices=["stream", "fixed-size"], default="stream", help="Ladder the rows must satisfy")
    p_diff.add_argument("--out", type=Path)

    args = ap.parse_args()
    try:
        handlers = {
            "pkg": cmd_pkg,
            "repo": cmd_repo,
            "profile": cmd_profile,
            "render-guard": cmd_render_guard,
            "render-bench": cmd_render_bench,
            "render-float-diff": cmd_render_float_diff,
            "render-diff": cmd_render_diff,
        }
        return int(handlers[args.cmd](args) or 0)
    except (ValueError, OSError, KeyError) as exc:
        sys.stderr.write(f"go_verify_gate: ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
