#!/usr/bin/env python3
"""Orthogonal tiered Go verification gate and guard-page test generator (v7.4).

Replaces ad-hoc multi-tag `-race` loops and unused v6 spec renderers with three
deterministic commands:
  - `pkg`: 阶段 5 minimal single-package orthogonal gate (non-race full pkg +
    `-short -race` pkg + negative-tag `-short` without `-race` + `.abi0` nm).
  - `repo`: 阶段 6 once-per-migration full-repo orthogonal regression with
    memory-tiered `-p` concurrency, OOM `-p 1` auto-recovery, and optional Go 1.16 compat build.
  - `render-guard`: Zero-friction `PROT_NONE` guard-page test generator.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parent.parent
GUARD_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "guard_page_test.go.tmpl"
BENCH_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "benchmark_test.go.tmpl"
FLOAT_DIFF_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "differential_float_test.go.tmpl"
RECOGNIZED_NEG_TAGS = ("noasmtest", "noasm", "purego", "nounsafe")
VALID_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PLACEHOLDER_RE = re.compile(r"{{\s*([A-Z0-9_]+)\s*}}")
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
    """Return (full_parallel, short_parallel) for 阶段 6 full-repo `go test` steps."""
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
    if not preflight_path or not preflight_path.is_file():
        return None
    try:
        doc = json.loads(preflight_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tools = doc.get("host", {}).get("tools", {})
    compat = tools.get("compat_go")
    if not compat or not isinstance(compat, str) or not os.access(compat, os.X_OK):
        return None
    go_mod_ver = _parse_go_ver_pair(
        doc.get("project", {}).get("build_system", {}).get("go_mod", {}).get("go_version", "")
    )
    if not go_mod_ver:
        return compat
    compat_ver: Optional[Tuple[int, int]] = None
    for item in tools.get("go_installations") or []:
        if item.get("path") == compat:
            compat_ver = _parse_go_ver_pair(item.get("version", ""))
            break
    if compat_ver is None:
        res = subprocess.run([compat, "version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
        if res.returncode == 0:
            compat_ver = _parse_go_ver_pair(res.stdout)
    if compat_ver and compat_ver < go_mod_ver:
        return None
    return compat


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


def run_step(
    name: str,
    cmd: List[str],
    cwd: Path,
    env: Dict[str, str],
    timeout_sec: int,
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
            out, _ = proc.communicate()
            rc = -9
    elapsed = round(time.monotonic() - started, 3)
    full_out = out or ""
    step: Dict[str, Any] = {
        "name": name,
        "cmd": cmd,
        "goos": env.get("GOOS", ""),
        "goarch": env.get("GOARCH", ""),
        "rc": rc,
        "elapsed_s": elapsed,
        "passed": (rc == 0) and not timed_out,
        "timed_out": timed_out,
        "output_tail": full_out.strip()[-1500:],
    }
    if not step["passed"] and not timed_out:
        oom_pkgs = detect_oom_killed_packages(full_out)
        if oom_pkgs:
            step["oom_killed_pkgs"] = oom_pkgs
    return step


def _inspect_asm_headers(asm_path: Path) -> Tuple[bool, bool, List[str]]:
    txt = asm_path.read_text(encoding="utf-8", errors="ignore")
    head = "\n".join(txt.splitlines()[:25])
    c2p9 = "Code generated by c2plan9.py" in head
    has_go_build = bool(re.search(r"(?m)^//go:build\s+", head))
    has_legacy = bool(re.search(r"(?m)^//\s*\+build\s+", head))
    syms: List[str] = []
    for raw in re.findall(r"(?m)^\s*TEXT\s+([^\s(]+)", txt):
        clean = raw.split("·")[-1].strip()
        if clean and clean not in syms:
            syms.append(clean)
    return (has_go_build and has_legacy), c2p9, syms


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

    asm_meta: List[Tuple[str, bool, bool, List[str]]] = []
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
                "asm_results": {},
            }
        if not raw_p.is_absolute():
            rel_key = raw_p.as_posix().lstrip("./")
        else:
            try:
                rel_key = ap.resolve().relative_to(project_root.resolve()).as_posix()
            except ValueError:
                rel_key = ap.as_posix()
        d_ok, c2_ok, parsed_syms = _inspect_asm_headers(ap)
        asm_meta.append((rel_key, d_ok, c2_ok, parsed_syms))

    dual_tags_ok = bool(asm_meta) and all(d for _, d, _, _ in asm_meta)
    c2p9_generated = bool(asm_meta) and all(c for _, _, c, _ in asm_meta)
    if len(asm_meta) == 1 and expect_symbols:
        symbols = list(dict.fromkeys(expect_symbols))
    else:
        symbols = list(dict.fromkeys(list(expect_symbols) + [s for _, _, _, psyms in asm_meta for s in psyms]))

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
                "c2plan9_generated": c2p9_generated,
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
                "c2plan9_generated": c2p9_generated,
                "asm_results": {},
            }

        nm_step = run_step("nm_abi0", [go_bin, "tool", "nm", str(target_obj)], project_root, env, 60)
        if not nm_step["passed"]:
            return {
                "step": nm_step,
                "abi0_verified": False,
                "dual_tags_ok": dual_tags_ok,
                "c2plan9_generated": c2p9_generated,
                "asm_results": {},
            }

        # Read full nm stdout separately so large binaries aren't truncated at 1500 chars
        full_nm = subprocess.run(
            [go_bin, "tool", "nm", str(target_obj)],
            cwd=str(project_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        ).stdout

        def _sym_present(sym: str) -> bool:
            return bool(re.search(rf"(?m)\s[Tt]\s+(?:[^\s]*[./·])?{re.escape(sym)}(?:\.abi0)?$", full_nm))

        asm_results: Dict[str, Dict[str, Any]] = {}
        for key, d_ok, c2_ok, psyms in asm_meta:
            f_check = list(dict.fromkeys(expect_symbols)) if (len(asm_meta) == 1 and expect_symbols) else list(psyms)
            f_missing = [sym for sym in f_check if not _sym_present(sym)]
            asm_results[key] = {
                "abi0_verified": not f_missing,
                "dual_tags_ok": d_ok,
                "c2plan9_generated": c2_ok,
                "checked_symbols": f_check,
                "missing_symbols": f_missing,
            }

        missing = [sym for sym in symbols if not _sym_present(sym)]
        passed = (not missing) and all(v["abi0_verified"] for v in asm_results.values())
        nm_step["passed"] = passed
        if missing:
            nm_step["rc"] = 1
            nm_step["output_tail"] = f"Missing symbols in go tool nm: {missing}"
        return {
            "step": nm_step,
            "abi0_verified": passed,
            "dual_tags_ok": dual_tags_ok,
            "c2plan9_generated": c2p9_generated,
            "checked_symbols": symbols,
            "missing_symbols": missing,
            "asm_results": asm_results,
        }


def build_pkg_plan(
    go_bin: str,
    pkg_spec: str,
    neg_tags: List[str],
    timeout_sec: int,
    short_test: bool = False,
    stage: str = "full",
    test_run: Optional[str] = None,
    exhaustive: bool = False,
) -> List[Dict[str, Any]]:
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

    if not exhaustive:
        # The stage-6 repo gate re-runs the full suite, `-short -race`, and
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

    test_cmd = [go_bin, "test"]
    if short_test:
        test_cmd.append("-short")
    if test_run:
        test_cmd.extend(["-run", test_run])
    test_cmd.extend(["-count=1", "-timeout", f"{timeout_sec}s", pkg_spec])
    plan.append({"name": "arm64_test", "goos": "linux", "goarch": "arm64", "cmd": test_cmd, "timeout": timeout_sec + 15})
    plan.append({
        "name": "arm64_test_short_race",
        "goos": "linux",
        "goarch": "arm64",
        "cmd": [go_bin, "test", "-short", "-race", "-count=1", "-timeout", f"{timeout_sec}s", pkg_spec],
        "timeout": timeout_sec + 15,
    })
    neg_to = min(90, timeout_sec)
    for tag in neg_tags:
        plan.extend([
            {"name": f"neg_{tag}_build", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "-tags", tag, pkg_spec], "timeout": neg_to},
            {"name": f"neg_{tag}_vet", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "-tags", tag, pkg_spec], "timeout": neg_to},
            # Hard orthogonal rule: negative fallback tags MUST NOT run with -race.
            {"name": f"neg_{tag}_test_short", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "test", "-short", "-count=1", "-timeout", f"{neg_to}s", "-tags", tag, pkg_spec], "timeout": neg_to + 15},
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


def validate_diff_manifest(path: Optional[Path], diff_mode: str = "stream") -> Dict[str, Any]:
    """Validate the differential size-ladder manifest for one target.

    The differential test template writes this manifest (sizes actually run +
    pass/fail) when KP_DIFF_MANIFEST is set. In `stream` mode (default), the
    ladder must span <=64B, a mid-range tier [64KB, 1MiB), and >=1MiB so size-
    dependent bugs (such as truncated hash-table positions) are caught. In
    `fixed-size` mode (for non-streaming fixed-block stubs), requires >=8
    passing cases without imposing the >=1MiB tier.
    """
    if path is None:
        return {
            "name": "diff_ladder",
            "mode": diff_mode,
            "passed": False,
            "elapsed_s": 0.0,
            "detail": "--diff-manifest is required at --stage full: render the differential test with "
                      "KP_DIFF_MANIFEST=<path> (assets/plan9-arm64/tests/differential_test.go.tmpl) covering "
                      "16B..256KB plus one >=1MiB case, run it, and pass the manifest path",
        }
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"name": "diff_ladder", "mode": diff_mode, "passed": False, "elapsed_s": 0.0, "detail": f"unreadable diff manifest: {exc}"}
    sizes = doc.get("sizes") or []
    cases_passed = int(doc.get("cases_passed") or 0)
    if diff_mode == "fixed-size":
        ok = (
            bool(doc.get("passed"))
            and int(doc.get("cases_failed") or 0) == 0
            and cases_passed >= 8
            and isinstance(sizes, list)
            and bool(sizes)
            and all(isinstance(s, int) and s > 0 for s in sizes)
        )
        detail = f"fixed-size mode cases passed/failed: {cases_passed}/{doc.get('cases_failed')}, sizes: {sorted(sizes)[:12]}"
        if not ok:
            detail += " | fixed-size mode requires passed=true, cases_failed=0, and cases_passed>=8"
        return {"name": "diff_ladder", "mode": diff_mode, "passed": ok, "elapsed_s": 0.0, "detail": detail}

    if diff_mode == "float-ulp":
        ulp_tol = doc.get("ulp_tolerance")
        max_ulp = doc.get("max_observed_ulp")
        has_ulp = isinstance(ulp_tol, int) and ulp_tol >= 0 and isinstance(max_ulp, int) and max_ulp >= 0
        ok = (
            bool(doc.get("passed"))
            and int(doc.get("cases_failed") or 0) == 0
            and has_ulp
            and max_ulp <= ulp_tol
            and isinstance(sizes, list)
            and len(sizes) >= 5
            and all(isinstance(s, int) and s > 0 for s in sizes)
            and min(sizes) <= 64
            and any(65536 <= s < 1048576 for s in sizes)
            and max(sizes) >= 1048576
        )
        detail = (
            f"float-ulp cases passed/failed: {cases_passed}/{doc.get('cases_failed')}, "
            f"ulp={max_ulp}/{ulp_tol}, sizes: {sorted(sizes)[:12] if isinstance(sizes, list) else []}"
        )
        if not ok:
            detail += " | float-ulp requires passed=true, max_observed_ulp<=ulp_tolerance, and full size ladder"
        return {"name": "diff_ladder", "mode": diff_mode, "passed": ok, "elapsed_s": 0.0, "detail": detail}

    ok = (
        bool(doc.get("passed"))
        and int(doc.get("cases_failed") or 0) == 0
        and isinstance(sizes, list)
        and len(sizes) >= 5
        and all(isinstance(s, int) and s > 0 for s in sizes)
        and min(sizes) <= 64
        and any(65536 <= s < 1048576 for s in sizes)
        and max(sizes) >= 1048576
    )
    detail = (
        f"cases passed/failed: {cases_passed}/{doc.get('cases_failed')}, "
        f"sizes: {sorted(sizes)[:12]}"
    ) if isinstance(sizes, list) else "manifest has no integer sizes list"
    if not ok:
        detail += " | stream ladder must cover >=5 sizes with min<=64B, mid [64KB,1MiB), max>=1MiB, and passed=true"
    return {"name": "diff_ladder", "mode": diff_mode, "passed": ok, "elapsed_s": 0.0, "detail": detail}


def cmd_pkg(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    pkg_spec = normalize_pkg_spec(args.pkg)
    stage = getattr(args, "stage", "full") or "full"
    test_run = getattr(args, "test_run", None)
    neg_tags = detect_negative_tags(args.preflight, args.neg_tag)
    exhaustive = bool(getattr(args, "exhaustive", False))
    plan = build_pkg_plan(
        args.go,
        pkg_spec,
        neg_tags,
        args.timeout_sec,
        short_test=args.short_test,
        stage=stage,
        test_run=test_run,
        exhaustive=exhaustive,
    )

    out_path = args.out or (work_dir / "build" / "verify" / f"pkg_{slugify(pkg_spec)}_gate.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        receipt = {
            "schema_version": 1,
            "mode": "pkg",
            "stage": stage,
            "dry_run": True,
            "pkg": pkg_spec,
            "neg_tags": neg_tags,
            "passed": True,
            "abi0_verified": False,
            "dual_tags_ok": False,
            "c2plan9_generated": False,
            "asm_files": [p.as_posix() for p in (args.asm_file or [])],
            "asm_results": {},
            "planned_steps": plan,
        }
        out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    started = time.monotonic()
    diff_step: Optional[Dict[str, Any]] = None
    diff_mode = getattr(args, "diff_mode", "stream") or "stream"
    if stage == "full":
        diff_step = validate_diff_manifest(getattr(args, "diff_manifest", None), diff_mode=diff_mode)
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
                "asm_files": [p.as_posix() for p in (args.asm_file or [])],
                "asm_results": {},
                "exhaustive": exhaustive,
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
        if old and old.get("passed") and old.get("stage") == stage:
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
            if same_pkg and current_keys and current_keys <= old_keys and not stale_asm:
                receipt = dict(old)
                receipt.update({
                    "receipt_path": str(out_path),
                    "reused": True,
                    "reused_from": str(reuse_p),
                    "total_elapsed_s": 0.0,
                })
                if diff_step is not None:
                    receipt["diff_ladder"] = diff_step
                    receipt["steps"] = list(old.get("steps", [])) + [diff_step]
                out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(json.dumps(receipt, ensure_ascii=False, indent=2))
                return 0
            reason = (
                "pkg mismatch" if not same_pkg else (
                    "asm file newer than receipt" if stale_asm else "missing --asm-file coverage"
                )
            )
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
    c2p9_generated = False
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
        c2p9_generated = bool(nm_info["c2plan9_generated"])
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
        "c2plan9_generated": c2p9_generated,
        "asm_results": asm_results,
        "neg_tags": neg_tags,
        "exhaustive": exhaustive,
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
            "passed": True,
            "planned_steps": plan,
        }
        out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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


def render_guard_source(package: str, test_name: str, call_guarded: str) -> str:
    if not GUARD_TEMPLATE.is_file():
        raise FileNotFoundError(f"Guard template not found: {GUARD_TEMPLATE}")
    raw = GUARD_TEMPLATE.read_text(encoding="utf-8")
    values = {
        "PACKAGE": package.strip(),
        "TEST_NAME": test_name.strip(),
        "CALL_GUARDED": call_guarded.strip(),
    }
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], raw)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered


def cmd_render_guard(args: argparse.Namespace) -> int:
    rendered = render_guard_source(args.package, args.test_name, args.call)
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


def cmd_render_float_diff(args: argparse.Namespace) -> int:
    rendered = render_float_diff_source(
        package=args.package,
        test_name=args.test_name,
        cases_code=args.cases,
        calls_code=args.calls,
        ulp_tolerance=args.ulp_tolerance,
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

        # Re-read without 1500-char tail limit if benchmark list is large
        if len(list_step.get("output_tail", "")) >= 1400:
            full_list = subprocess.run(
                [args.go, "test", "-list", "^Benchmark", pkg_spec],
                cwd=str(project_root), env=env, capture_output=True, text=True, check=False,
            )
            all_benches = [
                ln.strip() for ln in (full_list.stdout or "").splitlines()
                if ln.strip().startswith("Benchmark")
            ]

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
            pp = subprocess.run(
                [args.go, "tool", "pprof", "-top", "-nodecount=120", str(cpu_file)],
                cwd=str(project_root), env=env, capture_output=True, text=True, check=False,
            )
            if pp.returncode == 0:
                pprof_rows = parse_pprof_top(pp.stdout)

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

    p_pkg = sub.add_parser("pkg", help="阶段 5 single-package orthogonal verification gate")
    p_pkg.add_argument("--project-root", required=True, type=Path)
    p_pkg.add_argument("--work-dir", required=True, type=Path)
    p_pkg.add_argument("--pkg", required=True, help="Relative single Go package path (no ./...)")
    p_pkg.add_argument("--stage", choices=["fast", "full"], default="full", help="fast: pre-ABBA build/vet/nm/targeted test; full: full orthogonal gate")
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
    p_pkg.add_argument("--short-test", action="store_true", help="Also pass -short on non-race package tests")
    p_pkg.add_argument(
        "--exhaustive",
        action="store_true",
        help="Restore the old full plan (full non-short test + -short -race + negative-tag tests); "
        "default full gate leaves those to the stage-6 repo gate",
    )
    p_pkg.add_argument(
        "--diff-manifest",
        type=Path,
        help="Differential size-ladder manifest (written by the differential test template via "
        "KP_DIFF_MANIFEST); required at --stage full",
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

    p_repo = sub.add_parser("repo", help="阶段 6 full-repo once-per-migration orthogonal regression gate")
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
    p_prof.add_argument("--benchtime", default="200ms")
    p_prof.add_argument("--timeout-sec", type=int, default=120)
    p_prof.add_argument("--out", type=Path)
    p_prof.add_argument("--dry-run", action="store_true")

    p_guard = sub.add_parser("render-guard", help="Render PROT_NONE trailing guard-page Go test from asset template")
    p_guard.add_argument("--package", required=True)
    p_guard.add_argument("--test-name", required=True)
    p_guard.add_argument("--call", required=True, help="Go expression(s) using `guarded` slice, e.g. `_ = SumU64(guarded)`")
    p_guard.add_argument("--out", type=Path)

    p_bench = sub.add_parser("render-bench", help="Render standard multi-size micro-benchmark Go test from asset template")
    p_bench.add_argument("--package", required=True)
    p_bench.add_argument("--bench-name", default="BenchmarkKernelSizes")
    p_bench.add_argument("--prepare", required=True, help="Go helper expression accepting (length int, seed int64) returning (run, reset)")
    p_bench.add_argument("--sizes", default="16,64,256,1024,16384,262144")
    p_bench.add_argument("--out", type=Path)

    p_fdiff = sub.add_parser("render-float-diff", help="Render ULP-tolerant floating-point differential Go test")
    p_fdiff.add_argument("--package", required=True)
    p_fdiff.add_argument("--test-name", default="TestFloatULPDiff")
    p_fdiff.add_argument("--ulp-tolerance", type=int, default=8)
    p_fdiff.add_argument("--cases", default='\t\t{name: "default", scenario: "values", length: 64, seed: 1},')
    p_fdiff.add_argument("--calls", default="\t\t\tcaseULP, ok = kpWithinULP32(0, 0, ulpTol)")
    p_fdiff.add_argument("--out", type=Path)

    args = ap.parse_args()
    try:
        handlers = {
            "pkg": cmd_pkg,
            "repo": cmd_repo,
            "profile": cmd_profile,
            "render-guard": cmd_render_guard,
            "render-bench": cmd_render_bench,
            "render-float-diff": cmd_render_float_diff,
        }
        return int(handlers[args.cmd](args) or 0)
    except (ValueError, OSError, KeyError) as exc:
        sys.stderr.write(f"go_verify_gate: ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
