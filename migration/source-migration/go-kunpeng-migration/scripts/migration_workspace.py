#!/usr/bin/env python3
"""Stage migration edits in a private source copy and export the selected patch."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

# Non-project source directories: never copied into the migration snapshot and
# never hashed by the source baseline (single source: references/migration-workspace.md).
EXCLUDED_DIRS = frozenset({
    # VCS metadata
    ".git", ".svn", ".hg",
    # AI assistants / agent workspaces
    ".zcode", ".opencode", ".claude", ".cursor", ".codex", ".continue",
    ".codeium", ".tabnine", ".windsurf", ".trae", ".cline", ".copilot",
    ".roo", ".augment", ".agent", ".gemini", ".agents", ".aider",
    # IDE / editor state
    ".idea", ".vscode", ".vs",
    # dependency & tool caches
    "node_modules", ".venv", "venv", "__pycache__", ".cache", ".gradle",
    ".tox", ".pytest_cache", ".mypy_cache", ".devcontainer",
})
import stat
import subprocess
import sys
import tempfile


WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


BINARY_SUFFIXES = {
    ".so", ".a", ".o", ".dll", ".dylib", ".exe", ".bin",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".zip", ".tar", ".gz", ".tgz",
}


def source_snapshot(root):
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
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                entries[name] = [mode, digest.hexdigest()]
            else:
                raise ValueError(f"Unsupported source entry: {path}")

    visit(root)
    return entries


def require_unchanged(source, baseline):
    current = source_snapshot(source)
    changed = sorted(name for name in baseline.keys() | current.keys()
                     if baseline.get(name) != current.get(name))
    if changed:
        paths = ", ".join(repr(name) for name in changed[:10])
        raise ValueError(f"Original source differs from the migration baseline: {paths}")


def git(project, *args, index=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_LITERAL_PATHSPECS="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.check_output(
        ["git", "-C", str(project), "-c", "core.autocrlf=false", "-c", "core.filemode=true", *args],
        env=env,
    )


def initialize(source, project, record):
    if project.exists() or record.exists():
        raise ValueError("An isolated source copy already exists. Resume it or use a new work directory.")
    baseline = source_snapshot(source)
    with tempfile.TemporaryDirectory(prefix=".migration-", dir=project.parent) as temp:
        copy = Path(temp) / "source"
        shutil.copytree(source, copy, symlinks=True, ignore=shutil.ignore_patterns(*EXCLUDED_DIRS))
        require_unchanged(copy, baseline)
        require_unchanged(source, baseline)

        git(copy, "init", "--quiet", "--template=")
        # Keep the migration baseline byte-for-byte regardless of project attributes.
        attributes = copy / ".git" / "info" / "attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("* -text -filter -ident -working-tree-encoding !diff\n", encoding="utf-8")
        git(copy, "add", "--all", "--force")
        git(copy, "-c", "user.name=Migration baseline", "-c", "user.email=migration@local",
            "commit", "--quiet", "--allow-empty", "-m", "Migration input snapshot")
        head = git(copy, "rev-parse", "HEAD").decode().strip()
        data = dict(source=str(source), entries=baseline, head=head)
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


def _validate_wt_name(name):
    if not name or not WORKTREE_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid worktree worker name: {name!r}")
    return name


def _git_ident_args():
    return ("-c", "user.name=Migration worker", "-c", "user.email=migration@local")


def wt_add(project, work, name):
    name = _validate_wt_name(name)
    wt_root = work / "wt"
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_dir = wt_root / name
    if wt_dir.exists():
        raise ValueError(f"Worker worktree already exists: {wt_dir}")
    branch = f"mig/{name}"
    git(project, "worktree", "add", "-b", branch, str(wt_dir), "HEAD")
    return wt_dir


def wt_merge(project, work, name):
    name = _validate_wt_name(name)
    wt_dir = work / "wt" / name
    if not wt_dir.is_dir():
        raise ValueError(f"Worker worktree not found: {wt_dir}")
    branch = f"mig/{name}"
    status_out = git(wt_dir, "status", "--short", "--untracked-files=all").decode("utf-8", errors="ignore").strip()
    if status_out:
        git(wt_dir, "add", "--all")
        git(wt_dir, *_git_ident_args(), "commit", "--quiet", "-m", f"Worker {name} changes")
    head_main = git(project, "rev-parse", "HEAD").decode().strip()
    head_wt = git(project, "rev-parse", branch).decode().strip()
    if head_wt != head_main:
        try:
            git(project, *_git_ident_args(), "merge", "--no-ff", "--quiet", "-m", f"Merge worker {name}", branch)
        except subprocess.CalledProcessError as exc:
            try:
                git(project, "merge", "--abort")
            except subprocess.CalledProcessError:
                pass
            raise ValueError(f"Merge conflict in worker worktree {name} (preserved at {wt_dir}): {exc}") from exc
    git(project, "worktree", "remove", "--force", str(wt_dir))
    git(project, "branch", "-D", branch)


def wt_clean(project, work):
    wt_root = work / "wt"
    if wt_root.is_dir():
        for child in list(wt_root.iterdir()):
            try:
                git(project, "worktree", "remove", "--force", str(child))
            except subprocess.CalledProcessError:
                pass
            if child.exists():
                shutil.rmtree(child, ignore_errors=True)
        try:
            wt_root.rmdir()
        except OSError:
            pass
    git(project, "worktree", "prune")
    branches = git(project, "branch", "--list", "mig/*").decode("utf-8", errors="ignore").splitlines()
    for b in branches:
        bname = b.lstrip("*+ ").strip()
        if bname:
            try:
                git(project, "branch", "-D", bname)
            except subprocess.CalledProcessError:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "check", "patch", "wt-add", "wt-merge", "wt-clean"))
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--name", help="Worker worktree name (for wt-add / wt-merge)")
    parser.add_argument("--path", action="append", default=[], help="Optional filter: migration file relative to source copy (defaults to all changes vs baseline)")
    parser.add_argument("--allow-partial", action="store_true", help="Allow patch export even if state_manager gate has pending targets")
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
            print(project)
            return

        data = json.loads(record.read_text(encoding="utf-8"))
        if source != Path(data["source"]):
            raise ValueError("This work directory belongs to a different original source")
        require_unchanged(source, data["entries"])
        if args.action in ("wt-add", "wt-merge", "wt-clean"):
            if not (project / ".git").is_dir() or (project / ".git").is_symlink():
                raise ValueError("Expected the private migration repository")
            if args.action == "wt-add":
                wt_dir = wt_add(project, work, args.name)
                print(wt_dir)
            elif args.action == "wt-merge":
                wt_merge(project, work, args.name)
                print(f"Merged and removed worker worktree {args.name}.")
            else:
                wt_clean(project, work)
                print("Cleaned worker worktrees.")
            return
        if args.action == "patch":
            if not (project / ".git").is_dir() or (project / ".git").is_symlink():
                raise ValueError("Expected the private migration repository")
            wt_root = work / "wt"
            if wt_root.is_dir() and any(wt_root.iterdir()) and not args.allow_partial:
                raise ValueError("Active worker worktrees remain in $WORK_DIR/wt; merge or clean them before patch export")
            if args.allow_partial:
                sys.stderr.write("WARNING: --allow-partial bypasses Phase 5 release gate; never use for final delivery.\n")
            state_file = reports / "migration_state.json"
            if state_file.is_file() and not args.allow_partial:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                from state_manager import evaluate_gate, load_state
                state_doc = load_state(work)
                if state_doc.get("required_targets"):
                    gate = evaluate_gate(state_doc, work, project, source)
                    if not gate["passed"]:
                        raise ValueError("Release gate blocked patch export:\n- " + "\n- ".join(gate["failures"]))
            export_patch(project, reports, data["head"], args.path)
        print("Original source matches the migration baseline.")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
