"""920B remote runner: sync the harness, run stages, pull results.

The remote side mirrors this harness next to a skill copy under
/home/clq716/Workspace/kunpeng-migration/. Real projects live alongside and
are consumed READ-ONLY (extraction/generation happen in throwaway WORK_DIRs
under /tmp — project sources are never written).
"""
import json
import subprocess
from pathlib import Path

from . import common

DEFAULT_HOST = "root@172.38.4.92"
DEFAULT_KEY = str(Path.home() / ".ssh" / "ahses-windows")
REMOTE_BASE = "/home/clq716/Workspace/kunpeng-migration"

PROJECTS_JSON = Path(__file__).resolve().parent / "projects.json"


def ssh(cmd, timeout=1800, host=None, key=None):
    host, key = host or DEFAULT_HOST, key or DEFAULT_KEY
    r = subprocess.run(["ssh", "-i", key, "-o", "ConnectTimeout=15", host, cmd],
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def rsync(src, dst, delete=False, timeout=600, host=None, key=None):
    host, key = host or DEFAULT_HOST, key or DEFAULT_KEY
    argv = ["rsync", "-az", "--exclude", "__pycache__"]
    if delete:
        argv.append("--delete")
    argv += ["-e", f"ssh -i {key}", str(src), f"{host}:{dst}"]
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def project_catalog(host=None, key=None):
    """List real projects on the remote (exclude migration outputs/backups)."""
    rc, out, _ = ssh(f"ls -1 {REMOTE_BASE}", host=host, key=key)
    if rc != 0:
        return []
    projects = []
    for name in out.split():
        if name.endswith("-arm-migration") or "-backup" in name:
            continue
        if "." in name or name.endswith(".md"):
            continue
        projects.append(name)
    return projects


def save_catalog(host=None, key=None):
    cat = {"base": REMOTE_BASE, "projects": project_catalog(host, key)}
    PROJECTS_JSON.write_text(json.dumps(cat, ensure_ascii=False, indent=1) + "\n",
                             encoding="utf-8")
    return cat
