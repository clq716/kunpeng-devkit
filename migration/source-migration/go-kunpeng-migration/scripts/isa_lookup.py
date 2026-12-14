#!/usr/bin/env python3
"""Lightweight CLI to query the Go Plan 9 amd64->arm64 ISA semantic mapping corpus.

Reads assets/plan9-arm64/atoms/isa-mapping.csv directly, so agents can look up exact
Plan 9 mnemonics, sub-register pitfalls, flags/carry semantics, and NEON/SVE route
notes on demand.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import re
import sys
from typing import Dict, List

sys.dont_write_bytecode = True

DEFAULT_CSV = (
    Path(__file__).resolve().parent.parent
    / "assets"
    / "plan9-arm64"
    / "atoms"
    / "isa-mapping.csv"
)


def load_rows(csv_path: Path) -> List[Dict[str, str]]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def main() -> int:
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

    rows = load_rows(args.csv)
    matched: List[Dict[str, str]] = []
    op_pattern = args.op or args.positional_op
    try:
        op_re = re.compile(op_pattern, re.I) if op_pattern else None
        q_re = re.compile(args.query, re.I) if args.query else None
    except re.error as exc:
        sys.stderr.write(f"isa_lookup: ERROR: invalid --op/--query regex: {exc}\n")
        return 2

    for r in rows:
        if args.id and r.get("id", "").upper() != args.id.upper():
            continue
        if args.category and r.get("category", "").upper() != args.category:
            continue
        if op_re and not op_re.search(r.get("amd64_plan9", "")):
            continue
        if q_re:
            blob = " ".join(
                r.get(k, "")
                for k in ("id", "section", "amd64_plan9", "arm64_plan9_or_expansion", "conditions", "sve_route", "neon_route")
            )
            if not q_re.search(blob):
                continue
        matched.append(r)

    matched = matched[: args.limit]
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
