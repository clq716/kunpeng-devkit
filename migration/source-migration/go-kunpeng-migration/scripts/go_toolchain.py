#!/usr/bin/env python3
"""Resolve the Go launcher used to build the helper modules (`plan9-cfg`).

阶段 1 installs Go into `/opt/kunpeng-migration/tools/` and registers it in `manifest.json`, but 阶段 4
used to take whatever `go` happened to be first on `PATH`. On a host whose `PATH` Go is older than
the helper module's `go.mod` requirement, the build failed even though a suitable Go was
registered. This module looks at the registry and `preflight.json` before falling back to `PATH`.

Read-only, stdlib only, Python 3.9+.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

_SEMVER_RE = re.compile(r"(?:go)?(\d+)\.(\d+)(?:\.(\d+))?")


class GoToolchainError(RuntimeError):
    """Raised when no usable Go launcher can be resolved."""


def parse_semver(text: str) -> Optional[Tuple[int, int, int]]:
    """Parse `go1.23.12`, `1.23` or a `go version` line into `(major, minor, patch)`."""
    m = _SEMVER_RE.search(text or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _min_version_tuple(min_version: Optional[str]) -> Optional[Tuple[int, int, int]]:
    if not min_version:
        return None
    parsed = parse_semver(min_version)
    if parsed is None:
        raise GoToolchainError(f"cannot parse minimum Go version: {min_version!r}")
    return parsed


def _go_exe(value: str) -> str:
    """Accept either a Go root or its `bin/go`."""
    p = Path(value)
    return str(p / "bin" / "go") if p.is_dir() else value


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def probe_go_version(exe: str, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Return the `go version` first line, or None when the launcher is unusable."""
    try:
        proc = subprocess.run(
            [exe, "version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = (proc.stdout or "").splitlines()
    return lines[0].strip() if lines else ""


def _candidates(
    explicit: Optional[str],
    manifest: Dict[str, Any],
    preflight: Dict[str, Any],
    path: Optional[str],
) -> List[Tuple[str, str]]:
    cands: List[Tuple[str, str]] = []
    if explicit:
        cands.append((_go_exe(explicit), "explicit"))
    for key in ("go_cpg", "go"):
        val = manifest.get(key)
        if isinstance(val, str) and val:
            cands.append((_go_exe(val), f"manifest:{key}"))
    extra = manifest.get("go_extra")
    if isinstance(extra, list):
        for val in extra:
            if isinstance(val, str) and val:
                cands.append((_go_exe(val), "manifest:go_extra"))
    elif isinstance(extra, str) and extra:
        cands.append((_go_exe(extra), "manifest:go_extra"))

    tools = (preflight.get("host") or {}).get("tools") or {}
    go_cpg = tools.get("go_cpg")
    if isinstance(go_cpg, str) and go_cpg:
        cands.append((_go_exe(go_cpg), "preflight:go_cpg"))
    for inst in tools.get("go_installations") or []:
        if isinstance(inst, dict) and inst.get("path"):
            cands.append((_go_exe(str(inst["path"])), "preflight:go_installations"))

    on_path = shutil.which("go", path=path) if path is not None else shutil.which("go")
    if on_path:
        cands.append((on_path, "PATH"))
    return cands


def resolve_go(
    explicit: Optional[str] = None,
    min_version: Optional[str] = None,
    work_dir: Optional[Path] = None,
    manifest_path: Path = MANIFEST_DEFAULT,
    preflight_path: Optional[Path] = None,
    path: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Return `{"path", "version", "source", "rejected"}` for the first Go that satisfies `min_version`.

    Lookup order: explicit argument, registry `go_cpg`/`go`/`go_extra`, `preflight.json`
    `host.tools.go_cpg` and `go_installations`, then `go` on `path` (defaults to the process PATH).
    Raises `GoToolchainError` when nothing usable is found.
    """
    required = _min_version_tuple(min_version)
    manifest = _load_json(manifest_path)
    if preflight_path is None and work_dir is not None:
        preflight_path = Path(work_dir) / "reports" / "preflight.json"
    preflight = _load_json(preflight_path) if preflight_path else {}

    # 显式给出的路径必须可用：静默换成登记表或 PATH 里的另一个 Go 会让提取器用上意料之外的工具链。
    if explicit and "/" in explicit and not (os.path.isfile(explicit) and os.access(explicit, os.X_OK)):
        raise GoToolchainError(
            f"--build-go 指向的 Go 不可执行: {explicit}。"
            "显式路径不做回退；请修正路径，或不传 --build-go 让脚本按登记表与 preflight.json 查找。"
        )

    seen: set = set()
    rejected: List[str] = []
    for raw, source in _candidates(explicit, manifest, preflight, path):
        exe = raw
        if "/" not in exe:
            found = shutil.which(exe, path=path) if path is not None else shutil.which(exe)
            if not found:
                continue
            exe = found
        if not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
            rejected.append(f"{source}: {exe} (not executable)")
            continue
        try:
            key = str(Path(exe).resolve())
        except OSError:
            key = exe
        if key in seen:
            continue
        seen.add(key)

        version = probe_go_version(exe, env=env)
        if version is None:
            rejected.append(f"{source}: {exe} (`go version` failed)")
            continue
        found_ver = parse_semver(version)
        if required is not None and (found_ver is None or found_ver < required):
            rejected.append(f"{source}: {exe} ({version or 'unknown version'} < {min_version})")
            continue
        return {"path": exe, "version": version, "source": source, "rejected": rejected}

    detail = "; ".join(rejected) if rejected else "no candidate found"
    need = f" >= {min_version}" if min_version else ""
    raise GoToolchainError(
        f"no usable Go launcher{need}: {detail}. Register one with "
        "`tool_registry.py register --key go_cpg --path <go root>` or pass --build-go."
    )


def _main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Resolve the Go launcher used to build helper modules")
    ap.add_argument("--build-go", dest="explicit", help="Explicit Go root or bin/go")
    ap.add_argument("--min-version", help="Minimum Go version, e.g. go1.23.0")
    ap.add_argument("--work-dir", type=Path, help="Task work dir; reads reports/preflight.json")
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    ap.add_argument("--preflight", type=Path, help="Explicit preflight.json path")
    args = ap.parse_args(argv)

    try:
        res = resolve_go(
            explicit=args.explicit,
            min_version=args.min_version,
            work_dir=args.work_dir,
            manifest_path=args.manifest,
            preflight_path=args.preflight,
        )
    except GoToolchainError as exc:
        print(json.dumps({"status": "tool_missing", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps({"status": "ok", **res}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
