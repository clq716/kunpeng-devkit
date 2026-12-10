#!/usr/bin/env python3
"""Compare Fortran numeric outputs against reference baselines with line filtering and section slicing."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

FLOAT_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eEdDqQ][-+]?\d+)?|[-+]?(?:nan|inf|infinity)", re.IGNORECASE)


def _parse_float(tok: str) -> Optional[float]:
    low = tok.strip().lower()
    if low in ("nan", "+nan", "-nan"):
        return math.nan
    if low in ("inf", "+inf", "infinity", "+infinity"):
        return math.inf
    if low in ("-inf", "-infinity"):
        return -math.inf
    norm = tok.replace("d", "e").replace("D", "e").replace("q", "e").replace("Q", "e")
    try:
        val = float(norm)
        return 0.0 if val == 0.0 else val
    except ValueError:
        return None


def _extract_line_numbers(line: str, mode: str) -> List[float]:
    if mode == "csv":
        parts = [p.strip() for p in line.split(",")]
        vals: List[float] = []
        for p in parts:
            v = _parse_float(p)
            if v is not None:
                vals.append(v)
        return vals
    vals = []
    for m in FLOAT_RE.finditer(line):
        v = _parse_float(m.group(0))
        if v is not None:
            vals.append(v)
    return vals


def _filter_lines(
    lines: List[str],
    ignore_rxs: List[re.Pattern[str]],
    section_start: Optional[re.Pattern[str]],
    section_end: Optional[re.Pattern[str]],
) -> List[Tuple[int, str]]:
    active = section_start is None
    kept: List[Tuple[int, str]] = []
    for idx, line in enumerate(lines, 1):
        if not active:
            if section_start and section_start.search(line):
                active = True
            else:
                continue
        elif section_end and section_end.search(line):
            break
        if any(rx.search(line) for rx in ignore_rxs):
            continue
        kept.append((idx, line))
    return kept


def compare_files(
    ref_path: Path,
    actual_path: Path,
    rtol: float,
    atol: float,
    mode: str = "auto",
    ignore_patterns: Optional[List[str]] = None,
    section_start: str = "",
    section_end: str = "",
) -> Dict[str, Any]:
    ignore_rxs = [re.compile(p) for p in (ignore_patterns or [])]
    s_start = re.compile(section_start) if section_start else None
    s_end = re.compile(section_end) if section_end else None

    ref_lines = _filter_lines(ref_path.read_text(encoding="utf-8", errors="ignore").splitlines(), ignore_rxs, s_start, s_end)
    act_lines = _filter_lines(actual_path.read_text(encoding="utf-8", errors="ignore").splitlines(), ignore_rxs, s_start, s_end)

    max_abs = 0.0
    max_rel = 0.0
    total_numbers = 0
    mismatches: List[Dict[str, Any]] = []

    if len(ref_lines) != len(act_lines):
        mismatches.append({
            "type": "line_count_mismatch",
            "ref_lines": len(ref_lines),
            "actual_lines": len(act_lines),
        })

    for (r_ln, rl), (a_ln, al) in zip(ref_lines, act_lines):
        r_nums = _extract_line_numbers(rl, mode)
        a_nums = _extract_line_numbers(al, mode)
        if len(r_nums) != len(a_nums):
            mismatches.append({
                "type": "token_count_mismatch",
                "ref_line": r_ln,
                "actual_line": a_ln,
                "ref_count": len(r_nums),
                "actual_count": len(a_nums),
            })
            continue
        for col, (rv, av) in enumerate(zip(r_nums, a_nums), 1):
            total_numbers += 1
            if math.isnan(rv) or math.isnan(av):
                if not (math.isnan(rv) and math.isnan(av)):
                    mismatches.append({"type": "nan_mismatch", "line": a_ln, "col": col, "ref": str(rv), "actual": str(av)})
                continue
            if math.isinf(rv) or math.isinf(av):
                if rv != av:
                    mismatches.append({"type": "inf_mismatch", "line": a_ln, "col": col, "ref": str(rv), "actual": str(av)})
                continue
            abs_err = abs(av - rv)
            rel_err = abs_err / max(abs(rv), 1e-300) if rv != 0.0 else abs_err
            max_abs = max(max_abs, abs_err)
            max_rel = max(max_rel, rel_err)
            limit = atol + rtol * abs(rv)
            if abs_err > limit:
                mismatches.append({
                    "type": "tolerance_exceeded",
                    "line": a_ln,
                    "col": col,
                    "ref": rv,
                    "actual": av,
                    "abs_err": abs_err,
                    "rel_err": rel_err,
                    "limit": limit,
                })

    return {
        "reference": str(ref_path),
        "actual": str(actual_path),
        "compared_lines": min(len(ref_lines), len(act_lines)),
        "total_numbers": total_numbers,
        "max_abs_err": max_abs,
        "max_rel_err": max_rel,
        "mismatch_count": len(mismatches),
        "mismatches_sample": mismatches[:20],
        "passed": len(mismatches) == 0 and total_numbers > 0,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True, help="Reference output file or directory")
    parser.add_argument("--actual", type=Path, required=True, help="Target output file or directory")
    parser.add_argument("--work-dir", type=Path, help="Optional work dir to write reports/numeric_receipt.json")
    parser.add_argument("--rtol", type=float, default=1e-10, help="Relative tolerance (default 1e-10)")
    parser.add_argument("--atol", type=float, default=1e-12, help="Absolute tolerance (default 1e-12)")
    parser.add_argument("--mode", choices=("auto", "numeric_table", "csv"), default="auto")
    parser.add_argument("--ignore-pattern", action="append", default=[], help="Regex for lines to skip (e.g. timestamps/wall clock)")
    parser.add_argument("--section-start", default="", help="Optional regex marking start of numeric section")
    parser.add_argument("--section-end", default="", help="Optional regex marking end of numeric section")
    args = parser.parse_args(argv)

    ref = args.reference.resolve()
    act = args.actual.resolve()
    comparisons: List[Dict[str, Any]] = []

    if ref.is_file() and act.is_file():
        comparisons.append(
            compare_files(ref, act, args.rtol, args.atol, args.mode, args.ignore_pattern, args.section_start, args.section_end)
        )
    elif ref.is_dir() and act.is_dir():
        ref_files = sorted(p for p in ref.rglob("*") if p.is_file())
        for rf in ref_files:
            rel = rf.relative_to(ref)
            af = act / rel
            if not af.is_file():
                comparisons.append({
                    "reference": str(rf),
                    "actual": str(af),
                    "compared_lines": 0,
                    "mismatch_count": 1,
                    "mismatches_sample": [{"type": "missing_actual_file"}],
                    "total_numbers": 0,
                    "max_abs_err": 0.0,
                    "max_rel_err": 0.0,
                    "passed": False,
                })
            else:
                comparisons.append(
                    compare_files(rf, af, args.rtol, args.atol, args.mode, args.ignore_pattern, args.section_start, args.section_end)
                )
    else:
        print(json.dumps({"status": "error", "error": "reference and actual must both be files or both be directories"}, ensure_ascii=False), file=sys.stderr)
        return 2

    passed = bool(comparisons) and all(c["passed"] for c in comparisons)
    receipt = {
        "schema_version": 1,
        "rtol": args.rtol,
        "atol": args.atol,
        "mode": args.mode,
        "ignore_patterns": args.ignore_pattern,
        "file_pairs": len(comparisons),
        "max_abs_err": max((c["max_abs_err"] for c in comparisons), default=0.0),
        "max_rel_err": max((c["max_rel_err"] for c in comparisons), default=0.0),
        "passed": passed,
        "comparisons": comparisons,
    }
    if args.work_dir:
        rdir = args.work_dir.resolve() / "reports"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "numeric_receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
