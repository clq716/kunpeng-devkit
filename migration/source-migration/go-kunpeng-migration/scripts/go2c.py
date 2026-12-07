#!/usr/bin/env python3
"""Offline driver for the Go-subset -> freestanding C99 classifier and generator (go2c).

Builds and caches the stdlib-only `go2c` binary inside `<work-dir>/build/go2c/`,
classifies pure-Go fallbacks into `eligible | needs-wrapper | fallback-to-asm`,
optionally probes Go struct layouts via `go_layout_probe.py`, emits Tier 0
freestanding C into `<work-dir>/build/csrc/`, and optionally verifies via `asm2arm_build.py`.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
GO2C_SRC_DIR = SCRIPT_DIR / "go2c"
GO2C_SRC_FILES = ("go.mod", "main.go", "classify.go", "emit.go")
# scripts/go2c/go.mod requires go 1.21; an older PATH `go` cannot build the helper.
MIN_GO_VERSION = "go1.21.0"

try:
    from go_toolchain import GoToolchainError, resolve_go
except ImportError:
    GoToolchainError = None
    resolve_go = None


class Go2CError(RuntimeError):
    pass


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "kernel"


def _build_env(build_dir: Path, tmp_dir: Path) -> Dict[str, str]:
    cache = build_dir / "cache"
    for sub in ("gopath", "modules", "build"):
        (cache / sub).mkdir(parents=True, exist_ok=True)
    sandbox_tmp = tmp_dir / "tmp"
    sandbox_cfg = tmp_dir / "cfg"
    sandbox_tmp.mkdir(parents=True, exist_ok=True)
    sandbox_cfg.mkdir(parents=True, exist_ok=True)

    env = {k: v for k, v in os.environ.items() if not k.startswith("GO")}
    env.update(
        TMPDIR=str(sandbox_tmp),
        XDG_CONFIG_HOME=str(sandbox_cfg),
        LC_ALL="C",
        CGO_ENABLED="0",
        GOENV="off",
        GOFLAGS="",
        GOWORK="off",
        GOTMPDIR=str(sandbox_tmp),
        GOTOOLCHAIN="local",
        GOPATH=str(cache / "gopath"),
        GOMODCACHE=str(cache / "modules"),
        GOCACHE=str(cache / "build"),
        GOPROXY="off",
        GOSUMDB="off",
        GOVCS="*:off",
        GOAUTH="off",
    )
    return env


def _resolve_go_exe(build_go: str, work_dir: Path) -> Tuple[str, str]:
    """Explicit `--go`/`--build-go` first, then registry / preflight.json, then PATH.

    阶段 3 登记的 `go_cpg` 应当被阶段 4 用上；只取 PATH 上的 `go` 时，旧版本会让 go2c 自身构建失败。
    """
    explicit = build_go if build_go and build_go != "go" else None
    if resolve_go is not None:
        try:
            resolved = resolve_go(
                explicit=explicit,
                min_version=MIN_GO_VERSION,
                work_dir=work_dir,
            )
        except GoToolchainError as exc:
            raise Go2CError(str(exc)) from exc
        return resolved["path"], resolved["source"]
    go_exe = shutil.which(build_go) or build_go
    return go_exe, "PATH"


def ensure_prepared(work_dir: Path, build_go: str = "go", force: bool = False) -> Dict[str, Any]:
    work = work_dir.resolve()
    build_dir = work / "build" / "go2c"
    build_dir.mkdir(parents=True, exist_ok=True)
    binary = build_dir / "go2c"
    if binary.is_symlink():
        raise Go2CError(f"go2c binary path must not be a symlink: {binary}")

    src_mtime = max((GO2C_SRC_DIR / f).stat().st_mtime for f in GO2C_SRC_FILES if (GO2C_SRC_DIR / f).exists())
    if not force and binary.is_file() and os.access(binary, os.X_OK):
        if binary.stat().st_mtime >= src_mtime:
            return {"status": "available", "binary": str(binary), "cached": True}

    go_exe, go_source = _resolve_go_exe(build_go, work)
    if not os.access(go_exe, os.X_OK):
        raise Go2CError(f"Go executable not found or not executable: {build_go}")

    with tempfile.TemporaryDirectory(prefix="go2c-build-", dir=build_dir) as td:
        tmp_dir = Path(td)
        env = _build_env(build_dir, tmp_dir)
        staged = tmp_dir / "go2c.tmp"
        proc = subprocess.run(
            [go_exe, "build", "-o", str(staged), "."],
            cwd=GO2C_SRC_DIR,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[-1500:]
            raise Go2CError(f"go build go2c failed (exit {proc.returncode}): {detail}")
        os.replace(staged, binary)

    return {
        "status": "available",
        "binary": str(binary),
        "cached": False,
        "go_launcher": go_exe,
        "go_source": go_source,
    }


def _extract_hints_from_briefs(briefs_path: Path, func_name: str, pkg_rel: str) -> Optional[Dict[str, Any]]:
    try:
        doc = json.loads(briefs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    briefs = doc.get("briefs") or []
    clean = func_name.lstrip("·").lower()
    norm_pkg = pkg_rel.strip("./")
    for b in briefs:
        sym = str(b.get("symbol", "")).lstrip("·").lower()
        gname = str((b.get("go_host") or {}).get("name", "")).lower()
        bfile = str(b.get("file", ""))
        if norm_pkg and norm_pkg != "." and not bfile.startswith(norm_pkg + "/"):
            continue
        if sym == clean or gname == clean:
            fp = b.get("fingerprints") or {}
            sig = str((b.get("go_host") or {}).get("signature", ""))
            return {
                "hints": {
                    "kernel_kind": b.get("kernel_kind", ""),
                    "variant_role": b.get("variant_role", ""),
                    "isa_tags": fp.get("isa_tags") or [],
                    "gc_pointer_writes": len(b.get("gc_pointer_writes") or []),
                    "instruction_count": fp.get("instruction_count", 0),
                    "natural_loop_count": fp.get("natural_loop_count", 0),
                },
                "target_sig": sig,
            }
    return None


def _run_go2c(
    binary: str,
    mode: str,
    project_root: Path,
    pkg_rel: str,
    func_name: str,
    target_sig: Optional[str] = None,
    asm_hints: Optional[str] = None,
    slice_mode: str = "ptr-len",
    layout_json: Optional[Path] = None,
    out_c: Optional[Path] = None,
) -> Dict[str, Any]:
    cmd: List[str] = [
        binary,
        "-mode", mode,
        "-project-root", str(project_root),
        "-pkg", pkg_rel,
        "-func", func_name,
        "-slice-mode", slice_mode,
    ]
    if target_sig:
        cmd.extend(["-target-sig", target_sig])
    if asm_hints:
        cmd.extend(["-asm-hints", asm_hints])
    if layout_json:
        cmd.extend(["-layout-json", str(layout_json)])
    if out_c:
        cmd.extend(["-out-c", str(out_c)])

    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
    )
    if not proc.stdout.strip():
        raise Go2CError(f"go2c returned empty output (rc={proc.returncode}): {proc.stderr.strip()}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise Go2CError(f"go2c returned invalid JSON: {exc}\n{proc.stdout[:500]}") from exc
    if proc.returncode != 0:
        raise Go2CError(data.get("error") or proc.stderr.strip() or f"go2c exited {proc.returncode}")
    return data


def _resolve_hints_and_sig(args: argparse.Namespace) -> tuple[Optional[str], Optional[str]]:
    hints_arg = args.asm_hints
    target_sig = getattr(args, "target_sig", None)
    if getattr(args, "briefs", None):
        extracted = _extract_hints_from_briefs(args.briefs, args.func, args.pkg)
        if extracted:
            if not hints_arg:
                hints_arg = json.dumps(extracted["hints"], ensure_ascii=False)
            if not target_sig and extracted.get("target_sig"):
                target_sig = extracted["target_sig"]
    return hints_arg, target_sig


def _write_json_out(doc: Dict[str, Any], out_json: Optional[Path]) -> None:
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if out_json:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(text, encoding="utf-8")
    sys.stdout.write(text)


def cmd_prepare(args: argparse.Namespace) -> int:
    res = ensure_prepared(args.work_dir, build_go=args.go_bin, force=args.force)
    _write_json_out(res, args.out_json)
    return 0


def cmd_classify(args: argparse.Namespace) -> int:
    prep = ensure_prepared(args.work_dir, build_go=args.go_bin)
    hints_arg, target_sig = _resolve_hints_and_sig(args)
    res = _run_go2c(
        binary=prep["binary"],
        mode="classify",
        project_root=args.project_root.resolve(),
        pkg_rel=args.pkg,
        func_name=args.func,
        target_sig=target_sig,
        asm_hints=hints_arg,
        slice_mode=args.slice_mode,
        layout_json=args.layout_json,
    )
    _write_json_out(res, args.out_json)
    return 0


def cmd_emit(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    prep = ensure_prepared(work_dir, build_go=args.go_bin)
    hints_arg, target_sig = _resolve_hints_and_sig(args)

    cls = _run_go2c(
        binary=prep["binary"],
        mode="classify",
        project_root=project_root,
        pkg_rel=args.pkg,
        func_name=args.func,
        target_sig=target_sig,
        asm_hints=hints_arg,
        slice_mode=args.slice_mode,
        layout_json=args.layout_json,
    )

    if cls.get("verdict") != "eligible":
        cls["emitted"] = False
        _write_json_out(cls, args.out_json)
        sys.stderr.write(
            f"go2c: {args.func} is not eligible (verdict={cls.get('verdict')}, "
            f"recommended_route={cls.get('recommended_route')})\n"
        )
        return 2

    layout_path = args.layout_json
    ref_structs = cls.get("referenced_structs") or []
    if ref_structs and not layout_path:
        if not args.auto_probe:
            raise Go2CError(
                f"Target references Go struct(s) {ref_structs}; pass --layout-json or --auto-probe"
            )
        probe_out = work_dir / "build" / "csrc" / f"{_slug(args.pkg)}_{_slug(args.func)}_layout.json"
        probe_out.parent.mkdir(parents=True, exist_ok=True)
        probe_cmd = [
            sys.executable, "-B", str(SCRIPT_DIR / "go_layout_probe.py"),
            "inspect",
            "--project-root", str(project_root),
            "--pkg", args.pkg,
            "--types", ",".join(ref_structs),
            "--go", args.go_bin,
            "--format", "json",
            "--out", str(probe_out),
        ]
        p_proc = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        if p_proc.returncode != 0:
            raise Go2CError(f"go_layout_probe failed: {(p_proc.stderr or p_proc.stdout).strip()}")
        layout_path = probe_out

    out_c = args.out_c
    if not out_c:
        out_c = work_dir / "build" / "csrc" / f"{_slug(args.pkg)}_{_slug(args.func)}_go2c_scalar.c"
    out_c = out_c.resolve()
    if out_c.is_relative_to(project_root):
        raise Go2CError(f"--out-c must stay outside project_root (use $WORK_DIR/build/csrc/): {out_c}")

    emitted = _run_go2c(
        binary=prep["binary"],
        mode="emit",
        project_root=project_root,
        pkg_rel=args.pkg,
        func_name=args.func,
        target_sig=target_sig,
        asm_hints=hints_arg,
        slice_mode=args.slice_mode,
        layout_json=layout_path,
        out_c=out_c,
    )
    emitted["emitted"] = True
    go_sig = emitted.get("go_signature") or target_sig or ""
    c_func = emitted.get("c_function") or ""
    emitted["go_sig"] = go_sig
    emitted["c_func"] = c_func
    if c_func and go_sig:
        pkg_name = emitted.get("package") or "pkg"
        emitted["asm2arm_cmd_template"] = (
            'python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" build '
            '--work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" '
            f'--mode SL --tier <scalar|neon|sve> --input {out_c} '
            f'--c-func {c_func} --go-sig "{go_sig}" --package {pkg_name} '
            f'--out-s "$PROJECT_ROOT/$PKG_REL/{c_func}_arm64.s" '
            f'--out-go "$PROJECT_ROOT/$PKG_REL/{c_func}_subr_arm64.go" --go "$PROJECT_GO"'
        )
    if layout_path:
        emitted["layout_json"] = str(layout_path)

    if args.verify_asm2arm:
        asm_s = work_dir / "build" / "csrc" / f"{_slug(args.pkg)}_{_slug(args.func)}_go2c_verify_arm64.s"
        asm_go = work_dir / "build" / "csrc" / f"{_slug(args.pkg)}_{_slug(args.func)}_go2c_verify_arm64.go"

        env_cmd = [sys.executable, "-B", str(SCRIPT_DIR / "asm2arm_build.py"), "check-env", "--work-dir", str(work_dir)]
        if args.custom_clang:
            env_cmd.extend(["--custom-clang", args.custom_clang])
        if args.asm2arm_tool:
            env_cmd.extend(["--asm2arm-tool", args.asm2arm_tool])
        if args.link_ld:
            env_cmd.extend(["--link-ld", args.link_ld])
        env_proc = subprocess.run(env_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
        try:
            tc_info = json.loads(env_proc.stdout) if env_proc.returncode == 0 else {}
        except ValueError:
            tc_info = {}

        if tc_info.get("ready"):
            bld_cmd = [
                sys.executable, "-B", str(SCRIPT_DIR / "asm2arm_build.py"),
                "build", "--work-dir", str(work_dir),
                "--mode", "SL", "--tier", "scalar",
                "--input", str(out_c),
                "--c-func", emitted["c_function"],
                "--go-sig", go_sig,
                "--package", emitted.get("package") or "pkg",
                "--out-s", str(asm_s),
                "--out-go", str(asm_go),
                "--go", args.go_bin,
            ]
            if args.preflight:
                bld_cmd.extend(["--preflight", str(args.preflight)])
            if args.vl:
                bld_cmd.extend(["--vl", str(args.vl)])
            if args.custom_clang:
                bld_cmd.extend(["--custom-clang", args.custom_clang])
            if args.asm2arm_tool:
                bld_cmd.extend(["--asm2arm-tool", args.asm2arm_tool])
            if args.link_ld:
                bld_cmd.extend(["--link-ld", args.link_ld])
            b_proc = subprocess.run(bld_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
            if b_proc.returncode != 0:
                emitted["asm2arm_verify"] = {
                    "passed": False,
                    "mode": "asm2arm_tool",
                    "error": (b_proc.stderr or b_proc.stdout).strip()[-1500:],
                }
                _write_json_out(emitted, args.out_json)
                sys.stderr.write(f"go2c: asm2arm verification failed:\n{emitted['asm2arm_verify']['error']}\n")
                return 1
            try:
                b_sum = json.loads(b_proc.stdout)
            except ValueError:
                b_sum = {}
            emitted["asm2arm_verify"] = {
                "passed": True,
                "mode": "asm2arm_tool",
                "asm2arm_ready": True,
                "output_s": str(asm_s),
                "output_go": str(asm_go),
                "word_count": b_sum.get("word_count"),
                "go_asm_verified": b_sum.get("go_asm_verified"),
                "stack_usage": b_sum.get("stack_usage", []),
                "warnings": b_sum.get("warnings", []),
            }
        else:
            if args.require_asm2arm:
                emitted["asm2arm_verify"] = {
                    "passed": False,
                    "mode": "asm2arm_tool",
                    "asm2arm_ready": False,
                    "missing": tc_info.get("missing", ["custom_llvm_clang", "asm2arm_tool", "link_ld"]),
                }
                _write_json_out(emitted, args.out_json)
                sys.stderr.write("go2c: --require-asm2arm specified, but Custom LLVM19 / asm2arm_tool is not ready\n")
                return 2
            # Syntax-check fallback with host Clang when Custom LLVM19 + asm2arm_tool is not yet built
            syn_clang = args.clang or (tc_info.get("custom_clang") or shutil.which("clang"))
            if not syn_clang:
                raise Go2CError("Neither asm2arm_tool toolchain nor host clang is available for C syntax verification")
            s_cmd = [
                syn_clang, "--target=aarch64-linux-gnu", "-ffreestanding", "-fsyntax-only",
                "-Werror=implicit-function-declaration", str(out_c),
            ]
            s_proc = subprocess.run(s_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
            if s_proc.returncode != 0:
                emitted["asm2arm_verify"] = {"passed": False, "mode": "syntax-only", "error": s_proc.stdout.strip()[-1500:]}
                _write_json_out(emitted, args.out_json)
                sys.stderr.write(f"go2c: C syntax verification failed:\n{s_proc.stdout}\n")
                return 1
            emitted["asm2arm_verify"] = {
                "passed": True,
                "mode": "syntax-only",
                "asm2arm_ready": False,
                "clang": syn_clang,
                "missing": tc_info.get("missing", []),
            }

    _write_json_out(emitted, args.out_json)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="Compile and cache the go2c binary offline")
    p_prep.add_argument("--work-dir", required=True, type=Path)
    p_prep.add_argument("--build-go", dest="go_bin", default="go")
    p_prep.add_argument("--force", action="store_true")
    p_prep.add_argument("--out-json", type=Path)

    for name in ("classify", "emit"):
        sp = sub.add_parser(
            name,
            help=("Classify Go function eligibility for go2c" if name == "classify" else "Emit freestanding Tier 0 C99 from pure Go"),
        )
        sp.add_argument("--project-root", required=True, type=Path)
        sp.add_argument("--work-dir", required=True, type=Path)
        sp.add_argument("--pkg", default=".", help="Relative package path inside project-root")
        sp.add_argument("--func", required=True, help="Target Go function name (comma-separated allowed in classify)")
        sp.add_argument("--target-sig", help="Optional Go assembly host signature")
        sp.add_argument("--briefs", type=Path, help="Optional *_briefs.json to pull asm hints automatically")
        sp.add_argument("--asm-hints", help="Optional JSON file or inline JSON with asm fingerprints")
        sp.add_argument("--slice-mode", choices=["ptr-len", "ptr-len-cap"], default="ptr-len")
        sp.add_argument("--layout-json", type=Path, help="Optional go_layout_probe.py JSON output")
        sp.add_argument("--go", dest="go_bin", default="go")
        sp.add_argument("--out-json", type=Path)
        if name == "emit":
            sp.add_argument("--out-c", type=Path, help="Output C path (default: $WORK_DIR/build/csrc/<slug>_go2c_scalar.c)")
            sp.add_argument("--auto-probe", action="store_true", help="Auto-run go_layout_probe.py if structs are referenced")
            sp.add_argument("--verify-asm2arm", action="store_true", help="Verify emitted C via asm2arm_build.py --mode SL --tier scalar (or clang -fsyntax-only if toolchain missing)")
            sp.add_argument("--require-asm2arm", action="store_true", help="Fail with exit 2 if Custom LLVM19 / asm2arm_tool is missing during --verify-asm2arm")
            sp.add_argument("--preflight", type=Path, help="Optional preflight.json path for asm2arm_build.py")
            sp.add_argument("--vl", type=int, help="Optional SVE VL in bytes for asm2arm_build.py")
            sp.add_argument("--clang", help="Optional clang executable path for syntax verification")
            sp.add_argument("--custom-clang", help="Optional Custom LLVM19 clang path for --verify-asm2arm")
            sp.add_argument("--asm2arm-tool", help="Optional asm2arm_tool path for --verify-asm2arm")
            sp.add_argument("--link-ld", help="Optional link.ld path for --verify-asm2arm")

    args = ap.parse_args()
    try:
        if args.cmd == "prepare":
            return cmd_prepare(args)
        if args.cmd == "classify":
            return cmd_classify(args)
        return cmd_emit(args)
    except (Go2CError, OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"go2c: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
