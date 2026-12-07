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
import platform
import re
import shutil
import struct
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

# Directories scanned for unpacked tool directories, in order.
SCAN_ROOTS = (Path("/opt/kunpeng-migration"), Path("/opt"))
# JDK layouts seen on Kunpeng hosts: machine-level prefix, /opt, and distro packages.
JDK_SCAN_ROOTS = (*SCAN_ROOTS, Path("/usr/lib/jvm"))
DEVKIT_FIXED_PATHS = (
    "/opt/kunpeng-migration/devkit/devkit",
    "/opt/kunpeng-migration/bin/devkit",
)

# Used only when `Ghidra/application.properties` cannot be read; 11.4 requires 21, 12.2 requires 25.
DEFAULT_GHIDRA_MIN_JAVA_MAJOR = 21
_MAX_JAVA_PROBES = 16

# ELF e_machine values of the decompiler binaries Ghidra ships.
_ELF_MACHINES = {0x3E: "x86_64", 0xB7: "aarch64", 0x28: "arm", 0x03: "x86"}

INSTALL_HINT = (
    "Install the JDK version this Ghidra release requires (read `application.java.min` from "
    "`<ghidra>/Ghidra/application.properties`) plus Ghidra, then register `java` and "
    "`ghidra_headless` in /opt/kunpeng-migration/manifest.json (or set JAVA_HOME / "
    "GHIDRA_INSTALL_DIR). Public Ghidra releases ship no linux_arm_64 decompiler, so on aarch64 "
    "the decompiler needs x86_64 emulation (qemu-x86_64 + binfmt_misc). "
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
    min_major: int = DEFAULT_GHIDRA_MIN_JAVA_MAJOR,
) -> Optional[Dict[str, Any]]:
    """Probe every JDK candidate and keep the best one.

    A host often carries an old `java` first on PATH while a newer JDK sits under
    `/opt/kunpeng-migration` or `/usr/lib/jvm`, so stopping at the first hit reports an
    unusable JDK on a machine that does have one.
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


def ghidra_root(headless: str) -> Optional[Path]:
    """Ghidra home from an `analyzeHeadless` path (`<root>/support/analyzeHeadless`)."""
    p = Path(headless)
    for parent in p.parents:
        if (parent / "Ghidra" / "application.properties").is_file():
            return parent
    return None


def ghidra_release_info(headless: Optional[str]) -> Dict[str, Any]:
    """`application.version` and `application.java.min` from the installed Ghidra release.

    The minimum JDK moves between releases (11.4 needs 21, 12.2 needs 25), so it is read from
    the package instead of being hardcoded.
    """
    info: Dict[str, Any] = {
        "root": None,
        "version": "",
        "java_min_major": DEFAULT_GHIDRA_MIN_JAVA_MAJOR,
        "java_min_source": "default",
    }
    if not headless:
        return info
    root = ghidra_root(headless)
    if root is None:
        return info
    info["root"] = str(root)
    props = root / "Ghidra" / "application.properties"
    try:
        text = props.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return info
    m_ver = re.search(r"(?m)^application\.version=(.+)$", text)
    if m_ver:
        info["version"] = m_ver.group(1).strip()
    m_java = re.search(r"(?m)^application\.java\.min=(\d+)", text)
    if m_java:
        info["java_min_major"] = int(m_java.group(1))
        info["java_min_source"] = "application.properties"
    return info


def _binary_arch(path: Path) -> Optional[str]:
    """`x86_64` / `aarch64` from an ELF header, `macho` / `pe` for the other formats."""
    try:
        with path.open("rb") as fh:
            head = fh.read(20)
    except OSError:
        return None
    if head[:4] == b"\x7fELF" and len(head) >= 20:
        (machine,) = struct.unpack("<H", head[18:20])
        return _ELF_MACHINES.get(machine, f"elf_machine_0x{machine:x}")
    if head[:4] in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
        return "macho"
    if head[:2] == b"MZ":
        return "pe"
    return None


def _normalize_host_arch(machine: str) -> str:
    m = (machine or "").lower()
    if m in ("amd64", "x86_64", "x64"):
        return "x86_64"
    if m in ("arm64", "aarch64"):
        return "aarch64"
    return m


def _host_os_family() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "mac"
    if sys.platform.startswith("win"):
        return "win"
    return sys.platform


def _platform_family(dir_name: str) -> str:
    """`linux_x86_64` -> `linux`, `mac_arm_64` -> `mac`, `win_x86_64` -> `win`."""
    return (dir_name or "").split("_", 1)[0].lower()


def _binfmt_x86_64_registered() -> bool:
    """Whether binfmt_misc can run x86_64 ELF binaries transparently on this host."""
    base = Path("/proc/sys/fs/binfmt_misc")
    if not base.is_dir():
        return False
    for name in ("qemu-x86_64", "qemu-x86_64-static"):
        entry = base / name
        try:
            if entry.is_file() and "enabled" in entry.read_text(encoding="utf-8", errors="ignore"):
                return True
        except OSError:
            continue
    return False


def decompiler_status(headless: Optional[str]) -> Dict[str, Any]:
    """Whether Ghidra's native `decompile` process can run on this host.

    `analyzeHeadless` is Java and runs anywhere, but decompilation itself is done by the native
    binary under `Ghidra/Features/Decompiler/os/<platform>/`. Public releases ship no
    `linux_arm_64` build, so on aarch64 the only options are x86_64 emulation
    (qemu-x86_64 plus binfmt_misc) or no Ghidra decompilation at all. A macOS arm64 binary is
    not a substitute on Linux, so both the OS family and the CPU arch have to match.
    """
    host_arch = _normalize_host_arch(platform.machine())
    host_os = _host_os_family()
    out: Dict[str, Any] = {
        "status": "unknown",
        "host_arch": host_arch,
        "host_os": host_os,
        "available": [],
        "native_path": None,
        "qemu_x86_64": shutil.which("qemu-x86_64"),
        "binfmt_x86_64": _binfmt_x86_64_registered(),
    }
    if not headless:
        out["status"] = "missing"
        return out
    root = ghidra_root(headless)
    if root is None:
        out["status"] = "unknown"
        return out
    os_dir = root / "Ghidra" / "Features" / "Decompiler" / "os"
    found: List[Dict[str, str]] = []
    if os_dir.is_dir():
        for child in sorted(os_dir.iterdir()):
            for name in ("decompile", "decompile.exe"):
                cand = child / name
                if cand.is_file():
                    arch = _binary_arch(cand)
                    found.append({
                        "platform": child.name,
                        "os": _platform_family(child.name),
                        "path": str(cand),
                        "arch": arch or "unknown",
                    })
    out["available"] = found
    if not found:
        out["status"] = "missing"
        return out
    native = [f for f in found if f["arch"] == host_arch and f["os"] == host_os]
    if native:
        out["status"] = "native"
        out["native_path"] = native[0]["path"]
        return out
    out["status"] = "foreign"
    x86_linux = [f for f in found if f["arch"] == "x86_64" and f["os"] == "linux"]
    if host_os == "linux" and host_arch == "aarch64" and x86_linux:
        out["emulation_path"] = x86_linux[0]["path"]
        if out["qemu_x86_64"] and out["binfmt_x86_64"]:
            out["status"] = "emulated"
            out["emulation"] = (
                "qemu-x86_64 + binfmt_misc registered; the x86_64 decompile binary runs "
                "transparently, expect slower decompilation"
            )
        elif out["qemu_x86_64"]:
            out["emulation"] = (
                "qemu-x86_64 present but binfmt_misc has no qemu-x86_64 entry; register it or "
                "run the decompile step on an x86_64 host before relying on Ghidra"
            )
        else:
            out["emulation"] = (
                "no qemu-x86_64 on this host; the x86_64 decompile binary cannot execute, "
                "run the decompile step on an x86_64 host or skip Ghidra"
            )
    return out


def discover_ghidra_env(
    manifest_path: Path = MANIFEST_DEFAULT,
    explicit_java: Optional[str] = None,
    explicit_ghidra: Optional[str] = None,
) -> Dict[str, Any]:
    """Readiness of JDK + Ghidra + the native decompiler, as `amd64_ghidra_decompile.py` prints it."""
    manifest = load_manifest(manifest_path)
    ghidra_path = discover_ghidra(manifest, explicit_ghidra)
    release = ghidra_release_info(ghidra_path)
    java_info = discover_java(manifest, explicit_java, min_major=int(release["java_min_major"]))
    decomp = decompiler_status(ghidra_path)

    missing: List[str] = []
    if not java_info:
        missing.append("java")
    elif not java_info.get("supports_ghidra"):
        missing.append(f"java_version_lt_{release['java_min_major']}")
    if not ghidra_path:
        missing.append("ghidra_headless")
    elif decomp["status"] not in ("native", "emulated"):
        missing.append(f"decompiler_{decomp['status']}")

    return {
        "ready": not missing,
        "missing": missing,
        "java": java_info,
        "java_min_major": release["java_min_major"],
        "java_min_source": release["java_min_source"],
        "ghidra_headless": ghidra_path,
        "ghidra_root": release["root"],
        "ghidra_version": release["version"],
        "decompiler": decomp,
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
