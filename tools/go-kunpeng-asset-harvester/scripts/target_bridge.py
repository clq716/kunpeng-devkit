#!/usr/bin/env python3
"""Bridge to go-kunpeng-migration and its built-in plan9-analysis analyzer.

Asset registry, c2plan9 and upstream_c_sniff are reused from go-kunpeng-migration;
plan9-cfg extraction runs through the Skill's built-in scripts/plan9-analysis public CLI
(`prepare` / `analyze`), located via the Skill's script_common.plan9_analyzer_root().

Python 3.9+ stdlib only. Non-interactive, JSON stdout, diagnostic errors.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True


def harvester_root() -> Path:
    return Path(__file__).resolve().parent.parent


def repo_root_from(start: Optional[Path] = None) -> Path:
    cur = (start or harvester_root()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / "migration" / "source-migration" / "go-kunpeng-migration").is_dir():
            return candidate
    return harvester_root().parent.parent


def resolve_target_skill(target_skill: Optional[str | Path] = None) -> Path:
    """Resolve go-kunpeng-migration root and validate required assets and scripts."""
    if target_skill:
        base = Path(target_skill).expanduser().resolve()
    else:
        env_val = os.environ.get("KP_TARGET_SKILL", "").strip()
        if env_val:
            base = Path(env_val).expanduser().resolve()
        else:
            base = repo_root_from() / "migration" / "source-migration" / "go-kunpeng-migration"

    required = [
        base / "scripts" / "script_common.py",
        base / "scripts" / "plan9_match.py",
        base / "scripts" / "asset_registry.py",
        base / "scripts" / "c2plan9.py",
        base / "scripts" / "plan9-analysis" / "plan9_analyzer.py",
        base / "assets" / "plan9-analysis",
        base / "assets" / "plan9-arm64" / "atoms",
        base / "assets" / "plan9-arm64" / "operators",
        base / "assets" / "plan9-arm64" / "optimizations",
    ]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        raise FileNotFoundError(
            f"Invalid --target-skill ({base}); missing required paths: {', '.join(missing)}"
        )
    return base


def analyzer_home(target_skill: Path) -> Path:
    """Resolve the Skill's built-in plan9-analysis root via script_common.

    Raises FileNotFoundError with a diagnostic message when the analyzer is
    absent. No silent fallback.
    """
    script_common = load_python_module(
        "_kp_target_script_common",
        target_scripts_dir(target_skill) / "script_common.py",
    )
    return script_common.plan9_analyzer_root()


def analyzer_cli(target_skill: Path) -> Path:
    return analyzer_home(target_skill) / "plan9_analyzer.py"


def graph_cli(target_skill: Path) -> Path:
    """ARM64-only repositories need the graph entry point without AMD64 analysis."""
    common = load_python_module("_kp_target_script_common", target_scripts_dir(target_skill) / "script_common.py")
    common.ensure_plan9_analyzer()
    from plan9_api import run

    return Path(run.__file__)


def target_assets_dir(target_skill: Path) -> Path:
    return target_skill / "assets" / "plan9-arm64"


def target_scripts_dir(target_skill: Path) -> Path:
    return target_skill / "scripts"


def default_provenance_dir(target_skill: Path) -> Path:
    root = repo_root_from(target_skill)
    return root / "doc" / "source-migration" / "go-kunpeng-migration"


def find_go_binary(explicit: Optional[str] = None) -> Optional[str]:
    candidates: List[str] = []
    if explicit:
        candidates.append(explicit)
    env_go = os.environ.get("KP_GO_BIN", "").strip()
    if env_go:
        candidates.append(env_go)
    home_go = Path.home() / ".local" / "bin" / "go"
    if home_go.is_file():
        candidates.append(str(home_go))
    which_go = shutil.which("go")
    if which_go:
        candidates.append(which_go)
    for cand in ("/usr/local/go/bin/go", "/usr/bin/go"):
        if Path(cand).is_file():
            candidates.append(cand)
    for c in candidates:
        p = Path(c)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def find_clang_binary(explicit: Optional[str] = None) -> Optional[str]:
    if explicit and Path(explicit).is_file():
        return str(Path(explicit).resolve())
    for name in ("clang", "clang-21", "clang-20", "clang-19", "clang-18"):
        found = shutil.which(name)
        if found:
            return found
    return None


def find_objdump_binary(explicit: Optional[str] = None) -> Optional[str]:
    if explicit and Path(explicit).is_file():
        return str(Path(explicit).resolve())
    for name in ("llvm-objdump", "objdump", "aarch64-linux-gnu-objdump"):
        found = shutil.which(name)
        if found:
            return found
    return None


def load_python_module(module_name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load module {module_name} from {file_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def import_asset_registry(target_skill: Path) -> Any:
    return load_python_module(
        "_kp_target_asset_registry",
        target_scripts_dir(target_skill) / "asset_registry.py",
    )


def import_upstream_c_sniff(target_skill: Path) -> Optional[Any]:
    path = target_scripts_dir(target_skill) / "upstream_c_sniff.py"
    if not path.is_file():
        return None
    try:
        return load_python_module("_kp_target_upstream_c_sniff", path)
    except Exception:
        return None


def ensure_plan9_extractor(
    target_skill: Path,
    work_dir: Path,
    project_root: Path,
    go_bin: Optional[str] = None,
) -> Tuple[Optional[Path], Dict[str, Any]]:
    """Build or reuse the plan9-cfg extractor through the analyzer's public prepare subcommand."""
    cli = analyzer_cli(target_skill)
    go_exe = find_go_binary(go_bin)
    if not go_exe:
        return None, {"status": "unavailable", "message": "go toolchain not found"}
    prep_work = (work_dir / "plan9_analyzer_build").resolve()
    prep_work.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-B",
        str(cli),
        "prepare",
        "--project-root",
        str(project_root.resolve()),
        "--work-dir",
        str(prep_work),
        "--build-go",
        go_exe,
        "--goproxy",
        "off",
        "--gosumdb",
        "off",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    raw = proc.stdout.strip()
    try:
        info = json.loads(raw) if raw else {}
    except ValueError:
        info = {"status": "error", "stdout": raw[-500:], "stderr": proc.stderr[-500:]}
    if proc.returncode == 0 and info.get("binary"):
        return Path(info["binary"]), info
    return None, info


def run_asset_validate(
    target_skill: Path,
    assets_dir: Optional[Path] = None,
    strict: bool = True,
) -> Dict[str, Any]:
    reg_script = target_scripts_dir(target_skill) / "asset_registry.py"
    cmd = [sys.executable, "-B", str(reg_script)]
    if assets_dir:
        cmd.extend(["--assets-dir", str(assets_dir.resolve())])
    cmd.append("validate")
    if strict:
        cmd.append("--strict")
    cmd.append("--json")
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        payload = {
            "ok": False,
            "errors": [f"validate returned non-JSON (rc={proc.returncode}): {proc.stderr.strip()}"],
            "stats": {},
        }
    payload["returncode"] = proc.returncode
    return payload


def run_c2plan9(
    target_skill: Path,
    src_path: Path,
    out_path: Path,
    go_sig: str,
    march: str = "armv8-a",
    include_dirs: Optional[List[Path]] = None,
    no_vectorize: bool = False,
    go_bin: Optional[str] = None,
    clang_bin: Optional[str] = None,
    objdump_bin: Optional[str] = None,
    emit_go_decl: Optional[Path] = None,
    package_name: Optional[str] = None,
    timeout: int = 180,
) -> Dict[str, Any]:
    c2p_script = target_scripts_dir(target_skill) / "c2plan9.py"
    cmd = [
        sys.executable,
        "-B",
        str(c2p_script),
        "--input",
        str(src_path.resolve()),
        "--output",
        str(out_path.resolve()),
        "--go-sig",
        go_sig,
        "--march",
        march,
    ]
    for inc in include_dirs or []:
        cmd.extend(["-I", str(inc.resolve())])
    if no_vectorize:
        cmd.append("--no-vectorize")
    go_exe = find_go_binary(go_bin)
    if go_exe:
        cmd.extend(["--go", go_exe])
    clang_exe = find_clang_binary(clang_bin)
    if clang_exe:
        cmd.extend(["--clang", clang_exe])
    obj_exe = find_objdump_binary(objdump_bin)
    if obj_exe:
        cmd.extend(["--objdump", obj_exe])
    if emit_go_decl:
        cmd.extend(["--emit-go-decl", str(emit_go_decl.resolve())])
    if package_name:
        cmd.extend(["--package", package_name])

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    try:
        info = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except ValueError:
        info = {"raw_stdout": proc.stdout[-500:]}
    info["ok"] = proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0
    if go_exe and info.get("ok") and not info.get("go_asm_verified"):
        info["ok"] = False
        info["error"] = "go_asm_verified is not true"
    if proc.returncode != 0:
        info["returncode"] = proc.returncode
        info["stderr"] = proc.stderr[-800:]
    return info


def check_environment(target_skill: Optional[str | Path] = None) -> Dict[str, Any]:
    target = resolve_target_skill(target_skill)
    analyzer = analyzer_home(target)
    go_exe = find_go_binary()
    clang_exe = find_clang_binary()
    obj_exe = find_objdump_binary()
    val = run_asset_validate(target, strict=True)
    return {
        "ok": bool(val.get("ok") and go_exe and clang_exe),
        "target_skill": str(target),
        "analyzer_home": str(analyzer),
        "analyzer_cli": str(analyzer / "plan9_analyzer.py"),
        "assets_dir": str(target_assets_dir(target)),
        "provenance_dir": str(default_provenance_dir(target)),
        "tools": {
            "go": go_exe,
            "clang": clang_exe,
            "objdump": obj_exe,
        },
        "target_validation": val,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect and bridge go-kunpeng-migration tools.")
    parser.add_argument("--target-skill", type=Path, help="Path to go-kunpeng-migration root")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="Check target skill, registry strict validation, and host toolchain")
    args = parser.parse_args()

    try:
        if args.cmd == "check":
            res = check_environment(args.target_skill)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res["ok"] else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
