#!/usr/bin/env python3
"""通用 Go 结构体内存布局探针工具。

在目标包内生成临时 `_test.go` 探针，借助 Go 标准库 `reflect.TypeOf` 实测导出或非导出
结构体的真实大小、对齐、字段偏移与 GC 指针标记，输出 JSON、C 头文件或 Plan 9 宏定义，
避免手工换算结构体偏移产生版本漂移。支持 `inspect` 与 `cleanup` 两个子命令。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from migration_workspace import EXCLUDED_DIRS  # noqa: E402
from script_common import build_project_go_env, classify_go_infra_error  # noqa: E402

_CLEANUP_SKIP_DIRS = EXCLUDED_DIRS | {"vendor"}

PROBE_FUNC = "TestGoLayoutProbeZZ"
PROBE_FILE = "zz_go_layout_probe_test.go"

_PROBE_GO_TMPL = """package {pkg_name}

import (
\t"encoding/json"
\t"fmt"
\t"reflect"
\t"testing"
)

func {probe_func}(t *testing.T) {{
\ttype fieldInfo struct {{
\t\tName        string  `json:"name"`
\t\tOffset      uintptr `json:"offset"`
\t\tSize        uintptr `json:"size"`
\t\tType        string  `json:"type"`
\t\tHasPointers bool    `json:"has_pointers"`
\t}}
\ttype structInfo struct {{
\t\tName   string      `json:"name"`
\t\tSize   uintptr     `json:"size"`
\t\tAlign  int         `json:"align"`
\t\tFields []fieldInfo `json:"fields"`
\t}}
\tvar hasPtr func(reflect.Type) bool
\thasPtr = func(rt reflect.Type) bool {{
\t\tswitch rt.Kind() {{
\t\tcase reflect.Ptr, reflect.UnsafePointer, reflect.Slice, reflect.String,
\t\t\treflect.Map, reflect.Chan, reflect.Func, reflect.Interface:
\t\t\treturn true
\t\tcase reflect.Array:
\t\t\treturn hasPtr(rt.Elem())
\t\tcase reflect.Struct:
\t\t\tfor i := 0; i < rt.NumField(); i++ {{
\t\t\t\tif hasPtr(rt.Field(i).Type) {{
\t\t\t\t\treturn true
\t\t\t\t}}
\t\t\t}}
\t\t}}
\t\treturn false
\t}}
\tresults := make([]structInfo, 0, {type_count})
\tdumpLayout := func(name string, rt reflect.Type) {{
\t\tsi := structInfo{{Name: name, Size: rt.Size(), Align: rt.Align()}}
\t\tfor i := 0; i < rt.NumField(); i++ {{
\t\t\tf := rt.Field(i)
\t\t\tsi.Fields = append(si.Fields, fieldInfo{{
\t\t\t\tName:        f.Name,
\t\t\t\tOffset:      f.Offset,
\t\t\t\tSize:        f.Type.Size(),
\t\t\t\tType:        f.Type.String(),
\t\t\t\tHasPointers: hasPtr(f.Type),
\t\t\t}})
\t\t}}
\t\tresults = append(results, si)
\t}}
{type_lines}
\tb, err := json.Marshal(results)
\tif err != nil {{
\t\tt.Fatal(err)
\t}}
\tfmt.Printf("LAYOUT_JSON:%s\\n", string(b))
}}
"""


def detect_pkg_name(pkg_dir: Path) -> str:
    """读取目标包目录中的 Go 声明识别包名，优先非测试文件，缺省时退回目录名。"""
    for g in sorted(pkg_dir.glob("*.go")):
        if g.name.endswith("_test.go"):
            continue
        m = re.search(r"(?m)^package\s+(\w+)", g.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return m.group(1)
    for g in sorted(pkg_dir.glob("*.go")):
        m = re.search(r"(?m)^package\s+(\w+)", g.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return m.group(1)
    return pkg_dir.name


def probe_types(
    project_root: Path,
    pkg_rel: str,
    type_names: List[str],
    go_bin: str = "go",
    tags: Optional[str] = None,
    keep_probe: bool = False,
    work_dir: Optional[Path] = None,
    preflight: Optional[Path] = None,
) -> Dict[str, Any]:
    """在目标包中写入临时探针并运行 `go test` 实测结构体布局，结束后自动清理探针文件。"""
    pkg_dir = (project_root / pkg_rel).resolve()
    if not pkg_dir.is_dir():
        raise ValueError(f"Package directory not found: {pkg_dir}")
    if not type_names:
        raise ValueError("No Go type names given (--types)")

    pkg_name = detect_pkg_name(pkg_dir)
    type_lines: List[str] = []
    for t in type_names:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", t):
            raise ValueError(f"Invalid Go type identifier: {t!r}")
        type_lines.append(f'\tdumpLayout("{t}", reflect.TypeOf({t}{{}}))')

    go_src = _PROBE_GO_TMPL.format(
        pkg_name=pkg_name,
        probe_func=PROBE_FUNC,
        type_count=len(type_names),
        type_lines="\n".join(type_lines),
    )

    probe_path = pkg_dir / PROBE_FILE
    if probe_path.exists():
        # 覆盖再删除会毁掉目标包里同名文件；残留探针由 cleanup 子命令负责删除。
        raise ValueError(f"Probe file already exists: {probe_path}; run cleanup first")
    try:
        probe_path.write_text(go_src, encoding="utf-8")
        cmd = [go_bin, "test", "-run", f"^{PROBE_FUNC}$", "-count=1", "-v"]
        if tags:
            cmd += ["-tags", tags]
        pkg_arg = "./" if pkg_rel in (".", "") else ("./" + pkg_rel.lstrip("./"))
        cmd.append(pkg_arg)

        if work_dir is not None:
            env, _ = build_project_go_env(work_dir, preflight=preflight, strip_goroot=True)
        else:
            env = dict(os.environ)
            env.pop("GOROOT", None)
            env["GOTOOLCHAIN"] = "local"
        try:
            proc = subprocess.run(
                cmd,
                cwd=project_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired as exc:
            captured = exc.output or exc.stdout or ""
            if isinstance(captured, bytes):
                captured = captured.decode("utf-8", errors="replace")
            infra = classify_go_infra_error(captured, timed_out=True)
            prefix = f"[{infra}] " if infra else ""
            raise RuntimeError(f"{prefix}go test layout probe timed out after 300s: {exc}") from exc
        m = re.search(r"(?m)^LAYOUT_JSON:(.+)$", proc.stdout)
        if proc.returncode != 0 or not m:
            infra = classify_go_infra_error(proc.stdout or "", timed_out=False)
            prefix = f"[{infra}] " if infra else ""
            raise RuntimeError(f"{prefix}go test layout probe failed (exit {proc.returncode}):\n{proc.stdout[-1500:]}")
        structs_list = json.loads(m.group(1))
        return {
            "schema_version": 1,
            "package": pkg_rel,
            "pkg_name": pkg_name,
            "structs": {s["name"]: s for s in structs_list},
        }
    finally:
        if not keep_probe and probe_path.exists():
            probe_path.unlink()


def format_defines(doc: Dict[str, Any], style: str) -> str:
    """将探针输出的布局 JSON 格式化为 C 头文件或 Plan 9 汇编 `#define` 偏移宏。"""
    lines = [f"// Auto-generated by go_layout_probe.py for package {doc['package']}"]
    for sname, sinfo in doc["structs"].items():
        prefix = re.sub(r"[^A-Za-z0-9]+", "_", sname).upper()
        lines.append(f"#define {prefix}_SIZE {sinfo['size']}")
        for f in sinfo["fields"]:
            fname = re.sub(r"[^A-Za-z0-9]+", "_", f["name"]).upper()
            ptr_note = " [GC_PTR]" if f["has_pointers"] else ""
            if style == "plan9":
                lines.append(f"#define {prefix}_{fname}_OFF {f['offset']} // {f['type']} ({f['size']}B){ptr_note}")
            else:
                lines.append(f"#define {prefix}_{fname}_OFF {f['offset']} /* {f['type']} ({f['size']}B){ptr_note} */")
    return "\n".join(lines) + "\n"


def cleanup_probes(project_root: Path, pkgs: Optional[List[str]] = None) -> List[str]:
    """清理异常中断或 `--keep-probe` 遗留在工作副本中的临时布局探针文件。"""
    roots = [project_root / p for p in pkgs] if pkgs else [project_root]
    removed: List[str] = []
    for root in roots:
        if not root.is_dir():
            raise ValueError(f"Package directory not found: {root}")
        for path in sorted(root.rglob(PROBE_FILE)):
            if any(part in _CLEANUP_SKIP_DIRS for part in path.relative_to(project_root).parts):
                continue
            path.unlink()
            removed.append(path.relative_to(project_root).as_posix())
    return removed


def main() -> int:
    """命令行入口：解析参数并执行 `inspect` 或 `cleanup` 子命令。"""
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    ins = sub.add_parser("inspect", help="Inspect struct layouts via reflect.TypeOf")
    ins.add_argument("--project-root", required=True, type=Path)
    ins.add_argument("--pkg", required=True, help="Relative package path inside project-root (use '.' for root)")
    ins.add_argument("--types", required=True, help="Comma-separated Go struct type names")
    ins.add_argument("--go", dest="go_bin", default="go")
    ins.add_argument("--tags", help="Optional Go build tags")
    ins.add_argument("--format", choices=["json", "header", "plan9"], default="json")
    ins.add_argument("--out", type=Path)
    ins.add_argument("--keep-probe", action="store_true")
    ins.add_argument("--work-dir", type=Path, help="Migration work dir for unified Go proxy/cache environment")
    ins.add_argument("--preflight", type=Path, help="Optional preflight.json for Go module proxy/cache environment")

    cl = sub.add_parser("cleanup", help="Remove leftover layout probe test files")
    cl.add_argument("--project-root", required=True, type=Path)
    cl.add_argument("--pkg", action="append", default=[], help="Relative package path (repeatable); default: whole tree")

    args = ap.parse_args()
    try:
        if args.cmd == "cleanup":
            removed = cleanup_probes(args.project_root.resolve(), args.pkg or None)
            print(json.dumps({"removed": removed}, ensure_ascii=False, indent=2))
            return 0
        type_names = [t.strip() for t in args.types.split(",") if t.strip()]
        doc = probe_types(
            project_root=args.project_root.resolve(),
            pkg_rel=args.pkg,
            type_names=type_names,
            go_bin=args.go_bin,
            tags=args.tags,
            keep_probe=args.keep_probe,
            work_dir=args.work_dir,
            preflight=args.preflight,
        )
        output = json.dumps(doc, ensure_ascii=False, indent=2) + "\n" if args.format == "json" else format_defines(doc, args.format)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(output, encoding="utf-8")
        else:
            sys.stdout.write(output)
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        sys.stderr.write(f"go_layout_probe: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
