#!/usr/bin/env python3
"""维护机器级工具登记表 `/opt/kunpeng-migration/manifest.json`。

本机所有迁移任务共享同一份登记表，避免在每个 WORK_DIR 中重复下载和构建工具：
  tool_registry.py list                          列出已登记键及其路径状态
  tool_registry.py register --key KEY --path P   校验并写入 KEY（go_extra 去重追加）
  tool_registry.py unset --key KEY               删除指定键
  tool_registry.py go-add --path P               `register --key go_extra` 的简写

路径均规范为绝对路径并按白名单校验；首次改写前自动备份为 `manifest.json.bak-<时间戳>`。
退出码：0 成功，1 参数或内容错误，2 登记表路径不可写。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import atomic_write_json  # noqa: E402

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

# 键名 -> (值类型, 脚本用途说明)
KEYS: Dict[str, Tuple[str, str]] = {
    "go": ("go", "Go root or bin/go; candidate for the project Go"),
    "go_cpg": ("go", "Go root or bin/go used to build the CPG extractor (needs 1.23+)"),
    "go_extra": ("go_list", "further Go versions; the compat build picks from all discovered ones"),
    "gomodcache": ("dir", "shared machine-level Go module cache directory (optional override for /opt/kunpeng-migration/cache/gomodcache)"),
    "clang": ("exe", "system Clang compiler used by c2plan9.py (cross-compiles --target=aarch64-linux-gnu)"),
    "custom_llvm_clang": ("exe", "custom LLVM19 clang (--go-frame, Sonic Native only)"),
    "asm2arm_tool": ("exe", "asm2arm_tool binary (Sonic Native only)"),
    "asm2arm_link_ld": ("file", "scripts/link.ld shipped with asm2arm_tool (Sonic Native only)"),
    "asm2arm_repo": ("text", "repository holding tools/asm2arm_tool (Sonic Native only)"),
    "asm2arm_branch": ("text", "branch of the asm2arm repository (Sonic Native only)"),
    "asm2arm_commit": ("text", "commit of the asm2arm_tool repo (Sonic Native only)"),
    "ai_migration": ("exe", "Kunpeng AI Migration Tool ai-migration binary (porting src-mig scan)"),
    "benchstat": ("exe", "benchstat binary"),
    "objdump": ("exe", "objdump or llvm-objdump binary"),
    "readelf": ("exe", "readelf binary"),
    "sonic_loader_dir": ("dir", "local ARM64-capable sonic/loader directory cloned with asm2arm_tool (Sonic Native JIT only)"),
    "confirmed_deps": ("file", "shared machine-level kunpeng_confirmed.md for cross-task ARM64 dependency reuse"),
}


class RegistryError(Exception):
    """用户可修复的登记表参数或文件错误。"""


class NotWritable(RegistryError):
    """当前用户对目标登记表或其父目录没有写权限。"""


def load_manifest(path: Path) -> Dict[str, Any]:
    """严格读取登记表 JSON；文件不存在返回空字典，内容损坏或非对象时抛 RegistryError。"""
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
    """展开用户目录并要求路径为绝对路径，返回规范化后的 Path。"""
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        raise RegistryError(f"{raw}: use an absolute path")
    return p.resolve()


def _go_root(p: Path) -> str:
    """将 Go 根目录或其 `bin/go` 路径统一规范为 Go 根目录字符串。"""
    if (p / "bin" / "go").is_file():
        return str(p)
    if p.is_file() and p.name == "go" and p.parent.name == "bin":
        return str(p.parent.parent)
    raise RegistryError(f"{p} is neither a Go root (needs bin/go) nor a bin/go executable")


def _go_entry_ok(value: Any) -> bool:
    """判断单个 Go 根目录或可执行文件记录是否仍指向有效且可执行的 Go 工具链。"""
    if not isinstance(value, str) or not value:
        return False
    p = Path(value)
    bin_go = p / "bin" / "go"
    return (bin_go.is_file() and os.access(bin_go, os.X_OK)) or (p.is_file() and os.access(p, os.X_OK))


def normalize(kind: str, raw: str) -> Any:
    """按值类型校验输入并转换为落盘格式（文本去首尾空白，路径解析并核验存在性）。"""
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
    if kind == "dir":
        if not p.is_dir():
            raise RegistryError(f"{p} is not a directory")
        return str(p)
    raise RegistryError(f"internal error: unknown value kind {kind}")


def _entry_ok(kind: str, value: Any) -> Optional[bool]:
    """检查已落盘的键值是否依然可用；未知类型返回 None。"""
    if kind == "text":
        return bool(value) if isinstance(value, str) else False
    if kind == "go_list":
        items = value if isinstance(value, list) else [value]
        return bool(items) and all(_go_entry_ok(v) for v in items)
    if kind == "go":
        return _go_entry_ok(value)
    if not isinstance(value, str) or not value:
        return False
    p = Path(value)
    if kind == "exe":
        return p.is_file() and os.access(p, os.X_OK)
    if kind == "file":
        return p.is_file()
    if kind == "dir":
        return p.is_dir()
    return None


def save_manifest(path: Path, doc: Dict[str, Any]) -> Optional[str]:
    """备份既有登记表并原子写入新内容，返回备份文件路径（首次创建时为 None）。"""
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
        while Path(backup).exists():  # 同秒内连续更新时追加序号，防止覆盖前一份备份
            nth += 1
            backup = f"{path}.bak-{stamp}-{nth}"
        try:
            Path(backup).write_bytes(path.read_bytes())
        except OSError as exc:
            raise RegistryError(f"cannot back up {path}: {exc}")
    try:
        atomic_write_json(path, doc, tmp_name=f"{path.name}.tmp-{os.getpid()}")
    except OSError as exc:
        raise RegistryError(f"cannot write {path}: {exc}")
    return backup


def cmd_list(args: argparse.Namespace) -> int:
    """执行 list 子命令：输出所有白名单键的可用状态及未识别键提示。"""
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
    """尽可能把既有 `go_extra` 条目规整为 Go 根目录；不可解析的旧条目原样保留。"""
    if not isinstance(item, str) or not Path(item).exists():
        return item
    try:
        return _go_root(Path(item))
    except RegistryError:
        return item


def _apply_register(doc: Dict[str, Any], key: str, value: Any) -> bool:
    """将已规范化的键值合入登记表对象，返回内容是否发生变更。"""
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
    """执行 register / go-add 子命令：校验并写入工具路径，输出 JSON 状态。"""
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
    """执行 unset 子命令：删除指定键并写回登记表。"""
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
    """解析命令行参数并分发到登记表读写子命令。"""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help=f"registry file (default: {MANIFEST_DEFAULT})")
    sub = ap.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="List registered keys")
    p_list.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    for name, help_text in (("register", "Set KEY to PATH after validating it"), ("go-add", "Append a Go root to go_extra")):
        p = sub.add_parser(name, help=help_text)
        if name == "register":
            p.add_argument("--key", required=True, help=f"one of: {', '.join(KEYS)}")
        p.add_argument("--path", required=True, help="absolute path of the tool or Go root")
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
