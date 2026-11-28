#!/usr/bin/env python3
"""Orthogonal tiered Go verification gate and guard-page test generator (v7.2).

Replaces ad-hoc multi-tag `-race` loops and unused v6 spec renderers with three
deterministic commands:
  - `pkg`: Phase 4 minimal single-package orthogonal gate (non-race full pkg +
    `-short -race` pkg + negative-tag `-short` without `-race` + `.abi0` nm).
  - `repo`: Phase 5 once-per-migration full-repo orthogonal regression with
    memory-aware `-p` concurrency and optional Go 1.16 compat build.
  - `render-guard`: Zero-friction `PROT_NONE` guard-page test generator.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parent.parent
GUARD_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "guard_page_test.go.tmpl"
RECOGNIZED_NEG_TAGS = ("noasmtest", "noasm", "purego", "nounsafe")
VALID_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PLACEHOLDER_RE = re.compile(r"{{\s*([A-Z0-9_]+)\s*}}")


def normalize_pkg_spec(pkg: str) -> str:
    raw = (pkg or "").strip()
    if "..." in raw:
        raise ValueError(
            "Single-package gate `pkg` forbids ./... wildcard; pass a single package path like `.` or `pkg/sub`"
        )
    if raw in ("", ".", "./"):
        return "."
    cleaned = raw.lstrip("/")
    return cleaned if cleaned.startswith("./") else f"./{cleaned}"


def slugify(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    return s or "root"


def compute_safe_parallel(max_cap: int = 4) -> int:
    cpus = os.cpu_count() or 1
    mem_gb = 8
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        txt = meminfo.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"(?m)^(?:MemAvailable|MemTotal):\s+(\d+)\s+kB", txt)
        if m:
            mem_gb = max(1, int(m.group(1)) // (1024 * 1024))
    return max(1, min(max_cap, cpus, max(1, mem_gb // 2)))


def detect_negative_tags(preflight_path: Optional[Path], extra_tags: Optional[List[str]] = None) -> List[str]:
    ordered: List[str] = []
    seen = set()

    def add_tag(tag: str) -> None:
        t = tag.strip()
        if not t or t in seen:
            return
        if not VALID_TAG_RE.fullmatch(t):
            raise ValueError(f"Invalid build tag: {t!r}")
        seen.add(t)
        ordered.append(t)

    if preflight_path and preflight_path.is_file():
        doc = json.loads(preflight_path.read_text(encoding="utf-8"))
        btags = doc.get("project", {}).get("build_tags", {})
        detected = btags.get("detected_negative_tags")
        if isinstance(detected, list) and detected:
            for t in detected:
                if isinstance(t, str) and t != "appengine":
                    add_tag(t)
        else:
            for group_key in ("negative_fallback_files", "missing_arm64_accel_files"):
                for item in btags.get(group_key, []):
                    blob = " ".join(item.get("tags") or [])
                    for nt in RECOGNIZED_NEG_TAGS:
                        if re.search(rf"\b{re.escape(nt)}\b", blob):
                            add_tag(nt)

    for t in extra_tags or []:
        add_tag(t)
    return ordered


def build_go_env(work_dir: Path, goos: str, goarch: str, strip_goroot: bool = False) -> Dict[str, str]:
    env = dict(os.environ)
    if strip_goroot:
        env.pop("GOROOT", None)
    env["GOOS"] = goos
    env["GOARCH"] = goarch
    gocache = work_dir / "build" / "gocache"
    gomodcache = work_dir / "build" / "gomodcache"
    gocache.mkdir(parents=True, exist_ok=True)
    env["GOCACHE"] = str(gocache)
    if "GOMODCACHE" not in env:
        gomodcache.mkdir(parents=True, exist_ok=True)
        env["GOMODCACHE"] = str(gomodcache)
    return env


def run_step(
    name: str,
    cmd: List[str],
    cwd: Path,
    env: Dict[str, str],
    timeout_sec: int,
) -> Dict[str, Any]:
    started = time.monotonic()
    timed_out = False
    with subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        try:
            out, _ = proc.communicate(timeout=timeout_sec)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, _ = proc.communicate()
            rc = -9
    elapsed = round(time.monotonic() - started, 3)
    return {
        "name": name,
        "cmd": cmd,
        "goos": env.get("GOOS", ""),
        "goarch": env.get("GOARCH", ""),
        "rc": rc,
        "elapsed_s": elapsed,
        "passed": (rc == 0) and not timed_out,
        "timed_out": timed_out,
        "output_tail": (out or "").strip()[-1500:],
    }


def _inspect_asm_headers(asm_path: Path) -> Tuple[bool, bool, List[str]]:
    txt = asm_path.read_text(encoding="utf-8", errors="ignore")
    head = "\n".join(txt.splitlines()[:25])
    c2p9 = "Code generated by c2plan9.py" in head
    has_go_build = bool(re.search(r"(?m)^//go:build\s+", head))
    has_legacy = bool(re.search(r"(?m)^//\s*\+build\s+", head))
    syms: List[str] = []
    for raw in re.findall(r"(?m)^\s*TEXT\s+([^\s(]+)", txt):
        clean = raw.split("·")[-1].strip()
        if clean and clean not in syms:
            syms.append(clean)
    return (has_go_build and has_legacy), c2p9, syms


def verify_asm_and_nm(
    go_bin: str,
    project_root: Path,
    work_dir: Path,
    pkg_spec: str,
    asm_file: Optional[Path],
    expect_symbols: List[str],
    timeout_sec: int,
) -> Dict[str, Any]:
    dual_tags_ok = False
    c2p9_generated = False
    symbols = list(expect_symbols)

    if asm_file:
        ap = asm_file if asm_file.is_absolute() else (project_root / asm_file)
        if not ap.is_file():
            return {
                "step": {
                    "name": "nm_abi0",
                    "cmd": [go_bin, "tool", "nm"],
                    "rc": 1,
                    "elapsed_s": 0.0,
                    "passed": False,
                    "timed_out": False,
                    "output_tail": f"Missing asm file: {ap}",
                },
                "abi0_verified": False,
                "dual_tags_ok": False,
                "c2plan9_generated": False,
            }
        dual_tags_ok, c2p9_generated, parsed_syms = _inspect_asm_headers(ap)
        if not symbols:
            symbols = parsed_syms

    env = build_go_env(work_dir, "linux", "arm64")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="nm-gate-", dir=work_dir / "build" if (work_dir / "build").is_dir() else None) as td:
        out_bin = Path(td) / "pkg.test"
        compile_step = run_step(
            "nm_compile_testbin",
            [go_bin, "test", "-c", "-o", str(out_bin), pkg_spec],
            project_root,
            env,
            timeout_sec,
        )
        if not compile_step["passed"]:
            return {
                "step": compile_step,
                "abi0_verified": False,
                "dual_tags_ok": dual_tags_ok,
                "c2plan9_generated": c2p9_generated,
            }

        target_obj: Optional[Path] = out_bin if out_bin.is_file() else None
        if target_obj is None:
            list_step = run_step(
                "nm_list_export",
                [go_bin, "list", "-export", "-f", "{{.Export}}", pkg_spec],
                project_root,
                env,
                timeout_sec,
            )
            exp = list_step["output_tail"].strip().splitlines()[-1] if list_step["output_tail"].strip() else ""
            if exp and Path(exp).is_file():
                target_obj = Path(exp)

        if target_obj is None:
            return {
                "step": {
                    "name": "nm_abi0",
                    "cmd": [go_bin, "tool", "nm"],
                    "rc": 1,
                    "elapsed_s": round(time.monotonic() - started, 3),
                    "passed": False,
                    "timed_out": False,
                    "output_tail": "Neither test binary nor package export archive was produced for nm inspection",
                },
                "abi0_verified": False,
                "dual_tags_ok": dual_tags_ok,
                "c2plan9_generated": c2p9_generated,
            }

        nm_step = run_step("nm_abi0", [go_bin, "tool", "nm", str(target_obj)], project_root, env, 60)
        if not nm_step["passed"]:
            return {
                "step": nm_step,
                "abi0_verified": False,
                "dual_tags_ok": dual_tags_ok,
                "c2plan9_generated": c2p9_generated,
            }

        # Read full nm stdout separately so large binaries aren't truncated at 1500 chars
        full_nm = subprocess.run(
            [go_bin, "tool", "nm", str(target_obj)],
            cwd=str(project_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        missing = [
            sym for sym in symbols
            if not re.search(rf"(?m)\s[Tt]\s+(?:[^\s]*[./·])?{re.escape(sym)}(?:\.abi0)?$", full_nm)
        ]
        passed = not missing
        nm_step["passed"] = passed
        if missing:
            nm_step["rc"] = 1
            nm_step["output_tail"] = f"Missing symbols in go tool nm: {missing}"
        return {
            "step": nm_step,
            "abi0_verified": passed,
            "dual_tags_ok": dual_tags_ok,
            "c2plan9_generated": c2p9_generated,
            "checked_symbols": symbols,
            "missing_symbols": missing,
        }


def build_pkg_plan(
    go_bin: str,
    pkg_spec: str,
    neg_tags: List[str],
    timeout_sec: int,
    short_test: bool = False,
) -> List[Dict[str, Any]]:
    plan: List[Dict[str, Any]] = [
        {"name": "arm64_build", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", pkg_spec], "timeout": timeout_sec},
        {"name": "arm64_vet", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", pkg_spec], "timeout": timeout_sec},
        {"name": "amd64_build", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "build", pkg_spec], "timeout": timeout_sec},
        {"name": "amd64_vet", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "vet", pkg_spec], "timeout": timeout_sec},
    ]
    test_cmd = [go_bin, "test"]
    if short_test:
        test_cmd.append("-short")
    test_cmd.extend(["-count=1", "-timeout", f"{timeout_sec}s", pkg_spec])
    plan.append({"name": "arm64_test", "goos": "linux", "goarch": "arm64", "cmd": test_cmd, "timeout": timeout_sec + 15})
    plan.append({
        "name": "arm64_test_short_race",
        "goos": "linux",
        "goarch": "arm64",
        "cmd": [go_bin, "test", "-short", "-race", "-count=1", "-timeout", f"{timeout_sec}s", pkg_spec],
        "timeout": timeout_sec + 15,
    })
    neg_to = min(90, timeout_sec)
    for tag in neg_tags:
        plan.extend([
            {"name": f"neg_{tag}_build", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "-tags", tag, pkg_spec], "timeout": neg_to},
            {"name": f"neg_{tag}_vet", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "-tags", tag, pkg_spec], "timeout": neg_to},
            # Hard orthogonal rule: negative fallback tags MUST NOT run with -race.
            {"name": f"neg_{tag}_test_short", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "test", "-short", "-count=1", "-timeout", f"{neg_to}s", "-tags", tag, pkg_spec], "timeout": neg_to + 15},
        ])
    return plan


def build_repo_plan(
    go_bin: str,
    neg_tags: List[str],
    parallel: int,
    timeout_sec: int,
    compat_go: Optional[str] = None,
) -> List[Dict[str, Any]]:
    race_to = min(600, timeout_sec)
    neg_to = min(300, timeout_sec)
    plan: List[Dict[str, Any]] = [
        {"name": "arm64_build_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "./..."], "timeout": 180},
        {"name": "arm64_vet_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "./..."], "timeout": 180},
        {"name": "amd64_build_all", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "build", "./..."], "timeout": 180},
        {"name": "amd64_vet_all", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "vet", "./..."], "timeout": 180},
        {
            "name": "arm64_test_full_norace",
            "goos": "linux",
            "goarch": "arm64",
            "cmd": [go_bin, "test", "-count=1", "-p", str(parallel), "-timeout", f"{timeout_sec}s", "./..."],
            "timeout": timeout_sec + 30,
        },
        {
            "name": "arm64_test_short_race",
            "goos": "linux",
            "goarch": "arm64",
            "cmd": [go_bin, "test", "-short", "-race", "-count=1", "-p", str(parallel), "-timeout", f"{race_to}s", "./..."],
            "timeout": race_to + 30,
        },
    ]
    for tag in neg_tags:
        plan.extend([
            {"name": f"neg_{tag}_build_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "-tags", tag, "./..."], "timeout": 180},
            {"name": f"neg_{tag}_vet_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "-tags", tag, "./..."], "timeout": 180},
            {
                "name": f"neg_{tag}_test_short_all",
                "goos": "linux",
                "goarch": "arm64",
                "cmd": [go_bin, "test", "-short", "-count=1", "-p", str(parallel), "-timeout", f"{neg_to}s", "-tags", tag, "./..."],
                "timeout": neg_to + 30,
            },
        ])
    if compat_go:
        plan.append({
            "name": "compat_go_build_all",
            "goos": "linux",
            "goarch": "arm64",
            "strip_goroot": True,
            "cmd": [compat_go, "build", "./..."],
            "timeout": 180,
        })
    return plan


def cmd_pkg(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    pkg_spec = normalize_pkg_spec(args.pkg)
    neg_tags = detect_negative_tags(args.preflight, args.neg_tag)
    plan = build_pkg_plan(args.go, pkg_spec, neg_tags, args.timeout_sec, short_test=args.short_test)

    out_path = args.out or (work_dir / "build" / "verify" / f"pkg_{slugify(pkg_spec)}_gate.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        receipt = {
            "schema_version": 1,
            "mode": "pkg",
            "dry_run": True,
            "pkg": pkg_spec,
            "neg_tags": neg_tags,
            "passed": True,
            "abi0_verified": False,
            "dual_tags_ok": False,
            "c2plan9_generated": False,
            "planned_steps": plan,
        }
        out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    started = time.monotonic()
    steps: List[Dict[str, Any]] = []
    all_ok = True
    for item in plan:
        env = build_go_env(work_dir, item["goos"], item["goarch"])
        res = run_step(item["name"], item["cmd"], project_root, env, item["timeout"])
        steps.append(res)
        if not res["passed"]:
            all_ok = False
            break

    abi0_verified = False
    dual_tags_ok = False
    c2p9_generated = False
    if all_ok and (args.asm_file or args.expect_symbol):
        nm_info = verify_asm_and_nm(
            args.go,
            project_root,
            work_dir,
            pkg_spec,
            args.asm_file,
            args.expect_symbol or [],
            args.timeout_sec,
        )
        steps.append(nm_info["step"])
        abi0_verified = bool(nm_info["abi0_verified"])
        dual_tags_ok = bool(nm_info["dual_tags_ok"])
        c2p9_generated = bool(nm_info["c2plan9_generated"])
        if not nm_info["step"]["passed"]:
            all_ok = False

    receipt = {
        "schema_version": 1,
        "mode": "pkg",
        "pkg": pkg_spec,
        "passed": all_ok,
        "total_elapsed_s": round(time.monotonic() - started, 3),
        "abi0_verified": abi0_verified,
        "dual_tags_ok": dual_tags_ok,
        "c2plan9_generated": c2p9_generated,
        "neg_tags": neg_tags,
        "receipt_path": str(out_path),
        "steps": steps,
    }
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def cmd_repo(args: argparse.Namespace) -> int:
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    neg_tags = detect_negative_tags(args.preflight, args.neg_tag)
    parallel = args.parallel if args.parallel and args.parallel > 0 else compute_safe_parallel()
    compat_go = str(args.compat_go) if args.compat_go else None
    plan = build_repo_plan(args.go, neg_tags, parallel, args.timeout_sec, compat_go=compat_go)

    out_path = args.out or (work_dir / "reports" / "repo_gate_receipt.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        receipt = {
            "schema_version": 1,
            "mode": "repo",
            "dry_run": True,
            "parallel": parallel,
            "neg_tags": neg_tags,
            "passed": True,
            "planned_steps": plan,
        }
        out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    started = time.monotonic()
    steps: List[Dict[str, Any]] = []
    all_ok = True
    for item in plan:
        env = build_go_env(
            work_dir,
            item["goos"],
            item["goarch"],
            strip_goroot=bool(item.get("strip_goroot")),
        )
        res = run_step(item["name"], item["cmd"], project_root, env, item["timeout"])
        steps.append(res)
        if not res["passed"]:
            all_ok = False
            break

    receipt = {
        "schema_version": 1,
        "mode": "repo",
        "parallel": parallel,
        "neg_tags": neg_tags,
        "passed": all_ok,
        "total_elapsed_s": round(time.monotonic() - started, 3),
        "receipt_path": str(out_path),
        "steps": steps,
    }
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def render_guard_source(package: str, test_name: str, call_guarded: str) -> str:
    if not GUARD_TEMPLATE.is_file():
        raise FileNotFoundError(f"Guard template not found: {GUARD_TEMPLATE}")
    raw = GUARD_TEMPLATE.read_text(encoding="utf-8")
    values = {
        "PACKAGE": package.strip(),
        "TEST_NAME": test_name.strip(),
        "CALL_GUARDED": call_guarded.strip(),
    }
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], raw)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered


def cmd_render_guard(args: argparse.Namespace) -> int:
    rendered = render_guard_source(args.package, args.test_name, args.call)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
        print(str(args.out))
    else:
        sys.stdout.write(rendered)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pkg = sub.add_parser("pkg", help="Phase 4 single-package orthogonal verification gate")
    p_pkg.add_argument("--project-root", required=True, type=Path)
    p_pkg.add_argument("--work-dir", required=True, type=Path)
    p_pkg.add_argument("--pkg", required=True, help="Relative single Go package path (no ./...)")
    p_pkg.add_argument("--preflight", type=Path, help="Optional preflight.json to auto-detect negative tags")
    p_pkg.add_argument("--neg-tag", action="append", default=[], help="Additional negative fallback tag (repeatable)")
    p_pkg.add_argument("--asm-file", type=Path, help="Generated *_arm64.s to inspect dual build tags & nm symbols")
    p_pkg.add_argument("--expect-symbol", action="append", default=[], help="Expected symbol in go tool nm (repeatable)")
    p_pkg.add_argument("--go", default="go")
    p_pkg.add_argument("--timeout-sec", type=int, default=180)
    p_pkg.add_argument("--short-test", action="store_true", help="Also pass -short on non-race package tests")
    p_pkg.add_argument("--out", type=Path, help="Receipt JSON output path")
    p_pkg.add_argument("--dry-run", action="store_true", help="Emit planned commands without running go")

    p_repo = sub.add_parser("repo", help="Phase 5 full-repo once-per-migration orthogonal regression gate")
    p_repo.add_argument("--project-root", required=True, type=Path)
    p_repo.add_argument("--work-dir", required=True, type=Path)
    p_repo.add_argument("--preflight", type=Path)
    p_repo.add_argument("--neg-tag", action="append", default=[])
    p_repo.add_argument("--go", default="go")
    p_repo.add_argument("--compat-go", type=Path, help="Optional older Go binary (e.g. go1.16.15) to verify compat build")
    p_repo.add_argument("--parallel", type=int, help="Override memory-safe go test -p concurrency")
    p_repo.add_argument("--timeout-sec", type=int, default=900)
    p_repo.add_argument("--out", type=Path, help="Receipt JSON output path")
    p_repo.add_argument("--dry-run", action="store_true")

    p_guard = sub.add_parser("render-guard", help="Render PROT_NONE trailing guard-page Go test from asset template")
    p_guard.add_argument("--package", required=True)
    p_guard.add_argument("--test-name", required=True)
    p_guard.add_argument("--call", required=True, help="Go expression(s) using `guarded` slice, e.g. `_ = SumU64(guarded)`")
    p_guard.add_argument("--out", type=Path)

    args = ap.parse_args()
    try:
        handlers = {"pkg": cmd_pkg, "repo": cmd_repo, "render-guard": cmd_render_guard}
        return int(handlers[args.cmd](args) or 0)
    except (ValueError, OSError, KeyError) as exc:
        sys.stderr.write(f"go_verify_gate: ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
