#!/usr/bin/env python3
"""阶段 1：检查环境及构建工具。"""

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile

EXCLUDED_DIRS = {".git", ".svn", "build", "out", "node_modules", "__pycache__"}
MAX_TEXT_BYTES = 2 * 1024 * 1024
BUILD_SYSTEMS = ("bazel", "cmake", "make", "blade", "scons")
VERSION_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+){1,3})(?![\w.])")
MARKERS = {
    ".bazelversion", ".bazelrc", "WORKSPACE", "WORKSPACE.bazel", "MODULE.bazel",
    "BUILD", "BUILD.bazel", "BLADE_ROOT", "BLADE", "CMakeLists.txt",
    "CMakePresets.json", "CMakeUserPresets.json", "CMakeCache.txt",
    "Makefile", "makefile", "GNUmakefile", "SConstruct", "SConscript",
    "Jenkinsfile", "Dockerfile", "requirements.txt", "conanfile.txt",
    "conanfile.py", "protobuf-version.h",
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _contains(parent, child):
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_paths(project_root, work_dir):
    """校验工程与工作目录，返回绝对路径。"""
    project = Path(project_root).expanduser().resolve(strict=True)
    work = Path(work_dir).expanduser().resolve()
    if not project.is_dir():
        raise ValueError("project-root must be an existing directory")
    if _contains(project, work) or _contains(work, project):
        raise ValueError("work-dir must be outside and must not contain project-root")
    work.mkdir(parents=True, exist_ok=True)
    for name in ("reports", "logs"):
        folder = work / name
        if folder.is_symlink() or not _contains(work, folder.resolve()):
            raise ValueError("work directory outputs must stay inside work-dir")
        folder.mkdir(exist_ok=True)
    with tempfile.TemporaryFile(dir=work):
        pass
    return project, work


def iter_files(root, max_files=None):
    """按固定顺序遍历工程文件，跳过构建目录和软链接。"""
    if max_files is not None and max_files < 1:
        raise ValueError("max-files must be positive")
    count = 0
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs
            if d not in EXCLUDED_DIRS and not d.startswith(("bazel-", "cmake-build-"))
            and not (Path(folder) / d).is_symlink()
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
    with Path(path).open("rb") as handle:
        content = handle.read(MAX_TEXT_BYTES + 1)
    if len(content) > MAX_TEXT_BYTES:
        raise ValueError("text file exceeds 2 MiB: %s" % path)
    return content.decode("utf-8-sig", errors="replace")


def atomic_write_text(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("refusing to overwrite a symbolic link: %s" % path)
    fd, tmp = tempfile.mkstemp(prefix=".%s-" % path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_write_json(path, data):
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _scrub(text):
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", str(text))
    return re.sub(r"(?i)([?&](?:token|password|secret|access_token)=)[^&\s]+", r"\1[redacted]", text)


def run_command(argv, cwd=None, timeout=10, log_dir=None):
    """执行命令并记录日志，返回前 2048 个字符的输出。"""
    if not argv or timeout <= 0:
        raise ValueError("command and a positive timeout are required")
    args = [str(x) for x in argv]
    res = {"argv": [_scrub(x) for x in args], "returncode": None, "output": "", "error": None, "log_path": None}
    env = os.environ.copy()
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=subprocess.STDOUT, timeout=timeout, shell=False, check=False)
            res["returncode"] = proc.returncode
        except subprocess.TimeoutExpired:
            res["error"] = "command timed out after %s seconds" % timeout
        except OSError as exc:
            res["error"] = str(exc)
        out.seek(0)
        text = _scrub(out.read().decode("utf-8", errors="replace"))
    res["output"] = text[:2048]
    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(json.dumps({"argv": res["argv"], "cwd": str(cwd or "")}, sort_keys=True).encode()).hexdigest()[:12]
        log_path = log_dir / ("command-%s.log" % key)
        atomic_write_text(log_path, text)
        res["log_path"] = str(log_path)
    return res


def markdown_cell(value):
    return str(value if value is not None else "-").replace("|", "\\|").replace("\r", "").replace("\n", "<br>")


def pending_markdown(items, category):
    if not items:
        return "# %s\n\n无待确认项\n" % category
    lines = ["# %s" % category, ""]
    q = lambda v: json.dumps(str(v), ensure_ascii=False)
    for item in items:
        lines.extend(["```yaml", "- id: %s" % q(item["id"]), "  category: %s" % q(item.get("category", category)),
                      "  question: %s" % q(item["question"]), "  options:"])
        for opt in item.get("options") or [{"id": "review", "label": "补充信息后继续"}, {"id": "abort", "label": "中止"}]:
            lines.extend(["    - id: %s" % q(opt["id"]), "      label: %s" % q(opt["label"])])
        if item.get("context"):
            lines.append("  context: %s" % q(item["context"]))
        if item.get("priority"):
            lines.append("  priority: %s" % q(item["priority"]))
        lines.extend(["```", ""])
    return "\n".join(lines)


def version_tuple(value):
    m = re.fullmatch(r"\s*[vV]?(\d+(?:\.\d+){0,3})\s*", str(value))
    return tuple(map(int, m.group(1).split("."))) if m else None


def compare_versions(actual, required, operator="=="):
    left, right = version_tuple(actual), version_tuple(required)
    if left is None or right is None or operator not in ("==", ">=", ">", "<=", "<"):
        return None
    n = max(len(left), len(right))
    left += (0,) * (n - len(left))
    right += (0,) * (n - len(right))
    return {"==": left == right, ">=": left >= right, ">": left > right, "<=": left <= right, "<": left < right}[operator]


def normalized_arch(value):
    v = str(value).lower()
    return "aarch64" if ("aarch64" in v or "arm64" in v) else ("x86_64" if ("x86_64" in v or "amd64" in v) else v)


def source(path, root, line=None):
    try:
        name = str(path.relative_to(root)).replace("\\", "/")
    except ValueError:
        name = str(path)
    return {"path": name, "line": line} if line else {"path": name}


def requirement(value, origin, operator="=="):
    return {"version": value, "operator": operator, "source": origin, "resolved": version_tuple(value) is not None}


def _literal(value):
    v = str(value).strip().strip("\"'")
    return v if v and not any(c in v for c in "$;`\n") else None


def _config_text(path, text):
    """剥离行注释与 CMake 块注释，保留行号。"""
    if Path(path).name == "CMakeLists.txt" or Path(path).suffix.lower() == ".cmake":
        text = re.sub(r"#\[(=*)\[[\s\S]*?\]\1\]", lambda m: "\n" * m.group(0).count("\n"), text)
    lines = []
    for line in text.splitlines():
        out, idx, quote = [], 0, ""
        while idx < len(line):
            ch = line[idx]
            if quote:
                out.append(ch)
                if ch == "\\" and idx + 1 < len(line):
                    idx += 1
                    out.append(line[idx])
                elif ch == quote:
                    quote = ""
            elif ch in "\"'":
                quote = ch
                out.append(ch)
            elif ch == "#":
                break
            else:
                out.append(ch)
            idx += 1
        lines.append("".join(out))
    return "\n".join(lines)


def _read_config_files(root, files, problems):
    configs = {}
    def collect(p):
        try:
            configs[str(p)] = read_text(p)
        except (OSError, ValueError) as exc:
            problems.append({"source": source(p, root), "detail": "Configuration unreadable: " + str(exc)})
    for p in files:
        if (p.name in MARKERS or p.suffix.lower() in (".cmake", ".mk", ".bzl", ".bazel", ".blade", ".yml", ".yaml")
                or p.name.lower().startswith(("dockerfile", "build.sh"))):
            collect(p)
    for base in (root, root / "build", root / "out", root / "cmake-build-debug", root / "cmake-build-release"):
        cache = base / "CMakeCache.txt"
        if cache.is_file() and not cache.is_symlink():
            collect(cache)
    return configs


def detect_build_system(root, files, configs):
    names = {p.name for p in files}
    candidates, root_candidates = set(), set()
    for sys_name, markers in {
        "bazel": {".bazelversion", "WORKSPACE", "WORKSPACE.bazel", "MODULE.bazel", "BUILD.bazel"},
        "cmake": {"CMakeLists.txt", "CMakePresets.json"},
        "make": {"Makefile", "makefile", "GNUmakefile"},
        "blade": {"BLADE_ROOT", "BLADE"},
        "scons": {"SConstruct", "SConscript"},
    }.items():
        if names.intersection(markers):
            candidates.add(sys_name)
        if any((root / m).is_file() and not (root / m).is_symlink() for m in markers):
            root_candidates.add(sys_name)
    for sys_name, suffix in (("cmake", ".cmake"), ("make", ".mk")):
        matches = [p for p in files if p.suffix.lower() == suffix]
        if matches:
            candidates.add(sys_name)
        if any(p.parent == root for p in matches):
            root_candidates.add(sys_name)
    if "BUILD" in names and not candidates.intersection({"bazel", "blade"}):
        texts = [_config_text(p, t) for p, t in configs.items() if Path(p).name == "BUILD"]
        if any(re.search(r"\bload\s*\(", t) for t in texts):
            candidates.add("bazel")
        elif any(re.search(r"\b(?:cc_library|cc_binary)\s*\(", t) for t in texts):
            candidates.update({"bazel", "blade"})
    primary = set(root_candidates or candidates)
    if {"blade", "scons"} <= primary:
        primary.discard("scons")
    if len(primary) > 1 and "cmake" in primary and (root / "CMakeLists.txt").is_file() and "bazel" not in primary and "blade" not in primary:
        selected = "cmake"
    else:
        selected = next(iter(primary)) if len(primary) == 1 else None
    return {"selected": selected, "candidates": sorted(candidates), "root_candidates": sorted(root_candidates),
            "requirements": {}, "compilers": {}, "unresolved": []}


def _bazel_requirement(root, configs):
    bv = root / ".bazelversion"
    if bv.is_file() and not bv.is_symlink():
        ver = configs.get(str(bv), "").strip()
        if ver:
            return requirement(ver, source(bv, root))
    for name in ("WORKSPACE", "WORKSPACE.bazel", "MODULE.bazel", ".bazelrc"):
        p = root / name
        text = _config_text(p, configs.get(str(p), ""))
        m = re.search(r"\b(bazel_version|minimum_bazel(?:_version)?|BAZEL_VERSION)\s*(?:=|:)\s*[\"']?([\w.+-]+)", text)
        if m:
            return requirement(m.group(2), source(p, root), ">=" if m.group(1).startswith("minimum") else "==")
    return None


def _extract_tool_requirements(text, origin, build):
    variables = {
        "MIN_GCC_VERSION": ("gcc", ">="), "GCC_MIN_VERSION": ("gcc", ">="), "GCC_VERSION": ("gcc", "=="),
        "MIN_MAKE_VERSION": ("make", ">="), "MAKE_MIN_VERSION": ("make", ">="), "MAKE_VERSION": ("make", "=="),
        "MIN_NINJA_VERSION": ("ninja", ">="), "NINJA_VERSION": ("ninja", "=="),
        "MIN_SCONS_VERSION": ("scons", ">="), "SCONS_VERSION": ("scons", "=="),
        "MIN_BLADE_VERSION": ("blade", ">="), "BLADE_VERSION": ("blade", "=="),
    }
    for var, (tool, op) in variables.items():
        m = re.search(r"(?m)^\s*" + var + r"\s*(?:\?=|:=|=|:)\s*([^#\r\n]+)", text) or re.search(r"(?i)set\s*\(\s*" + var + r"\s+([^\s)]+)", text)
        if not m:
            continue
        val = m.group(1).strip().strip("\"'")
        c = re.fullmatch(r"(>=|<=|==|>|<)?\s*(\d+(?:\.\d+){0,3})", val)
        if c:
            build["requirements"][tool] = requirement(c.group(2), origin, c.group(1) or op)


def parse_build_config(root, files, configs, requested=None, toolchain_path=None):
    build = detect_build_system(root, files, configs)
    if requested:
        build["selected"] = requested
        build["selection_source"] = "argument"
    system = build["selected"]
    if system is None:
        return build
    if system == "bazel":
        req = _bazel_requirement(root, configs)
        if req:
            build["requirements"]["bazel"] = req
    elif system == "cmake":
        cm = root / "CMakeLists.txt"
        text = _config_text(cm, configs.get(str(cm), ""))
        m = re.search(r"(?i)cmake_minimum_required\s*\(\s*VERSION\s+([^\s)]+)", text)
        if m:
            build["requirements"]["cmake"] = requirement(m.group(1).strip("\"'").split("...")[0], source(cm, root), ">=")
        if toolchain_path and Path(toolchain_path).is_file():
            build["toolchain_file"] = str(Path(toolchain_path).resolve())
    for name, raw in sorted(configs.items()):
        p = Path(name)
        if p.parent != root and p.name != "CMakeCache.txt":
            continue
        text = _config_text(p, raw)
        _extract_tool_requirements(text, source(p, root), build)
        if system == "cmake":
            for key, comp in (("CMAKE_C_COMPILER", "cc"), ("CMAKE_CXX_COMPILER", "cxx")):
                m = (re.search(r"(?m)^" + key + r":[^=]+=([^\r\n]+)", text) if p.name == "CMakeCache.txt"
                     else re.search(r"(?i)set\s*\(\s*" + key + r'\s+("[^"]*"|[^\s)]+)', text))
                if m and _literal(m.group(1)):
                    build["compilers"][comp] = {"value": _literal(m.group(1)), "source": source(p, root)}
            m = re.search(r"(?m)^CMAKE_GENERATOR:[^=]+=([^\r\n]+)", text)
            if m:
                build["generator"] = m.group(1).strip()
        elif system == "make" and p.name in ("Makefile", "makefile", "GNUmakefile"):
            for m in re.finditer(r"(?m)^\s*(CC|CXX)\s*(?:\?=|:=|=)\s*([^#\r\n]+)", text):
                val = _literal(m.group(2))
                if val:
                    build["compilers"]["cc" if m.group(1) == "CC" else "cxx"] = {"value": val, "source": source(p, root)}
    return build


def detect_protobuf(root, files, configs):
    evidence, versions, unread = [], [], []
    for p in files:
        if p.suffix == ".proto":
            evidence.append(source(p, root))
        elif p.name in ("protobuf-version.h", "common.h") and "protobuf" in str(p).lower():
            evidence.append(source(p, root))
            try:
                text = read_text(p)
            except (OSError, ValueError) as exc:
                unread.append({"source": source(p, root), "detail": str(exc)})
                continue
            m = re.search(r"#\s*define\s+(?:GOOGLE_)?PROTOBUF_VERSION\s+(\d+)", text)
            if m:
                num = int(m.group(1))
                versions.append(requirement("%d.%d.%d" % (num // 1000000, num // 1000 % 1000, num % 1000), source(p, root)))
    for name, raw in configs.items():
        text = _config_text(name, raw)
        if "protobuf" not in text.lower():
            continue
        p = Path(name)
        evidence.append(source(p, root))
        for pat in (
            r"(?i)find_package\s*\(\s*Protobuf\s+([\d.]+)",
            r"(?im)protobuf[^\r\n()]{0,80}?\bversion\s*=\s*[\"']([\d.]+)[\"']",
            r"(?i)protobuf/(?:archive|releases/download)/(?:refs/tags/)?v?(\d+\.\d+(?:\.\d+)?)",
            r"(?im)PROTOBUF_VERSION\s*[:=]\s*[\"']?(\d+\.\d+(?:\.\d+)?)[\"']?",
        ):
            for m in re.finditer(pat, text):
                versions.append(requirement(m.group(1), source(p, root)))
    unique = sorted({e["version"] for e in versions})
    return {"used": bool(evidence), "evidence": evidence[:10], "version_declarations": versions[:10],
            "required_version": unique[0] if len(unique) == 1 and not unread else None,
            "conflicting_versions": unique if len(unique) > 1 else [], "unread_files": unread}


def detect_blade_sources(root, files):
    entries = []
    for p in files:
        if "blade" not in str(p.relative_to(root)).lower():
            continue
        if p.suffix.lower() == ".zip":
            entry = {"source": source(p, root), "kind": "zip", "version": None}
            try:
                with zipfile.ZipFile(p) as zf:
                    for info in zf.infolist():
                        if info.file_size <= 2000000 and Path(info.filename).name in ("__init__.py", "version.py", "VERSION"):
                            txt = zf.read(info).decode("utf-8", errors="replace")
                            m = re.search(r"(?:__version__|VERSION|version)\s*=\s*[\"'](\d+(?:\.\d+)+)", txt) or (VERSION_RE.search(txt) if Path(info.filename).name == "VERSION" else None)
                            if m:
                                entry["version"] = m.group(1)
                                break
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                entry["error"] = str(exc)
            entries.append(entry)
        elif p.name in ("blade", "blade.py", "version.py", "__init__.py"):
            try:
                txt = read_text(p)
                m = re.search(r"(?:__version__|VERSION|version)\s*=\s*[\"'](\d+(?:\.\d+)+)", txt)
                entries.append({"source": source(p, root), "kind": "local_source", "version": m.group(1) if m else None})
            except (OSError, ValueError) as exc:
                entries.append({"source": source(p, root), "kind": "local_source", "version": None, "error": str(exc)})
    return entries


class EnvironmentChecker:
    def __init__(self, args, project, work):
        self.args, self.project, self.work = args, project, work
        self.report_dir = work / "reports"
        self.log_dir = work / "logs" / "environment"
        self.result_path = self.report_dir / "environment_result.json"
        self.result = {
            "stage": 1, "execution_status": "in_progress", "project_root": str(project),
            "inputs": {"project_root": str(project), "target_arch": args.target_arch,
                       "build_system": args.build_system, "toolchain_path": args.toolchain_path},
            "environment": {}, "build_system": {}, "tools": {}, "issues": [], "pending_items": [],
            "reports": {"json": str(self.result_path),
                        "environment": str(self.report_dir / "environment_check_report.md"),
                        "pending": str(self.report_dir / "stage_1_pending_items.md")},
            "checked_at": utc_now(),
        }

    def add_problem(self, code, message, context=None, options=None):
        if any(item["id"] == "env_" + code for item in self.result["pending_items"]):
            return
        ctx = str(context or message)[:300]
        self.result["pending_items"].append({
            "id": "env_" + code, "category": "环境检测", "question": message, "context": ctx,
            "priority": "normal", "options": options or [{"id": "manual", "label": "由现有阶段流程处理后重新检查"}],
        })
        self.result["issues"].append({"code": code, "message": message, "context": ctx})

    def command(self, argv):
        return run_command(argv, cwd=str(self.work), timeout=self.args.timeout, log_dir=self.log_dir)

    def resolve_tool(self, name, configured=None):
        if configured:
            lit = _literal(configured)
            if not lit:
                return shutil.which(name), "system_default"
            p = Path(lit)
            if p.is_absolute():
                return (str(p) if p.is_file() else None), "project_configuration"
            if len(p.parts) > 1:
                cand = self.project / p
                return (str(cand) if cand.is_file() else None), "project_configuration"
            return shutil.which(lit) or shutil.which(name), "project_configuration"
        tc = Path(self.args.toolchain_path) if self.args.toolchain_path else None
        if tc and tc.is_dir() and name in ("gcc", "g++"):
            for d in (tc / "bin", tc):
                cands = sorted(d.glob("*" + name + (".exe" if os.name == "nt" else "")))
                pref = [p for p in cands if normalized_arch(p.name) == normalized_arch(self.args.target_arch)]
                cands = pref or cands
                if len(cands) == 1 and cands[0].is_file():
                    return str(cands[0]), "toolchain_argument"
        return shutil.which(name), "system_default"

    def check_tool(self, name, requirement_value=None, configured=None, version_args=None, compiler=False, required_tool=True):
        path, selection = self.resolve_tool(name, configured)
        entry = {"name": name, "path": path, "selection_source": selection, "requirement": requirement_value,
                 "available": bool(path), "version": None, "version_match": None,
                 "query_status": "missing" if not path else "pending"}
        self.result["tools"][name] = entry
        if not path:
            if required_tool:
                self.add_problem("tool_" + re.sub(r"\W", "_", name), "构建工具未找到: " + name, name)
            return entry
        resp = self.command([path] + (version_args or ["--version"]))
        entry["query_status"] = "ok" if resp.get("returncode") == 0 else "failed"
        out = resp.get("output", "")
        m = (re.search(r"(?i)(?:version|javac)\s*[\"']?(\d+(?:\.\d+){0,3})", out)
             if name in ("java", "javac") else VERSION_RE.search(out))
        if m:
            entry["version"] = m.group(1)
        if required_tool and (entry["query_status"] != "ok" or not entry["version"]):
            self.add_problem("query_" + re.sub(r"\W", "_", name), "工具版本查询失败: " + name, out[:200])
        if requirement_value and entry["query_status"] == "ok":
            actual = entry["version"]
            if requirement_value.get("match_scope") == "jdk_major" and actual:
                parts = version_tuple(actual)
                if parts:
                    actual = str(parts[1] if parts[0] == 1 and len(parts) > 1 else parts[0])
            entry["version_match"] = compare_versions(actual, requirement_value["version"], requirement_value.get("operator", "=="))
            if entry["version_match"] is False:
                self.add_problem("version_" + re.sub(r"\W", "_", name),
                                 "工具版本不满足项目要求: %s (当前 %s，要求 %s %s)" % (name, entry["version"], requirement_value.get("operator", "=="), requirement_value["version"]))
        if compiler:
            resp = self.command([path, "-dumpmachine"])
            lines = resp.get("output", "").strip().splitlines()
            entry["target"] = lines[0] if resp.get("returncode") == 0 and lines else None
            entry["target_matches"] = normalized_arch(entry["target"]) == normalized_arch(self.args.target_arch) if entry["target"] else None
        return entry

    def check_environment(self, files):
        env = self.result["environment"]
        env.update({"os": platform.platform(), "system": platform.system(), "kernel": platform.release(),
                    "architecture": platform.machine(), "target_architecture": self.args.target_arch,
                    "host_matches_target": normalized_arch(platform.machine()) == normalized_arch(self.args.target_arch)})
        if platform.system() == "Linux":
            try:
                env["os"] = platform.freedesktop_os_release().get("PRETTY_NAME", env["os"])
            except (OSError, AttributeError):
                pass
        name, version = platform.libc_ver()
        env["libc"] = {"name": name or None, "version": version or None}
        if platform.system() == "Linux" and not version and shutil.which("ldd"):
            resp = self.command([shutil.which("ldd"), "--version"])
            m = VERSION_RE.search(resp.get("output", ""))
            if m and resp.get("returncode") == 0:
                env["libc"] = {"name": "glibc", "version": m.group(1)}
        size = sum(p.stat().st_size for p in files if p.exists())
        disk = shutil.disk_usage(self.project)
        required = max(size * 5, 1024 ** 3)
        env["disk"] = {"project_bytes": size, "free_bytes": disk.free, "total_bytes": disk.total,
                       "recommended_free_bytes": required, "sufficient": disk.free >= required,
                       "checked_path": str(self.project), "shortfall_bytes": max(required - disk.free, 0)}
        if disk.free < required:
            self.add_problem("disk_space_project_root",
                             "项目所在分区可用空间不足（代码 %.1f MB，需 %.2f GB，当前可用 %.2f GB）" % (size / 1048576, required / 1073741824, disk.free / 1073741824),
                             options=[{"id": "change_workdir", "label": "更改产物落盘地址"}, {"id": "abort", "label": "中止迁移"}])
        self.check_tool("gcc", compiler=True)

    def check_tools(self, files, configs):
        build = self.result["build_system"]
        system = build["selected"]
        if not system:
            self.add_problem("build_system", "构建系统未明确，请指定 --build-system", json.dumps(build["candidates"], ensure_ascii=False))
        else:
            blade_sources = detect_blade_sources(self.project, files) if system == "blade" else []
            local_scons = [source(p, self.project) for p in files if p.name in ("scons.py", "scons", "scons-local.zip") or p.name.startswith("scons-local-")]
            for name in ({"bazel": ["bazel"], "cmake": ["cmake"], "make": ["make"],
                          "blade": ["python3"] if blade_sources else ["blade", "python3"],
                          "scons": [] if local_scons else ["scons"]}[system]):
                self.check_tool(name, build["requirements"].get(name))
            if system == "blade" and blade_sources:
                build["blade_sources"] = blade_sources
                self.result["tools"]["blade"] = {"name": "blade", "path": blade_sources[0]["source"]["path"], "selection_source": "project_source",
                                                 "available": True, "version": blade_sources[0].get("version"), "version_match": True, "query_status": "ok", "requirement": None}
                for idx, entry in enumerate(blade_sources):
                    ver = entry.get("version")
                    if ver and compare_versions(ver, "2.0", ">=") is False:
                        self.add_problem("blade_legacy_%d" % (idx + 1), "项目 Blade 低于 2.0，不支持鲲鹏和 Python3，建议升级至 2.0", ver,
                                         [{"id": "upgrade_2", "label": "升级到 Blade 2.0"}, {"id": "manual", "label": "手动处理"}])
            if system == "scons" and local_scons:
                build["scons_sources"] = local_scons
                self.result["tools"]["scons"] = {"name": "scons", "path": local_scons[0]["path"], "selection_source": "project_source",
                                                 "available": True, "version": "project_bundled", "version_match": True, "query_status": "ok", "requirement": None}
            if system == "cmake":
                gen = build.get("generator", "")
                if "Ninja" in gen:
                    self.check_tool("ninja", build["requirements"].get("ninja"))
                elif "Makefiles" in gen:
                    self.check_tool("make", build["requirements"].get("make"))
                else:
                    # 未指定生成器时，优先检查 make，其次检查 ninja。
                    make_ok = bool(shutil.which("make") or shutil.which("gmake"))
                    ninja_ok = bool(shutil.which("ninja") or shutil.which("ninja-build"))
                    if make_ok:
                        self.check_tool("make", build["requirements"].get("make"), required_tool=False)
                    elif ninja_ok:
                        self.check_tool("ninja", build["requirements"].get("ninja"), required_tool=False)
                    else:
                        self.add_problem("cmake_backend", "CMake 后端构建工具未找到（需安装 make 或 ninja）")
            cxx_cfg = build["compilers"].get("cxx", {}).get("value")
            cxx = self.check_tool("g++", configured=cxx_cfg, compiler=True)
            build["checked_compilers"] = {"cc": self.result["tools"].get("gcc", {}).get("path"), "cxx": cxx.get("path")}
        protobuf = detect_protobuf(self.project, files, configs)
        self.result["protobuf"] = protobuf
        if protobuf["used"]:
            req = requirement(protobuf["required_version"], {"path": "project_protobuf"}) if protobuf["required_version"] else None
            self.check_tool("protoc", req, required_tool=bool(req))
        self.check_jdk(configs)

    def check_jdk(self, configs):
        evidence, decls = [], []
        for name, raw in configs.items():
            text = _config_text(name, raw)
            if re.search(r"(?i)\b(?:find_package\s*\(\s*(?:Java|JNI)|JAVA_HOME|java_library|java_binary|java_runtime|JDK_VERSION)\b", text):
                evidence.append(source(Path(name), self.project))
            for m in re.finditer(r"(?i)\bJDK_VERSION\s*[:=]+\s*[\"']?(\d+(?:\.\d+)*)", text):
                decls.append(requirement(m.group(1), source(Path(name), self.project)))
        self.result["jdk"] = {"required": bool(evidence), "evidence": evidence[:5]}
        if not evidence:
            return
        req = dict(decls[0]) if len({e["version"] for e in decls}) == 1 else None
        if req and re.fullmatch(r"\d+", req["version"]):
            req["match_scope"] = "jdk_major"
        entry = self.check_tool("java", req, version_args=["-version"])
        self.check_tool("javac", req, version_args=["-version"])
        bisheng = bool(re.search(r"(?i)bisheng|bi\s*sheng|毕昇", entry.get("version") or ""))
        self.result["jdk"]["bisheng"] = bisheng

    def check_scope(self, config_problems):
        selected = self.result["build_system"].get("selected")
        issues = {item["code"] for item in self.result["issues"]}
        rows = [
            {"item": "system_baseline", "skill_reference": "environment-prepare.md:1", "status": "review_required" if "tool_gcc" in issues else "checked"},
            {"item": "disk_space", "skill_reference": "environment-prepare.md:1.1", "status": "review_required" if "disk_space_project_root" in issues else "checked"},
            {"item": "build_system", "skill_reference": "environment-prepare.md:2", "status": "review_required" if not selected or config_problems else "checked"},
            {"item": "build_tools", "skill_reference": "environment-prepare.md:3", "status": "review_required" if any(c.startswith(("tool_", "version_", "query_", "cmake_")) for c in issues) else "checked"},
            {"item": "reports", "skill_reference": "environment-prepare.md:6", "status": "checked"},
        ]
        return {"replacement_scope": "fixed_checks_only", "items": rows, "configuration_files_complete": not config_problems}

    def report(self):
        result, env = self.result, self.result["environment"]
        disk = env.get("disk", {})
        lines = [
            "=== 环境检测与修复报告 ===", "", "--- 表一：环境基础信息 ---",
            "| 项目 | 目标环境（鲲鹏） |", "|---|---|",
            "| 操作系统 | %s |" % markdown_cell(env.get("os", "未知")),
            "| 内核版本 | %s |" % markdown_cell(env.get("kernel", "未知")),
            "| GCC 版本 | %s |" % markdown_cell(self.result["tools"].get("gcc", {}).get("version") or "未知"),
            "| glibc 版本 | %s |" % markdown_cell(env.get("libc", {}).get("version") or "未知"),
            "| 实际架构 / 目标架构 | %s / %s |" % (markdown_cell(env.get("architecture", "未知")), markdown_cell(self.args.target_arch)),
            "", "--- 表二：磁盘可用空间（鲲鹏目标环境） ---",
            "| 项目代码大小 | 所在分区 | 可用空间 | 估算所需空间 | 是否达标 | 处理状态 |", "|---|---|---|---|---|---|",
            "| %.2f MB | %s | %.2f MB | %.2f MB | %s | %s |" % (
                disk.get("project_bytes", 0) / 1048576, markdown_cell(self.project),
                disk.get("free_bytes", 0) / 1048576, disk.get("recommended_free_bytes", 0) / 1048576,
                "达标" if disk.get("sufficient") else "不足", "已就绪" if disk.get("sufficient") else "待处理"),
            "", "--- 表三：编译依赖状态 ---",
            "| 依赖项 | 所需版本 | 当前版本 | 安装状态 | 版本匹配 | 处理状态 | 安装方式 | 安装路径 |", "|---|---|---|---|---|---|---|---|",
        ]
        for name, entry in result["tools"].items():
            req = entry.get("requirement")
            req_txt = (req.get("operator", "==") + " " + str(req.get("version"))) if req else "无特定要求"
            match = entry.get("version_match")
            state = "已就绪" if entry["available"] and (not req or match is not False) else "待处理"
            lines.append("| %s | %s | %s | %s | %s | %s | 系统默认 | %s |" % (
                markdown_cell(name), markdown_cell(req_txt), markdown_cell(entry.get("version") or "未确认"),
                "已安装" if entry["available"] else "未安装",
                "匹配" if match is True else ("不匹配" if match is False else "兼容"),
                state, markdown_cell(entry.get("path") or "-")))
        lines += [
            "", "--- 检查结论 ---", "",
            "构建系统：%s。待确认项：%d。" % (result["build_system"].get("selected") or "待确认", len(result["pending_items"])),
            ("配置文件读取不完整，详见 environment_result.json 中的 build_system.unresolved。"
             if not result["check_scope"]["configuration_files_complete"] else
             "固定检查未发现待确认项，编译结果在阶段 5 验证。" if not result["pending_items"] else
             "存在待处理或待确认的环境项，详见待确认项清单。"),
        ]
        return "\n".join(lines) + "\n"

    def run(self):
        files = list(iter_files(self.project, max_files=self.args.max_files))
        config_problems = []
        configs = _read_config_files(self.project, files, config_problems)
        self.check_environment(files)
        build = parse_build_config(self.project, files, configs, self.args.build_system, self.args.toolchain_path)
        build["unresolved"].extend(config_problems)
        build["configuration_read_complete"] = not config_problems
        self.result["build_system"] = build
        self.check_tools(files, configs)
        self.result["check_scope"] = self.check_scope(config_problems)
        atomic_write_text(Path(self.result["reports"]["environment"]), self.report())
        atomic_write_text(Path(self.result["reports"]["pending"]), pending_markdown(self.result["pending_items"], "阶段 1 待确认项（stage_1_pending_items）"))
        self.result["execution_status"] = "completed"
        atomic_write_json(self.result_path, self.result)
        return self.result


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parser():
    cmd = JsonArgumentParser(description=__doc__)
    cmd.add_argument("--project-root", required=True)
    cmd.add_argument("--work-dir", required=True)
    cmd.add_argument("--target-arch", default="aarch64", choices=("aarch64", "arm64", "x86_64", "amd64"))
    cmd.add_argument("--build-system", choices=BUILD_SYSTEMS)
    cmd.add_argument("--toolchain-path")
    cmd.add_argument("--timeout", type=float, default=10)
    cmd.add_argument("--max-files", type=int, default=None)
    return cmd


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    checker = None
    try:
        args = parser().parse_args(argv)
        if args.timeout <= 0 or (args.max_files is not None and args.max_files <= 0):
            raise ValueError("timeout and max-files must be positive")
        project, work = validate_paths(args.project_root, args.work_dir)
        if args.toolchain_path:
            p = Path(args.toolchain_path).expanduser().resolve()
            if not p.exists():
                raise ValueError("toolchain path does not exist: " + str(p))
            args.toolchain_path = str(p)
        checker = EnvironmentChecker(args, project, work)
        result = checker.run()
        review_cnt = sum(item["status"] == "review_required" for item in result["check_scope"]["items"])
        ready = len(result["pending_items"]) == 0 and bool(result["build_system"].get("selected")) and review_cnt == 0
        summary = {
            "execution_status": result["execution_status"],
            "stage_complete": ready,
            "needs_detail": not ready,
            "build_system": result["build_system"].get("selected"),
            "issue_count": len(result["issues"]),
            "pending_count": len(result["pending_items"]),
            "replacement_scope": result["check_scope"]["replacement_scope"],
            "scope_review_count": review_cnt,
            "major_issues": [item["message"] for item in result["issues"][:5]],
            "next_action": ("固定检查完成，无待确认项；输出检查结论及报告位置。" if ready else
                            "配置文件未完整读取；核对 environment_result.json 中的 build_system.unresolved，并处理待确认项。"
                            if not result["check_scope"]["configuration_files_complete"] else
                            "存在待处理或待确认项；完整问题见待确认项清单，处理后重跑或交阶段 3 确认。"),
            "reports": result["reports"],
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (ValueError, OSError) as error:
        code = 2 if checker is None or isinstance(error, ValueError) else 1
        if checker:
            checker.result.update(execution_status="failed", error=str(error))
            try:
                atomic_write_json(checker.result_path, checker.result)
            except OSError:
                pass
        print(json.dumps({"execution_status": "failed", "error": str(error)}, ensure_ascii=False))
        return code
    except Exception as error:
        if checker:
            checker.result.update(execution_status="failed", error=str(error))
            try:
                atomic_write_json(checker.result_path, checker.result)
            except OSError:
                pass
        print(json.dumps({"execution_status": "failed", "error": str(error)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
