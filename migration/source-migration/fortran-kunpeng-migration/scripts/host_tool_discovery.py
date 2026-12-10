#!/usr/bin/env python3
"""Read-only host discovery for Fortran compilers, MPI, math libraries, and OS/CPU metadata."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")
SKILL_ROOT = Path(__file__).resolve().parent.parent

FIXED_CANDIDATES: Dict[str, List[str]] = {
    "gfortran": ["gfortran", "/usr/bin/gfortran", "/usr/local/bin/gfortran"],
    "bisheng_flang": ["flang", "/opt/bisheng/bin/flang", "/opt/kunpeng-migration/tools/bisheng/bin/flang"],
    "gcc": ["gcc", "/usr/bin/gcc"],
    "clang": ["clang", "/usr/bin/clang"],
    "cmake": ["cmake", "/usr/bin/cmake"],
    "make": ["make", "/usr/bin/make"],
    "fpm": ["fpm", "/usr/local/bin/fpm"],
    "mpif90": ["mpif90", "/usr/bin/mpif90"],
    "mpirun": ["mpirun", "/usr/bin/mpirun"],
    "ai_migration": [
        "ai-migration",
        "/opt/kunpeng-migration/tools/ai-migration/ai-migration",
        "/opt/kunpeng-migration/tools/DevKit-AI-Migration-Tool-Linux-Kunpeng/ai-migration",
    ],
    "dos2unix": ["dos2unix", "/usr/bin/dos2unix"],
    "iconv": ["iconv", "/usr/bin/iconv"],
    "file": ["file", "/usr/bin/file"],
    "readelf": ["readelf", "/usr/bin/readelf"],
}

KML_DIR_CANDIDATES = [
    "/usr/local/kml/lib",
    "/opt/kml/lib",
    "/opt/kunpeng-migration/tools/kml/lib",
]


def load_manifest(path: Path = MANIFEST_DEFAULT) -> Dict[str, Any]:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _pick_exe(candidates: List[str]) -> Optional[str]:
    for cand in candidates:
        if not cand:
            continue
        if "/" in cand:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return str(Path(cand).resolve())
        else:
            found = shutil.which(cand)
            if found:
                return str(Path(found).resolve())
    return None


def _run_version(exe: Optional[str], flag: str = "--version") -> Optional[str]:
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, flag], capture_output=True, text=True, timeout=15)
        out = (proc.stdout or proc.stderr or "").strip()
        return out.splitlines()[0][:200] if out else None
    except (OSError, subprocess.SubprocessError):
        return None


def _detect_os_release() -> Dict[str, str]:
    info: Dict[str, str] = {"system": platform.system(), "machine": platform.machine()}
    os_rel = Path("/etc/os-release")
    if os_rel.is_file():
        for line in os_rel.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                if k in ("ID", "VERSION_ID", "PRETTY_NAME"):
                    info[k.lower()] = v.strip().strip('"')
    return info


def _detect_kml(manifest: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cands = []
    if isinstance(manifest.get("kml_dir"), str):
        cands.append(manifest["kml_dir"])
    env_kml = os.environ.get("KML_LIB_DIR", "").strip()
    if env_kml:
        cands.append(env_kml)
    cands.extend(KML_DIR_CANDIDATES)
    for c in cands:
        p = Path(c)
        if not p.is_dir():
            continue
        libs = sorted(x.name for x in p.rglob("libk*.so") if x.is_file())
        if libs:
            return {"dir": str(p), "libraries": libs[:30]}
    return None


def _detect_cpp_skill() -> Optional[str]:
    cand = SKILL_ROOT.parent / "cpp-kunpeng-migration" / "SKILL.md"
    if cand.is_file():
        return str(cand.parent.resolve())
    return None


def discover_host(manifest_path: Path = MANIFEST_DEFAULT) -> Dict[str, Any]:
    manifest = load_manifest(manifest_path)
    tools: Dict[str, Any] = {}
    versions: Dict[str, Optional[str]] = {}
    for key, defaults in FIXED_CANDIDATES.items():
        cands = []
        if isinstance(manifest.get(key), str):
            cands.append(manifest[key])
        cands.extend(defaults)
        exe = _pick_exe(cands)
        tools[key] = exe
        if key in ("gfortran", "bisheng_flang", "gcc", "clang", "cmake", "make", "mpif90"):
            versions[key] = _run_version(exe)
    cpp_skill = _detect_cpp_skill()
    tools["cpp_migration_skill"] = cpp_skill
    return {
        "os": _detect_os_release(),
        "is_arm64": platform.machine().lower() in ("aarch64", "arm64"),
        "tools": tools,
        "versions": versions,
        "kml": _detect_kml(manifest),
        "cpp_migration_skill": cpp_skill,
        "manifest_path": str(manifest_path),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help="Override manifest.json path")
    args = parser.parse_args(argv)
    print(json.dumps(discover_host(args.manifest), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
