#!/usr/bin/env python3
"""隔离工作副本管理与补丁导出：保持原始源码只读，在私有副本中迁移并导出干净补丁。"""

import argparse
import json
import os
from pathlib import Path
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

from script_common import hash_file_sha256, load_json_dict, now_iso  # noqa: E402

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


ARCHIVED_DEPENDENCIES = "_deps"
# 生成记录里需要随 C 源一起归档的依赖：库原语头来自 Skill 自身，系统头来自工具链。
ARCHIVED_KINDS = ("layout-header", "project-header", "other-header", "source")


def _archived_dependencies(reports):
    """从生成记录里收集 C 源目录之外的头文件依赖，返回 `{原始路径: (归档相对路径, 摘要)}`。"""
    found = {}
    for record in sorted((reports / "plan9").rglob("*.build.json")):
        try:
            doc = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for compiled in doc.get("compiles") or []:
            for dependency in compiled.get("dependencies") or []:
                kind = dependency.get("kind")
                if kind not in ARCHIVED_KINDS[:3] or not dependency.get("path"):
                    continue
                source = Path(dependency["path"])
                if not source.is_file():
                    continue
                digest = _hash_file(source)
                # 同名不同内容的头文件用摘要前缀区分，避免归档时互相覆盖。
                name = source.name
                for other, (rel, other_digest) in found.items():
                    if Path(rel).name == name and other_digest != digest:
                        name = f"{digest[:12]}-{source.name}"
                        break
                found[str(source)] = (f"{ARCHIVED_DEPENDENCIES}/{name}", digest)
    return found


def verify_archive(reports):
    """核对归档的可重建性：批次清单引用的输入与包含目录、生成记录里的依赖，都要在归档里且摘要一致。"""
    manifest_path = reports / "csrc_manifest.json"
    if not manifest_path.is_file():
        return ["reports/csrc_manifest.json 缺失"]
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"reports/csrc_manifest.json 无法解析：{exc}"]
    root = reports / "csrc"
    digests = {entry["path"]: entry["sha256"] for entry in doc.get("files") or []}
    problems = []
    for batch in doc.get("batch_manifests") or []:
        path = root / batch["manifest"]
        if not path.is_file():
            problems.append(f"归档的批次清单缺失：{batch['manifest']}")
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"归档的批次清单无法解析：{batch['manifest']}：{exc}")
            continue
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
    for record in sorted((reports / "plan9").rglob("*.build.json")):
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"生成记录无法解析：{record.name}：{exc}")
            continue
        for compiled in data.get("compiles") or []:
            for dependency in compiled.get("dependencies") or []:
                kind = dependency.get("kind")
                if kind in ("system-header", "library-header") or not dependency.get("path"):
                    continue
                source = Path(dependency["path"])
                if kind == "source":
                    # C 源按原目录结构归档，按文件名在归档里查找。
                    archived = next((item for item in sorted(root.rglob(source.name)) if item.is_file()), None)
                else:
                    candidates = [root / source.name, root / ARCHIVED_DEPENDENCIES / source.name,
                                  root / f"{str(dependency.get('sha256'))[:12]}-{source.name}"]
                    archived = next((item for item in candidates if item.is_file()), None)
                if archived is None:
                    problems.append(f"{record.name}：依赖未归档：{source}")
                elif dependency.get("sha256") and _hash_file(archived) != dependency["sha256"]:
                    problems.append(f"{record.name}：归档的依赖与生成时不同：{source}")
    return problems


def export_csrc(csrc_dir, reports):
    """归档 `$WORK_DIR/build/csrc` 下的 freestanding C 源码到 `reports/csrc/` 并写出溯源清单。

    c2plan9 内核 C 源码位于工作副本外，不会进入 migration.patch；随报告导出可保证 `*_arm64.s` 可复现。
    嵌套目录下的批次清单逐个登记；生成记录里位于 C 源目录之外的头文件依赖一并归档到 `_deps/`。
    """
    dest = reports / "csrc"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    files = []
    for src in sorted(path for path in csrc_dir.rglob("*") if path.is_file()):
        rel = src.relative_to(csrc_dir).as_posix()
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        files.append({
            "path": rel,
            "bytes": src.stat().st_size,
            "sha256": _hash_file(src),
        })
    dependencies = _archived_dependencies(reports)
    for source, (relative, digest) in sorted(dependencies.items()):
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        files.append({"path": relative, "bytes": target.stat().st_size, "sha256": digest})
    manifests = []
    clang = _clang_path(reports)
    for mf in sorted(path for path in csrc_dir.rglob("*_batch.json") if path.is_file()):
        try:
            doc = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        rel = mf.relative_to(csrc_dir).as_posix()
        # 嵌套目录下的清单先进入所在目录再重建；顶层清单直接在 reports/csrc 下执行。
        parent = "/" + Path(rel).parent.as_posix() if Path(rel).parent != Path(".") else ""
        # 归档里的批次清单改用归档内的依赖目录，重建时不再依赖任务目录的其他位置。
        if doc.get("include_dirs") and dependencies:
            doc["include_dirs"] = [os.path.relpath(dest / ARCHIVED_DEPENDENCIES, (dest / rel).parent)]
            (dest / rel).write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            files = [entry for entry in files if entry["path"] != rel]
            files.append({"path": rel, "bytes": (dest / rel).stat().st_size, "sha256": _hash_file(dest / rel)})
        manifests.append({
            "manifest": rel,
            "output_s": doc.get("output_s"),
            "plan_digest": doc.get("plan_digest"),
            "entries": [variant.get("go_sig") for variant in doc.get("variants") or []],
            "regenerate": (
                f"cd reports/csrc{parent} && python3 -B \"$SKILL_DIR/scripts/c2plan9.py\" "
                f"--batch {Path(rel).name} --go \"$PROJECT_GO\" --clang {shlex.quote(clang)}"
            ),
        })
    (reports / "csrc_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": now_iso(),
                "source_dir": str(csrc_dir),
                "files": files,
                "batch_manifests": manifests,
                "dependencies": [
                    {"original": source, "archived": relative, "sha256": digest}
                    for source, (relative, digest) in sorted(dependencies.items())
                ],
                "build_records": sorted(path.relative_to(reports).as_posix() for path in (reports / "plan9").rglob("*.build.json")),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return len(files)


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
