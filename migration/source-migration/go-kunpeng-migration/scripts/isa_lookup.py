#!/usr/bin/env python3
"""查询 Go Plan 9 amd64 到 ARM64 指令语义映射语料库（`atoms/isa-mapping.csv`）。

支持按条目 ID、类别、amd64 助记符或全文正则检索精确的 ARM64 映射、子寄存器陷阱、
标志位语义与 NEON/SVE 路线建议。纯标准库，Python 3.9+。
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import re
import sys
from typing import Dict, List, Optional

sys.dont_write_bytecode = True

DEFAULT_CSV = (
    Path(__file__).resolve().parent.parent
    / "assets"
    / "plan9-arm64"
    / "atoms"
    / "isa-mapping.csv"
)

_QUERY_FIELDS = (
    "id",
    "section",
    "amd64_plan9",
    "arm64_plan9_or_expansion",
    "conditions",
    "sve_route",
    "neon_route",
)


def load_rows(csv_path: Path) -> List[Dict[str, str]]:
    """读取 UTF-8（含 BOM）格式的指令映射 CSV，返回字典行列表。"""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _filter_rows(
    rows: List[Dict[str, str]],
    entry_id: Optional[str],
    category: Optional[str],
    op_re: Optional["re.Pattern[str]"],
    q_re: Optional["re.Pattern[str]"],
) -> List[Dict[str, str]]:
    """按 ID、映射类别、指令正则与全文正则筛选语料条目。"""
    matched: List[Dict[str, str]] = []
    for r in rows:
        if entry_id and r.get("id", "").upper() != entry_id.upper():
            continue
        if category and r.get("category", "").upper() != category:
            continue
        if op_re and not op_re.search(r.get("amd64_plan9", "")):
            continue
        if q_re and not q_re.search(" ".join(r.get(k, "") for k in _QUERY_FIELDS)):
            continue
        matched.append(r)
    return matched


def main() -> int:
    """命令行入口：解析过滤参数并以 JSON 或可读文本输出匹配到的指令映射。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    ap.add_argument("positional_op", nargs="?", help="Optional positional amd64 Plan 9 opcode/mnemonic")
    ap.add_argument("--op", help="Match amd64 Plan 9 opcode/mnemonic (case-insensitive substring or regex)")
    ap.add_argument("--query", "-q", help="Search across amd64, arm64, section, and conditions")
    ap.add_argument("--id", help="Exact corpus ID (e.g. S05, V45)")
    ap.add_argument("--category", choices=["D", "E", "U"], help="Filter by mapping category")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--json", dest="as_json", action="store_true")
    args = ap.parse_args()

    if not args.csv.is_file():
        sys.stderr.write(f"isa_lookup: corpus CSV not found: {args.csv}\n")
        return 2

    op_pattern = args.op or args.positional_op
    try:
        op_re = re.compile(op_pattern, re.I) if op_pattern else None
        q_re = re.compile(args.query, re.I) if args.query else None
    except re.error as exc:
        sys.stderr.write(f"isa_lookup: ERROR: invalid --op/--query regex: {exc}\n")
        return 2

    matched = _filter_rows(load_rows(args.csv), args.id, args.category, op_re, q_re)[: args.limit]
    if args.as_json:
        clean = [
            {
                "id": r.get("id", ""),
                "section": r.get("section", ""),
                "category": r.get("category", ""),
                "amd64": r.get("amd64_plan9", ""),
                "arm64": r.get("arm64_plan9_or_expansion", ""),
                "conditions": r.get("conditions", ""),
                "neon_route": r.get("neon_route", ""),
                "sve_route": r.get("sve_route", ""),
            }
            for r in matched
        ]
        print(json.dumps({"count": len(clean), "items": clean}, ensure_ascii=False, indent=2))
        return 0

    if not matched:
        print("No matching ISA corpus entries.")
        return 0

    for r in matched:
        print(f"[{r.get('id')}] ({r.get('category')} / {r.get('section')})")
        print(f"  amd64 : {r.get('amd64_plan9')}")
        print(f"  arm64 : {r.get('arm64_plan9_or_expansion')}")
        if r.get("conditions"):
            print(f"  notes : {r.get('conditions')}")
        if r.get("neon_route") or r.get("sve_route"):
            print(f"  simd  : NEON={r.get('neon_route') or '-'} | SVE={r.get('sve_route') or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
