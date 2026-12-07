#!/usr/bin/env python3
"""
Register machine-level tools in /opt/kunpeng-migration/manifest.json.

Every migration task on the machine reads this table, so a tool is installed once and
reused instead of being rebuilt inside each WORK_DIR.

  tool_registry.py list                          show registered keys and whether their paths exist
  tool_registry.py register --key KEY --path P   set KEY to P (go_extra: append when absent)
  tool_registry.py unset --key KEY               remove KEY
  tool_registry.py go-add --path P               shorthand for `register --key go_extra`

Values are stored as absolute paths. A key outside the table in KEYS is rejected: a
misspelled key is never read by any script, so it would look registered and do nothing.
Before the first change the previous table is copied to manifest.json.bak-<timestamp>.
Exit codes: 0 success, 1 error (message on stderr), 2 manifest not writable.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

# key -> (value kind, what the scripts use it for)
KEYS: Dict[str, Tuple[str, str]] = {
    "go": ("go", "Go root or bin/go; candidate for the project Go"),
    "go_cpg": ("go", "Go root or bin/go used to build the CPG extractor (needs 1.23+)"),
    "go_extra": ("go_list", "further Go versions; the compat build picks from all discovered ones"),
    "custom_llvm_clang": ("exe", "custom LLVM19 clang that accepts --go-frame"),
    "asm2arm_tool": ("exe", "asm2arm_tool binary"),
    "asm2arm_link_ld": ("file", "scripts/link.ld shipped with asm2arm_tool"),
    "asm2arm_repo": ("text", "repository holding tools/asm2arm_tool"),
    "custom_llvm_url": ("text", "repository of the custom LLVM19"),
    "custom_llvm_branch": ("text", "branch of the custom LLVM19"),
    "custom_llvm_commit": ("text", "commit the custom LLVM19 was built at; provenance only"),
    "devkit": ("exe", "DevKit CLI binary"),
    "benchstat": ("exe", "benchstat binary"),
    "encoder": ("exe", "LLVM toolchain binary used for disassembly"),
    "llvm19": ("exe", "older alias of encoder"),
    "clang": ("exe", "older alias of encoder"),
    "objdump": ("exe", "objdump binary"),
    "readelf": ("exe", "readelf binary"),
    "java": ("java", "JDK root or java binary (Ghidra decompilation)"),
    "jdk": ("java", "older alias of java"),
    "ghidra_headless": ("ghidra", "Ghidra root or analyzeHeadless binary"),
    "ghidra": ("ghidra", "older alias of ghidra_headless"),
    "tiancheng": ("exe", "tiancheng binary"),
    "tiancheng_tool": ("exe", "older alias of tiancheng"),
    "tiancheng_bin": ("exe", "older alias of tiancheng"),
}


class RegistryError(Exception):
    """A user-correctable problem; the message says what to change."""


class NotWritable(RegistryError):
    """The table lives where this user may not change it."""


def load_manifest(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegistryError(
            f"cannot read {path}: {exc}; restore the newest manifest.json.bak-* or fix the JSON"
        )
    if not isinstance(doc, dict):
        raise RegistryError(f"{path} must hold a JSON object")
    return doc


def _abs(raw: str) -> Path:
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        raise RegistryError(f"{raw}: use an absolute path")
    return p.resolve()


def _go_root(p: Path) -> str:
    """Accept a Go root or its bin/go and store the root; readers accept both forms."""
    if (p / "bin" / "go").is_file():
        return str(p)
    if p.is_file() and p.name == "go" and p.parent.name == "bin":
        return str(p.parent.parent)
    raise RegistryError(f"{p} is neither a Go root (needs bin/go) nor a bin/go executable")


def normalize(kind: str, raw: str) -> Any:
    """Validate one value for `kind` and return the stored form."""
    if kind == "text":
        if not raw.strip():
            raise RegistryError("the value must not be empty")
        return raw.strip()
    p = _abs(raw)
    if not p.exists():
        raise RegistryError(f"{p} does not exist")
    if kind in ("go", "go_list"):
        return _go_root(p)
    if kind == "exe":
        if not (p.is_file() and os.access(p, os.X_OK)):
            raise RegistryError(f"{p} is not an executable file")
        return str(p)
    if kind == "file":
        if not p.is_file():
            raise RegistryError(f"{p} is not a file")
        return str(p)
    if kind == "java":
        if (p / "bin" / "java").is_file():
            return str(p)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        raise RegistryError(f"{p} is neither a JDK root (needs bin/java) nor a java executable")
    if kind == "ghidra":
        if (p / "support" / "analyzeHeadless").is_file():
            return str(p)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        raise RegistryError(f"{p} is neither a Ghidra root (needs support/analyzeHeadless) nor analyzeHeadless")
    raise RegistryError(f"internal error: unknown value kind {kind}")


def _entry_ok(kind: str, value: Any) -> Optional[bool]:
    """Whether a stored value still points at something usable; None for non-path kinds."""
    if kind == "text":
        return bool(value) if isinstance(value, str) else False
    if kind == "go_list":
        items = value if isinstance(value, list) else [value]
        return bool(items) and all(
            isinstance(v, str) and ((Path(v) / "bin" / "go").is_file() or Path(v).is_file()) for v in items
        )
    if not isinstance(value, str) or not value:
        return False
    p = Path(value)
    probe = {"go": p / "bin" / "go", "java": p / "bin" / "java", "ghidra": p / "support" / "analyzeHeadless"}
    if kind in probe:
        return probe[kind].is_file() or (p.is_file() and os.access(p, os.X_OK))
    if kind == "exe":
        return p.is_file() and os.access(p, os.X_OK)
    if kind == "file":
        return p.is_file()
    return None


def save_manifest(path: Path, doc: Dict[str, Any]) -> Optional[str]:
    """Write atomically after keeping a timestamped copy of the previous table."""
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RegistryError(f"cannot create {parent}: {exc}; run once as the owner of /opt/kunpeng-migration")
    if path.exists() and not os.access(path, os.W_OK):
        raise NotWritable(str(path))
    if not os.access(parent, os.W_OK):
        raise NotWritable(str(parent))
    backup: Optional[str] = None
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = f"{path}.bak-{stamp}"
        nth = 1
        while Path(backup).exists():  # two changes within one second must not overwrite the copy
            nth += 1
            backup = f"{path}.bak-{stamp}-{nth}"
        try:
            Path(backup).write_bytes(path.read_bytes())
        except OSError as exc:
            raise RegistryError(f"cannot back up {path}: {exc}")
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise RegistryError(f"cannot write {path}: {exc}")
    return backup


def cmd_list(args: argparse.Namespace) -> int:
    path = args.manifest
    doc = load_manifest(path)
    known = [k for k in KEYS if k in doc]
    unknown = [k for k in doc if k not in KEYS and k != "schema_version"]
    rows: List[Dict[str, Any]] = []
    for key in known:
        kind = KEYS[key][0]
        rows.append({"key": key, "kind": kind, "purpose": KEYS[key][1], "value": doc[key], "ok": _entry_ok(kind, doc[key])})
    if args.json:
        sys.stdout.write(json.dumps({
            "manifest": str(path),
            "exists": path.exists(),
            "keys": rows,
            "unused_keys": unknown,
        }, ensure_ascii=False, indent=2) + "\n")
        return 0
    if not path.exists():
        sys.stdout.write(f"{path} does not exist yet; nothing is registered\n")
    for row in rows:
        mark = {True: "ok", False: "MISSING", None: "-"}[row["ok"]]
        sys.stdout.write(f"{row['key']:20s} {mark:8s} {json.dumps(row['value'], ensure_ascii=False)}\n")
    if unknown:
        sys.stdout.write("unused keys (no script reads them): " + ", ".join(unknown) + "\n")
    return 0


def _go_root_or_keep(item: Any) -> Any:
    """Normalize an existing go_extra entry; entries a reader would skip are left untouched."""
    if not isinstance(item, str) or not Path(item).exists():
        return item
    try:
        return _go_root(Path(item))
    except RegistryError:
        return item


def _apply_register(doc: Dict[str, Any], key: str, value: Any) -> bool:
    """Merge one normalized value; returns True when the table changed."""
    if KEYS[key][0] != "go_list":
        changed = doc.get(key) != value
        doc[key] = value
        return changed
    items = doc.get("go_extra")
    items = list(items) if isinstance(items, list) else ([] if items in (None, "") else [items])
    roots = [_go_root_or_keep(item) for item in items]
    if value not in roots:
        roots.append(value)
    doc["go_extra"] = roots
    return roots != items


def cmd_register(args: argparse.Namespace) -> int:
    key = "go_extra" if args.command == "go-add" else args.key
    if key not in KEYS:
        raise RegistryError(f"unknown key {key!r}; known keys: {', '.join(KEYS)}")
    path = args.manifest
    doc = load_manifest(path)
    value = normalize(KEYS[key][0], args.path)
    if not _apply_register(doc, key, value):
        sys.stdout.write(json.dumps({"status": "unchanged", "key": key, "value": doc[key], "manifest": str(path)}, ensure_ascii=False) + "\n")
        return 0
    doc.setdefault("schema_version", 1)
    backup = save_manifest(path, doc)
    sys.stdout.write(json.dumps({
        "status": "registered", "key": key, "value": doc[key], "manifest": str(path), "backup": backup,
    }, ensure_ascii=False) + "\n")
    return 0


def cmd_unset(args: argparse.Namespace) -> int:
    path = args.manifest
    doc = load_manifest(path)
    if args.key not in doc:
        sys.stdout.write(json.dumps({"status": "absent", "key": args.key, "manifest": str(path)}) + "\n")
        return 0
    removed = doc.pop(args.key)
    backup = save_manifest(path, doc)
    sys.stdout.write(json.dumps({"status": "unset", "key": args.key, "value": removed, "manifest": str(path), "backup": backup}, ensure_ascii=False) + "\n")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help=f"registry file (default: {MANIFEST_DEFAULT})")
    sub = ap.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="List registered keys")
    p_list.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    for name, help_text in (("register", "Set KEY to PATH after validating it"), ("go-add", "Append a Go root to go_extra")):
        p = sub.add_parser(name, help=help_text)
        if name == "register":
            p.add_argument("--key", required=True, help=f"one of: {', '.join(KEYS)}")
        p.add_argument("--path", required=True, help="absolute path of the tool, Go root, JDK root or Ghidra root")
    p_unset = sub.add_parser("unset", help="Remove KEY")
    p_unset.add_argument("--key", required=True)
    args = ap.parse_args()
    try:
        return {"list": cmd_list, "register": cmd_register, "go-add": cmd_register, "unset": cmd_unset}[args.command](args)
    except NotWritable as exc:
        sys.stderr.write(f"tool_registry: NOT_WRITABLE: {exc}; rerun as the owner of the manifest or pass --manifest <writable file>\n")
        return 2
    except RegistryError as exc:
        sys.stderr.write(f"tool_registry: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
