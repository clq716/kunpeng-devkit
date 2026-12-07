#!/usr/bin/env python3
"""Shared lookup for the host tools that Ghidra decompilation and DevKit scans need.

`preflight_scan.py` (阶段 1 探测) and `amd64_ghidra_decompile.py` (阶段 4 反编译) must agree on
where JDK, Ghidra and DevKit live, otherwise 阶段 3 installs a tool that 阶段 4 cannot find.
Both import this module so the lookup order is defined once.

Read-only, stdlib only, Python 3.9+.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

# Directories scanned for unpacked tool directories, in order.
SCAN_ROOTS = (Path("/opt/kunpeng-migration"), Path("/opt"))
# JDK layouts seen on Kunpeng hosts: machine-level prefix, /opt, and distro packages.
JDK_SCAN_ROOTS = (*SCAN_ROOTS, Path("/usr/lib/jvm"))
DEVKIT_FIXED_PATHS = (
    "/opt/kunpeng-migration/devkit/devkit",
    "/opt/kunpeng-migration/bin/devkit",
)

GHIDRA_MIN_JAVA_MAJOR = 17
_MAX_JAVA_PROBES = 16

INSTALL_HINT = (
    "Install OpenJDK 17+ or 21+ and Ghidra, then register `java` and `ghidra_headless` in "
    "/opt/kunpeng-migration/manifest.json (or set JAVA_HOME / GHIDRA_INSTALL_DIR). "
    "See environment-prepare/references/ghidra-tiancheng-install.md."
)


def load_manifest(path: Path = MANIFEST_DEFAULT) -> Dict[str, Any]:
    """Return the machine-level registry, or `{}` when it is missing or unreadable."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _pick_exe(candidates: List[str]) -> Optional[str]:
    """First usable candidate: absolute paths must be executable, bare names go through PATH."""
    for cand in candidates:
        if not cand:
            continue
        if "/" in cand:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def _java_exe(value: str) -> str:
    """Accept either a JDK home or a `java` executable."""
    p = Path(value)
    return str(p / "bin" / "java") if p.is_dir() else value


def _ghidra_exe(value: str) -> str:
    """Accept either a Ghidra home or an `analyzeHeadless` executable."""
    p = Path(value)
    return str(p / "support" / "analyzeHeadless") if p.is_dir() else value


def java_candidates(manifest: Dict[str, Any], explicit: Optional[str] = None) -> List[str]:
    """Ordered JDK candidates: explicit > registry > JAVA_HOME > known directories > PATH."""
    cands: List[str] = []
    if explicit:
        cands.append(_java_exe(explicit))
    val = manifest.get("java")
    if isinstance(val, str) and val:
        cands.append(_java_exe(val))
    if os.environ.get("JAVA_HOME"):
        cands.append(_java_exe(os.environ["JAVA_HOME"]))
    for root in JDK_SCAN_ROOTS:
        if not root.is_dir():
            continue
        for child in sorted(root.glob("jdk*"), reverse=True):
            cands.append(str(child / "bin" / "java"))
        if root == Path("/usr/lib/jvm"):
            for child in sorted(root.glob("*"), reverse=True):
                cands.append(str(child / "bin" / "java"))
    cands.append("java")
    return cands


def probe_java(path: str) -> Optional[Dict[str, Any]]:
    """Run `java -version` and return `{"path", "version", "major"}`, or None when unusable."""
    try:
        proc = subprocess.run(
            [path, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout or ""
    ver_line = out.splitlines()[0].strip() if out.splitlines() else ""
    major: Optional[int] = None
    m = re.search(r'"(\d+)(?:\.(\d+))?', ver_line) or re.search(r"\b(\d+)(?:\.(\d+))?", ver_line)
    if m:
        first = int(m.group(1))
        major = int(m.group(2)) if (first == 1 and m.group(2)) else first
    return {"path": path, "version": ver_line, "major": major}


def discover_java(
    manifest: Optional[Dict[str, Any]] = None,
    explicit: Optional[str] = None,
    min_major: int = GHIDRA_MIN_JAVA_MAJOR,
) -> Optional[Dict[str, Any]]:
    """Probe every JDK candidate and keep the best one.

    A host often carries an old `java` first on PATH while a JDK 17/21 sits under
    `/opt/kunpeng-migration` or `/usr/lib/jvm`, so stopping at the first hit reports
    `java_version_lt_17` on a machine that does have a usable JDK.
    """
    manifest = manifest if manifest is not None else {}
    seen: set = set()
    probed: List[Dict[str, Any]] = []
    for cand in java_candidates(manifest, explicit):
        exe = _pick_exe([cand])
        if not exe:
            continue
        try:
            key = str(Path(exe).resolve())
        except OSError:
            key = exe
        if key in seen:
            continue
        seen.add(key)
        info = probe_java(exe)
        if info:
            probed.append(info)
        if len(probed) >= _MAX_JAVA_PROBES:
            break
    if not probed:
        return None

    def _major(info: Dict[str, Any]) -> int:
        return int(info.get("major") or 0)

    usable = [i for i in probed if _major(i) >= min_major]
    best = max(usable, key=_major) if usable else max(probed, key=_major)
    best = dict(best)
    best["supports_ghidra"] = bool(_major(best) >= min_major)
    best["probed"] = len(probed)
    return best


def ghidra_candidates(manifest: Dict[str, Any], explicit: Optional[str] = None) -> List[str]:
    """Ordered Ghidra candidates, including release archives unpacked one level deeper."""
    cands: List[str] = []
    if explicit:
        cands.append(_ghidra_exe(explicit))
    val = manifest.get("ghidra_headless")
    if isinstance(val, str) and val:
        cands.append(_ghidra_exe(val))
    if os.environ.get("GHIDRA_INSTALL_DIR"):
        cands.append(_ghidra_exe(os.environ["GHIDRA_INSTALL_DIR"]))
    for root in SCAN_ROOTS:
        if not root.is_dir():
            continue
        for child in sorted(root.glob("ghidra*"), reverse=True):
            cands.append(str(child / "support" / "analyzeHeadless"))
            try:
                nested = sorted(child.glob("*"), reverse=True)
            except OSError:
                nested = []
            for sub in nested:
                if sub.is_dir():
                    cands.append(str(sub / "support" / "analyzeHeadless"))
    cands.append("analyzeHeadless")
    return cands


def discover_ghidra(
    manifest: Optional[Dict[str, Any]] = None,
    explicit: Optional[str] = None,
) -> Optional[str]:
    """Return the first usable `analyzeHeadless` path, or None."""
    manifest = manifest if manifest is not None else {}
    return _pick_exe(ghidra_candidates(manifest, explicit))


def discover_devkit(manifest: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Registry > machine-level fixed paths > PATH; DevKit is often unpacked, not installed."""
    manifest = manifest if manifest is not None else {}
    val = manifest.get("devkit")
    cands: List[str] = []
    if isinstance(val, str) and val:
        cands.append(str(Path(val) / "devkit") if Path(val).is_dir() else val)
    cands.extend(DEVKIT_FIXED_PATHS)
    cands.append("devkit")
    return _pick_exe(cands)


def discover_ghidra_env(
    manifest_path: Path = MANIFEST_DEFAULT,
    explicit_java: Optional[str] = None,
    explicit_ghidra: Optional[str] = None,
) -> Dict[str, Any]:
    """Readiness of the JDK + Ghidra pair, in the shape `amd64_ghidra_decompile.py` prints."""
    manifest = load_manifest(manifest_path)
    java_info = discover_java(manifest, explicit_java)
    ghidra_path = discover_ghidra(manifest, explicit_ghidra)

    missing: List[str] = []
    if not java_info:
        missing.append("java")
    elif not java_info.get("supports_ghidra"):
        missing.append("java_version_lt_17")
    if not ghidra_path:
        missing.append("ghidra_headless")

    return {
        "ready": not missing,
        "missing": missing,
        "java": java_info,
        "ghidra_headless": ghidra_path,
        "install_hint": INSTALL_HINT,
    }


def _main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Report JDK / Ghidra / DevKit discovery results as JSON")
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    ap.add_argument("--java", help="Explicit JDK home or java executable")
    ap.add_argument("--ghidra-headless", dest="ghidra", help="Explicit Ghidra home or analyzeHeadless")
    args = ap.parse_args(argv)

    manifest = load_manifest(args.manifest)
    env = discover_ghidra_env(args.manifest, args.java, args.ghidra)
    env["devkit"] = discover_devkit(manifest)
    print(json.dumps(env, ensure_ascii=False, indent=2))
    return 0 if env["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(_main())
