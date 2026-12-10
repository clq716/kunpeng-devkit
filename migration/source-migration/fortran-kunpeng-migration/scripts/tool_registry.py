#!/usr/bin/env python3
"""Manage machine-level Fortran migration tools in /opt/kunpeng-migration/manifest.json."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

sys.dont_write_bytecode = True

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

KEYS: Dict[str, Tuple[str, str]] = {
    "gfortran": ("exe", "GNU Fortran compiler (default target compiler)"),
    "bisheng_flang": ("exe", "Kunpeng Bisheng classic Flang compiler (optional target)"),
    "gcc": ("exe", "GNU C compiler"),
    "clang": ("exe", "Clang C compiler"),
    "cmake": ("exe", "CMake build system"),
    "make": ("exe", "GNU Make"),
    "fpm": ("exe", "Fortran Package Manager"),
    "mpif90": ("exe", "MPI Fortran compiler wrapper (OpenMPI / HMPI)"),
    "mpirun": ("exe", "MPI launcher"),
    "kml_dir": ("dir", "Kunpeng Math Library (KML) root or lib directory"),
    "ai_migration": ("exe", "Kunpeng AI Migration Tool binary (porting src-mig)"),
    "dos2unix": ("exe", "CRLF to LF converter"),
    "iconv": ("exe", "Encoding converter (GBK/CP936 to UTF-8)"),
    "file": ("exe", "ELF / file type inspection utility"),
    "readelf": ("exe", "ELF binary inspection utility"),
}


class RegistryError(Exception):
    """User-correctable registry error."""


class NotWritable(RegistryError):
    """Manifest file is not writable."""


def load_manifest(path: Path = MANIFEST_DEFAULT) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegistryError(f"Failed to read manifest {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise RegistryError(f"Manifest must be a JSON object: {path}")
    return doc


def _validate_entry(key: str, raw_path: str) -> str:
    if key not in KEYS:
        raise RegistryError(f"Unsupported registry key {key!r}. Allowed: {', '.join(sorted(KEYS))}")
    kind, _ = KEYS[key]
    p = Path(raw_path).expanduser().resolve()
    if kind == "dir":
        if not p.is_dir():
            raise RegistryError(f"Expected existing directory for {key}: {p}")
    else:
        if not p.is_file() or not os.access(p, os.X_OK):
            raise RegistryError(f"Expected executable file for {key}: {p}")
    return str(p)


def _save_manifest(path: Path, doc: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            bak = path.with_name(f"{path.name}.bak-{int(time.time())}")
            bak.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise NotWritable(f"Cannot write manifest {path}: {exc}") from exc


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help="Override manifest.json path")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List registered keys and path validity")
    p_list.add_argument("--json", action="store_true", help="Output JSON format")

    p_reg = sub.add_parser("register", help="Register or update a tool path")
    p_reg.add_argument("--key", required=True, choices=sorted(KEYS))
    p_reg.add_argument("--path", required=True)

    p_unset = sub.add_parser("unset", help="Remove a registered key")
    p_unset.add_argument("--key", required=True, choices=sorted(KEYS))

    args = parser.parse_args(argv)
    try:
        doc = load_manifest(args.manifest)
        if args.cmd == "list":
            items = {}
            for k in sorted(KEYS):
                val = doc.get(k)
                exists = False
                if isinstance(val, str) and val:
                    p = Path(val)
                    exists = p.is_dir() if KEYS[k][0] == "dir" else (p.is_file() and os.access(p, os.X_OK))
                items[k] = {"path": val, "exists": exists, "desc": KEYS[k][1]}
            if getattr(args, "json", False):
                print(json.dumps({"manifest": str(args.manifest), "keys": items}, ensure_ascii=False, indent=2))
            else:
                for k, info in items.items():
                    status = "OK" if info["exists"] else ("MISSING" if info["path"] else "UNSET")
                    print(f"{k:16s} [{status:7s}] {info['path'] or '-'}")
            return 0

        if args.cmd == "register":
            resolved = _validate_entry(args.key, args.path)
            doc[args.key] = resolved
            _save_manifest(args.manifest, doc)
            print(json.dumps({"status": "ok", "key": args.key, "path": resolved, "manifest": str(args.manifest)}, ensure_ascii=False))
            return 0

        if args.cmd == "unset":
            removed = doc.pop(args.key, None)
            _save_manifest(args.manifest, doc)
            print(json.dumps({"status": "ok", "key": args.key, "removed": removed, "manifest": str(args.manifest)}, ensure_ascii=False))
            return 0
    except NotWritable as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except RegistryError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
