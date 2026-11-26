"""Read and write the environment tool manifest.

`env_preflight.py --fix` discovers tool paths and writes them here.
Skill scripts call `resolve()` to locate tools: manifest first,
`shutil.which()` fallback. No system-wide search when the manifest exists.

Search order:
  1. --manifest CLI argument (if the caller provides one)
  2. $WORK_DIR/env_manifest.json
  3. ~/.cache/kunpeng-migration/env_manifest.json
"""

import json
import os
import shutil
from pathlib import Path

MANIFEST_NAME = "env_manifest.json"
GLOBAL_DIR = Path.home() / ".cache" / "kunpeng-migration"


def candidate_paths(work_dir=None):
    """Return manifest paths from most to least specific."""
    out = []
    if work_dir:
        out.append(Path(work_dir) / MANIFEST_NAME)
    out.append(GLOBAL_DIR / MANIFEST_NAME)
    return out


def find_manifest(work_dir=None):
    """Return the first existing manifest path, or None."""
    for p in candidate_paths(work_dir):
        if p.is_file():
            return p
    return None


def load(work_dir=None):
    """Load the manifest, or {} if not found / not valid JSON."""
    p = find_manifest(work_dir)
    if p is None:
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save(tools, work_dir=None):
    """Write tool paths. Returns the manifest path.

    tools: dict[str, str] — manifest key → absolute path.
    """
    if work_dir:
        d = Path(work_dir)
    else:
        d = GLOBAL_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / MANIFEST_NAME
    doc = {"schema_version": 1, **tools}
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def resolve(name, work_dir=None):
    """Locate a tool: manifest first, shutil.which() fallback.

    Returns the absolute path as a string, or None if not found.
    """
    manifest = load(work_dir)
    path = manifest.get(name)
    if path and Path(path).is_file() and os.access(path, os.X_OK):
        return path
    return shutil.which(name)


def resolve_or_none(name, work_dir=None):
    """Like resolve() but returns None for missing tools (no which fallback).

    Use this when the caller needs to distinguish "manifest says here"
    from "found on PATH".
    """
    manifest = load(work_dir)
    path = manifest.get(name)
    if path and Path(path).is_file() and os.access(path, os.X_OK):
        return path
    return None
