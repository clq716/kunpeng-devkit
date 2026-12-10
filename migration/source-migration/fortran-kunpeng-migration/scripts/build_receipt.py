#!/usr/bin/env python3
"""Execute Fortran build/test commands, audit flags and ELF architecture, and issue receipts."""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from migration_workspace import EXCLUDED_DIRS  # noqa: E402
from numeric_compare import compare_files  # noqa: E402

RELAXER_FLAGS = {
    "-fallow-argument-mismatch",
    "-std=legacy",
    "-fdec",
    "-ffast-math",
    "-Ofast",
    "-funsafe-math-optimizations",
    "-ffixed-line-length-none",
    "-finit-local-zero",
    "-fno-automatic",
}
ELF_MACHINE_NAMES = {
    62: "x86-64",
    3: "x86",
    183: "aarch64",
}


def _read_elf_machine(path: Path) -> Optional[str]:
    try:
        with path.open("rb") as fh:
            hdr = fh.read(20)
        if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
            return None
        endian = "<" if hdr[5] == 1 else ">"
        e_machine = struct.unpack(endian + "H", hdr[18:20])[0]
        return ELF_MACHINE_NAMES.get(e_machine, f"elf_machine_{e_machine}")
    except OSError:
        return None


def _audit_elf_artifacts(project_root: Path, require_arm64: bool) -> Dict[str, Any]:
    aarch64_bins: List[str] = []
    non_arm64_bins: List[Dict[str, str]] = []
    for root, dirs, files in os.walk(project_root):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith(".git")]
        for fn in files:
            p = Path(root) / fn
            if p.is_symlink() or not p.is_file():
                continue
            if p.suffix.lower() in (".o", ".mod", ".smod"):
                continue
            mach = _read_elf_machine(p)
            if not mach:
                continue
            rel = p.relative_to(project_root).as_posix()
            if mach == "aarch64":
                aarch64_bins.append(rel)
            else:
                non_arm64_bins.append({"file": rel, "arch": mach})
    return {
        "require_arm64": require_arm64,
        "aarch64_binaries": sorted(aarch64_bins)[:50],
        "non_arm64_binaries": non_arm64_bins,
        "passed": (not non_arm64_bins) if require_arm64 else True,
    }


def _extract_used_flags(cmd: str, stdout_stderr: str, project_root: Path) -> List[str]:
    tokens = set(re.findall(r"(?<![A-Za-z0-9_-])-[A-Za-z0-9_=-]+", cmd + "\n" + stdout_stderr))
    cc_json = project_root / "compile_commands.json"
    if not cc_json.is_file():
        cc_json = project_root / "build" / "compile_commands.json"
    if cc_json.is_file():
        try:
            entries = json.loads(cc_json.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(entries, list):
                for entry in entries:
                    cstr = str(entry.get("command") or " ".join(entry.get("arguments") or []))
                    tokens.update(re.findall(r"(?<![A-Za-z0-9_-])-[A-Za-z0-9_=-]+", cstr))
        except ValueError:
            pass
    return sorted(tokens)


def run_step(
    kind: str,
    cmd: str,
    project_root: Path,
    work_dir: Path,
    waivers: List[str],
    require_arm64: bool,
    strict_fp: bool,
    timeout: int,
) -> Dict[str, Any]:
    t0 = time.time()
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    elapsed = round(time.time() - t0, 3)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")

    log_dir = work_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{kind}_run.log"
    log_file.write_text(combined, encoding="utf-8")

    used_flags = _extract_used_flags(cmd, combined, project_root)
    waiver_set = set(waivers)
    unwaived_relaxers = sorted(f for f in used_flags if f in RELAXER_FLAGS and f not in waiver_set)

    elf_audit = _audit_elf_artifacts(project_root, require_arm64=require_arm64) if kind == "build" else None
    strict_fp_violation = bool(
        kind == "build"
        and strict_fp
        and any(f in used_flags for f in ("-ffast-math", "-Ofast", "-funsafe-math-optimizations"))
        and "-ffast-math" not in waiver_set
    )

    passed = (
        proc.returncode == 0
        and not unwaived_relaxers
        and not strict_fp_violation
        and (elf_audit["passed"] if elf_audit is not None else True)
    )

    receipt: Dict[str, Any] = {
        "schema_version": 1,
        "kind": kind,
        "cmd": cmd,
        "cwd": str(project_root),
        "returncode": proc.returncode,
        "elapsed_s": elapsed,
        "log_file": str(log_file),
        "unwaived_relaxers": unwaived_relaxers,
        "strict_fp_violation": strict_fp_violation,
        "elf_audit": elf_audit,
        "passed": passed,
        "tail": combined.splitlines()[-20:],
    }

    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    receipt_name = "build_receipt.json" if kind == "build" else "test_receipt.json"
    (reports_dir / receipt_name).write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return receipt


def run_diag(cmd: str, project_root: Path, work_dir: Path, timeout: int) -> Dict[str, Any]:
    t0 = time.time()
    proc = subprocess.run(cmd, shell=True, cwd=str(project_root), capture_output=True, text=True, timeout=timeout)
    elapsed = round(time.time() - t0, 3)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    log_dir = work_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "diag_run.log"
    log_file.write_text(combined, encoding="utf-8")

    uninit_hits = [ln.strip() for ln in combined.splitlines() if "uninitialized" in ln.lower()]
    temp_hits = [ln.strip() for ln in combined.splitlines() if "array temporary" in ln.lower()]
    conv_hits = [ln.strip() for ln in combined.splitlines() if "wconversion" in ln.lower() or "possible change of value" in ln.lower()]

    receipt = {
        "schema_version": 1,
        "kind": "diag",
        "cmd": cmd,
        "returncode": proc.returncode,
        "elapsed_s": elapsed,
        "log_file": str(log_file),
        "uninitialized_warnings": len(uninit_hits),
        "array_temporary_warnings": len(temp_hits),
        "conversion_warnings": len(conv_hits),
        "samples": {
            "uninitialized": uninit_hits[:15],
            "array_temporaries": temp_hits[:15],
        },
        "passed": proc.returncode == 0,
    }
    rdir = work_dir / "reports"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "diag_receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return receipt


def run_init_diff(
    zero_output: Path, snan_output: Path, work_dir: Path, rtol: float, atol: float, ignore_patterns: List[str]
) -> Dict[str, Any]:
    comp = compare_files(zero_output, snan_output, rtol=rtol, atol=atol, ignore_patterns=ignore_patterns)
    receipt = {
        "schema_version": 1,
        "kind": "init_diff",
        "zero_output": str(zero_output),
        "snan_output": str(snan_output),
        "uninitialized_dependency_detected": not comp["passed"],
        "comparison": comp,
        "passed": comp["passed"],
    }
    rdir = work_dir / "reports"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "init_sensitivity_receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return receipt


def _normalize_dash_values(argv: List[str], value_flags: tuple[str, ...]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in value_flags and i + 1 < len(argv):
            out.append(f"{tok}={argv[i + 1]}")
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("build", "test", "diag", "init-diff"), help="Receipt kind to generate")
    parser.add_argument("--project-root", type=Path, help="Isolated project copy (required for build/test/diag)")
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--cmd", default="", help="Shell command to run inside PROJECT_ROOT")
    parser.add_argument("--waiver", action="append", default=[], help="Registered compatibility waiver flags")
    parser.add_argument("--require-arm64", action="store_true", help="Fail build receipt if non-aarch64 ELF artifacts exist")
    parser.add_argument("--strict-fp", action="store_true", help="Flag fast-math flags unless waived")
    parser.add_argument("--zero-output", type=Path, help="Output from -finit-local-zero run (for init-diff)")
    parser.add_argument("--snan-output", type=Path, help="Output from -finit-real=snan run (for init-diff)")
    parser.add_argument("--rtol", type=float, default=1e-10)
    parser.add_argument("--atol", type=float, default=1e-12)
    parser.add_argument("--ignore-pattern", action="append", default=[])
    parser.add_argument("--timeout", type=int, default=1800)
    raw_argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(_normalize_dash_values(list(raw_argv), ("--waiver", "--cmd", "--ignore-pattern")))

    if args.kind == "init-diff":
        if not args.zero_output or not args.snan_output:
            parser.error("init-diff requires --zero-output and --snan-output")
        receipt = run_init_diff(
            args.zero_output.resolve(),
            args.snan_output.resolve(),
            args.work_dir.resolve(),
            rtol=args.rtol,
            atol=args.atol,
            ignore_patterns=args.ignore_pattern,
        )
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0 if receipt["passed"] else 1

    if not args.project_root or not args.cmd:
        parser.error(f"{args.kind} requires --project-root and --cmd")

    if args.kind == "diag":
        receipt = run_diag(args.cmd, args.project_root.resolve(), args.work_dir.resolve(), args.timeout)
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0 if receipt["passed"] else 1

    receipt = run_step(
        kind=args.kind,
        cmd=args.cmd,
        project_root=args.project_root.resolve(),
        work_dir=args.work_dir.resolve(),
        waivers=args.waiver,
        require_arm64=args.require_arm64,
        strict_fp=args.strict_fp,
        timeout=args.timeout,
    )
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
