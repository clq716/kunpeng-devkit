#!/usr/bin/env python3
"""Plan and install missing baseline/route tools for Fortran migration."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
ROUTE_TOOLS_DEFAULT = SKILL_DIR / "environment-prepare" / "assets" / "route-tools.json"
TOOL_SOURCES_DEFAULT = SKILL_DIR / "environment-prepare" / "assets" / "tool-sources.json"
MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _detect_pkg_mgr() -> Optional[str]:
    for mgr in ("dnf", "yum", "apt-get"):
        if shutil.which(mgr):
            return mgr
    return None


def _plan_missing(preflight: Dict[str, Any], route_tools: Dict[str, Any]) -> List[Dict[str, str]]:
    host_tools = ((preflight.get("host") or {}).get("tools")) or {}
    involved = ((preflight.get("routing") or {}).get("involved_routes")) or ["baseline"]
    needed: List[str] = list((route_tools.get("baseline") or {}).get("tools") or [])
    routes = route_tools.get("routes") or {}
    for rname in involved:
        rdef = routes.get(rname) or {}
        for t in rdef.get("tools") or []:
            if t not in needed:
                needed.append(t)

    actions: List[Dict[str, str]] = []
    for tool in needed:
        if not host_tools.get(tool):
            actions.append({"tool": tool, "reason": f"missing_for_routes:{','.join(involved)}"})
    return actions


def _install_pkg(pkg_mgr: str, pkg: str, no_sudo: bool) -> Dict[str, Any]:
    if pkg_mgr in ("dnf", "yum"):
        cmd = [pkg_mgr, "install", "-y", pkg]
    elif pkg_mgr == "apt-get":
        cmd = ["apt-get", "install", "-y", pkg]
    else:
        return {"status": "failed", "error": f"Unsupported package manager: {pkg_mgr}"}

    if os.geteuid() != 0:
        if no_sudo or not shutil.which("sudo"):
            return {"status": "manual_required", "cmd": " ".join(["sudo", *cmd]), "error": "Root privileges required"}
        cmd = ["sudo", "-n", *cmd]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode == 0:
            return {"status": "installed", "cmd": " ".join(cmd)}
        return {"status": "failed", "cmd": " ".join(cmd), "error": (proc.stderr or proc.stdout)[-400:]}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "failed", "cmd": " ".join(cmd), "error": str(exc)}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True, help="Task work directory")
    parser.add_argument("--dry-run", action="store_true", help="Report plan without installing packages")
    parser.add_argument("--no-sudo", action="store_true", help="Do not invoke sudo; emit manual commands")
    parser.add_argument("--only", default="", help="Comma-separated tool subset to install")
    parser.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help="Override manifest.json path")
    args = parser.parse_args(argv)

    preflight_path = args.work_dir / "reports" / "preflight.json"
    if not preflight_path.is_file():
        print(json.dumps({"status": "error", "error": f"Missing preflight.json: {preflight_path}"}, ensure_ascii=False), file=sys.stderr)
        return 2

    preflight = _load_json(preflight_path)
    route_tools = _load_json(ROUTE_TOOLS_DEFAULT)
    tool_sources = _load_json(TOOL_SOURCES_DEFAULT)
    actions = _plan_missing(preflight, route_tools)
    if args.only:
        allow = {x.strip() for x in args.only.split(",") if x.strip()}
        actions = [a for a in actions if a["tool"] in allow]

    pkg_mgr = _detect_pkg_mgr()
    results: List[Dict[str, Any]] = []
    failed = 0
    for act in actions:
        tool = act["tool"]
        spec = (tool_sources.get("tools") or {}).get(tool) or {}
        method = spec.get("method", "manual")
        if args.dry_run:
            results.append({"tool": tool, "status": "planned", "method": method, "reason": act["reason"]})
            continue
        if method == "package" and pkg_mgr:
            pkg = (spec.get("packages") or {}).get(pkg_mgr) or spec.get("default_package") or tool
            res = _install_pkg(pkg_mgr, pkg, args.no_sudo)
            if res["status"] != "installed":
                failed += 1
            results.append({"tool": tool, "method": method, "package": pkg, **res})
        else:
            failed += 1
            results.append({
                "tool": tool,
                "status": "manual_required",
                "method": method,
                "note": spec.get("manual_note", "Install manually and register via tool_registry.py"),
            })

    report = {
        "schema_version": 1,
        "dry_run": args.dry_run,
        "package_manager": pkg_mgr,
        "actions": results,
        "failed_count": failed,
    }
    report_path = args.work_dir / "reports" / "tool_install_report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if (not args.dry_run and failed > 0) else 0


if __name__ == "__main__":
    sys.exit(main())
