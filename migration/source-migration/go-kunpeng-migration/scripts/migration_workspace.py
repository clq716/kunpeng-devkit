#!/usr/bin/env python3
"""隔离工作副本管理与补丁导出：保持原始源码只读，在私有副本中迁移并导出干净补丁。"""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import hash_file_sha256, load_json_dict, now_iso, strip_c_style_comments  # noqa: E402

# 非项目源码目录：不复制到迁移工作副本，也不纳入原始源码基线哈希（文档源：references/migration-workspace.md）。
EXCLUDED_DIRS = frozenset({
    # VCS 元数据
    ".git", ".svn", ".hg",
    # AI 助手与 Agent 工作目录
    ".zcode", ".opencode", ".claude", ".cursor", ".codex", ".continue",
    ".codeium", ".tabnine", ".windsurf", ".trae", ".cline", ".copilot",
    ".roo", ".augment", ".agent", ".gemini", ".agents", ".aider", ".dsh",
    # IDE / 编辑器状态
    ".idea", ".vscode", ".vs",
    # 依赖与工具缓存
    "node_modules", ".venv", "venv", "__pycache__", ".cache", ".gradle",
    ".tox", ".pytest_cache", ".mypy_cache", ".devcontainer",
})

BINARY_SUFFIXES = {
    ".so", ".a", ".o", ".dll", ".dylib", ".exe", ".bin",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".zip", ".tar", ".gz", ".tgz",
}


def _clean_git_env(index=None):
    """构造隔离宿主 Git 全局配置与环境变量的干净子进程环境。"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_LITERAL_PATHSPECS="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


def _git_output(root, *args):
    """在指定目录执行只读 git 命令，返回标准输出字节串；非 Git 目录或失败时返回 None。"""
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
    """判断相对路径中是否包含排除目录或相对导航段（`.`/`..`）。"""
    parts = Path(rel).parts
    return not parts or any(part in EXCLUDED_DIRS or part in (".", "..") for part in parts)


def list_git_tracked_relpaths(root):
    """返回目录下按字典序排列的 Git 受控相对路径（POSIX 格式），非 Git 工作树返回 None。"""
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
    """计算文件 SHA-256 摘要，复用公共分块实现。"""
    return hash_file_sha256(path)


def _snapshot_tracked_paths(root, relpaths):
    """对 Git 受控文件列表生成包含目录权限、软链目标与文件哈希的基线快照字典。"""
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
    """仅将 Git 受控文件按原始符号链接与权限复制到隔离工作副本目录。"""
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
    """按 `git-tracked` 或 `directory-walk` 模式采集源码目录基线快照。"""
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
        """递归遍历目录并记录非排除项的元数据与内容哈希。"""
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
    """校验原始源码目录与迁移起始基线逐字节一致，发现差异则抛 ValueError 阻断。"""
    current = source_snapshot(source, snapshot_mode=snapshot_mode or "directory-walk")
    changed = sorted(name for name in baseline.keys() | current.keys()
                     if baseline.get(name) != current.get(name))
    if changed:
        paths = ", ".join(repr(name) for name in changed[:10])
        raise ValueError(f"Original source differs from the migration baseline: {paths}")


def git(project, *args, index=None):
    """在隔离工作副本内执行 git 命令并返回标准输出字节串，关闭自动换行转换以保真。"""
    return subprocess.check_output(
        ["git", "-C", str(project), "-c", "core.autocrlf=false", "-c", "core.filemode=true", *args],
        env=_clean_git_env(index=index),
    )


def initialize(source, project, record):
    """创建原始源码的隔离副本、初始化独立 Git 基线提交并原子落盘基线记录文件。"""
    if project.exists() or record.exists():
        raise ValueError("An isolated source copy already exists. Resume it or use a new work directory.")
    project.parent.mkdir(parents=True, exist_ok=True)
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
        # 禁止项目自带的 .gitattributes 改写换行或过滤内容，保证基线字节一致。
        attributes = copy / ".git" / "info" / "attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("* -text -filter -ident -working-tree-encoding !diff\n", encoding="utf-8")
        git(copy, "add", "--all", "--force")
        git(copy, "-c", "user.name=Migration baseline", "-c", "user.email=migration@local",
            "commit", "--quiet", "--allow-empty", "-m", "Migration input snapshot")
        head = git(copy, "rev-parse", "HEAD").decode().strip()
        data = dict(source=str(source), project=str(project), snapshot_mode=snapshot_mode, entries=baseline, head=head)
        temporary_record = Path(temp) / record.name
        temporary_record.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        copy.rename(project)
        temporary_record.rename(record)


def collect_changed_paths(project, baseline_head):
    """汇总工作副本相对基线提交的所有修改、新增、删除与未跟踪文件路径。"""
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


def _clang_path(reports):
    """从 reports/preflight.json 读取本机 clang 路径，不可用时退回裸名 `clang`。"""
    doc = load_json_dict(reports / "preflight.json")
    host = doc.get("host")
    tools = host.get("tools") if isinstance(host, dict) else None
    clang = tools.get("clang") if isinstance(tools, dict) else None
    return str(clang.get("path") or "clang") if isinstance(clang, dict) else "clang"


ARCHIVED_INPUTS = "_inputs"
ARCHIVED_INCLUDES = "_includes"
ARCHIVED_OUTPUTS = "_outputs"
ARCHIVED_DEPENDENCIES = "_deps"
SYSTEM_KIND = "system-header"
SKILL_DIR = Path(__file__).resolve().parent.parent


class _ArchiveLayout:
    """按实际依赖图给 C 源目录之外的文件安排归档位置。

    外层包含根各占一个目录，内层包含根保留原有层级，供相对路径与多重搜索根共同使用。
    同名目录用摘要前缀区分。
    来自资产库的批次输入保留它在 Skill 目录下的相对路径。其余文件按文件名归档，同名不同内容时
    加摘要前缀。
    """

    def __init__(self, csrc_dir):
        self.csrc_dir = Path(csrc_dir).resolve()
        self.copies = {}    # 原始绝对路径 -> 归档相对路径
        self.digests = {}   # 原始绝对路径 -> sha256
        self.roots = {}     # 目录外包含根的原始绝对路径 -> 归档相对路径
        self.root_order = []
        self.taken = {path.relative_to(self.csrc_dir).as_posix(): str(path) for path in self.csrc_dir.rglob("*") if path.is_file()}

    def inside(self, path):
        return Path(path).resolve().is_relative_to(self.csrc_dir)

    def _claim(self, relative, original, digest):
        """归档名已被别的文件占用时改用摘要前缀；同一文件重复请求时返回同一个名字。"""
        if self.taken.get(relative) not in (None, original):
            head, tail = PurePosixPath(relative).parent, PurePosixPath(relative).name
            relative = (head / f"{digest[:12]}-{tail}").as_posix()
        self.taken[relative] = original
        return relative

    def include_root(self, directory):
        """登记一个 C 源目录之外的包含根，返回它的归档相对路径。"""
        directory = Path(directory).resolve()
        if self.inside(directory):
            return directory.relative_to(self.csrc_dir).as_posix()
        key = str(directory)
        if key not in self.roots:
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
            name = directory.name or f"root-{digest[:12]}"
            parent = next((root for root in directory.parents if str(root) in self.roots), None)
            if parent is None:
                relative = f"{ARCHIVED_INCLUDES}/{name}"
            else:
                relative = (PurePosixPath(self.roots[str(parent)]) / directory.relative_to(parent)).as_posix()
            self.roots[key] = self._claim(relative, key, digest)
            self.root_order.append(key)
        return self.roots[key]

    def _place(self, path, relative):
        key = str(path)
        if key not in self.copies:
            digest = _hash_file(path) if path.is_file() else ""
            self.copies[key] = self._claim(relative, key, digest)
            self.digests[key] = digest
        return self.copies[key]

    def input_location(self, path):
        """批次输入：C 源目录内的按原位置，资产库里的保留相对路径，其余按文件名。"""
        path = Path(path).resolve()
        if self.inside(path):
            return path.relative_to(self.csrc_dir).as_posix()
        if path.is_relative_to(SKILL_DIR):
            relative = (PurePosixPath(ARCHIVED_INPUTS) / path.relative_to(SKILL_DIR).as_posix()).as_posix()
        else:
            relative = f"{ARCHIVED_INPUTS}/{path.name}"
        return self._place(path, relative)

    def header_location(self, path):
        """头文件或被包含的源文件：在包含根下的保留相对子目录，其余归入 `_deps`。"""
        path = Path(path).resolve()
        if self.inside(path):
            return path.relative_to(self.csrc_dir).as_posix()
        if str(path) in self.copies:
            return self.copies[str(path)]
        for key in self.root_order:
            if path.is_relative_to(Path(key)):
                relative = (PurePosixPath(self.roots[key]) / path.relative_to(Path(key)).as_posix()).as_posix()
                return self._place(path, relative)
        return self._place(path, f"{ARCHIVED_DEPENDENCIES}/{path.name}")


def _build_records(reports):
    """读取全部生成记录：返回 `[(记录路径, 文档或 None, 解析错误或 None)]`。"""
    records = []
    for record in sorted((reports / "plan9").rglob("*.build.json")):
        try:
            records.append((record, json.loads(record.read_text(encoding="utf-8")), None))
        except (OSError, ValueError) as exc:
            records.append((record, None, exc))
    return records


def _compile_include_order(doc):
    """批次实际编译时 `-I` 目录的出现顺序（全路径）。"""
    order = []
    for compiled in (doc or {}).get("compiles") or []:
        for directory in compiled.get("include_dirs") or []:
            key = str(Path(directory).resolve())
            if key not in order:
                order.append(key)
    return order


def _batch_manifests(csrc_dir):
    return sorted(path for path in Path(csrc_dir).rglob("*_batch.json") if path.is_file())


def _read_json(path):
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


_DIRECT_REPLAYS = {
    "word_replay": ("word_view", "具名无符号字"),
    "slice_replay": ("slice_result", "切片返回"),
}


def _direct_replays(manifest, record):
    """从已核对的直调来源取出各类重建证据，入口不能遗漏或重复。"""
    sources = (record or {}).get("entry_sources") or {}
    variants = manifest.get("variants") or []
    replays = {}
    for key, (field, label) in _DIRECT_REPLAYS.items():
        tagged = {name: origins for name, origins in sources.items()
                  if any(field in origin for origin in origins)}
        if field == "slice_result" and variants:
            import c2plan9

            try:
                names = c2plan9.slice_origins(manifest)
            except c2plan9.TranspileError as exc:
                raise ValueError(f"{label}入口不符合重建条件：{exc}") from exc
        else:
            names = [entry["go_name"] for variant in variants
                     if (entry := variant.get("direct_entry")) and field in entry["origin"]]
        if sorted(names) != sorted(tagged):
            raise ValueError(f"{label}入口与生成记录不匹配")
        if tagged:
            replays[key] = tagged
    return replays


def _batch_directory(relative):
    """批次目录保留相对层级，不能匹配清单的 *_batch.json 模式。"""
    batch = Path(relative)
    if batch.is_absolute() or ".." in batch.parts or not batch.name.endswith("_batch.json"):
        raise ValueError(f"批次相对路径无效：{relative}")
    return batch.with_suffix(".d")


def _rebuilt_asm(relative):
    directory = _batch_directory(relative)
    stem = directory.stem.removesuffix("_batch")
    return Path("csrc_rebuilt") / directory / f"{stem}.s"


def export_csrc(csrc_dir, reports):
    """按实际依赖图归档 C 源、批次输入、头文件和汇编产物，并写出溯源清单。

    `build/csrc` 整棵镜像到 `reports/csrc/`。物化记录不进归档：它引用任务目录里的摘要和 CPG，
    而归档的用途是在任务目录不可用时重编。批次清单里来自资产库等 C 源目录之外的输入归档到
    `_inputs/`。C 源目录之外的包含根各归档为一个目录并保留相对子目录，里面放实际读到的头和
    其他包含根下同名的头。既不在 C 源目录也不在包含根下的依赖归档到 `_deps/`，汇编产物复制到
    `_outputs/`。归档的批次清单改写为归档内的输入与包含目录，顺序与实际编译参数一致；重建时
    不再需要任务目录和 Skill 的原语头目录。
    """
    csrc_dir = Path(csrc_dir).resolve()
    dest = reports / "csrc"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    layout = _ArchiveLayout(csrc_dir)
    by_manifest = {}
    for _, doc, _ in _build_records(reports):
        batch = str(((doc or {}).get("inputs") or {}).get("batch_manifest", {}).get("path") or "")
        if batch:
            by_manifest.setdefault(str(Path(batch).resolve()), doc)
    manifests = _batch_manifests(csrc_dir)
    records = {str(manifest.resolve()): by_manifest.get(str(manifest.resolve())) for manifest in manifests}
    # 按层级登记，保证子目录中的相对引用仍指向原来的父目录。
    # 各清单的 -I 顺序另从编译记录原样重建，不按层级重排。
    directories = dict.fromkeys(path for doc in records.values() for path in _compile_include_order(doc))
    for directory in sorted(directories, key=lambda path: len(Path(path).parts)):
        layout.include_root(directory)
    for manifest in manifests:
        for variant in (_read_json(manifest) or {}).get("variants") or []:
            if variant.get("input"):
                layout.input_location(manifest.parent / variant["input"])
    for doc in records.values():
        for compiled in (doc or {}).get("compiles") or []:
            for dependency in compiled.get("dependencies") or []:
                if dependency.get("kind") != SYSTEM_KIND and dependency.get("path"):
                    layout.header_location(dependency["path"])
    # 同名头：一个包含根下归档了某个头，其他包含根下同名的头也归档，重建时的搜索顺序才有完整含义。
    for key in list(layout.root_order):
        for other in layout.root_order:
            if other != key:
                for original in list(layout.copies):
                    path = Path(original)
                    if path.is_relative_to(Path(key)) and (Path(other) / path.relative_to(Path(key))).is_file():
                        layout.header_location(Path(other) / path.relative_to(Path(key)))

    files = []

    def add_file(target, relative, digest):
        files[:] = [entry for entry in files if entry["path"] != relative]
        files.append({"path": relative, "bytes": target.stat().st_size, "sha256": digest})

    for src in sorted(path for path in csrc_dir.rglob("*") if path.is_file() and path.name != "materialize.json"):
        relative = src.relative_to(csrc_dir).as_posix()
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        add_file(target, relative, _hash_file(src))
    for original, relative in sorted(layout.copies.items(), key=lambda item: item[1]):
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)
        add_file(target, relative, layout.digests[original])

    # 每个包含根都建出来：没有读到任何头的包含根（原任务里可能本就不存在）也要能在重建时原样传给编译器。
    for relative in sorted(set(layout.roots.values())):
        (dest / relative).mkdir(parents=True, exist_ok=True)

    batches, outputs = [], []
    clang = _clang_path(reports)
    for manifest in manifests:
        rel = manifest.relative_to(csrc_dir).as_posix()
        archived_path = dest / rel
        data = _read_json(archived_path) or {}
        doc = records.get(str(manifest.resolve()))
        output = None
        replay = None
        for key, (_, label) in _DIRECT_REPLAYS.items():
            if key in data:
                raise ValueError(f"原始批次不得自带{label}重建记录：{rel}")
        if data.get("variants"):
            direct = any("direct_entry" in v for v in data["variants"])
            forward = "forward_template" in data or any("forwarders" in v for v in data["variants"])
            if forward or direct:
                import plan9_plan

                inputs = (doc or {}).get("inputs") or {}
                if (not data.get("plan_digest") or data["plan_digest"] != inputs.get("plan_digest")
                        or (inputs.get("batch_manifest") or {}).get("sha256") != _hash_file(manifest)):
                    raise ValueError(f"转发或直调批次缺少匹配的生成记录或批次已修改：{rel}")
                if direct:
                    plan9_plan.verify_direct_entries(data, doc)
            data.update(_direct_replays(data, doc))
            if forward:
                replay = plan9_plan.forward_snapshot(data, doc)
                if not replay:
                    raise ValueError(f"转发批次缺少转发记录：{rel}")
                data["forward_replay"] = replay
            # 输入与包含目录改写成归档内的位置；包含目录的顺序取自实际编译参数，包含默认追加的原语头目录。
            data["variants"] = [
                {**variant, "input": os.path.relpath(dest / layout.input_location(manifest.parent / variant["input"]), archived_path.parent)}
                for variant in data["variants"] if variant.get("input")
            ]
            order = _compile_include_order(doc)
            if order:
                data["include_dirs"] = [os.path.relpath(dest / layout.include_root(Path(directory)), archived_path.parent) for directory in order]
            data["output_s"] = os.path.relpath(reports / _rebuilt_asm(rel), archived_path.parent)
            archived_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            add_file(archived_path, rel, _hash_file(archived_path))
            original_asm = str(((doc or {}).get("output") or {}).get("asm") or "")
            if original_asm and Path(original_asm).is_file():
                # 不同目录可以声明同一 Go 包名，产物必须随源批次分开。
                output = (Path(ARCHIVED_OUTPUTS) / _batch_directory(rel) / Path(original_asm).name).as_posix()
                target = dest / output
                if target.exists():
                    raise ValueError(f"汇编产物与已有归档文件冲突：{output}")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(original_asm, target)
                add_file(target, output, _hash_file(original_asm))
                outputs.append({
                    "asm": output, "original": original_asm, "package": str(data.get("package") or ""),
                    "sha256": _hash_file(original_asm), "manifest": rel,
                })
        parent = "/" + Path(rel).parent.as_posix() if Path(rel).parent != Path(".") else ""
        batches.append({
            "manifest": rel,
            "output_s": data.get("output_s"),
            "plan_digest": data.get("plan_digest"),
            "entries": ([e["go_sig"] for e in replay["entries"]] if replay else
                        [str(variant.get("go_sig") or "") for variant in data.get("variants") or []]),
            "include_dirs": [layout.roots[directory] for directory in _compile_include_order(doc) if directory in layout.roots],
            "output": output,
            "regenerate": (
                f"cd reports/csrc{parent} && C2PLAN9_NO_DEFAULT_INCLUDES=1 python3 -B \"$SKILL_DIR/scripts/c2plan9.py\" "
                f"--batch {archived_path.name} --clang {shlex.quote(clang)}"
            ),
        })
    files.sort(key=lambda entry: entry["path"])
    outputs.sort(key=lambda entry: entry["asm"])
    (reports / "csrc_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "generated_at": now_iso(),
                "source_dir": str(csrc_dir),
                "files": files,
                "batch_manifests": batches,
                "dependencies": [
                    {"original": original, "archived": relative, "sha256": layout.digests[original]}
                    for original, relative in sorted(layout.copies.items(), key=lambda item: item[1])
                ],
                "outputs": outputs,
                "build_records": sorted(
                    path.relative_to(reports).as_posix() for path in (reports / "plan9").rglob("*.build.json")
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return len(files)


def verify_archive(reports, *, require_records=False):
    """核对归档的可重建性：登记的生成记录所用的批次清单、输入、C 源与头文件都要在归档里且摘要一致。

    以生成记录和批次清单登记的对象为准，不以归档目录里扫到的文件为准。
    """
    manifest_path = reports / "csrc_manifest.json"
    if not manifest_path.is_file():
        return ["reports/csrc_manifest.json 缺失"]
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"reports/csrc_manifest.json 无法解析：{exc}"]
    root = reports / "csrc"
    digests = {entry["path"]: entry["sha256"] for entry in doc.get("files") or []}
    source_dir = Path(str(doc.get("source_dir") or "")).resolve()
    archived = {str(item.get("original")): str(item.get("archived")) for item in doc.get("dependencies") or []}
    problems = []
    for relative, digest in sorted(digests.items()):
        if not (root / relative).is_file():
            problems.append(f"归档文件缺失：{relative}")
        elif _hash_file(root / relative) != digest:
            problems.append(f"归档文件与清单摘要不一致：{relative}")
    outputs, paths = {}, set()
    for output in doc.get("outputs") or []:
        rel, asm = output.get("manifest"), output.get("asm")
        if not rel or rel in outputs or asm in paths:
            problems.append(f"汇编产物缺少独立批次或路径重复：{rel}，{asm}")
        if not asm or asm not in digests or digests[asm] != output.get("sha256"):
            problems.append(f"汇编产物未归档或摘要不一致：{rel}，{asm}")
        outputs[rel] = output
        paths.add(asm)

    def located(original):
        """原始路径在归档里的位置；既不在 C 源目录也不在依赖表里时返回 None。"""
        resolved = Path(str(original)).resolve()
        if str(source_dir) and resolved.is_relative_to(source_dir):
            return resolved.relative_to(source_dir).as_posix()
        return archived.get(str(resolved))

    def archived_input(original):
        relative = located(original)
        return root / relative if relative in digests else None

    def check(original, relative, digest, label):
        if relative is None or relative not in digests or not (root / relative).is_file():
            problems.append(f"{label}未归档：{original}")
        elif digest and digests[relative] != digest:
            problems.append(f"{label}归档后与生成时不同：{original}")

    directs = {}
    forwards = {}
    verified = set()
    batches = set()
    for batch in doc.get("batch_manifests") or []:
        rel = batch["manifest"]
        if rel in batches or batch.get("output") != outputs.get(rel, {}).get("asm"):
            problems.append(f"归档批次重复或汇编产物不匹配：{rel}")
        batches.add(rel)
        path = root / rel
        if not path.is_file():
            problems.append(f"归档的批次清单缺失：{batch['manifest']}")
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"归档的批次清单无法解析：{batch['manifest']}：{exc}")
            continue
        if _DIRECT_REPLAYS.keys() & data.keys() or any("direct_entry" in v for v in data.get("variants") or []):
            directs[batch["manifest"]] = data
        if ("forward_replay" in data or "forward_template" in data
                or any("forwarders" in v for v in data.get("variants") or [])):
            forwards[batch["manifest"]] = (batch, data)
        base = path.parent
        for include in data.get("include_dirs") or []:
            if not (base / include).resolve().is_dir():
                problems.append(f"{batch['manifest']}：包含目录未归档：{include}")
        for variant in data.get("variants") or []:
            source = (base / variant["input"]).resolve()
            try:
                relative = source.relative_to(root.resolve()).as_posix()
            except ValueError:
                relative = None
            if relative is None or relative not in digests or not source.is_file():
                problems.append(f"{batch['manifest']}：输入未归档：{variant['input']}")
            elif _hash_file(source) != digests[relative]:
                problems.append(f"{batch['manifest']}：归档的输入摘要与清单不一致：{variant['input']}")
    for rel in outputs.keys() - batches:
        problems.append(f"汇编产物缺少归档批次：{rel}")
    recorded = set()
    for record in sorted((reports / "plan9").rglob("*.build.json")):
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"生成记录无法解析：{record.name}：{exc}")
            continue
        batch = str(((data.get("inputs") or {}).get("batch_manifest") or {}).get("path") or "")
        if batch:
            relative = located(batch)
            check(batch, relative, None, f"{record.name}：批次清单")
            original = data.get("output") or {}
            if original.get("asm"):
                copy = outputs.get(relative, {})
                if (copy.get("original") != original["asm"]
                        or original.get("sha256") and copy.get("sha256") != original["sha256"]):
                    problems.append(f"{relative}：归档汇编与生成记录不一致：{record.name}")
                recorded.add(relative)
            try:
                direct = directs.get(relative, {})
                if direct:
                    import plan9_plan

                    if not direct.get("plan_digest") or direct["plan_digest"] != data["inputs"].get("plan_digest"):
                        raise ValueError("直调批次计划摘要不一致")
                    plan9_plan.verify_direct_entries(direct, data, locate=archived_input)
                replays = _direct_replays(direct, data)
                if direct:
                    for key, (_, label) in _DIRECT_REPLAYS.items():
                        expected = replays.get(key)
                        if (bool(expected) != (key in direct)
                                or expected and plan9_plan.digest_of(direct[key]) != plan9_plan.digest_of(expected)):
                            raise ValueError(f"{label}重建记录与入口来源不一致")
                    verified.add(relative)
            except (AttributeError, TypeError, KeyError, ValueError) as exc:
                problems.append(f"{record.name}：直调记录不匹配：{exc}")
            if relative in forwards:
                import plan9_plan

                summary, archived_batch = forwards[relative]
                try:
                    snapshot = plan9_plan.forward_snapshot(archived_batch, data)
                    digest = (data.get("inputs") or {}).get("plan_digest")
                    if (not snapshot or snapshot != archived_batch.get("forward_replay")
                            or not digest or digest != archived_batch.get("plan_digest")
                            or digest != summary.get("plan_digest")
                            or summary.get("entries") != [e["go_sig"] for e in snapshot["entries"]]):
                        raise ValueError("转发记录、入口或计划摘要不一致")
                    verified.add(relative)
                except (AttributeError, TypeError, KeyError, ValueError) as exc:
                    problems.append(f"{record.name}：转发记录不匹配：{exc}")
            elif (data.get("inputs") or {}).get("forward_template_sha256"):
                problems.append(f"{record.name}：缺少转发批次")
        for compiled in data.get("compiles") or []:
            if compiled.get("c_source"):
                check(compiled["c_source"], located(compiled["c_source"]), compiled.get("c_sha256"), f"{record.name}：C 源")
            for dependency in compiled.get("dependencies") or []:
                if dependency.get("kind") == SYSTEM_KIND or not dependency.get("path"):
                    continue
                check(dependency["path"], located(dependency["path"]), dependency.get("sha256"), f"{record.name}：依赖")
    # 独立归档可以只带 C 源树与清单。阶段 6 在原任务里还须逐批核对生成记录。
    if require_records:
        for rel in sorted(outputs.keys() - recorded):
            problems.append(f"汇编产物缺少生成记录：{rel}")
    problems.extend(f"{rel}：缺少匹配的直调记录" for rel in sorted(directs.keys() - verified))
    problems.extend(f"{rel}：缺少匹配的转发记录" for rel in sorted(forwards.keys() - verified))
    return problems


_SYMBOL_LINE = re.compile(r"^(TEXT|GLOBL)\s+(\S+?)\(SB\)\s*,?\s*(.*)$")
_DATA_LINE = re.compile(r"^DATA\s+(\S+?)\(SB\)/\d+\s*,\s*(.*)$")


def _assembly_code(text):
    """每个符号的 ABI 与机器码：TEXT 的标志、帧大小和指令序列，数据符号的大小与内容。

    注释、空行与文件头的生成信息不计；辅助函数和只读常量各自作为独立符号。
    """
    code, current = {}, None
    for line in strip_c_style_comments(text).splitlines():
        line = line.strip()
        if not line:
            continue
        match = _SYMBOL_LINE.match(line)
        if match:
            kind, name, rest = match.groups()
            current = name
            # DATA 可位于 GLOBL 前。后续声明不能覆盖已收集的数据或同名声明。
            code.setdefault(name, {"decl": [], "body": []})["decl"].append((kind, " ".join(rest.split())))
            continue
        # 字面量里的空格也是数据。含引号时保守地保留整行内部的空白。
        if '"' not in line and "'" not in line:
            line = " ".join(line.split())
        match = _DATA_LINE.match(line)
        if match:
            code.setdefault(match.group(1), {"decl": [], "body": []})["body"].append(line)
            current = None
            continue
        if current is not None:
            code[current]["body"].append(line)
    return code


def _assembly_differences(original, rebuilt):
    """逐符号比较两份汇编；返回 `(符号, 差异说明)` 列表。"""
    before, after = _assembly_code(original), _assembly_code(rebuilt)
    for name in sorted(set(before) - set(after)):
        yield name, "重建结果缺少这个符号"
    for name in sorted(set(after) - set(before)):
        yield name, "重建结果多出这个符号"
    for name in sorted(set(before) & set(after)):
        if before[name]["decl"] != after[name]["decl"]:
            yield name, f"声明不同：归档 {before[name]['decl']}，重建 {after[name]['decl']}"
        elif before[name]["body"] != after[name]["body"]:
            index = next(
                (position for position, pair in enumerate(zip(before[name]["body"], after[name]["body"])) if pair[0] != pair[1]),
                min(len(before[name]["body"]), len(after[name]["body"])),
            )
            old = before[name]["body"][index] if index < len(before[name]["body"]) else "<结束>"
            new = after[name]["body"][index] if index < len(after[name]["body"]) else "<结束>"
            yield name, f"第 {index + 1} 条指令或数据不同：归档 {old}，重建 {new}"


def rebuild_check(reports, scratch):
    """只凭归档在空目录里重编每个批次，逐符号比较 ABI、机器码、数据与辅助函数；返回问题列表。

    重建副本放在 `scratch` 下，禁用 Skill 自身的原语头目录，所以原任务目录、工作副本和原资产目录
    不可用时也必须得到相同的汇编。
    """
    manifest_path = reports / "csrc_manifest.json"
    if not manifest_path.is_file():
        return ["reports/csrc_manifest.json 缺失：先运行 migration_workspace.py patch 导出 C 源"]
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"reports/csrc_manifest.json 无法解析：{exc}"]
    scratch = Path(scratch)
    if scratch.exists() and any(scratch.iterdir()):
        return [f"重建目录不是空目录：{scratch}"]
    scratch.mkdir(parents=True, exist_ok=True)
    shutil.copytree(reports / "csrc", scratch / "csrc")
    env = {**os.environ, "C2PLAN9_NO_DEFAULT_INCLUDES": "1"}
    problems = []
    for batch in doc.get("batch_manifests") or []:
        if not batch.get("output"):
            continue
        relative = Path(batch["manifest"])
        output = scratch / _rebuilt_asm(relative)
        names = [re.sub(r"^func\s+(\w+).*", r"\1", signature) for signature in batch.get("entries") or []]
        label = f"{batch['manifest']}（入口：{', '.join(names) or relative.name}）"
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve().parent / "c2plan9.py"), "--batch", str(scratch / "csrc" / relative),
             "--output", str(output), "--clang", _clang_path(reports), "--build-record", str(output.with_suffix(".build.json"))],
            capture_output=True, text=True, env=env, cwd=scratch,
        )
        if proc.returncode != 0 or not output.is_file():
            problems.append(f"{label}：重建失败：{(proc.stderr or proc.stdout).strip()[-400:]}")
            continue
        original = reports / "csrc" / batch["output"]
        for symbol, detail in _assembly_differences(original.read_text(encoding="utf-8"), output.read_text(encoding="utf-8")):
            problems.append(f"{label}：重建结果与归档的汇编不一致，符号 {symbol}：{detail}")
    return problems


def check_rebuildable(reports):
    """阶段 6 闭合前的可重建性核对：先核对归档，再在临时空目录里实际重编比较。"""
    problems = verify_archive(reports, require_records=True)
    if problems:
        return problems
    reports = Path(reports)
    holding = reports.parent / "build" / "verify"
    holding.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rebuild-", dir=holding) as temp:
        return rebuild_check(reports, Path(temp))


def export_patch(project, reports, baseline_head, paths, csrc_dir=None):
    """基于临时 Git 索引导出文本改动补丁 `migration.patch`、二进制改动清单与可选 C 源码归档。"""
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

    # 空的 build/csrc 不得覆盖已经导出的 C 源码与清单。
    if csrc_dir is not None and any(p.is_file() for p in csrc_dir.rglob("*")):
        export_csrc(csrc_dir, reports)


def _enforce_patch_gate(work, project, source, allow_partial):
    """在导出补丁前联动阶段 5 发布门禁；显式开启 `--allow-partial` 时记录绕过状态。"""
    state_file = work / "reports" / "migration_state.json"
    if allow_partial:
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
        sys.stderr.write("WARNING: --allow-partial bypasses 阶段 5 验收门禁; 阶段 6 闭合会被拒绝。\n")
    elif state_file.is_file():
        from state_manager import evaluate_gate, load_state, save_state, set_partial_bypass
        state_doc = load_state(work)
        if state_doc.get("required_targets"):
            gate = evaluate_gate(state_doc, work, project, source)
            if not gate["passed"]:
                raise ValueError("Release gate blocked patch export:\n- " + "\n- ".join(gate["failures"]))
        if set_partial_bypass(state_doc, "patch", False):
            save_state(work, state_doc)


def main():
    """命令行入口：处理 init / check / patch 动作并维护原码只读与门禁校验。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "check", "patch"))
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--path", action="append", default=[], help="Optional filter: migration file relative to source copy (defaults to all changes vs baseline)")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help=(
            "绕过门禁导出草稿补丁；需设置 KUNPENG_MIGRATION_ALLOW_PARTIAL=1，"
            "且用过之后阶段 6 闭合会被拒绝"
        ),
    )
    args = parser.parse_args()
    try:
        source, work = args.source.resolve(strict=True), args.work_dir.resolve()
        if not source.is_dir() or source.is_relative_to(work) or work.is_relative_to(source):
            raise ValueError("The original source and work directory must be separate")
        reports = work / "reports"
        record = reports / "source_baseline.json"
        # 副本放在 $WORK_DIR/source/<源码目录名>，PROJECT_ROOT 由此保留真实项目名（与 CPP Skill 一致）
        project = work / "source" / source.name
        data = {}
        if args.action != "init":
            data = json.loads(record.read_text(encoding="utf-8"))
            project = Path(data.get("project") or (work / "source"))  # 旧工作目录的副本直接放在 $WORK_DIR/source
        if any(p.is_symlink() for p in (project, project.parent, reports, record)):
            raise ValueError("The source copy and baseline report paths must not be symbolic links")
        if args.action == "init":
            reports.mkdir(parents=True, exist_ok=True)
            initialize(source, project, record)
            print(project)
            return

        if source != Path(data["source"]):
            raise ValueError("This work directory belongs to a different original source")
        require_unchanged(source, data["entries"], snapshot_mode=data.get("snapshot_mode"))
        if args.action == "patch":
            if not (project / ".git").is_dir() or (project / ".git").is_symlink():
                raise ValueError("Expected the private migration repository")
            _enforce_patch_gate(work, project, source, args.allow_partial)
            export_patch(project, reports, data["head"], args.path, csrc_dir=work / "build" / "csrc")
        print("Original source matches the migration baseline.")
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
