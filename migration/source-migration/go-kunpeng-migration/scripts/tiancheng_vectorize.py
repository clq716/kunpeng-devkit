#!/usr/bin/env python3
"""Optional accelerator: drive Tiancheng (天秤源码优化工具) over freestanding C seeds.

Copies a scalar C seed into an isolated analysis directory, runs
`tiancheng function -i <copy> --funcs <entry> -o <dir> --simd-target <tier>`,
parses `Vectorization_Optimization_Result_*.json`, applies every `sample_code`
onto the copy (merged by original line range in one pass, header add/replace),
normalizes `reinterpret_cast<T>(x)` to `(T)(x)`, and rejects candidates that
change the C entry signature. The applied file is written to
`<work-dir>/build/csrc/<stem>_<tier>_tiancheng.c` as a candidate for
`asm2arm_build.py build --mode SL`.

The tool only emits source-level suggestions; nothing it produces is trusted
until the differential, guard-page and ABBA gates pass. Missing tool =>
{"status": "tool_missing"} with exit 2, so the caller falls back to manual C.

Read-only on --input and on --project-root.
Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")
RESULT_GLOB = "Vectorization_Optimization_Result_*.json"
HTML_GLOB = "Vectorization_Source_*.html"
TIERS = ("neon", "sve")
ISA_LEVELS = ("sse2", "avx", "avx2", "avx512")
SUFFIX = "_tiancheng"
PROBE_TIMEOUT = 30

try:
    from asm2arm_build import (
        detect_host_vl as _asm2arm_detect_vl,
        resolve_toolchain as _asm2arm_resolve_tc,
    )
except ImportError:
    _asm2arm_detect_vl = None
    _asm2arm_resolve_tc = None


class TianchengError(RuntimeError):
    pass


def _load_manifest(path: Path) -> Dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
    return {}


def _as_binary(value: str) -> str:
    p = Path(os.path.expanduser(value))
    return str(p / "tiancheng") if p.is_dir() else str(p)


def _probe_version(binary: str) -> Optional[str]:
    """First output line of `tiancheng --version`; None when the binary cannot run here."""
    try:
        with tempfile.TemporaryDirectory(prefix="tiancheng-probe-") as td:
            proc = subprocess.run(
                [binary, "--version"], cwd=td, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=PROBE_TIMEOUT, check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def detect_tiancheng(manifest_path: Path, explicit: Optional[str] = None) -> Dict[str, Any]:
    """Locate `tiancheng`: explicit > env > manifest.json > known dirs > PATH."""
    manifest = _load_manifest(manifest_path)
    cands: List[Tuple[str, str]] = []
    if explicit:
        cands.append((_as_binary(explicit), "explicit"))
    if os.environ.get("TIANCHENG_BIN"):
        cands.append((_as_binary(os.environ["TIANCHENG_BIN"]), "env:TIANCHENG_BIN"))
    for key in ("tiancheng",):
        val = manifest.get(key)
        if isinstance(val, str) and val:
            cands.append((_as_binary(val), f"manifest:{key}"))
    for root in (Path("/opt/kunpeng-migration"), Path("/opt")):
        if root.is_dir():
            for child in sorted(root.glob("tiancheng*"), reverse=True):
                cands.append((str(child / "tiancheng"), "path-scan"))
                # 发行包常解压成 tiancheng-x.y.z/tiancheng-x.y.z/tiancheng，多扫一层。
                try:
                    nested = sorted(child.glob("*"), reverse=True)
                except OSError:
                    nested = []
                for sub in nested:
                    if sub.is_dir():
                        cands.append((str(sub / "tiancheng"), "path-scan"))
    on_path = shutil.which("tiancheng")
    if on_path:
        cands.append((on_path, "PATH"))
    for path, source in cands:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            version = _probe_version(path)
            if version is not None:
                return {"binary": path, "version": version, "source": source}
    return {"binary": None, "version": "", "source": ""}


def _resolve_vl(
    explicit: Optional[int],
    preflight: Optional[Path],
    work_dir: Optional[Path] = None,
) -> Tuple[Optional[int], str]:
    if explicit:
        return explicit, "arg"
    if _asm2arm_detect_vl is not None:
        info = _asm2arm_detect_vl(None, preflight, work_dir=work_dir)
        vl_val = info.get("vl_bytes")
        return (int(vl_val) if vl_val is not None else None), str(info.get("vl_source") or "unknown")
    if preflight and preflight.is_file():
        try:
            host = (json.loads(preflight.read_text(encoding="utf-8")) or {}).get("host") or {}
            for section in ("capabilities", "isa_caps"):
                sec = host.get(section) or {}
                if str(sec.get("sve_vl_source") or "") == "user_decision(neon_only)":
                    return None, "user_decision(neon_only)"
                val = sec.get("sve_vl_bytes")
                if val:
                    return int(val), "preflight"
        except (OSError, ValueError, TypeError):
            pass
    wd = work_dir or (preflight.resolve().parent.parent if preflight and preflight.resolve().parent.name == "reports" else None)
    if wd is not None:
        st_path = wd / "reports" / "migration_state.json"
        if st_path.is_file():
            try:
                decs = (json.loads(st_path.read_text(encoding="utf-8")) or {}).get("decisions") or {}
                ev = str((decs.get("env_sve_vl") or {}).get("choice") or "").strip().lower()
                if ev == "neon_only":
                    return None, "state_decision(neon_only)"
                m = re.fullmatch(r"(?:vl_)?(\d+)(?:b)?", ev)
                if m:
                    return int(m.group(1)), "state_decision"
            except (OSError, ValueError, TypeError):
                pass
    return None, "unknown"


def _newest(dir_path: Path, pattern: str) -> Optional[Path]:
    hits = [p for p in dir_path.glob(pattern) if p.is_file()]
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*[\s\S]*?\*/", " ", text)
    return re.sub(r"//[^\n]*", " ", text)


def _read_lines(path: Path) -> List[str]:
    text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line + "\n" for line in lines] or ["\n"]


def _as_code_lines(code: str) -> List[str]:
    parts = code.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [part + "\n" for part in parts] or ["\n"]


def parse_result(path: Path, line_count: int, expect_name: str = "") -> Dict[str, Any]:
    """Normalize Tiancheng's result JSON; drop entries whose target file or line range is unusable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TianchengError(f"Unreadable result JSON {path}: {exc}")
    doc = data if isinstance(data, dict) else {}
    out: Dict[str, Any] = {
        "code": doc.get("code"),
        "recognized_pattern": _as_int(doc.get("recognizedPattern")) or 0,
        "candidates": [],
        "parse_warnings": [],
    }
    items = doc.get("advisor_items")
    if not isinstance(items, list):
        out["parse_warnings"].append("RESULT_NO_ADVISOR_ITEMS")
        return out
    for idx, item in enumerate(items, 1):
        opt = item.get("opt_file") if isinstance(item, dict) else None
        if not isinstance(opt, dict):
            out["parse_warnings"].append(f"ITEM_{idx}_NO_OPT_FILE")
            continue
        begin = _as_int(opt.get("begin_line"))
        end = _as_int(opt.get("end_line"))
        sample = str(opt.get("sample_code") or "")
        file_name = str(opt.get("fileName") or "")
        if begin is None or end is None or not (1 <= begin <= end <= line_count) or not sample.strip():
            out["parse_warnings"].append(f"ITEM_{idx}_BAD_RANGE")
            continue
        if expect_name and file_name and Path(file_name).name != expect_name:
            out["parse_warnings"].append(f"ITEM_{idx}_FOREIGN_FILE")
            continue
        header = opt.get("headerFile") if isinstance(opt.get("headerFile"), dict) else {}
        out["candidates"].append({
            "id": f"cand-{idx}",
            "file": file_name,
            "begin_line": begin,
            "end_line": end,
            "sample_code": sample,
            "description": str(opt.get("description") or ""),
            "header": str(header.get("name") or "").strip(),
            "header_action": str(header.get("operation") or "").strip().lower(),
            "header_loc": _as_int(opt.get("headerLocBegin")),
        })
    return out


def _normalize_cpp(code: str) -> Tuple[str, List[str]]:
    """Rewrite `reinterpret_cast<T>(expr)` to `(T)(expr)`; report whatever is left."""
    notes: List[str] = []
    out: List[str] = []
    key = "reinterpret_cast"
    i = 0
    converted = 0
    while True:
        j = code.find(key, i)
        if j < 0:
            out.append(code[i:])
            break
        if j > 0 and (code[j - 1].isalnum() or code[j - 1] == "_"):
            # A longer identifier such as `not_reinterpret_cast`: keep scanning after it.
            out.append(code[i:j + len(key)])
            i = j + len(key)
            continue
        out.append(code[i:j])
        k = j + len(key)
        while k < len(code) and code[k] in " \t\r\n":
            k += 1
        bounds: Optional[Tuple[int, int, int, int]] = None
        if k < len(code) and code[k] == "<":
            depth, t = 0, k
            while t < len(code):
                if code[t] == "<":
                    depth += 1
                elif code[t] == ">":
                    depth -= 1
                    if depth == 0:
                        break
                t += 1
            p = t + 1
            while p < len(code) and code[p] in " \t\r\n":
                p += 1
            if t < len(code) and p < len(code) and code[p] == "(":
                q, d = p, 0
                while q < len(code):
                    if code[q] == "(":
                        d += 1
                    elif code[q] == ")":
                        d -= 1
                        if d == 0:
                            break
                    q += 1
                if q < len(code):
                    bounds = (k, t, p, q)
        if bounds is None:
            notes.append("REINTERPRET_CAST_UNCONVERTED")
            out.append(code[j:k])
            i = k
            continue
        k, t, p, q = bounds
        out.append(f"({code[k + 1:t].strip()})({code[p + 1:q].strip()})")
        converted += 1
        i = q + 1
    if converted:
        notes.append(f"REINTERPRET_CAST_CONVERTED x{converted}")
    return "".join(out), notes


_CPP_TOKENS = (
    "static_cast", "const_cast", "dynamic_cast", "reinterpret_cast", "template", "namespace",
    "typename", "class ", "new ", "delete ", "::",
)


def _cpp_residue(text: str) -> List[str]:
    body = re.sub(r'"(?:\\.|[^"\\])*"', '""', _strip_comments(text))
    return [tok.strip() for tok in _CPP_TOKENS if tok in body]


def _find_definition(lines: Sequence[str], func: str) -> Optional[Tuple[str, int, int]]:
    """Return (normalized signature, 0-based start line, 0-based line holding '{'), or None."""
    text = "".join(lines)
    for m in re.finditer(r"\b" + re.escape(func) + r"\s*\(", text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        prefix = text[line_start:m.start()]
        if re.search(r"[=;{}]\s*$", prefix) or re.search(r"\breturn\b\s*$", prefix):
            continue
        depth, j = 0, m.end() - 1
        while j < len(text):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= len(text):
            continue
        k = j + 1
        while k < len(text) and text[k] in " \t\r\n":
            k += 1
        if k < len(text) and text[k] == "{":
            sig_start = line_start
            back = line_start
            while back > 0 and (text[back - 1] in " \t\r\n_*" or text[back - 1].isalnum()):
                back -= 1
            # A return type on its own line (`int64_t\nkp_entry(...)`) belongs to the signature.
            head = text[back:m.start()]
            if "\n" in head and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\s\*]*", head.strip()):
                first = back + (len(head) - len(head.lstrip()))
                sig_start = text.rfind("\n", 0, first) + 1
            sig = re.sub(r"\s+", "", text[sig_start:j + 1])
            return sig, text.count("\n", 0, sig_start), text.count("\n", 0, k)
    return None


_C_KEYWORDS = frozenset({"if", "for", "while", "switch", "return", "sizeof", "else", "do"})
_FUNC_DEF_RE = re.compile(r"(?m)^(?P<sig>[A-Za-z_][^;=#{}]*?\b(?P<name>[A-Za-z_]\w*)\s*\([^;{}]*?\))\s*\{")


def _non_static_functions(text: str) -> List[str]:
    names = []
    for m in _FUNC_DEF_RE.finditer(_strip_comments(text)):
        head = m.group("sig")[: m.start("name") - m.start("sig")]
        if m.group("name") not in _C_KEYWORDS and not re.search(r"\bstatic\b", head):
            names.append(m.group("name"))
    return names


def _non_overlapping(cands: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    kept: List[Dict[str, Any]] = []
    last_end = 0
    for cand in sorted(cands, key=lambda c: (c["begin_line"], c["end_line"])):
        if cand.get("reject_reason"):
            continue
        if kept and cand["begin_line"] <= last_end:
            cand["reject_reason"] = "OVERLAPS_CANDIDATE"
            continue
        kept.append(cand)
        last_end = cand["end_line"]
    return kept


def _merge(lines: List[str], kept: List[Dict[str, Any]], warnings: List[str]) -> List[str]:
    repl: Dict[int, Tuple[int, List[str]]] = {}
    for cand in kept:
        body, cand["normalizations"] = _normalize_cpp(cand["sample_code"])
        repl[cand["begin_line"] - 1] = (cand["end_line"] - 1, _as_code_lines(body))

    inserts: Dict[int, List[str]] = {}
    subst: Dict[int, str] = {}
    present = {line.strip() for line in lines}
    last_include = max((i for i, line in enumerate(lines) if line.lstrip().startswith("#include")), default=-1)
    for cand in kept:
        name = cand.get("header") or ""
        if not name or name in present:
            continue
        if not name.startswith("#include"):
            warnings.append(f"HEADER_IGNORED: {name}")
            continue
        loc = cand.get("header_loc")
        if (
            cand.get("header_action") == "replace" and loc is not None and 1 <= loc <= len(lines)
            and lines[loc - 1].lstrip().startswith("#include") and (loc - 1) not in repl
        ):
            subst[loc - 1] = name
        else:
            inserts.setdefault(last_include + 1, []).append(name)
        present.add(name)

    merged: List[str] = []
    i = 0
    while i < len(lines):
        if i in inserts:
            merged.extend(item + "\n" for item in inserts[i])
        if i in repl:
            end, body = repl[i]
            merged.extend(body)
            i = end + 1
            continue
        merged.append((subst[i] + "\n") if i in subst else lines[i])
        i += 1
    if len(lines) in inserts:
        merged.extend(item + "\n" for item in inserts[len(lines)])
    return merged


def apply_candidates(
    lines: List[str], cands: List[Dict[str, Any]], func: str,
) -> Tuple[List[str], List[Dict[str, Any]], List[str]]:
    """Merge candidates onto `lines`; returns (new_lines, candidate records, warnings)."""
    warnings: List[str] = []
    base_def = _find_definition(lines, func)
    merged: List[str] = list(lines)
    for _ in range(len(cands) + 1):
        kept = _non_overlapping(cands)
        merged = _merge(lines, kept, warnings)
        new_def = _find_definition(merged, func)
        if base_def is None or (new_def is not None and base_def[0] == new_def[0]):
            break
        sig_lo, sig_hi = base_def[1], base_def[2]
        culprits = [
            c for c in kept
            if new_def is not None and c["begin_line"] - 1 <= sig_hi and c["end_line"] - 1 >= sig_lo
        ] or kept
        for cand in culprits:
            cand["reject_reason"] = "SIGNATURE_CHANGED"
    records: List[Dict[str, Any]] = []
    for cand in sorted(cands, key=lambda c: c["begin_line"]):
        rec = {key: val for key, val in cand.items() if key != "sample_code"}
        rec["applied"] = not cand.get("reject_reason")
        if not rec["applied"]:
            rec["reject_reason"] = cand.get("reject_reason")
        records.append(rec)
    return merged, records, warnings


_SEED_SUFFIXES = ("_go2c_scalar", "_ghidra_raw", "_scalar")


def _base_stem(stem: str) -> str:
    """Seed stem without the suffixes this Skill's own seed generators append."""
    for tier in TIERS:
        suffix = f"_{tier}{SUFFIX}"
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    if stem.endswith(SUFFIX):
        return stem[: -len(SUFFIX)]
    for suffix in _SEED_SUFFIXES:
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem


def _next_pass_dir(root: Path) -> Path:
    n = 1 + len([p for p in root.glob("pass-*") if p.is_dir()])
    path = root / f"pass-{n}"
    while path.exists():
        n += 1
        path = root / f"pass-{n}"
    return path


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _resolve_out_c(
    csrc_dir: Path, base: str, tier: str, explicit: Optional[Path], in_c: Path, project_root: Optional[Path],
) -> Path:
    if explicit:
        return explicit.resolve()
    n = 1
    while True:
        suffix = f"_{tier}{SUFFIX}" if n == 1 else f"_{tier}{SUFFIX}{n}"
        cand = (csrc_dir / f"{base}{suffix}.c").resolve()
        if cand != in_c and not (project_root is not None and _inside(cand, project_root)):
            return cand
        n += 1


def _write_json(doc: Dict[str, Any], path: Optional[Path]) -> None:
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _emit(doc: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")


def _run_tool(
    binary: str, copy: Path, func: str, tier: str, out_dir: Path, args: argparse.Namespace, intrinsics: bool,
) -> Tuple[List[str], int, str]:
    cmd = [binary, "function", "-i", str(copy), "--funcs", func, "-o", str(out_dir), "--simd-target", tier]
    for inc in args.include:
        cmd.extend(["-I", inc])
    if args.header_root:
        cmd.extend(["-r", args.header_root])
    if intrinsics:
        cmd.append("--enable-intel-intrinsics")
        if args.isa:
            cmd.append(f"--isa={args.isa}")
        if args.features:
            cmd.append(f"--features={args.features}")
    try:
        proc = subprocess.run(
            cmd, cwd=str(out_dir.parent), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=args.timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return cmd, 1, f"failed to start tiancheng: {exc}"
    return cmd, proc.returncode, (proc.stdout or "").strip()[-1500:]


def _run_compile_check(
    out_c: Path,
    tier: str,
    includes: Sequence[str],
    work_dir: Path,
    explicit_clang: Optional[str] = None,
) -> Dict[str, Any]:
    clang_bin = explicit_clang
    if not clang_bin and _asm2arm_resolve_tc is not None:
        tc = _asm2arm_resolve_tc(work_dir=work_dir)
        clang_bin = tc.get("custom_clang")
    if not clang_bin:
        clang_bin = shutil.which("clang")
    if not clang_bin:
        return {"passed": False, "skipped": True, "reason": "clang not found"}
    march = "armv8-a+sve" if tier == "sve" else "armv8-a+simd"
    cmd = [
        clang_bin, "--target=aarch64-linux-gnu", f"-march={march}",
        "-ffreestanding", "-fsyntax-only", "-Werror=implicit-function-declaration",
    ]
    for inc in includes:
        cmd.append(f"-I{inc}")
    cmd.append(str(out_c))
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"passed": False, "clang": clang_bin, "error": str(exc)}
    return {
        "passed": proc.returncode == 0,
        "clang": clang_bin,
        "march": march,
        "error": "" if proc.returncode == 0 else (proc.stdout or "").strip()[-1200:],
    }


def cmd_check_env(args: argparse.Namespace) -> int:
    tool = detect_tiancheng(args.manifest, args.tiancheng)
    vl, vl_source = _resolve_vl(args.vl, args.preflight, work_dir=args.work_dir)
    ready = bool(tool["binary"])
    _emit({
        "status": "ok" if ready else "tool_missing",
        **tool,
        "vl_bytes": vl,
        "vl_source": vl_source,
        "sve_tier_runnable": bool(vl),
    })
    return 2 if (args.strict and not ready) else 0


def cmd_run(args: argparse.Namespace) -> int:
    work_dir = args.work_dir.resolve()
    in_c = args.input.resolve()
    if not in_c.is_file():
        raise TianchengError(f"Input C seed not found: {in_c}")
    project_root = args.project_root.resolve() if args.project_root else None

    tiers = [tier.strip() for tier in args.tiers.split(",") if tier.strip()]
    if not tiers or any(tier not in TIERS for tier in tiers):
        raise TianchengError(f"--tiers must be a comma list of {TIERS}; got {args.tiers!r}")
    if args.out_c and len(tiers) != 1:
        raise TianchengError("--out-c is only valid with exactly one --tier")

    result: Dict[str, Any] = {"status": "ok", "input": str(in_c), "c_func": args.c_func, "warnings": [], "tiers": {}}
    if args.enable_intel_intrinsics and "neon" in tiers:
        result["warnings"].append("INTRINSICS_REQUIRES_SVE: dropped tier neon")
        tiers = ["sve"]

    tool = detect_tiancheng(args.manifest, args.tiancheng)
    result["tool"] = tool
    if not tool["binary"]:
        result["status"] = "tool_missing"
        _write_json(result, args.out_json)
        _emit(result)
        return 2

    vl, vl_source = _resolve_vl(args.vl, args.preflight, work_dir=work_dir)
    result["vl_bytes"], result["vl_source"] = vl, vl_source
    if "sve" in tiers and not vl:
        result["warnings"].append("SVE_SKIPPED_NO_VL")
        tiers = [tier for tier in tiers if tier != "sve"]
    if not tiers:
        result["status"] = "no_tier_run"
        _write_json(result, args.out_json)
        _emit(result)
        return 0

    lines = _read_lines(in_c)
    csrc_dir = work_dir / "build" / "csrc"
    base = _base_stem(in_c.stem)
    analysis_root = (args.out_dir or work_dir / "build" / "tiancheng" / base).resolve()
    pass_dir = _next_pass_dir(analysis_root)
    input_dir = pass_dir / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    copy = input_dir / in_c.name
    shutil.copyfile(in_c, copy)

    seed_funcs = _non_static_functions("".join(lines))

    for tier in tiers:
        tier_dir = pass_dir / tier
        tier_dir.mkdir(parents=True, exist_ok=True)
        cmd, rc, tail = _run_tool(tool["binary"], copy, args.c_func, tier, tier_dir, args, args.enable_intel_intrinsics)
        res_json = _newest(tier_dir, RESULT_GLOB)
        report_html = _newest(tier_dir, HTML_GLOB)
        info: Dict[str, Any] = {
            "status": "failed",
            "error": tail if rc else "",
            "tool_cmd": cmd,
            "report_json": str(res_json) if res_json else "",
            "report_html": str(report_html) if report_html else "",
        }
        if rc == 0 and res_json is not None:
            parsed = parse_result(res_json, len(lines), expect_name=copy.name)
            info["code"] = parsed["code"]
            info["recognized_pattern"] = parsed["recognized_pattern"]
            info["parse_warnings"] = parsed["parse_warnings"]
            if parsed["candidates"]:
                new_lines, records, warns = apply_candidates(lines, parsed["candidates"], args.c_func)
                out_c = _resolve_out_c(csrc_dir, base, tier, args.out_c, in_c, project_root)
                if not any(rec["applied"] for rec in records):
                    info.update({"status": "no_candidates", "rejected_candidates": records, "warnings": warns})
                elif project_root is not None and _inside(out_c, project_root):
                    info["status"] = "failed"
                    info["error"] = f"refusing to write inside --project-root: {out_c}"
                else:
                    out_text = "".join(new_lines)
                    out_c.parent.mkdir(parents=True, exist_ok=True)
                    out_c.write_text(out_text, encoding="utf-8")
                    added = [n for n in _non_static_functions(out_text) if n not in seed_funcs]
                    if added:
                        warns.append(f"NEW_NON_STATIC_FUNCTIONS: {','.join(added)} (pass --c-func to asm2arm_build.py)")
                    residue = _cpp_residue(out_text)
                    if residue:
                        warns.append(f"CPP_SYNTAX_REMAINING: {' '.join(residue)}")
                    tier_status = "ok"
                    compile_res: Optional[Dict[str, Any]] = None
                    if getattr(args, "check_compile", False):
                        compile_res = _run_compile_check(
                            out_c, tier, args.include, work_dir,
                            explicit_clang=getattr(args, "clang", None),
                        )
                        if not compile_res.get("skipped") and not compile_res.get("passed"):
                            tier_status = "compile_failed"
                            warns.append("TIANCHENG_COMPILE_FAILED")
                    info.update({
                        "status": tier_status, "output_c": str(out_c), "candidates": records, "warnings": warns,
                    })
                    if compile_res is not None:
                        info["compile_check"] = compile_res
            else:
                info["status"] = "no_candidates"
        elif rc == 0:
            info["error"] = "RESULT_JSON_NOT_FOUND"
        result["tiers"][tier] = info

    statuses = [info["status"] for info in result["tiers"].values()]
    if all(status == "no_candidates" for status in statuses):
        result["status"] = "no_candidates"
    elif all(status in ("failed", "compile_failed") for status in statuses):
        result["status"] = statuses[0] if len(set(statuses)) == 1 else "failed"
    result["pass_dir"] = str(pass_dir)
    result["result_json"] = str(pass_dir / "result.json")
    _write_json(result, pass_dir / "result.json")
    _write_json(result, args.out_json)
    _emit(result)
    return 1 if result["status"] == "failed" else 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Drive Tiancheng over freestanding C seeds and apply its vectorization suggestions.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--work-dir", required=True, type=Path)
        p.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes")
        p.add_argument("--vl", type=int, help="Explicit SVE vector length in bytes; enables the sve tier")
        p.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
        p.add_argument("--tiancheng", help="Explicit tiancheng binary path or install directory")

    p_env = sub.add_parser("check-env", help="Locate tiancheng and report whether the sve tier can run")
    add_common(p_env)
    p_env.add_argument("--strict", action="store_true", help="Exit 2 when tiancheng is missing")

    p_run = sub.add_parser("run", help="Vectorize a C seed per tier and apply the suggestions")
    add_common(p_run)
    p_run.add_argument("--input", required=True, type=Path, help="Scalar C seed under $WORK_DIR/build/csrc/")
    p_run.add_argument("--c-func", required=True, help="C entry symbol analyzed by tiancheng")
    p_run.add_argument("--tiers", default="neon", help="Comma list of tiers: neon, sve (default: neon)")
    p_run.add_argument("--enable-intel-intrinsics", action="store_true",
                       help="Rewrite x86 Intel intrinsics; tiancheng then emits SVE only")
    p_run.add_argument("--isa", choices=ISA_LEVELS, help="x86 ISA level used with --enable-intel-intrinsics")
    p_run.add_argument("--features", help="Comma list of x86 feature flags used with --enable-intel-intrinsics")
    p_run.add_argument("-I", "--include", action="append", default=[], help="Extra header directory (repeatable)")
    p_run.add_argument("--header-root", help="Project root passed as tiancheng -r for header search")
    p_run.add_argument("--project-root", type=Path, help="Refuse any output path inside this tree")
    p_run.add_argument("--out-dir", type=Path, help="Analysis root (default: $WORK_DIR/build/tiancheng/<stem>)")
    p_run.add_argument("--out-json", type=Path, help="Also write the normalized result JSON here")
    p_run.add_argument("--out-c", type=Path, help="Explicit output C path for a single tier")
    p_run.add_argument("--check-compile", action="store_true", help="Syntax-check generated C with Clang and mark compile_failed on errors")
    p_run.add_argument("--clang", help="Optional clang executable path for --check-compile")
    p_run.add_argument("--timeout", type=int, default=600, help="Per-tier tiancheng timeout in seconds")

    args = ap.parse_args()
    try:
        if args.cmd == "check-env":
            return cmd_check_env(args)
        return cmd_run(args)
    except TianchengError as exc:
        _emit({"status": "error", "error": str(exc)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
