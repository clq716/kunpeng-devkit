#!/usr/bin/env python3
"""Stage Fortran migration edits in an isolated source copy and export the selected patch."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True

EXCLUDED_DIRS = frozenset({
    ".git", ".svn", ".hg",
    ".zcode", ".opencode", ".claude", ".cursor", ".codex", ".continue",
    ".codeium", ".tabnine", ".windsurf", ".trae", ".cline", ".copilot",
    ".roo", ".augment", ".agent", ".gemini", ".agents", ".aider", ".dsh",
    ".idea", ".vscode", ".vs",
    "node_modules", ".venv", "venv", "__pycache__", ".cache", ".gradle",
    ".tox", ".pytest_cache", ".mypy_cache", ".devcontainer",
})

BINARY_SUFFIXES = {
    ".so", ".a", ".o", ".obj", ".lib", ".dll", ".dylib", ".exe", ".bin", ".pdb",
    ".mod", ".smod",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".zip", ".tar", ".gz", ".tgz",
}


def _clean_git_env(index=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_LITERAL_PATHSPECS="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


def _git_output(root, *args):
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "-c", "safe.directory=*", *args],
            env=_clean_git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _is_excluded_relpath(rel):
    parts = Path(rel).parts
    return not parts or any(part in EXCLUDED_DIRS or part in (".", "..") for part in parts)


def list_git_tracked_relpaths(root):
    """Return sorted Git-tracked relative paths (POSIX) under root, or None if not Git-managed."""
    root = Path(root)
    in_wt = _git_output(root, "rev-parse", "--is-inside-work-tree")
    if in_wt is None or in_wt.strip() != b"true":
        return None

    raw = _git_output(root, "ls-files", "--stage", "-z")
    if raw is None:
        return None

    tokens = [token for token in raw.split(b"\0") if token]
    if not tokens:
        toplevel = _git_output(root, "rev-parse", "--show-toplevel")
        head_ok = _git_output(root, "rev-parse", "--verify", "HEAD")
        if toplevel is None or head_ok is None:
            return None
        try:
            if Path(os.fsdecode(toplevel.rstrip(b"\r\n"))).resolve() != root.resolve():
                return None
        except OSError:
            return None
        return []

    tracked = []
    seen = set()
    for token in tokens:
        if b"\t" not in token:
            continue
        meta, raw_rel = token.split(b"\t", 1)
        mode_str = meta.split(b" ", 1)[0].decode("ascii", errors="ignore")
        rel = os.fsdecode(raw_rel)
        if _is_excluded_relpath(rel):
            continue
        full_path = root / rel
        if not os.path.lexists(full_path):
            continue
        if mode_str == "160000":
            if full_path.is_dir() and not full_path.is_symlink() and (full_path / ".git").exists():
                sub_paths = list_git_tracked_relpaths(full_path)
                if sub_paths:
                    for sp in sub_paths:
                        sub_rel = f"{rel}/{sp}"
                        if not _is_excluded_relpath(sub_rel) and sub_rel not in seen:
                            seen.add(sub_rel)
                            tracked.append(sub_rel)
            continue
        if full_path.is_dir() and not full_path.is_symlink():
            continue
        if rel not in seen:
            seen.add(rel)
            tracked.append(rel)

    return sorted(tracked)


def _hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_tracked_paths(root, relpaths):
    entries = {}
    seen_dirs = set()
    for rel in relpaths:
        rel_path = Path(rel)
        for parent in rel_path.parents:
            if parent == Path("."):
                continue
            pname = parent.as_posix()
            if pname not in seen_dirs:
                seen_dirs.add(pname)
                entries[pname] = [(root / parent).lstat().st_mode]
        path = root / rel_path
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            entries[rel] = [mode, os.readlink(path)]
        elif stat.S_ISREG(mode):
            entries[rel] = [mode, _hash_file(path)]
        else:
            raise ValueError(f"Unsupported tracked source entry: {path}")
    return entries


def _copy_tracked_paths(source, copy, relpaths):
    copy.mkdir(parents=True, exist_ok=True)
    copied_dirs = set()
    for rel in relpaths:
        rel_path = Path(rel)
        src = source / rel_path
        dst = copy / rel_path
        for parent in rel_path.parents:
            if parent != Path("."):
                copied_dirs.add(parent)
        dst.parent.mkdir(parents=True, exist_ok=True)
        mode = src.lstat().st_mode
        if stat.S_ISLNK(mode):
            os.symlink(os.readlink(src), dst)
        elif stat.S_ISREG(mode):
            shutil.copy2(src, dst, follow_symlinks=False)
        else:
            raise ValueError(f"Unsupported tracked source entry: {src}")
    for rel_dir in sorted(copied_dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            os.chmod(copy / rel_dir, stat.S_IMODE((source / rel_dir).lstat().st_mode))
        except OSError:
            pass


def source_snapshot(root, snapshot_mode=None, tracked_paths=None):
    if snapshot_mode is None:
        if tracked_paths is None:
            tracked_paths = list_git_tracked_relpaths(root)
        snapshot_mode = "git-tracked" if tracked_paths is not None else "directory-walk"

    if snapshot_mode == "git-tracked":
        if tracked_paths is None:
            tracked_paths = list_git_tracked_relpaths(root)
        if tracked_paths is None:
            raise ValueError(f"Original source is no longer a valid Git work tree: {root}")
        return _snapshot_tracked_paths(root, tracked_paths)

    if snapshot_mode != "directory-walk":
        raise ValueError(f"Unsupported snapshot_mode: {snapshot_mode!r}")

    entries = {}

    def visit(directory):
        for path in directory.iterdir():
            if path.name in EXCLUDED_DIRS:
                continue
            mode = path.lstat().st_mode
            name = path.relative_to(root).as_posix()
            if stat.S_ISDIR(mode):
                entries[name] = [mode]
                visit(path)
            elif stat.S_ISLNK(mode):
                entries[name] = [mode, os.readlink(path)]
            elif stat.S_ISREG(mode):
                entries[name] = [mode, _hash_file(path)]
            else:
                raise ValueError(f"Unsupported source entry: {path}")

    visit(root)
    return entries


def require_unchanged(source, baseline, snapshot_mode=None):
    current = source_snapshot(source, snapshot_mode=snapshot_mode or "directory-walk")
    changed = sorted(name for name in baseline.keys() | current.keys()
                     if baseline.get(name) != current.get(name))
    if changed:
        paths = ", ".join(repr(name) for name in changed[:10])
        raise ValueError(f"Original source differs from the migration baseline: {paths}")


def git(project, *args, index=None):
    return subprocess.check_output(
        ["git", "-C", str(project), "-c", "core.autocrlf=false", "-c", "core.filemode=true", *args],
        env=_clean_git_env(index=index),
    )


def initialize(source, project, record):
    if project.exists() or record.exists():
        raise ValueError("An isolated source copy already exists. Resume it or use a new work directory.")
    tracked_paths = list_git_tracked_relpaths(source)
    snapshot_mode = "git-tracked" if tracked_paths is not None else "directory-walk"
    baseline = source_snapshot(source, snapshot_mode=snapshot_mode, tracked_paths=tracked_paths)
    with tempfile.TemporaryDirectory(prefix=".migration-", dir=project.parent) as temp:
        copy = Path(temp) / "source"
        if snapshot_mode == "git-tracked":
            _copy_tracked_paths(source, copy, tracked_paths)
        else:
            shutil.copytree(source, copy, symlinks=True, ignore=shutil.ignore_patterns(*EXCLUDED_DIRS))
        require_unchanged(copy, baseline, snapshot_mode="directory-walk")
        require_unchanged(source, baseline, snapshot_mode=snapshot_mode)

        git(copy, "init", "--quiet", "--template=")
        attributes = copy / ".git" / "info" / "attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("* -text -filter -ident -working-tree-encoding !diff\n", encoding="utf-8")
        git(copy, "add", "--all", "--force")
        git(copy, "-c", "user.name=Migration baseline", "-c", "user.email=migration@local",
            "commit", "--quiet", "--allow-empty", "-m", "Migration input snapshot")
        head = git(copy, "rev-parse", "HEAD").decode().strip()
        data = dict(source=str(source), snapshot_mode=snapshot_mode, entries=baseline, head=head)
        temporary_record = Path(temp) / record.name
        temporary_record.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        copy.rename(project)
        temporary_record.rename(record)


def collect_changed_paths(project, baseline_head):
    """Collect all modified/added/deleted/untracked paths relative to baseline_head."""
    raw = bytearray()
    raw.extend(git(project, "diff", "--name-only", "--no-renames", "-z", baseline_head))
    raw.extend(git(project, "ls-files", "--others", "--exclude-standard", "-z"))
    out = []
    seen = set()
    for token in bytes(raw).split(b"\0"):
        if not token:
            continue
        rel = os.fsdecode(token)
        parts = Path(rel).parts
        if not parts or any(part in EXCLUDED_DIRS or part == ".git" for part in parts):
            continue
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
    return sorted(out)


def export_patch(project, reports, baseline_head, paths):
    if not paths:
        paths = collect_changed_paths(project, baseline_head)
    selected = []
    for name in dict.fromkeys(paths):
        path = Path(name)
        if (
            path.is_absolute() or not path.parts or ".." in path.parts or ".git" in path.parts
            or not (project / path).parent.resolve().is_relative_to(project)
            or ((project / path).is_dir() and not (project / path).is_symlink())
        ):
            raise ValueError(f"Specify an individual source-relative file: {name!r}")
        selected.append(path.as_posix())

    with tempfile.TemporaryDirectory(prefix=".migration-patch-", dir=reports) as temp:
        staging = Path(temp)
        index = staging / "index"
        git(project, "read-tree", baseline_head, index=index)
        if selected:
            git(project, "add", "--all", "--force", "--", *selected, index=index)
        flags = ("--cached", "--no-renames", "--no-ext-diff", "--no-textconv")
        changed = git(project, "diff", *flags, "--numstat", "-z", baseline_head, index=index)
        text_paths, binaries = [], []
        for row in changed.rstrip(b"\0").split(b"\0") if changed else ():
            added, removed, raw_path = row.split(b"\t", 2)
            path = os.fsdecode(raw_path)
            if (added, removed) == (b"-", b"-") or Path(path).suffix.lower() in BINARY_SUFFIXES:
                binaries.append(path)
            else:
                text_paths.append(path)

        patch = staging / "migration.patch"
        patch.write_bytes(
            git(project, "diff", *flags, "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
                baseline_head, "--", *text_paths, index=index)
            if text_paths else b""
        )
        if patch.stat().st_size:
            git(project, "read-tree", baseline_head, index=index)
            git(project, "apply", "--cached", "--check", str(patch), index=index)
        binary_list = staging / "binary_files.txt"
        binary_list.write_text("".join(f"{x}\n" for x in binaries), encoding="utf-8")
        binary_list.replace(reports / binary_list.name)
        patch.replace(reports / patch.name)
        return len(text_paths), len(binaries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "check", "patch"))
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--path", action="append", default=[], help="Optional relative path filter for patch export")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Bypass Stage 5 gate for draft patch export (requires KUNPENG_MIGRATION_ALLOW_PARTIAL=1; blocks Stage 6 close)",
    )
    args = parser.parse_args()
    try:
        source, work = args.source.resolve(strict=True), args.work_dir.resolve()
        if not source.is_dir() or source.is_relative_to(work) or work.is_relative_to(source):
            raise ValueError("The original source and work directory must be separate")
        project, reports = work / "source", work / "reports"
        record = reports / "source_baseline.json"
        if any(p.is_symlink() for p in (project, reports, record)):
            raise ValueError("The source copy and baseline report paths must not be symbolic links")
        if args.action == "init":
            reports.mkdir(parents=True, exist_ok=True)
            initialize(source, project, record)
            print(json.dumps({"status": "ok", "action": "init", "project_root": str(project)}, ensure_ascii=False))
            return

        data = json.loads(record.read_text(encoding="utf-8"))
        if source != Path(data["source"]):
            raise ValueError("This work directory belongs to a different original source")
        require_unchanged(source, data["entries"], snapshot_mode=data.get("snapshot_mode"))
        if args.action == "patch":
            if not (project / ".git").is_dir() or (project / ".git").is_symlink():
                raise ValueError("Expected the private migration repository")
            state_file = reports / "migration_state.json"
            if args.allow_partial:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                from state_manager import (
                    load_state,
                    require_partial_bypass_opt_in,
                    save_state,
                    set_partial_bypass,
                )
                require_partial_bypass_opt_in("patch")
                if state_file.is_file():
                    state_doc = load_state(work)
                    if set_partial_bypass(state_doc, "patch", True):
                        save_state(work, state_doc)
                sys.stderr.write("WARNING: --allow-partial bypasses Stage 5 gate; Stage 6 close will be blocked.\n")
            elif state_file.is_file():
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                from state_manager import evaluate_gate, load_state, save_state, set_partial_bypass
                state_doc = load_state(work)
                gate = evaluate_gate(state_doc, work, project, source)
                if not gate["passed"]:
                    raise ValueError("Release gate blocked patch export:\n- " + "\n- ".join(gate["failures"]))
                if set_partial_bypass(state_doc, "patch", False):
                    save_state(work, state_doc)
            text_count, bin_count = export_patch(project, reports, data["head"], args.path)
            print(json.dumps({
                "status": "ok",
                "action": "patch",
                "patch_file": str(reports / "migration.patch"),
                "text_files": text_count,
                "binary_files": bin_count,
            }, ensure_ascii=False))
            return
        print(json.dumps({"status": "ok", "action": "check", "baseline_match": True}, ensure_ascii=False))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
