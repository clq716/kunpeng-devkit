#!/usr/bin/env python3
"""Local-directory-only batch queue manager with resume and failure isolation.

Does NOT clone or fetch remote Git URLs. Accepts local repo directories,
parent roots containing multiple repos, or local path lists (TXT/JSON/CSV).
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Optional, Set

sys.dont_write_bytecode = True

VALID_STATUSES = (
    "pending",
    "scanned",
    "distilled",
    "verified",
    "staged",
    "merged",
    "skipped",
    "failed",
)

IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "vendor",
    "node_modules",
    "testdata",
    "__pycache__",
    ".idea",
    ".vscode",
}

URL_PREFIXES = ("http://", "https://", "git@", "ssh://", "git://")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def manifest_path(work_dir: Path) -> Path:
    return work_dir.resolve() / "batch_manifest.json"


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _reject_remote_url(raw: str) -> None:
    low = raw.strip().lower()
    for pfx in URL_PREFIXES:
        if low.startswith(pfx):
            raise ValueError(
                f"Remote Git URL is not supported ({raw}); pass local pre-downloaded directories only."
            )


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-").lower()
    return s or "repo"


def _read_go_module(repo_dir: Path) -> str:
    gomod = repo_dir / "go.mod"
    if not gomod.is_file():
        return ""
    try:
        for line in gomod.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"^\s*module\s+(\S+)", line)
            if m:
                return m.group(1).strip('"')
    except OSError:
        return ""
    return ""


def _read_local_git_rev(repo_dir: Path) -> str:
    if not (repo_dir / ".git").exists():
        return ""
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--short=12", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _quick_repo_stats(repo_dir: Path) -> Dict[str, Any]:
    go_count = 0
    s_count = 0
    amd64_s = 0
    arm64_s = 0
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and not d.startswith(".")]
        for fn in files:
            if fn.endswith(".go"):
                go_count += 1
            elif fn.endswith(".s"):
                s_count += 1
                low = fn.lower()
                if "amd64" in low:
                    amd64_s += 1
                elif "arm64" in low:
                    arm64_s += 1
    fp = hashlib.sha256(
        f"{repo_dir.resolve()}|{go_count}|{s_count}|{amd64_s}|{arm64_s}".encode("utf-8")
    ).hexdigest()[:12]
    return {
        "go_files": go_count,
        "asm_files": s_count,
        "amd64_asm_files": amd64_s,
        "arm64_asm_files": arm64_s,
        "quick_fingerprint": fp,
    }


def discover_repos_under(root: Path, max_depth: int = 2) -> List[Path]:
    root = root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"--repos-root does not exist or is not a directory: {root}")
    found: List[Path] = []

    def _walk(cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        if depth > 0 and ((cur / "go.mod").is_file() or any(cur.glob("*.s"))):
            found.append(cur)
            return
        try:
            entries = sorted(p for p in cur.iterdir() if p.is_dir())
        except OSError:
            return
        for sub in entries:
            if sub.name in IGNORE_DIRS or sub.name.startswith("."):
                continue
            _walk(sub, depth + 1)

    _walk(root, 0)
    if not found and ((root / "go.mod").is_file() or any(root.rglob("*.s"))):
        found.append(root)
    return found


def parse_repo_list_file(list_file: Path) -> List[Path]:
    list_file = list_file.resolve()
    if not list_file.is_file():
        raise FileNotFoundError(f"--repo-list file not found: {list_file}")
    suffix = list_file.suffix.lower()
    raw_items: List[str] = []
    if suffix == ".json":
        doc = json.loads(list_file.read_text(encoding="utf-8"))
        entries = doc.get("repos", doc) if isinstance(doc, dict) else doc
        if not isinstance(entries, list):
            raise ValueError("JSON repo list must be an array or an object with a 'repos' array")
        for item in entries:
            if isinstance(item, str):
                raw_items.append(item)
            elif isinstance(item, dict) and item.get("path"):
                raw_items.append(str(item["path"]))
    elif suffix == ".csv":
        with list_file.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames and "path" in reader.fieldnames:
                for row in reader:
                    if row.get("path"):
                        raw_items.append(row["path"])
            else:
                f.seek(0)
                for row in csv.reader(f):
                    if row and row[0].strip() and not row[0].strip().startswith("#"):
                        raw_items.append(row[0].strip())
    else:
        for line in list_file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                raw_items.append(s)

    paths: List[Path] = []
    base = list_file.parent
    for raw in raw_items:
        _reject_remote_url(raw)
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (base / p).resolve()
        else:
            p = p.resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"Listed local repository directory does not exist: {p}")
        paths.append(p)
    return paths


def load_manifest(work_dir: Path) -> Dict[str, Any]:
    p = manifest_path(work_dir)
    if not p.is_file():
        raise FileNotFoundError(f"Queue manifest not found: {p}; run 'batch_queue.py init' first.")
    return json.loads(p.read_text(encoding="utf-8"))


def save_manifest(work_dir: Path, doc: Dict[str, Any]) -> None:
    doc["updated_at"] = utc_now()
    _atomic_write_json(manifest_path(work_dir), doc)


def init_queue(
    work_dir: Path,
    repo_dirs: Iterable[Path],
    append: bool = False,
) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    existing_doc: Optional[Dict[str, Any]] = None
    mp = manifest_path(work_dir)
    if append and mp.is_file():
        existing_doc = json.loads(mp.read_text(encoding="utf-8"))

    repos: List[Dict[str, Any]] = list(existing_doc.get("repos", [])) if existing_doc else []
    by_path: Dict[str, Dict[str, Any]] = {r["path"]: r for r in repos}
    used_slugs: Set[str] = {r["slug"] for r in repos}

    added = 0
    skipped_dup = 0
    for rd in repo_dirs:
        resolved = rd.resolve()
        if not resolved.is_dir():
            raise FileNotFoundError(f"Repository directory does not exist: {resolved}")
        key = str(resolved)
        if key in by_path:
            skipped_dup += 1
            continue
        base_slug = _slugify(resolved.name)
        slug = base_slug
        idx = 2
        while slug in used_slugs:
            slug = f"{base_slug}-{idx}"
            idx += 1
        used_slugs.add(slug)

        entry = {
            "slug": slug,
            "name": resolved.name,
            "path": key,
            "go_module": _read_go_module(resolved),
            "git_rev": _read_local_git_rev(resolved),
            "status": "pending",
            "mode": None,
            "quick_stats": _quick_repo_stats(resolved),
            "error": None,
            "updated_at": utc_now(),
        }
        repos.append(entry)
        by_path[key] = entry
        added += 1

    doc = {
        "schema_version": 1,
        "work_dir": str(work_dir),
        "created_at": existing_doc["created_at"] if existing_doc else utc_now(),
        "updated_at": utc_now(),
        "repos": repos,
    }
    save_manifest(work_dir, doc)
    return {
        "ok": True,
        "manifest": str(mp),
        "total_repos": len(repos),
        "added": added,
        "skipped_duplicates": skipped_dup,
        "status_counts": status_counts(doc),
    }


def status_counts(doc: Dict[str, Any]) -> Dict[str, int]:
    counts: Dict[str, int] = {s: 0 for s in VALID_STATUSES}
    for r in doc.get("repos", []):
        st = r.get("status", "pending")
        counts[st] = counts.get(st, 0) + 1
    return counts


def update_repo_status(
    work_dir: Path,
    slug: str,
    status: str,
    mode: Optional[str] = None,
    error: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_STATUSES}")
    doc = load_manifest(work_dir)
    for r in doc["repos"]:
        if r["slug"] == slug:
            r["status"] = status
            if mode is not None:
                r["mode"] = mode
            r["error"] = error
            if extra:
                r.update(extra)
            r["updated_at"] = utc_now()
            save_manifest(work_dir, doc)
            return {"ok": True, "repo": r}
    raise KeyError(f"Repository slug not found in manifest: {slug}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manage a local-directory-only repository queue for go-kunpeng-asset-harvester."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize or append local repositories into batch_manifest.json")
    p_init.add_argument("--work-dir", type=Path, required=True)
    p_init.add_argument("--repo-dir", action="append", default=[], help="Local repository directory (repeatable)")
    p_init.add_argument("--repos-root", type=Path, help="Local parent directory containing multiple Go repositories")
    p_init.add_argument("--max-depth", type=int, default=2, help="Max directory depth under --repos-root")
    p_init.add_argument("--repo-list", type=Path, help="Local TXT/JSON/CSV file listing local repository directories")
    p_init.add_argument("--append", action="store_true", help="Append to an existing queue manifest")

    p_status = sub.add_parser("status", help="Show queue status summary")
    p_status.add_argument("--work-dir", type=Path, required=True)

    p_next = sub.add_parser("next", help="Return next repositories matching a given status")
    p_next.add_argument("--work-dir", type=Path, required=True)
    p_next.add_argument("--status", default="pending", choices=VALID_STATUSES)
    p_next.add_argument("--limit", type=int, default=20)

    p_upd = sub.add_parser("update", help="Update one repository status")
    p_upd.add_argument("--work-dir", type=Path, required=True)
    p_upd.add_argument("--slug", required=True)
    p_upd.add_argument("--status", required=True, choices=VALID_STATUSES)
    p_upd.add_argument("--mode")
    p_upd.add_argument("--error")

    p_retry = sub.add_parser("retry-failed", help="Reset all failed repositories back to pending")
    p_retry.add_argument("--work-dir", type=Path, required=True)

    args = parser.parse_args()
    try:
        if args.cmd == "init":
            collected: List[Path] = []
            for raw in args.repo_dir:
                _reject_remote_url(raw)
                collected.append(Path(raw).expanduser().resolve())
            if args.repos_root:
                _reject_remote_url(str(args.repos_root))
                collected.extend(discover_repos_under(args.repos_root, max_depth=args.max_depth))
            if args.repo_list:
                collected.extend(parse_repo_list_file(args.repo_list))
            if not collected:
                raise ValueError("Provide at least one of --repo-dir, --repos-root, or --repo-list")
            res = init_queue(args.work_dir, collected, append=args.append)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "status":
            doc = load_manifest(args.work_dir)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "work_dir": doc["work_dir"],
                        "total_repos": len(doc["repos"]),
                        "status_counts": status_counts(doc),
                        "repos": doc["repos"],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.cmd == "next":
            doc = load_manifest(args.work_dir)
            items = [r for r in doc["repos"] if r.get("status") == args.status][: args.limit]
            print(json.dumps({"ok": True, "count": len(items), "repos": items}, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "update":
            res = update_repo_status(args.work_dir, args.slug, args.status, mode=args.mode, error=args.error)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "retry-failed":
            doc = load_manifest(args.work_dir)
            reset = 0
            for r in doc["repos"]:
                if r.get("status") == "failed":
                    r["status"] = "pending"
                    r["error"] = None
                    r["updated_at"] = utc_now()
                    reset += 1
            save_manifest(args.work_dir, doc)
            print(json.dumps({"ok": True, "reset_count": reset, "status_counts": status_counts(doc)}, indent=2))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
