#!/usr/bin/env python3
"""阶段 1 环境与构建工具检测脚本。"""

import argparse
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# 遍历工程文件时跳过的目录名（版本控制、构建产物、依赖缓存）
EXCLUDED_DIRS = {".git", ".svn", "build", "out", "node_modules", "__pycache__"}
# 单文件读取上限 2 MiB，避免误读大型生成文件
MAX_TEXT_BYTES = 2 * 1024 * 1024
BUILD_SYSTEMS = ("bazel", "cmake", "make", "blade", "scons")
# 从工具 --version 输出中提取 x.y(.z) 格式版本号
VERSION_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+){1,3})(?![\w.])")
# 各构建系统需要检查的命令行工具（Blade 运行依赖 Python3）
SYSTEM_TOOLS = {
    "bazel": ("bazel",),
    "cmake": ("cmake",),
    "make": ("make",),
    "blade": ("blade", "python3"),
    "scons": ("scons",),
}


def utc_now():
    """返回当前 UTC 时间的 ISO-8601 字符串。"""
    return datetime.now(timezone.utc).isoformat()


def _contains(parent, child):
    """判断 child 路径是否位于 parent 目录内。"""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_paths(project_root, work_dir):
    """校验工程目录与工作目录，确保两者互不包含并在工作目录下初始化 reports/ 和 logs/。"""
    project = Path(project_root).expanduser().resolve(strict=True)
    if not project.is_dir():
        raise ValueError("project-root must be an existing directory")
    work = Path(work_dir).expanduser().resolve()
    if _contains(project, work) or _contains(work, project):
        raise ValueError("work-dir must be outside and must not contain project-root")
    work.mkdir(parents=True, exist_ok=True)
    for name in ("reports", "logs"):
        folder = work / name
        if folder.is_symlink() or not _contains(work, folder.resolve()):
            raise ValueError("work directory outputs must stay inside work-dir")
        folder.mkdir(exist_ok=True)
    # 探测工作目录是否具备实际文件写入权限
    with tempfile.TemporaryFile(dir=work):
        pass
    return project, work


def iter_files(root, max_files=None):
    """递归遍历工程下的普通文件，跳过软链接与构建产物目录。"""
    if max_files is not None and max_files < 1:
        raise ValueError("max-files must be positive")
    count = 0

    def fail(exc):
        raise exc

    for folder, directories, names in os.walk(root, followlinks=False, onerror=fail):
        directories[:] = sorted(
            name for name in directories
            if name not in EXCLUDED_DIRS
            and not name.startswith(("bazel-", "cmake-build-"))
            and not (Path(folder) / name).is_symlink()
        )
        for name in sorted(names):
            path = Path(folder) / name
            if path.is_symlink() or not path.is_file():
                continue
            count += 1
            if max_files is not None and count > max_files:
                raise ValueError("file scan exceeded max-files; increase the limit and retry")
            yield path


def read_text(path):
    """按 UTF-8 读取文本文件；读取失败或超过大小上限时返回 None。"""
    try:
        with Path(path).open("rb") as handle:
            content = handle.read(MAX_TEXT_BYTES + 1)
    except OSError:
        return None
    if len(content) > MAX_TEXT_BYTES:
        return None
    return content.decode("utf-8-sig", errors="replace")


def atomic_write_text(path, content):
    """通过同目录临时文件原子写入文本，避免异常中断留下残缺文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("refusing to overwrite a symbolic link: %s" % path)
    descriptor, temporary = tempfile.mkstemp(prefix=".%s-" % path.name, dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def run_command(argv, cwd=None, timeout=10, log_dir=None):
    """执行外部命令并捕获输出与退出码，可选将原始输出落盘到日志目录。"""
    if not argv or timeout <= 0:
        raise ValueError("command and a positive timeout are required")
    arguments = [str(item) for item in argv]
    result = {"argv": arguments, "returncode": None, "output": "", "error": None, "log_path": None}
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.run(
                arguments, cwd=cwd, env=os.environ.copy(), stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT, timeout=timeout,
                shell=False, check=False,
            )
            result["returncode"] = process.returncode
        except subprocess.TimeoutExpired:
            result["error"] = "command timed out after %s seconds" % timeout
        except OSError as exc:
            result["error"] = str(exc)
        output.seek(0)
        text = output.read().decode("utf-8", errors="replace")
    # 限制嵌入 JSON 的输出长度，完整输出保存在命令日志文件中
    result["output"] = text[:32768]
    if len(text) > 32768:
        result["output_truncated"] = True
    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        key = re.sub(r"\W", "_", "_".join(arguments))[-80:]
        log_path = log_dir / ("command-%s.log" % key)
        atomic_write_text(log_path, json.dumps(result["argv"], ensure_ascii=False) + "\n" + text)
        result["log_path"] = str(log_path)
    return result


def normalized_arch(value):
    """归一化架构名称，将 arm64/aarch64、amd64/x86_64 统一映射。"""
    value = str(value).lower()
    if "aarch64" in value or "arm64" in value:
        return "aarch64"
    if "x86_64" in value or "amd64" in value:
        return "x86_64"
    return value


def find_mount_point(path):
    """向上查找路径所在的文件系统挂载点。"""
    current = Path(path).resolve()
    while not os.path.ismount(current) and current.parent != current:
        current = current.parent
    return str(current)


def check_disk_space(project, files):
    """统计项目代码大小（排除 .git/build/out 等目录）并按 max(代码大小×5, 1GB) 评估所在分区可用空间。"""
    total_bytes = 0
    for path in files:
        try:
            total_bytes += path.stat().st_size
        except OSError:
            pass
    project_mb = max(1, math.ceil(total_bytes / (1024 * 1024))) if total_bytes > 0 else 0
    required_mb = max(project_mb * 5, 1024)
    usage = shutil.disk_usage(project)
    free_mb = usage.free // (1024 * 1024)
    sufficient = free_mb >= required_mb
    return {
        "mount_point": find_mount_point(project),
        "project_size_mb": project_mb,
        "free_mb": free_mb,
        "free_gb": round(usage.free / (1024 ** 3), 2),
        "required_mb": required_mb,
        "required_gb": round(required_mb / 1024, 2),
        "shortfall_mb": 0 if sufficient else (required_mb - free_mb),
        "sufficient": sufficient,
    }


def detect_build_system(root, files):
    """扫描构建标志文件识别构建系统，优先采用工程根目录下的标志。"""
    names = {path.name for path in files}
    candidates, root_candidates = set(), set()
    # 1. 按固定文件名匹配构建系统标志
    for system, markers in {
        "bazel": {".bazelversion", ".bazelrc", "WORKSPACE", "WORKSPACE.bazel", "MODULE.bazel", "BUILD.bazel"},
        "cmake": {"CMakeLists.txt", "CMakePresets.json"},
        "make": {"Makefile", "makefile", "GNUmakefile"},
        "blade": {"BLADE_ROOT", "BLADE"},
        "scons": {"SConstruct", "SConscript"},
    }.items():
        if names.intersection(markers):
            candidates.add(system)
        if any((root / marker).is_file() and not (root / marker).is_symlink() for marker in markers):
            root_candidates.add(system)
    # 2. 按文件后缀匹配 .cmake / .mk
    for system, suffix in (("cmake", ".cmake"), ("make", ".mk")):
        matches = [path for path in files if path.suffix.lower() == suffix]
        if matches:
            candidates.add(system)
        if any(path.parent == root for path in matches):
            root_candidates.add(system)
    # 3. BUILD 文件在 Bazel 和 Blade 中同名，通过 load() 等语法特征区分
    if "BUILD" in names and not candidates.intersection({"bazel", "blade"}):
        build_texts = [read_text(path) for path in files if path.name == "BUILD"]
        readable = [text for text in build_texts if text is not None]
        if any(text and re.search(r"\bload\s*\(", text) for text in readable):
            candidates.add("bazel")
        elif any(text and re.search(r"\b(?:cc_library|cc_binary)\s*\(", text) for text in readable):
            candidates.update({"bazel", "blade"})
        elif build_texts and not readable:
            candidates.update({"bazel", "blade"})
    root_build = root / "BUILD"
    if root_build.is_file() and not root_build.is_symlink() and not root_candidates.intersection({"bazel", "blade"}):
        text = read_text(root_build)
        if text is not None and re.search(r"\bload\s*\(", text):
            root_candidates.add("bazel")
        elif text is not None and re.search(r"\b(?:cc_library|cc_binary)\s*\(", text):
            root_candidates.update({"bazel", "blade"})
        elif text is None:
            root_candidates.update({"bazel", "blade"})
    # 优先使用根目录候选；根目录无标志文件时退回全工程候选
    primary = set(root_candidates or candidates)
    # Blade 底层基于 SCons，同时检出时以 Blade 为准
    if {"blade", "scons"} <= primary:
        primary.discard("scons")
    build = {
        "candidates": sorted(candidates),
        "root_candidates": sorted(root_candidates),
        "primary_candidates": sorted(primary),
        "selected": primary.pop() if len(primary) == 1 else None,
    }
    return build


def query_tool(name, timeout, log_dir, compiler=False):
    """查询单个命令的安装路径与版本号；若为编译器则额外查询 -dumpmachine 目标三元组。"""
    path = shutil.which(name)
    entry = {
        "name": name,
        "path": path,
        "available": bool(path),
        "version": None,
        "query_status": "missing" if not path else "pending",
    }
    if not path:
        return entry
    response = run_command([path, "--version"], timeout=timeout, log_dir=log_dir)
    entry["query"] = response
    entry["query_status"] = "ok" if response.get("returncode") == 0 else "failed"
    match = VERSION_RE.search(response.get("output", ""))
    if match and entry["query_status"] == "ok":
        entry["version"] = match.group(1)
    if compiler:
        target = run_command([path, "-dumpmachine"], timeout=timeout, log_dir=log_dir)
        entry["target_query"] = target
        lines = target.get("output", "").strip().splitlines()
        entry["target"] = lines[0] if target.get("returncode") == 0 and lines else None
    return entry


def check_environment(args, project, work):
    """汇总系统环境基线、磁盘可用空间、构建系统识别结果与对应工具的已安装版本。"""
    log_dir = work / "logs" / "environment"
    files = list(iter_files(project, max_files=args.max_files))
    result = {
        "stage": 1,
        "execution_status": "in_progress",
        "project_root": str(project),
        "checked_at": utc_now(),
        "inputs": {
            "project_root": str(project),
            "build_system": args.build_system,
            "target_arch": args.target_arch,
            "max_files": args.max_files,
        },
        "environment": {},
        "disk": {},
        "build_system": {},
        "tools": {},
    }
    # 收集操作系统、内核、架构与 glibc 版本
    env = result["environment"]
    env.update({
        "os": platform.platform(),
        "system": platform.system(),
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "target_architecture": args.target_arch,
        "host_matches_target": normalized_arch(platform.machine()) == normalized_arch(args.target_arch),
    })
    if platform.system() == "Linux":
        try:
            distribution = platform.freedesktop_os_release()
            env["os"] = distribution.get("PRETTY_NAME", env["os"])
        except (OSError, AttributeError):
            pass
    name, version = platform.libc_ver()
    env["libc"] = {"name": name or None, "version": version or None}
    if platform.system() == "Linux" and not version:
        ldd = shutil.which("ldd")
        if ldd:
            response = run_command([ldd, "--version"], timeout=args.timeout, log_dir=log_dir)
            env["libc"]["query"] = response
            match = VERSION_RE.search(response.get("output", ""))
            if match and response.get("returncode") == 0:
                env["libc"] = {"name": "glibc", "version": match.group(1), "query": response}
    # 检查项目代码大小与所在分区可用磁盘空间
    result["disk"] = check_disk_space(project, files)
    # 查询基础 C/C++ 编译器版本
    for name in ("gcc", "g++"):
        result["tools"][name] = query_tool(name, args.timeout, log_dir, compiler=True)
    # 识别构建系统并按需查询对应构建工具版本
    build = detect_build_system(project, files)
    if args.build_system:
        build["selected"] = args.build_system
        build["selection_source"] = "argument"
    result["build_system"] = build
    systems = [build["selected"]] if build["selected"] else build["primary_candidates"]
    for system in systems:
        for tool in SYSTEM_TOOLS.get(system, ()):
            if tool not in result["tools"]:
                result["tools"][tool] = query_tool(tool, args.timeout, log_dir)
    return result


def parser():
    """构建命令行参数解析器。"""
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("--project-root", required=True, help="待迁移工程根目录")
    command.add_argument("--work-dir", required=True, help="迁移工作目录（位于工程目录外）")
    command.add_argument("--build-system", choices=BUILD_SYSTEMS, help="显式指定构建系统")
    command.add_argument("--target-arch", default="aarch64", choices=("aarch64", "arm64", "x86_64", "amd64"))
    command.add_argument("--timeout", type=float, default=10, help="单条工具版本查询超时秒数")
    command.add_argument("--max-files", type=int, default=None, help="工程文件遍历数量上限")
    return command


def main(argv=None):
    """脚本主入口：执行环境检测，保存完整 JSON 并向 stdout 输出单行摘要。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        args = parser().parse_args(argv)
        if args.timeout <= 0 or (args.max_files is not None and args.max_files <= 0):
            raise ValueError("timeout and max-files must be positive")
        project, work = validate_paths(args.project_root, args.work_dir)
        result = check_environment(args, project, work)
        result["execution_status"] = "completed"
        result_path = work / "reports" / "environment_result.json"
        atomic_write_text(result_path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        summary = {
            "execution_status": "completed",
            "build_system": result["build_system"].get("selected"),
            "build_system_candidates": result["build_system"]["primary_candidates"],
            "tools": {name: entry["version"] for name, entry in result["tools"].items()},
            "disk": result["disk"],
            "result_file": str(result_path),
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except ValueError as error:
        print(json.dumps({"execution_status": "failed", "error": str(error)}, ensure_ascii=False))
        return 2
    except Exception as error:
        print(json.dumps({"execution_status": "failed", "error": str(error)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
