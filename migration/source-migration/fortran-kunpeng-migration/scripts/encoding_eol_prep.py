#!/usr/bin/env python3
"""Normalize Windows Fortran encodings (GBK/BOM), CRLF line endings, and case-sensitive INCLUDE paths."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from migration_workspace import EXCLUDED_DIRS  # noqa: E402

TEXT_EXTS = {
    ".f", ".for", ".ftn", ".f77", ".f90", ".f95", ".f03", ".f08", ".f18",
    ".fpp", ".inc", ".h", ".c", ".cpp", ".hpp", ".txt", ".cmake", ".mk", ".sh",
}
INCLUDE_RE = re.compile(r"""(?im)^\s*(?:#\s*include|include)\s+['"<]([^'">\r\n]+)['">]""")


FIXED_EXTS = {".f", ".for", ".ftn", ".f77"}


def _decode_bytes(raw: bytes) -> Optional[Tuple[str, str]]:
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le"), "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be"), "utf-16-be"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8-bom"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        for enc in ("gb18030", "gbk", "cp1252"):
            try:
                return raw.decode(enc), enc
            except UnicodeDecodeError:
                continue
    return None


def _expand_fixed_leading_tabs(text: str) -> Tuple[str, int]:
    """Expand Intel-style leading TAB in fixed-form Fortran (col 1-6 -> col 7, or col 6 if continuation digit)."""
    changed = 0
    out_lines: List[str] = []
    for line in text.split("\n"):
        if "\t" in line[:6] and line and line[0] not in ("c", "C", "*", "!"):
            idx = line.index("\t")
            prefix = line[:idx]
            rest = line[idx + 1:]
            if rest and rest[0] in "123456789":
                pad = max(5 - len(prefix), 0)
            else:
                pad = max(6 - len(prefix), 0)
            line = prefix + (" " * pad) + rest
            changed += 1
        out_lines.append(line)
    return "\n".join(out_lines), changed


def _build_case_index(project_root: Path) -> Dict[str, str]:
    idx: Dict[str, str] = {}
    for root, dirs, files in os.walk(project_root):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith(".git")]
        for fn in files:
            rel = (Path(root) / fn).relative_to(project_root).as_posix()
            idx[rel.lower()] = rel
    return idx


def run_prep(project_root: Path, apply: bool) -> Dict[str, Any]:
    converted_eol: List[str] = []
    converted_encoding: List[Dict[str, str]] = []
    expanded_tab_files: List[Dict[str, Any]] = []
    case_mismatches: List[Dict[str, str]] = []
    skipped_decode: List[str] = []

    case_idx = _build_case_index(project_root)

    for root, dirs, files in os.walk(project_root):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith(".git"))
        for fn in sorted(files):
            fpath = Path(root) / fn
            if fpath.suffix.lower() not in TEXT_EXTS and fn not in ("Makefile", "GNUmakefile", "CMakeLists.txt"):
                continue
            rel = fpath.relative_to(project_root).as_posix()
            raw = fpath.read_bytes()
            if b"\x00" in raw and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            decoded = _decode_bytes(raw)
            if decoded is None:
                skipped_decode.append(rel)
                continue
            text, src_enc = decoded
            had_crlf = "\r\n" in text
            new_text = text.replace("\r\n", "\n").replace("\r", "\n")

            tab_lines = 0
            if fpath.suffix.lower() in FIXED_EXTS:
                new_text, tab_lines = _expand_fixed_leading_tabs(new_text)
                if tab_lines:
                    expanded_tab_files.append({"file": rel, "lines": tab_lines})

            if src_enc != "utf-8":
                converted_encoding.append({"file": rel, "from": src_enc, "to": "utf-8"})
            if had_crlf:
                converted_eol.append(rel)

            for m in INCLUDE_RE.finditer(new_text):
                inc = m.group(1).replace("\\", "/")
                if not inc or inc.startswith("/"):
                    continue
                direct = (fpath.parent / inc)
                if not direct.exists():
                    try:
                        rel_target = (fpath.parent.relative_to(project_root) / inc).as_posix().lower()
                    except ValueError:
                        rel_target = inc.lower()
                    if rel_target in case_idx:
                        case_mismatches.append({"file": rel, "include": m.group(1), "actual_rel": case_idx[rel_target]})

            if apply and (src_enc != "utf-8" or had_crlf or tab_lines > 0):
                fpath.write_text(new_text, encoding="utf-8", newline="\n")

    return {
        "schema_version": 1,
        "applied": apply,
        "converted_eol_count": len(converted_eol),
        "converted_eol_files": converted_eol,
        "converted_encoding_count": len(converted_encoding),
        "converted_encoding_files": converted_encoding,
        "expanded_fixed_tab_files": expanded_tab_files,
        "include_case_mismatches": case_mismatches,
        "skipped_decode": skipped_decode,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, help="Optional work dir to store reports/encoding_eol_receipt.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect only without modifying files (default)")
    mode.add_argument("--apply", action="store_true", help="Write UTF-8 LF changes into PROJECT_ROOT")
    args = parser.parse_args(argv)

    res = run_prep(args.project_root.resolve(), apply=args.apply)
    if args.work_dir:
        out = args.work_dir.resolve() / "reports" / "encoding_eol_receipt.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
