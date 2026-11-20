"""Work directory, Git snapshots and artifact checks for Plan 9 candidates."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


class WorkspaceError(ValueError):
    pass


def read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise WorkspaceError("Expected a JSON object: " + str(path))
    return value


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def matches_cfg_source(data, expected):
    """Accept the same assembly source checked out with Git LF or CRLF line endings."""
    if not expected:
        return False
    if hashlib.sha256(data).hexdigest() == expected:
        return True
    unix = data.replace(b"\r\n", b"\n")
    return any(hashlib.sha256(other).hexdigest() == expected
               for other in (unix, unix.replace(b"\n", b"\r\n")) if other != data)


def write_json(path, value):
    """Publish a complete record without replacing an archived record."""
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                     newline="\n", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.close()
            os.link(temporary, path)
        finally:
            temporary.unlink()


def ref(workspace, path):
    path = workspace.path(path)
    return {"path": workspace.relative(path), "sha256": sha256_file(path)}


def verify_ref(workspace, reference):
    raw = Path(reference["path"])
    if raw.is_absolute() or ".." in raw.parts:
        raise WorkspaceError("Expected a work-directory relative artifact path")
    path = workspace.path(raw)
    expected = reference["sha256"]
    if raw.parent == Path("asm_graph/semantics") and re.fullmatch(r"[0-9a-f]{64}\.facts\.json", raw.name):
        # Older inspections named facts by the function or by a partial context.
        # Two legitimate source checkouts could therefore publish different bytes to the same name.
        if re.fullmatch(r"[0-9a-f]{64}", expected):
            snapshot = workspace.path(raw.parent / "facts" / (expected + ".facts.json"))
            if snapshot.is_file():
                if sha256_file(snapshot) != expected:
                    raise WorkspaceError("Block facts snapshot digest mismatch: " + str(snapshot))
                return snapshot
    if sha256_file(path) != expected:
        raise WorkspaceError("Artifact digest mismatch: " + str(raw))
    return path


class Workspace:
    def __init__(self, work_dir, repo):
        self.root = Path(work_dir).resolve(strict=True)
        self.repo = self.path(repo)
        self.env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
        if not self.root.is_dir() or not self.repo.is_dir():
            raise WorkspaceError("The work directory and candidate repository must exist")
        if self.repo == self.root:
            raise WorkspaceError("Use an independent repository inside the work directory")
        if Path(self.git("rev-parse", "--show-toplevel")).resolve() != self.repo:
            raise WorkspaceError("The project path must be the root of the candidate repository")
        git_dir = self.path(self.git("rev-parse", "--absolute-git-dir"))
        if git_dir != self.repo / ".git":
            raise WorkspaceError("Use an independent Git directory inside the candidate repository")

    def path(self, value):
        raw = Path(value)
        resolved = (self.root / raw).resolve()
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise WorkspaceError("Path is outside the work directory: " + str(raw)) from exc
        return resolved

    def relative(self, value):
        return self.path(value).relative_to(self.root).as_posix()

    def fresh_path(self, value):
        raw = self.root / Path(value)
        path = self.path(raw)
        if path.exists() or raw.is_symlink():
            raise WorkspaceError("Output already exists: " + str(raw))
        return path

    def git_bytes(self, *args, cwd=None):
        root = self.repo if cwd is None else self.path(cwd)
        command = ["git", "-C", str(root), *(str(arg) for arg in args)]
        result = subprocess.run(command, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False)
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise WorkspaceError(f"git {args[0]} failed ({result.returncode}): {detail}")
        return result.stdout

    def git(self, *args, cwd=None):
        return self.git_bytes(*args, cwd=cwd).decode("utf-8", errors="surrogateescape").strip()

    def _oid(self, value, kind):
        if not isinstance(value, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", value):
            raise WorkspaceError("Expected a full Git object ID: " + str(value))
        if self.git("cat-file", "-t", value) != kind:
            raise WorkspaceError(f"Expected a Git {kind}: {value}")
        return value

    def commit(self, oid):
        return self._oid(oid, "commit")

    def tree(self, oid):
        return self._oid(oid, "tree")

    def commit_tree(self, commit):
        return self.git("rev-parse", self.commit(commit) + "^{tree}")

    def checkout(self, tree, output):
        tree = self.tree(tree)
        output = self.fresh_path(output)
        if self.repo in output.parents:
            raise WorkspaceError("Place the verification copy outside the candidate repository")
        # Local clone copies the objects, including snapshots made with git write-tree.
        # Keep independent metadata and use the same checkout conversion settings.
        settings = self.git_bytes("config", "--null", "--list").split(b"\0")
        keys = {b"core.autocrlf", b"core.eol", b"core.filemode", b"core.symlinks"}
        effective = {}
        for setting in settings:
            key, _, value = setting.partition(b"\n")
            if key in keys:
                effective[key] = value
        config_args = []
        for key, value in effective.items():
            config_args.extend(("-c", (key + b"=" + value).decode("utf-8")))
        self.git("clone", "--local", "--no-hardlinks", "--no-checkout",
                 *config_args, "--", self.repo, output)
        self.git("read-tree", "--reset", "-u", tree, cwd=output)
        if self.index_tree(output) != tree:
            raise WorkspaceError("The isolated checkout did not reproduce the source tree")
        return output

    def apply_patch(self, root, patch):
        patch = self.path(patch)
        self.git("apply", "--index", "--check", "--whitespace=nowarn", "--", patch, cwd=root)
        self.git("apply", "--index", "--whitespace=nowarn", "--", patch, cwd=root)

    def index_tree(self, root):
        return self.git("write-tree", cwd=root)
