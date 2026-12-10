#!/usr/bin/env python3
"""Map Intel ifort/ifx compiler flags and .vfproj options to gfortran or Bisheng flang."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fortran-arm64" / "option-maps"


def _load_map(target: str) -> Dict[str, Any]:
    fname = "ifort_to_bisheng.json" if target == "bisheng_flang" else "ifort_to_gfortran.json"
    return json.loads((ASSETS_DIR / fname).read_text(encoding="utf-8"))


def map_tokens(tokens: List[str], target: str = "gfortran", strict_fp: bool = True) -> Dict[str, Any]:
    cfg = _load_map(target)
    direct = cfg.get("direct_map") or {}
    strip_prefixes = tuple(cfg.get("strip_x86_prefixes") or [])
    manual_map = cfg.get("requires_decision_or_manual") or {}
    waiver_set = set(cfg.get("waiver_required_flags") or [])

    mapped: List[str] = []
    stripped_x86: List[str] = []
    manual_items: List[Dict[str, str]] = []
    waivers_needed: List[str] = []
    unmapped: List[str] = []

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        # Handle two-token flags like `-fp-model precise` or `-extend-source 132`
        pair = f"{tok} {tokens[i + 1]}" if i + 1 < len(tokens) else ""
        if pair and pair in direct:
            val = direct[pair]
            if val:
                mapped.extend(val.split())
            i += 2
            continue
        if tok in direct:
            val = direct[tok]
            if val:
                mapped.extend(val.split())
            i += 1
            continue
        # Prefix matches like -I/path, /Ipath, -DNAME, /DNAME
        if tok.startswith(("/I", "/D")):
            mapped.append("-" + tok[1:])
            i += 1
            continue
        if tok.startswith("/module:"):
            mapped.extend(["-J", tok.split(":", 1)[1]])
            i += 1
            continue
        if any(tok.lower().startswith(p.lower()) for p in strip_prefixes) or re.match(
            r"^-march=(?:native|core|skylake|cascadelake|icelake|sapphirerapids|znver)", tok, re.IGNORECASE
        ):
            stripped_x86.append(tok)
            i += 1
            continue
        if tok in manual_map:
            manual_items.append({"flag": tok, "guidance": manual_map[tok]})
            i += 1
            continue
        if tok in waiver_set:
            waivers_needed.append(tok)
            mapped.append(tok)
            i += 1
            continue
        if tok.startswith(("-I", "-D", "-L", "-l", "-W", "-f", "-std=", "-O", "-g")):
            mapped.append(tok)
            if tok in waiver_set and tok not in waivers_needed:
                waivers_needed.append(tok)
        else:
            unmapped.append(tok)
            mapped.append(tok)
        i += 1

    # Deduplicate while preserving order
    deduped: List[str] = []
    for item in mapped:
        if item not in deduped:
            deduped.append(item)

    if strict_fp and "-ffast-math" not in deduped and "-Ofast" not in deduped:
        if "-ffp-contract=off" not in deduped:
            deduped.append("-ffp-contract=off")

    return {
        "schema_version": 1,
        "target_compiler": target,
        "input_tokens": tokens,
        "mapped_flags": deduped,
        "stripped_x86": stripped_x86,
        "manual_items": manual_items,
        "waivers_needed": sorted(set(waivers_needed)),
        "unmapped": unmapped,
    }


def extract_vfproj_flags(vfproj_path: Path) -> List[str]:
    tree = ET.parse(vfproj_path)
    root = tree.getroot()
    tokens: List[str] = []
    for tool in root.iter("Tool"):
        if tool.attrib.get("Name") == "VFFortranCompilerTool":
            add_opts = tool.attrib.get("AdditionalOptions", "")
            if add_opts:
                tokens.extend(shlex.split(add_opts))
            if tool.attrib.get("FloatingPointExceptionHandling") == "fpe0":
                tokens.append("/fpe:0")
            if tool.attrib.get("PreprocessorDefinitions"):
                for d in tool.attrib["PreprocessorDefinitions"].split(";"):
                    if d.strip():
                        tokens.append(f"/D{d.strip()}")
            if tool.attrib.get("AdditionalIncludeDirectories"):
                for inc in tool.attrib["AdditionalIncludeDirectories"].split(";"):
                    if inc.strip():
                        tokens.append(f"/I{inc.strip()}")
    return tokens


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("gfortran", "bisheng_flang"), default="gfortran")
    parser.add_argument("--flags", default="", help="Compiler flag string to map")
    parser.add_argument("--vfproj", type=Path, help="Optional Windows .vfproj file to extract and map flags")
    parser.add_argument("--no-strict-fp", action="store_true", help="Do not auto-inject -ffp-contract=off")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    norm_argv: List[str] = []
    idx = 0
    while idx < len(raw_argv):
        if raw_argv[idx] == "--flags" and idx + 1 < len(raw_argv):
            norm_argv.append(f"--flags={raw_argv[idx + 1]}")
            idx += 2
            continue
        norm_argv.append(raw_argv[idx])
        idx += 1
    args = parser.parse_args(norm_argv)

    tokens: List[str] = []
    if args.vfproj:
        tokens.extend(extract_vfproj_flags(args.vfproj.resolve()))
    if args.flags:
        tokens.extend(shlex.split(args.flags))

    res = map_tokens(tokens, target=args.target, strict_fp=not args.no_strict_fp)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
