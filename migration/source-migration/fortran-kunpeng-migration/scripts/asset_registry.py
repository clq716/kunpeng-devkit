#!/usr/bin/env python3
"""Validate and query Fortran migration assets (rules, option-maps, api-maps, shims)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

ASSETS_DEFAULT = Path(__file__).resolve().parent.parent / "assets" / "fortran-arm64"
ALLOWED_SEVERITIES = {"build_break", "silent_wrong", "runtime", "warn"}
FORBIDDEN_PROJECT_TERMS = (
    "fastgo", "gonum", "klauspost", "dynamicgo", "gomonkey", "mockey",
    "openfast", "modflow", "quantum espresso", "2decomp", "dtfft", "hec-ras", "gamess",
)


def _check_no_leakage(text: str, rel: str, errors: List[str]) -> None:
    low = text.lower()
    for term in FORBIDDEN_PROJECT_TERMS:
        if re.search(rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", low):
            errors.append(f"Project name leakage {term!r} in {rel}")


def load_all_rules(assets_dir: Path = ASSETS_DEFAULT) -> List[Dict[str, Any]]:
    rules: List[Dict[str, Any]] = []
    rules_dir = assets_dir / "rules"
    if not rules_dir.is_dir():
        return rules
    for path in sorted(rules_dir.glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        for rule in doc.get("rules") or []:
            rules.append({**rule, "_source": path.relative_to(assets_dir).as_posix()})
    return rules


def validate_assets(assets_dir: Path = ASSETS_DEFAULT, strict: bool = False) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    seen_ids: set[str] = set()
    rule_count = 0

    for subdir in ("rules", "option-maps", "api-maps", "shims"):
        if not (assets_dir / subdir).is_dir():
            errors.append(f"Missing asset subdirectory: {subdir}")

    for path in sorted((assets_dir / "rules").glob("*.json")) if (assets_dir / "rules").is_dir() else []:
        rel = path.relative_to(assets_dir).as_posix()
        raw = path.read_text(encoding="utf-8")
        _check_no_leakage(raw, rel, errors)
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            errors.append(f"Invalid JSON in {rel}: {exc}")
            continue
        for rule in doc.get("rules") or []:
            rule_count += 1
            rid = rule.get("id")
            if not rid or not isinstance(rid, str):
                errors.append(f"Rule missing string id in {rel}")
                continue
            if rid in seen_ids:
                errors.append(f"Duplicate rule id {rid!r}")
            seen_ids.add(rid)
            sev = rule.get("severity")
            if sev not in ALLOWED_SEVERITIES:
                errors.append(f"Rule {rid} has invalid severity {sev!r}")
            for req in ("title", "message", "fix_guidance", "detector"):
                if not rule.get(req):
                    errors.append(f"Rule {rid} missing required field {req!r}")
            if strict:
                for ex in ("good_example", "bad_example"):
                    if not rule.get(ex):
                        errors.append(f"Rule {rid} missing {ex!r} in strict mode")
            for pat_key in ("pattern", "c_pattern"):
                pat = rule.get(pat_key)
                if pat:
                    try:
                        re.compile(pat)
                    except re.error as exc:
                        errors.append(f"Rule {rid} invalid regex in {pat_key}: {exc}")

    for subdir in ("option-maps", "api-maps"):
        sdir = assets_dir / subdir
        if not sdir.is_dir():
            continue
        for path in sorted(sdir.glob("*.json")):
            rel = path.relative_to(assets_dir).as_posix()
            raw = path.read_text(encoding="utf-8")
            _check_no_leakage(raw, rel, errors)
            try:
                json.loads(raw)
            except ValueError as exc:
                errors.append(f"Invalid JSON in {rel}: {exc}")

    shims_dir = assets_dir / "shims"
    if shims_dir.is_dir():
        for path in sorted(shims_dir.iterdir()):
            if path.is_file():
                _check_no_leakage(path.read_text(encoding="utf-8", errors="ignore"), path.relative_to(assets_dir).as_posix(), errors)

    if rule_count == 0:
        errors.append("No rules found in assets/rules/")

    return {
        "schema_version": 1,
        "assets_dir": str(assets_dir),
        "passed": len(errors) == 0,
        "rule_count": rule_count,
        "errors": errors,
        "warnings": warnings,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets-dir", type=Path, default=ASSETS_DEFAULT, help="Override assets/fortran-arm64 path")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate rules, option-maps, api-maps, and shims")
    p_val.add_argument("--strict", action="store_true", help="Require good/bad examples on every rule")

    sub.add_parser("catalog", help="List all registered rules and asset files")

    p_match = sub.add_parser("match", help="Filter rules by category or severity")
    p_match.add_argument("--category", default="")
    p_match.add_argument("--severity", default="")

    args = parser.parse_args(argv)
    if args.cmd == "validate":
        res = validate_assets(args.assets_dir, strict=args.strict)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["passed"] else 1

    rules = load_all_rules(args.assets_dir)
    if args.cmd == "catalog":
        print(json.dumps({
            "rules": [{"id": r["id"], "severity": r["severity"], "category": r.get("category"), "title": r.get("title")} for r in rules],
            "option_maps": [p.name for p in sorted((args.assets_dir / "option-maps").glob("*.json"))],
            "api_maps": [p.name for p in sorted((args.assets_dir / "api-maps").glob("*.json"))],
            "shims": [p.name for p in sorted((args.assets_dir / "shims").iterdir()) if p.is_file()],
        }, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "match":
        filtered = [
            r for r in rules
            if (not args.category or r.get("category") == args.category)
            and (not args.severity or r.get("severity") == args.severity)
        ]
        print(json.dumps({"count": len(filtered), "rules": filtered}, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
