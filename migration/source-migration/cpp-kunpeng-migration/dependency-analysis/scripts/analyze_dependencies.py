#!/usr/bin/env python3
"""阶段 2：收集依赖，分析引用关系及鲲鹏兼容性。"""

import argparse
import ast
import configparser
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import struct
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit, urlunsplit
import zipfile

EXCLUDED_DIRS = {".git", ".svn", "build", "out", "node_modules", "__pycache__"}
MAX_TEXT_BYTES = 2 * 1024 * 1024
VENDOR_DIRS = {"third_party", "thirdparty", "thirdparty_arm", "vendor", "deps", "external", "contrib"}
SOURCE_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inc", ".ipp", ".s", ".S"}
BINARY_SUFFIXES = {".a", ".so", ".o", ".lo", ".lib", ".dll", ".dylib", ".exe"}
REPO_RULES = {
    "http_archive", "git_repository", "new_git_repository", "local_repository",
    "new_local_repository", "bazel_dep", "archive_override", "git_override", "local_path_override",
}
TARGET_RULES = {
    "cc_binary", "cc_library", "cc_test", "cc_import", "filegroup", "alias", "genrule",
    "proto_library", "cc_proto_library", "py_binary", "py_library", "py_test",
    "sh_binary", "sh_library", "sh_test", "java_library", "java_binary", "java_test",
}
ARM_PATTERN = re.compile(r"arm|aarch64|cross.?compil|kunpeng|鲲鹏", re.I)
X86_PATTERN = re.compile(r"-m(?:sse\S*|avx\S*|f16c|popcnt|64)\b|-march=(?:[^\s'\"]*86[^\s'\"]*|core\S*|native)\b")
PUBLIC_HOSTS = {"github.com", "gitlab.com", "bitbucket.org"}
TEST_NAME_RE = re.compile(r"(?:^|[_-])tests?(?:$|[_-])", re.I)
CMAKE_SCOPE_WORDS = {
    "PUBLIC", "PRIVATE", "INTERFACE", "SYSTEM", "BEFORE", "AFTER",
    "LINK_PUBLIC", "LINK_PRIVATE", "LINK_INTERFACE_LIBRARIES", "debug", "optimized", "general",
}
CMAKE_LINK_PROPERTIES = {
    "LINK_LIBRARIES", "INTERFACE_LINK_LIBRARIES",
    "IMPORTED_LINK_INTERFACE_LIBRARIES", "IMPORTED_LINK_DEPENDENT_LIBRARIES",
}
CMAKE_BUILTIN_MODULES = {
    "CTest", "GNUInstallDirs", "FetchContent", "ExternalProject", "GoogleTest",
    "CheckCXXCompilerFlag", "CheckCCompilerFlag", "CheckIncludeFile", "CheckIncludeFileCXX",
    "CheckFunctionExists", "CheckSymbolExists", "CheckCXXSourceCompiles", "CheckCSourceCompiles",
    "CheckLibraryExists", "CheckTypeSize", "CMakePackageConfigHelpers", "CMakeDependentOption",
    "CMakeParseArguments", "FindPackageHandleStandardArgs", "FindPkgConfig", "GenerateExportHeader",
    "CPack", "TestBigEndian", "ProcessorCount", "CheckLanguage", "CheckIPOSupported",
    "InstallRequiredSystemLibraries", "Threads",
}
CMAKE_NEUTRAL = {
    "cmake_minimum_required", "cmake_policy", "project", "enable_testing", "enable_language",
    "add_test", "set_tests_properties", "add_compile_options", "add_compile_definitions",
    "add_definitions", "target_compile_options", "target_compile_definitions", "target_compile_features",
    "target_link_directories", "link_directories", "set", "unset", "option", "list", "string", "math",
    "file", "message", "find_library", "find_path", "find_program", "find_file", "get_filename_component",
    "get_target_property", "get_property", "get_directory_property", "set_directory_properties",
    "set_source_files_properties", "define_property", "configure_file", "install", "source_group",
    "mark_as_advanced", "return", "break", "continue", "execute_process", "add_custom_command",
    "check_cxx_compiler_flag", "check_c_compiler_flag", "check_include_file", "check_include_file_cxx",
    "check_function_exists", "check_symbol_exists", "check_cxx_source_compiles", "check_c_source_compiles",
    "check_library_exists", "check_type_size", "cmake_dependent_option", "cmake_parse_arguments",
    "find_package_handle_standard_args", "pkg_check_modules", "pkg_search_module", "include_guard",
    "fetchcontent_makeavailable", "fetchcontent_getproperties", "fetchcontent_populate",
    "cpack_add_component", "write_basic_package_version_file", "configure_package_config_file",
    "generate_export_header", "gtest_discover_tests", "gtest_add_tests", "processorcount",
    "try_compile", "try_run", "site_name", "separate_arguments", "variable_watch", "export",
    "aux_source_directory",
}
# 4.1 报告精简规则中必定兼容的系统通用库/基础包
STANDARD_COMPATIBLE_PACKAGES = {
    "threads", "pthread", "pthreads", "rt", "dl", "m", "c", "stdc++", "gcc_s",
    "z", "zlib", "gflags", "glog", "gtest", "gmock", "benchmark", "protobuf",
    "openssl", "ssl", "crypto", "lz4", "zstd", "snappy", "bz2", "bzip2", "xz", "lzma",
    "curl", "leveldb", "rocksdb", "sqlite3", "cares", "re2", "abseil", "absl",
    "fmt", "spdlog", "nlohmann_json", "jsoncpp", "yaml-cpp", "tinyxml2", " libxml2",
    "boost", "eigen3", "eigen", "openmp", "numa", "aio", "uuid", "uring", "jemalloc", "tcmalloc",
    "crc32c", "utf8proc", "double-conversion", "flatbuffers", "capnproto", "thrift", "grpc",
    "c-ares", "libevent", "ev", "uv", "libuv", "http_parser", "nghttp2", "pcre", "pcre2",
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


def load_json(path):
    try:
        with Path(path).open(encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid JSON in %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise ValueError("JSON root must be an object: %s" % path)
    return data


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
    res["output"] = text[:4096]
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


def relative(path, root):
    path = Path(path)
    if path.is_absolute():
        path = path.resolve()
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def inside(path, root):
    try:
        Path(path).resolve().relative_to(root)
        return True
    except (ValueError, OSError):
        return False


def clean_source(value):
    value = str(value or "").strip()
    if "://" in value:
        try:
            parts = urlsplit(value)
            host = (parts.hostname or "") + ((":%d" % parts.port) if parts.port else "")
            return urlunsplit((parts.scheme, host, parts.path, "", ""))
        except ValueError:
            return re.sub(r"[?#].*$", "", re.sub(r"(://)[^/@\s]+@", r"\1", value))
    return value


def dependency_name(value):
    name = str(value).rstrip("/").split("/")[-1].split("::")[0]
    name = re.sub(r"^lib", "", name)
    return re.sub(r"\.(?:so(?:\.\d+)*|a|lib|dll|dylib|git|tar\.gz|tgz|zip|rpm)$", "", name)


def pending(state, item_id, question, context, priority="P2", options=None):
    items = state.setdefault("pending_items", [])
    if any(item["id"] == item_id for item in items):
        return
    items.append({
        "id": item_id, "question": question, "context": str(context)[:300],
        "priority": priority, "options": options or [{"id": "review", "label": "补充证据后确认"}],
    })


def warning(state, code, path, line, detail):
    item = {"code": code, "path": path, "line": line, "detail": detail}
    if item not in state.setdefault("warnings", []):
        state["warnings"].append(item)


def add_dependency(state, name, source="", local_path="", version="", kind="declared", evidence=None, **extra):
    source = clean_source(source)
    identity = [str(name).lower(), source, str(local_path), str(version)]
    dep_id = "dep_" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:12]
    dep = next((item for item in state["dependencies"] if item["id"] == dep_id), None)
    if dep is None:
        dep = {"id": dep_id, "name": str(name), "source": source, "local_path": str(local_path),
               "version": str(version), "kind": kind, "declarations": [], "aliases": [str(name)],
               "binary_paths": [], "reference": {"status": "unknown", "evidence": [], "uses": []}}
        state["dependencies"].append(dep)
    if evidence and evidence not in dep["declarations"] and len(dep["declarations"]) < 10:
        dep["declarations"].append(evidence)
    for key, value in extra.items():
        if isinstance(value, list):
            dest = dep.setdefault(key, [])
            dest.extend(item for item in value if item not in dest)
        elif value is not None:
            dep[key] = value
    return dep


def literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return None


def strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def evidence(path, line, detail, use="build"):
    return {"path": path, "line": line, "detail": detail, "use": use}


def repo_for(path, repositories):
    parents = [r for r in repositories if path == r["path"] or path.startswith(r["path"].rstrip("/") + "/")]
    return max(parents, key=lambda r: len(r["path"])) if parents else repositories[0]


def graph_key(repo, system, label):
    return repo["path"] + "|" + system + "|" + label


def bazel_label(label, package):
    if label.startswith(("@", "#", "//")):
        return (label + ":" + label.rstrip("/").split("/")[-1]) if (label.startswith("//") and ":" not in label) else label
    return "//" + package + (label if label.startswith(":") else ":" + label)


def new_node(state, repo, system, label, path, line, rule, sources=None, refs=None):
    key = graph_key(repo, system, label)
    if key in state["graph"]:
        state["graph_complete"] = False
    node = {"key": key, "repo": repo["path"], "system": system, "label": label, "path": path, "line": line,
            "rule": rule, "sources": sources or [], "refs": refs or [], "includes": [], "test": "test" in rule.lower()}
    state["graph"][key] = node
    return node


def inspect_build_flags(state, path, text):
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        if X86_PATTERN.search(line):
            warning(state, "x86_flags", path, lineno, "x86 编译标志：" + stripped[:160])
        if "_GLIBCXX_USE_CXX11_ABI" in line:
            warning(state, "cxx_abi", path, lineno, "全局 ABI 约束：" + stripped[:160])
        if re.search(r"\bMKL\b|mkl_|MKLROOT|Intel.*Math.*Kernel", line, re.I):
            warning(state, "mkl", path, lineno, "MKL 引用：" + stripped[:160])


def package_mode(text):
    if re.search(r"\.so\b|\.a\b|lib64|prebuilt\s*=\s*1|bin/", text):
        return "prebuilt"
    if re.search(r"\.c(?:c|pp|xx)?[\"'\s\]]", text):
        return "source"
    if re.search(r"\.h(?:pp)?[\"'\s\]]", text):
        return "headers"
    return "unknown"


def collect_python_build(state, root, path, text, repo, system):
    rel = relative(path, root)
    repo_root = root / repo["path"] if repo["path"] else root
    package = relative(path.parent, repo_root)
    package = "" if package == "." else package
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        state["graph_complete"] = False
        return
    top_calls = [n.value for n in tree.body if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)]
    if any(not isinstance(s, ast.Expr) or not isinstance(s.value, (ast.Call, ast.Constant)) for s in tree.body):
        state["graph_complete"] = False
    for call in top_calls:
        fn = call.func.id if isinstance(call.func, ast.Name) else (call.func.attr if isinstance(call.func, ast.Attribute) else "")
        attrs = {kw.arg: literal(kw.value) for kw in call.keywords if kw.arg}
        if any(kw.arg is None or (literal(kw.value) is None and not isinstance(kw.value, ast.Constant)) for kw in call.keywords):
            state["graph_complete"] = False
        if system == "scons":
            for item in strings(attrs.get("LIBS")):
                add_dependency(state, item, source="system:" + item, kind="system", evidence=evidence(rel, call.lineno, "SCons LIBS"), repository=repo["path"])
        if system == "blade" and fn in {"cc_config", "global_config"}:
            for item in strings(attrs.get("extra_incs")):
                state.setdefault("global_includes", []).append({"directory": relative(path.parent, root), "paths": [relative((path.parent / item).resolve(), root)]})
        name = attrs.get("name")
        if fn in REPO_RULES and isinstance(name, str):
            src = attrs.get("remote") or attrs.get("url") or next(iter(strings(attrs.get("urls"))), "")
            kind = "git" if "git_repository" in fn else ("local" if "local_repository" in fn else ("registry" if fn == "bazel_dep" else "archive"))
            if fn == "bazel_dep":
                src = "bazel-central-registry:" + name
            local_p = relative((path.parent / attrs["path"]).resolve(), root) if attrs.get("path") else ""
            dep = add_dependency(state, name, src, local_p, attrs.get("commit") or attrs.get("tag") or attrs.get("version") or "", kind,
                                 evidence(rel, call.lineno, fn), build_file=attrs.get("build_file"), repository=repo["path"])
            if attrs.get("repo_name"):
                dep["aliases"].append(attrs["repo_name"])
            if attrs.get("build_file_content"):
                dep["package_mode"] = package_mode(attrs["build_file_content"])
            continue
        if system in {"bazel", "blade"} and fn in TARGET_RULES and isinstance(name, str):
            label = "//" + package + ":" + name
            refs = [bazel_label(i, package) for a in ("deps", "implementation_deps", "runtime_deps", "data", "tools", "actual") for i in strings(attrs.get(a))]
            src_paths = [relative(path.parent / i, root) for a in ("srcs", "hdrs", "textual_hdrs") for i in strings(attrs.get(a)) if not i.startswith(("@", "//", ":"))]
            src_labels = [i for a in ("srcs", "hdrs", "textual_hdrs") for i in strings(attrs.get(a)) if i.startswith(("@", "//", ":"))]
            if src_labels or strings(attrs.get("linkopts")) or any("*" in i or "$" in i for i in src_paths):
                state["graph_complete"] = False
                refs.extend(bazel_label(i, package) for i in src_labels)
            node = new_node(state, repo, system, label, rel, call.lineno, fn, src_paths, refs)
            node["includes"] = [relative(path.parent / i, root) for i in strings(attrs.get("includes")) + strings(attrs.get("export_incs"))]
            if fn == "cc_import":
                for item in strings(attrs.get("static_library")) + strings(attrs.get("shared_library")) + strings(attrs.get("interface_library")):
                    full = (path.parent / item).resolve()
                    dep = add_dependency(state, dependency_name(item), local_path=relative(full, root), kind="binary",
                                         evidence=evidence(rel, call.lineno, "cc_import"), binary_paths=[relative(full, root)], aliases=[label], repository=repo["path"])
                    node["refs"].append(dep["id"])
            if system == "blade":
                parts = Path(rel).parts
                if any(p in VENDOR_DIRS for p in parts):
                    v_idx = next(i for i, p in enumerate(parts) if p in VENDOR_DIRS)
                    dep_p = Path(*parts[:v_idx + 2]).as_posix()
                    mode = "prebuilt" if attrs.get("prebuilt") else ("source" if src_paths else ("proxy" if refs else "headers"))
                    add_dependency(state, Path(dep_p).name, local_path=dep_p, kind="embedded", evidence=evidence(rel, call.lineno, "Blade " + mode), aliases=[label], package_mode=mode, repository=repo["path"])
                for r in refs:
                    if r.startswith("#"):
                        add_dependency(state, r[1:], source="system:" + r[1:], kind="system", evidence=evidence(rel, call.lineno, "Blade 系统库"), aliases=[r], repository=repo["path"])
            continue
        if system == "scons" and fn in {"Program", "SharedLibrary", "StaticLibrary", "Library"}:
            state["graph_complete"] = False
            continue


def cmake_commands(text):
    def strip_brackets(content, comments):
        marker = re.compile(r"#\[(=*)\[" if comments else r"\[(=*)\[")
        pos = 0
        while True:
            m = marker.search(content, pos)
            if not m:
                return content
            closing = "]" + m[1] + "]"
            end = content.find(closing, m.end())
            if end < 0:
                raise ValueError("unclosed CMake bracket block")
            end += len(closing)
            block = content[m.start():end]
            repl = ("" if comments else '"${UNRESOLVED_BRACKET_VALUE}"') + ("\n" * block.count("\n"))
            content = content[:m.start()] + repl + content[end:]
            pos = m.start() + len(repl)

    text = strip_brackets(strip_brackets(text, True), False)
    parts = list(re.finditer(r'"(?:\\.|[^"\\])*"|#[^\n]*|\(|\)|[^\s()]+', text))
    idx = 0
    while idx + 1 < len(parts):
        name = parts[idx].group()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or parts[idx + 1].group() != "(":
            idx += 1
            continue
        start, depth, values = idx, 1, []
        idx += 2
        while idx < len(parts) and depth:
            val = parts[idx].group()
            if val == "(":
                depth += 1
            elif val == ")":
                depth -= 1
            if depth and not val.startswith("#"):
                values.append(val.strip('"').replace('\\"', '"'))
            idx += 1
        if depth:
            raise ValueError("unbalanced CMake command")
        yield name.lower(), values, text.count("\n", 0, parts[start].start()) + 1


def cmake_field(values, name):
    for i, val in enumerate(values[:-1]):
        if val.upper() == name:
            return values[i + 1]
    return ""


def graph_gap(state, rel, line, detail):
    state["graph_complete"] = False
    gaps = state.setdefault("graph_gaps", [])
    item = {"path": rel, "line": line, "detail": detail}
    if item not in gaps and len(gaps) < 25:
        gaps.append(item)


def cmake_expand(value, path, repo_root, root):
    for name, base in (("CMAKE_CURRENT_SOURCE_DIR", path.parent), ("CMAKE_CURRENT_LIST_DIR", path.parent),
                       ("PROJECT_SOURCE_DIR", repo_root), ("CMAKE_SOURCE_DIR", root)):
        value = value.replace("${%s}" % name, base.as_posix())
    value = re.sub(r"\$<BUILD_INTERFACE:([^<>]*)>", r"\1", value)
    return "" if value.startswith("$<INSTALL_INTERFACE:") else value


def add_link_items(state, node, items, path, root, rel, line, repo, how):
    items = [relative(i, root) if Path(i).is_absolute() and inside(i, root) else i for i in items]
    node["refs"].extend(items)
    for item in items:
        if Path(item).suffix.lower() in BINARY_SUFFIXES or ".so." in item:
            full = (root / item).resolve() if (root / item).exists() else (path.parent / item).resolve()
            add_dependency(state, dependency_name(item), local_path=relative(full, root), kind="binary",
                           evidence=evidence(rel, line, how), binary_paths=[relative(full, root)], aliases=[item], repository=repo["path"])
        elif "::" in item:
            pkg = item.split("::")[0]
            known = [d for d in state["dependencies"] if d["name"].lower() == pkg.lower() and d["source"].lower() == ("system:" + pkg).lower() and d.get("repository", "") == repo["path"]]
            if known:
                for d in known:
                    if item not in d["aliases"]:
                        d["aliases"].append(item)
            else:
                add_dependency(state, pkg, source="system:" + pkg, kind="system", evidence=evidence(rel, line, how), aliases=[item], repository=repo["path"])


def link_property(state, targets, items, path, root, rel, line, repo, how):
    items = [i for i in items if i]
    if any("$" in i for i in items):
        graph_gap(state, rel, line, how + " 含变量或生成器表达式")
        items = [i for i in items if "$" not in i]
    for t in targets:
        node = state["graph"].get(graph_key(repo, "cmake", t))
        if node is None:
            graph_gap(state, rel, line, how + " 的目标未静态定义：" + t)
            continue
        add_link_items(state, node, items, path, root, rel, line, repo, how)


def collect_cmake(state, root, path, text, repo):
    rel = relative(path, root)
    try:
        commands = list(cmake_commands(text))
    except ValueError:
        graph_gap(state, rel, 1, "CMake 命令不完整")
        return
    repo_root = root / repo["path"] if repo["path"] else root
    blocks = []
    for name, values, line in commands:
        if name in {"if", "foreach", "while", "function", "macro"}:
            blocks.append("if" if name == "if" else "loop")
            if name != "if":
                graph_gap(state, rel, line, name + "() 块内容无法静态展开")
            continue
        if name in {"endif", "endforeach", "endwhile", "endfunction", "endmacro"}:
            if blocks:
                blocks.pop()
            continue
        if name in {"else", "elseif"}:
            continue
        values = [i for i in (cmake_expand(v, path, repo_root, root) for v in values) if i != ""]
        in_loop = "loop" in blocks
        dynamic = in_loop or any("$" in v or ";" in v for v in values)
        if name in {"add_compile_options", "target_compile_options", "add_definitions"}:
            opts = values[1:] if name == "target_compile_options" else values
            if any(re.search(r"(?:^|[\s,:])(?:-include|-imacros|/FI|@)", v) for v in opts):
                graph_gap(state, rel, line, name + " 含强制头文件")
            continue
        if name == "include_directories":
            dirs = [relative((path.parent / v).resolve(), root) for v in values if "$" not in v and v not in CMAKE_SCOPE_WORDS]
            state.setdefault("global_includes", []).append({"directory": relative(path.parent, root), "paths": dirs})
            continue
        if name in {"fetchcontent_declare", "externalproject_add", "find_package", "add_subdirectory"} and values:
            dep_name = values[0]
            src = cmake_field(values, "GIT_REPOSITORY") or cmake_field(values, "URL")
            ver = cmake_field(values, "GIT_TAG") or (values[1] if name == "find_package" and len(values) > 1 and re.match(r"\d", values[1]) else "")
            kind = "git" if cmake_field(values, "GIT_REPOSITORY") else ("system" if name == "find_package" else ("embedded" if name == "add_subdirectory" else "archive"))
            local = relative((path.parent / dep_name).resolve(), root) if name == "add_subdirectory" and not dynamic else ""
            if kind == "system":
                src = "system:" + dep_name
            dep = add_dependency(state, Path(dep_name).name, src, local, ver, kind, evidence(rel, line, name), repository=repo["path"])
            if name == "find_package":
                dep["required"] = dep.get("required", False) or "REQUIRED" in values
                dep["aliases"].extend([dep_name + "::" + dep_name, dep_name.lower(), dep_name.upper()])
            elif name == "externalproject_add":
                graph_gap(state, rel, line, "ExternalProject_Add 产物需结合链接确认：" + dep_name)
            elif name == "add_subdirectory":
                if dynamic:
                    graph_gap(state, rel, line, "add_subdirectory 路径含变量")
                else:
                    state["cmake_subdirectories"].append({"caller": rel, "path": local + "/CMakeLists.txt"})
            continue
        if name in {"add_executable", "add_library", "add_custom_target"} and values:
            if "$" in values[0] or ";" in values[0]:
                graph_gap(state, rel, line, name + " 目标名含变量")
                continue
            if dynamic:
                graph_gap(state, rel, line, values[0] + " 源码列表含变量")
            sources = [] if name == "add_custom_target" else [relative(path.parent / v, root) for v in values[1:] if "$" not in v and Path(v).suffix.lower() in SOURCE_SUFFIXES]
            node = new_node(state, repo, "cmake", values[0], rel, line, "test" if TEST_NAME_RE.search(values[0]) else name, sources)
            if "IMPORTED" in values:
                node["imported"] = True
            if "ALIAS" in values:
                node["refs"] = values[values.index("ALIAS") + 1:]
            continue
        if name in {"target_link_libraries", "add_dependencies", "target_sources"} and values:
            node = state["graph"].get(graph_key(repo, "cmake", values[0]))
            if node is None:
                graph_gap(state, rel, line, name + " 目标未静态定义：" + values[0])
                continue
            items = [v for v in values[1:] if v not in CMAKE_SCOPE_WORDS]
            if in_loop or any("$" in v or ";" in v for v in items):
                graph_gap(state, rel, line, name + "(" + values[0] + ") 含变量或生成器表达式")
            items = [v for v in items if "$" not in v and ";" not in v]
            if name == "target_sources":
                node["sources"].extend(relative(path.parent / v, root) for v in items)
            else:
                add_link_items(state, node, items, path, root, rel, line, repo, name)
            continue
        if name == "target_include_directories" and values:
            node = state["graph"].get(graph_key(repo, "cmake", values[0]))
            if node:
                node["includes"].extend(relative(path.parent / v, root) for v in values[1:] if v not in CMAKE_SCOPE_WORDS and "$" not in v)
            continue
        if name == "target_precompile_headers" and values:
            node = state["graph"].get(graph_key(repo, "cmake", values[0]))
            if node is None or in_loop or "REUSE_FROM" in values:
                graph_gap(state, rel, line, "预编译头需补充分析")
                continue
            for v in values[1:]:
                if v not in CMAKE_SCOPE_WORDS:
                    if any(s in v for s in ("$", ";", "<", ">", '"')):
                        graph_gap(state, rel, line, "预编译头含表达式：" + v)
                    else:
                        node["sources"].append(relative(path.parent / v, root))
            continue
        if name in {"target_link_options", "add_link_options", "link_libraries"}:
            graph_gap(state, rel, line, name + " 可能指定额外链接库")
            continue
        if name == "set_target_properties" and "PROPERTIES" in values:
            idx = values.index("PROPERTIES")
            targets, props = values[:idx], values[idx + 1:]
            for k, v in zip(props[0::2], props[1::2]):
                if k == "IMPORTED_LOCATION":
                    if "$" in v:
                        graph_gap(state, rel, line, "IMPORTED_LOCATION 含变量")
                        continue
                    full = (path.parent / v).resolve()
                    for t in targets:
                        dep = add_dependency(state, dependency_name(v), local_path=relative(full, root), kind="binary",
                                             evidence=evidence(rel, line, "IMPORTED_LOCATION"), binary_paths=[relative(full, root)], aliases=[t], repository=repo["path"])
                        node = state["graph"].get(graph_key(repo, "cmake", t))
                        if node:
                            node["refs"].append(dep["id"])
                elif k.startswith(("IMPORTED_LOCATION_", "IMPORTED_IMPLIB")):
                    graph_gap(state, rel, line, "配置相关 IMPORTED 路径：" + k)
                elif k in CMAKE_LINK_PROPERTIES:
                    link_property(state, targets, v.split(";"), path, root, rel, line, repo, k)
            continue
        if name == "set_property" and values and values[0] == "TARGET" and "PROPERTY" in values:
            idx = values.index("PROPERTY")
            targets = [v for v in values[1:idx] if v not in {"APPEND", "APPEND_STRING"}]
            if idx + 1 < len(values) and values[idx + 1] in CMAKE_LINK_PROPERTIES:
                link_property(state, targets, [i for v in values[idx + 2:] for i in v.split(";")], path, root, rel, line, repo, values[idx + 1])
            continue
        if name == "include" and values:
            mod = values[0]
            if "$" in mod:
                graph_gap(state, rel, line, "include() 路径含变量：" + mod)
                continue
            cands = [path.parent / mod] if Path(mod).suffix else [path.parent / (mod + ".cmake"), path.parent / "cmake" / (mod + ".cmake"), repo_root / "cmake" / (mod + ".cmake")]
            found = next((i for i in cands if inside(i, root) and i.is_file()), None)
            if found:
                state["cmake_subdirectories"].append({"caller": rel, "path": relative(found, root)})
            elif mod not in CMAKE_BUILTIN_MODULES:
                graph_gap(state, rel, line, "include() 模块未找到：" + mod)
            continue
        if name not in CMAKE_NEUTRAL:
            graph_gap(state, rel, line, name + "() 未建模")
    if re.search(r"git\s+submodule|GIT_SUBMODULE|git\s+(?:reset|checkout)", text, re.I):
        warning(state, "cmake_auto_checkout", rel, 1, "CMake 配置期可能重置子模块")


def collect_make(state, root, path, text, repo):
    rel = relative(path, root)
    for lineno, line in enumerate(text.splitlines(), 1):
        for lib in re.findall(r"(?:^|\s)-l([\w+.-]+)", line):
            add_dependency(state, lib, source="system:" + lib, kind="system", evidence=evidence(rel, lineno, "Make -l"), repository=repo["path"])


def collect_shell(state, root, path, text, repo):
    rel = relative(path, root)
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if re.search(r"\b(?:curl|wget)\b", line):
            state["graph_complete"] = False
            for url in re.findall(r"(?:https?|ftp)://[^\s'\"<>]+", line):
                add_dependency(state, dependency_name(urlsplit(url).path) or "download", url, kind="download",
                               evidence=evidence(rel, lineno, "脚本下载"), repository=repo["path"],
                               package_mode="prebuilt" if re.search(r"\.(?:rpm|deb)|x86|amd64", url, re.I) else "unknown")
        m = re.search(r"\b(?:yum|dnf|apt-get|apt)\s+(?:-\S+\s+)*install\s+(.+)", line)
        if m:
            state["graph_complete"] = False
            try:
                words = shlex.split(m[1], comments=True)
            except ValueError:
                words = []
            for w in words:
                if not w.startswith("-") and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.:@=-]*", w):
                    add_dependency(state, w.split("=")[0], source="system-package:" + w, kind="system_package", evidence=evidence(rel, lineno, "系统包安装"), repository=repo["path"])


def collect_dependencies(root, files, environment):
    state = {"dependencies": [], "graph": {}, "graph_complete": True, "cmake_subdirectories": [], "global_includes": [],
             "warnings": [], "pending_items": [], "repositories": [{"path": "", "parent": None, "build_systems": []}]}
    for path in sorted((p for p in files if p.name == ".gitmodules"), key=lambda p: len(p.parts)):
        rel = relative(path, root)
        cfg = configparser.ConfigParser(interpolation=None)
        try:
            cfg.read_string(read_text(path))
        except (configparser.Error, ValueError) as exc:
            pending(state, "dep_submodules_" + hashlib.sha256(rel.encode()).hexdigest()[:8], "补充子模块声明", rel + ": " + str(exc))
            state["graph_complete"] = False
            continue
        parent_repo = repo_for(relative(path.parent, root), state["repositories"])
        for sec in cfg.sections():
            val = cfg.get(sec, "path", fallback="")
            src = cfg.get(sec, "url", fallback="")
            if not val:
                continue
            loc = (path.parent / val).resolve()
            local = relative(loc, root)
            dep = add_dependency(state, Path(val).name, src, local, kind="submodule", evidence=evidence(rel, 1, sec), repository=parent_repo["path"])
            init = inside(loc, root) and loc.is_dir() and (loc / ".git").exists()
            dep["initialized"] = init
            if init:
                state["repositories"].append({"path": local, "parent": parent_repo["path"], "build_systems": []})
    for path in files:
        rel = relative(path, root)
        parts = Path(rel).parts
        for idx, part in enumerate(parts[:-1]):
            if part in VENDOR_DIRS and idx + 1 < len(parts) - 1:
                local = Path(*parts[:idx + 2]).as_posix()
                repo = repo_for(rel, state["repositories"])
                if not any(d["local_path"] == local for d in state["dependencies"]):
                    add_dependency(state, parts[idx + 1], local_path=local, kind="embedded", evidence=evidence(local, 1, "第三方目录"), repository=repo["path"])
                break
        repo = repo_for(rel, state["repositories"])
        lower = path.name.lower()
        if path.suffix.lower() in BINARY_SUFFIXES or ".so." in lower or path.suffix.lower() in {".rpm", ".zip", ".tgz"} or lower.endswith(".tar.gz"):
            owner = next((d for d in state["dependencies"] if d["local_path"] and rel.startswith(d["local_path"].rstrip("/") + "/")), None)
            if owner:
                if rel not in owner["binary_paths"]:
                    owner["binary_paths"].append(rel)
            else:
                add_dependency(state, dependency_name(path.name), local_path=rel, kind="binary", evidence=evidence(rel, 1, "仓库内二进制/归档"), binary_paths=[rel], repository=repo["path"])
        elif not path.suffix and os.access(path, os.X_OK):
            try:
                with path.open("rb") as h:
                    hdr = h.read(4)
                if hdr == b"\x7fELF" or hdr[:2] == b"MZ":
                    add_dependency(state, path.name, local_path=rel, kind="binary", evidence=evidence(rel, 1, "仓库内可执行文件"), binary_paths=[rel], repository=repo["path"])
            except OSError:
                pass
        is_cmake = path.name == "CMakeLists.txt" or path.suffix == ".cmake"
        is_bazel = path.name in {"WORKSPACE", "WORKSPACE.bazel", "MODULE.bazel", "BUILD.bazel"} or path.suffix in {".bzl", ".BUILD"}
        is_blade = path.name == "BLADE_ROOT"
        if path.name in {"BUILD", "BUILD.x86"}:
            has_blade = (root / repo["path"] / "BLADE_ROOT").is_file()
            is_blade, is_bazel = has_blade, not has_blade
        is_scons = path.name in {"SConstruct", "SConscript"}
        is_make = lower in {"makefile", "gnumakefile"} or path.suffix == ".mk"
        if not (is_cmake or is_bazel or is_blade or is_scons or is_make or path.suffix in {".sh", ".spec"} or path.name in {".bazelrc", "CROSSTOOL"}):
            continue
        try:
            text = read_text(path)
        except (OSError, ValueError):
            state["graph_complete"] = False
            continue
        if path.name == "BUILD.x86":
            warning(state, "dual_arch_build", rel, 1, "存在 BUILD.x86")
            continue
        if is_cmake or is_bazel or is_blade or is_scons or is_make or path.name in {".bazelrc", "CROSSTOOL"}:
            inspect_build_flags(state, rel, text)
        system = ""
        if is_cmake:
            collect_cmake(state, root, path, text, repo)
            system = "cmake"
        elif is_bazel or is_blade or is_scons:
            system = "blade" if is_blade else ("scons" if is_scons else "bazel")
            collect_python_build(state, root, path, text, repo, system)
        elif is_make:
            system = "make"
            collect_make(state, root, path, text, repo)
        if system and system not in repo["build_systems"]:
            repo["build_systems"].append(system)
        if path.suffix == ".sh":
            collect_shell(state, root, path, text, repo)
        if path.suffix == ".spec":
            fields = dict(re.findall(r"^(Name|Version|Source\d*)\s*:\s*(.+)$", text, re.M))
            if fields.get("Name"):
                add_dependency(state, fields["Name"], fields.get("Source0") or fields.get("Source") or "", version=fields.get("Version", ""), kind="rpm_spec", evidence=evidence(rel, 1, "RPM spec"), spec_path=rel, spec_arm="aarch64" in text, repository=repo["path"])
    for dep in state["dependencies"]:
        bf = dep.get("build_file")
        if bf:
            lp = re.sub(r"^//", "", bf).replace(":", "/").lstrip("/")
            loc = root / dep.get("repository", "") / lp
            if loc.is_file() and inside(loc, root):
                dep["package_mode"] = package_mode(read_text(loc))
    return state


def matching_dependencies(state, node, ref):
    repo = node["repo"]
    res = []
    for dep in state["dependencies"]:
        if dep.get("repository", "") != repo:
            continue
        ext = re.match(r"@+([^/]+)//", ref)
        if ref == dep["id"] or ref in dep["aliases"] or (ext and ext[1] in dep["aliases"]):
            res.append(dep)
            continue
        if "::" in ref and ref.split("::")[0].lower() == dep["name"].lower():
            res.append(dep)
            continue
        if dep["local_path"]:
            p_ref = ref[2:].split(":")[0] if ref.startswith("//") else ref
            joined = (Path(repo) / p_ref).as_posix() if repo else p_ref
            if joined == dep["local_path"] or joined.startswith(dep["local_path"].rstrip("/") + "/"):
                res.append(dep)
    if len({(d["source"], d["version"], d["local_path"]) for d in res}) > 1 and not any(ref == d["id"] for d in res):
        return []
    return res


def mark_reference(dep, ev, use):
    ref = dep["reference"]
    ref["status"] = "referenced"
    if ev not in ref["evidence"] and len(ref["evidence"]) < 10:
        ref["evidence"].append(ev)
    if use not in ref["uses"]:
        ref["uses"].append(use)


def selected_system(environment):
    val = environment.get("build_system", {}).get("selected")
    if isinstance(val, dict):
        val = val.get("name") or val.get("system")
    return str(val or "").lower()


def source_records(path, max_line_bytes=65536):
    """快速扫描源码中的 #include 和动态加载调用。"""
    records, issues = [], []
    with path.open("rb") as h:
        data = h.read(MAX_TEXT_BYTES + 1)
    if len(data) > MAX_TEXT_BYTES:
        return {"records": [], "issues": [(1, "源码文件超过 2 MiB")]}
    text = data.decode("utf-8-sig", errors="replace")
    # 剥离 /* ... */ 块注释但保留换行以维持行号
    text = re.sub(r"/\*[\s\S]*?\*/", lambda m: "\n" * m.group(0).count("\n"), text)
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(line) > max_line_bytes:
            issues.append((lineno, "单行超过 64 KiB"))
            break
        if line.rstrip().endswith("\\"):
            issues.append((lineno, "源码存在续行"))
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        clean = re.sub(r"//.*$", "", stripped).strip()
        if re.match(r"#\s*(?:if|ifdef|ifndef|else|elif|endif|include)\b", clean) or re.search(r"\b(?:dlopen|LoadLibrary[A-W]?|dlsym)\s*\(", clean):
            records.append((lineno, clean))
    return {"records": records, "issues": issues}


def analyze_references(state, root, files, environment, targets, build_config, include_tests):
    system = selected_system(environment)
    graph = state["graph"]
    active_cmake = {"CMakeLists.txt"}
    changed = True
    while changed:
        changed = False
        for entry in state["cmake_subdirectories"]:
            if entry["caller"] in active_cmake and entry["path"] not in active_cmake:
                active_cmake.add(entry["path"])
                changed = True
    inactive_cmake = {k for k, n in graph.items() if n["system"] == "cmake" and n["path"] not in active_cmake}
    if not targets and system in {"cmake", "bazel", "blade"} and graph:
        # 未指定目标时优先选取非测试目标，无非测试目标时选取全部目标。
        active_nodes = [n for k, n in graph.items() if k not in inactive_cmake and n["system"] == system]
        non_test = [n["label"] for n in active_nodes if not n["test"] and not n.get("imported")]
        targets = non_test or [n["label"] for n in active_nodes if not n.get("imported")]
        if not build_config:
            build_config = "default"
    complete = bool(targets and build_config and system and state["graph_complete"])
    incomplete_reasons = []

    def incomplete(reason):
        nonlocal complete
        complete = False
        if reason not in incomplete_reasons:
            incomplete_reasons.append(reason)

    if not state["graph_complete"]:
        gaps = state.get("graph_gaps", [])
        shown = gaps[:3] or state.get("warnings", [])[:3]
        detail = "；".join("%s:%s %s" % (i["path"], i["line"], i["detail"]) for i in shown)
        incomplete("构建文件存在动态逻辑：" + (detail or "详见 warnings"))
    if not targets or not build_config:
        incomplete("未显式指定 --targets 和 --build-config，保守探测全部依赖。")
    if not system:
        incomplete("未选定构建系统。")
    queue, reached = [], []
    for node in graph.values():
        for entry in state.get("global_includes", []):
            prefix = entry["directory"].rstrip("/")
            if prefix == "." or node["path"].startswith(prefix + "/"):
                node["includes"].extend(v for v in entry["paths"] if v not in node["includes"])
    for target in targets:
        label = bazel_label(target, "") if system in {"bazel", "blade"} else target
        key = "|" + system + "|" + label
        if key not in graph or key in inactive_cmake:
            incomplete("未静态解析到目标：" + target)
        elif graph[key]["test"] and not include_tests:
            incomplete("所选测试目标不在当前分析范围：" + target)
        else:
            queue.append(key)
    while queue:
        key = queue.pop()
        if key in reached:
            continue
        reached.append(key)
        node = graph[key]
        for ref in node["refs"]:
            edge = evidence(node["path"], node["line"], node["label"] + " -> " + ref, "test" if node["test"] else "build")
            child = node["repo"] + "|" + node["system"] + "|" + ref
            if child in inactive_cmake:
                incomplete("CMake 目标所在目录无确定构建入口：" + ref)
                continue
            matches = matching_dependencies(state, node, ref)
            for dep in matches:
                mark_reference(dep, edge, edge["use"])
            if child in graph and child not in inactive_cmake:
                if graph[child]["test"] and not include_tests:
                    incomplete("依赖链含测试目标：" + ref)
                else:
                    queue.append(child)
            elif not matches:
                incomplete("目标依赖边无法定位：" + ref)
        for dep in state["dependencies"]:
            if dep["local_path"] and node["path"].startswith(dep["local_path"].rstrip("/") + "/"):
                mark_reference(dep, evidence(node["path"], node["line"], "目标可达：" + node["label"]), "test" if node["test"] else "build")
    source_nodes = {}
    for key in reached:
        node = graph[key]
        inc_q, inc_vis = list(node["refs"]), set()
        while inc_q:
            ref = inc_q.pop()
            ck = node["repo"] + "|" + node["system"] + "|" + ref
            if ck in inc_vis or ck not in graph or ck in inactive_cmake:
                continue
            inc_vis.add(ck)
            child = graph[ck]
            node["includes"].extend(v for v in child["includes"] if v not in node["includes"])
            inc_q.extend(child["refs"])
        for src in node["sources"]:
            if not inside(root / src, root) or not (root / src).is_file():
                incomplete("目标源码不存在：" + src)
                continue
            for dep in state["dependencies"]:
                if dep["local_path"] and (src == dep["local_path"] or src.startswith(dep["local_path"].rstrip("/") + "/")):
                    mark_reference(dep, evidence(node["path"], node["line"], "目标源码：" + src, "compile"), "compile")
            source_nodes.setdefault(src, []).append(node)
    project_files = {}
    for p in files:
        project_files.setdefault(p.name, []).append(relative(p, root))
    visited_contexts, record_cache = set(), {}
    source_queue = [(src, node) for src, nodes in source_nodes.items() for node in nodes]
    while source_queue:
        src, node = source_queue.pop()
        ctx = (src, tuple(node.get("includes", [])))
        if ctx in visited_contexts:
            continue
        visited_contexts.add(ctx)
        owner = next((d for d in state["dependencies"] if d["local_path"] and src.startswith(d["local_path"].rstrip("/") + "/")), None)
        if owner and owner["reference"]["status"] != "referenced":
            continue
        try:
            if src not in record_cache:
                record_cache[src] = source_records(root / src)
            scanned = record_cache[src]
        except OSError:
            incomplete("源码读取失败：" + src)
            continue
        for lineno, detail in scanned["issues"]:
            incomplete("%s:%d %s" % (src, lineno, detail))
        for lineno, line in scanned["records"]:
            m = re.match(r'\s*#\s*include\s*([<"])([^>"]+)[>"]', line)
            if m:
                search_dirs = ([Path(src).parent.as_posix()] if m[1] == '"' else []) + node.get("includes", [])
                resolved = next((d for d in search_dirs if inside(root / d / m[2], root) and (root / d / m[2]).is_file()), None)
                if resolved is not None:
                    target = relative((root / resolved / m[2]).resolve(), root)
                    for dep in state["dependencies"]:
                        if dep["local_path"] and (target == dep["local_path"] or target.startswith(dep["local_path"].rstrip("/") + "/")):
                            if not owner or owner["id"] != dep["id"]:
                                mark_reference(dep, evidence(src, lineno, "头文件引用：" + m[2], "compile"), "compile")
                    source_queue.append((target, node))
                else:
                    tail = m[2].replace("\\", "/")
                    in_proj = [i for i in project_files.get(Path(tail).name, []) if i == tail or i.endswith("/" + tail)]
                    if in_proj:
                        incomplete("工程内头文件未按 include 目录定位：%s:%d %s" % (src, lineno, m[2]))
            elif re.match(r"\s*#\s*include\b", line):
                incomplete("宏展开头文件：%s:%d" % (src, lineno))
            if re.search(r"\b(?:dlopen|LoadLibrary[A-W]?|dlsym)\s*\(", line):
                incomplete("存在运行时动态加载：%s:%d" % (src, lineno))
    if len(state["repositories"]) > 1 or system in {"make", "scons"}:
        incomplete("子模块或 Make/SCons 的静态目标关系保守按全量依赖探测。")
    for dep in state["dependencies"]:
        if dep["reference"]["status"] == "referenced":
            continue
        if complete:
            dep["reference"] = {
                "status": "unused", "uses": [],
                "evidence": [evidence("", 0, "完整静态目标图中不属于所选目标(%s)的可达依赖" % ", ".join(targets))],
            }
        # 引用关系无法确定时保留 unknown，继续检查兼容性。
    state["reference_scope"] = {
        "targets": targets, "build_config": build_config, "include_tests": include_tests,
        "build_system": system, "graph_complete": complete, "incomplete_reasons": incomplete_reasons,
    }
    return state


def parse_confirmed(text):
    records, name, headings, fenced = {}, None, None, False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            name, headings = m[1].strip().lower(), None
            continue
        if not name or not line.strip().startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-+:?", c.replace(" ", "")) for c in cells):
            continue
        if headings is None:
            headings = cells
        elif len(cells) == len(headings):
            records.setdefault(name, []).append(dict(zip(headings, cells)))
    return records


def confirmed_match(dep, records):
    matches = records.get(dep["name"].lower(), [])
    if not matches:
        return None, None
    applicable = []
    for rec in matches:
        arm_ref = next((v for k, v in rec.items() if "ARM" in k and ("commit" in k or "分支" in k)), "")
        arm_url = next((v for k, v in rec.items() if "ARM" in k and ("URL" in k or "路径" in k)), "")
        src = next((v for k, v in rec.items() if k in {"原始来源", "依赖来源", "源URL", "原仓库", "source"}), "")
        ver = next((v for k, v in rec.items() if k in {"原始版本", "依赖版本", "version"}), "")
        same_arm_src = bool(arm_url not in {"", "—", "-"} and clean_source(arm_url) in {dep["source"], dep["local_path"]})
        already_arm_ref = bool(dep["version"] and dep["version"] in {p.strip() for p in re.split(r"\s*@\s*", arm_ref)})
        if not src and not ver:
            applicable.append({"arm_branch": arm_ref, "arm_url": arm_url, "notes": rec.get("备注", "")})
        elif (not src or clean_source(src) == dep["source"]) and (not ver or ver == dep["version"]):
            applicable.append({"arm_branch": arm_ref, "arm_url": arm_url, "notes": rec.get("备注", "")})
        elif same_arm_src and already_arm_ref:
            applicable.append({"arm_branch": arm_ref, "arm_url": arm_url, "notes": rec.get("备注", "")})
    if len(applicable) == 1:
        return applicable[0], None
    return None, "确认清单记录与当前依赖版本/来源不符。"


def header_architecture(data):
    if data.startswith(b"\x7fELF") and len(data) >= 20:
        endian = "<" if data[5] == 1 else ">"
        machine = struct.unpack(endian + "H", data[18:20])[0]
        return {3: "x86", 62: "x86_64", 40: "arm32", 183: "aarch64"}.get(machine, "elf_" + str(machine))
    if data[:2] == b"MZ" and len(data) >= 64:
        off = struct.unpack("<I", data[60:64])[0]
        if off + 6 <= len(data) and data[off:off + 4] == b"PE\0\0":
            machine = struct.unpack("<H", data[off + 4:off + 6])[0]
            return {0x14C: "x86", 0x8664: "x86_64", 0xAA64: "aarch64", 0x1C4: "arm32"}.get(machine, "pe_" + str(machine))
    if len(data) >= 8 and data[:4] in {b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"}:
        endian = "<" if data[0] in {0xCF, 0xCE} else ">"
        machine = struct.unpack(endian + "I", data[4:8])[0]
        return {7: "x86", 0x1000007: "x86_64", 12: "arm32", 0x100000C: "aarch64"}.get(machine, "macho_" + str(machine))
    return None


def inspect_binary(path):
    arches, complete, members = set(), True, 0
    with path.open("rb") as h:
        head = h.read(65536)
        direct = header_architecture(head)
        if direct:
            return {"path": str(path), "architectures": [direct], "complete": True, "format": "object"}
        if head.startswith(b"!<arch>\n"):
            h.seek(8)
            while True:
                hdr = h.read(60)
                if not hdr:
                    break
                if len(hdr) != 60 or hdr[58:60] != b"`\n":
                    complete = False
                    break
                try:
                    size = int(hdr[48:58].strip())
                except ValueError:
                    complete = False
                    break
                name = hdr[:16].decode("ascii", "replace").strip()
                members += 1
                if size < 0 or members > 5000:
                    complete = False
                    break
                start = h.tell()
                obj = h.read(min(size, 4096))
                if name.startswith("#1/"):
                    try:
                        obj = obj[int(name[3:]):]
                    except ValueError:
                        complete = False
                arch = header_architecture(obj)
                if arch:
                    arches.add(arch)
                h.seek(start + size + (size % 2))
            return {"path": str(path), "architectures": sorted(arches), "complete": complete and bool(arches), "format": "ar"}
    return {"path": str(path), "architectures": [], "complete": False, "format": "unknown"}


def inspect_archive(path):
    binaries = []
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                infos = zf.infolist()
                for m in infos[:1000]:
                    if not m.is_dir() and (Path(m.filename).suffix in BINARY_SUFFIXES or ".so." in m.filename):
                        with zf.open(m) as s:
                            arch = header_architecture(s.read(4096))
                        binaries.append({"member": m.filename, "architectures": [arch] if arch else [], "complete": bool(arch)})
                return {"path": str(path), "format": "zip", "binaries": binaries, "complete": len(infos) <= 1000}
        if tarfile.is_tarfile(path):
            with tarfile.open(path, "r|*") as tf:
                cnt = 0
                for m in tf:
                    cnt += 1
                    if cnt > 1000:
                        return {"path": str(path), "format": "tar", "binaries": binaries, "complete": False}
                    if m.isfile() and (Path(m.name).suffix in BINARY_SUFFIXES or ".so." in m.name):
                        s = tf.extractfile(m)
                        if s:
                            with s:
                                arch = header_architecture(s.read(4096))
                            binaries.append({"member": m.name, "architectures": [arch] if arch else [], "complete": bool(arch)})
                return {"path": str(path), "format": "tar", "binaries": binaries, "complete": True}
    except Exception as exc:
        return {"path": str(path), "format": "archive", "complete": False, "error": str(exc), "binaries": []}
    return None


def source_trace(dep, state, root, files):
    declared = [i for i in state["dependencies"] if i["name"].lower() == dep["name"].lower() and i["source"] and i["kind"] in {"git", "submodule", "archive"}]
    if declared:
        return {"level": 1, "detail": "构建配置中已有源码地址", "sources": [i["source"] for i in declared[:5]]}
    embedded = [relative(p, root) for p in files if p.suffix in SOURCE_SUFFIXES and dep["name"].lower() in [pt.lower() for pt in p.parts]]
    if embedded:
        return {"level": 2, "detail": "项目内有同名源码线索", "sources": embedded[:5]}
    return {"level": 4, "detail": "需人工确认 ARM 版本包或源码来源"}


def source_host(source):
    if "://" in source:
        try:
            return (urlsplit(source).hostname or "").lower()
        except ValueError:
            return ""
    m = re.match(r"(?:[^@/]+@)?([^/:]+):", source)
    return m[1].lower() if m else ""


def git_probe(argv, cwd, timeout, logs):
    cmd = ["git", "-c", "credential.interactive=false", "-c", "core.askPass=", "-c", "protocol.ext.allow=never"] + argv
    return run_command(cmd, cwd=cwd, timeout=timeout, log_dir=logs)


def safe_git_source(source):
    if not source or source.startswith("-") or "::" in source:
        return False
    if "://" in source:
        return urlsplit(source).scheme.lower() in {"http", "https", "ssh", "git", "file"}
    return bool(re.match(r"^(?:[^@/:]+@)?[A-Za-z0-9.-]+:[^:]+$", source) or re.match(r"^(?:\.{1,2}[/\\]|[/\\]|[A-Za-z]:[/\\])", source))


def check_binaries(state, dep, root, result, ask):
    for val in dep["binary_paths"]:
        binary = Path(val) if Path(val).is_absolute() else root / val
        if not binary.is_file() or binary.is_symlink():
            continue
        try:
            check = inspect_archive(binary) if (binary.suffix.lower() in {".zip", ".tgz"} or binary.name.endswith(".tar.gz")) else None
            check = check or inspect_binary(binary)
            check["path"] = val
            result["binary_checks"].append(check)
        except OSError:
            pass


def is_standard_compatible(dep):
    """判定是否属于 4.1 规则定义的系统通用兼容包（如 pthread/m/z/zlib/openssl/gtest 等）。"""
    clean = re.sub(r"^lib", "", dep["name"].lower()).strip()
    return clean in STANDARD_COMPATIBLE_PACKAGES


def check_dependency(state, dep, records, root, work_dir, files, timeout, offline):
    reference = dep["reference"]["status"]
    if reference == "unused":
        skipped = {"status": "skipped", "reason": "当前已确认范围未引用", "binary_checks": []}
        check_binaries(state, dep, root, skipped, ask=False)
        dep["compatibility"] = skipped
        return
    result = {"status": "unknown", "evidence": [], "binary_checks": [], "reference_pending": reference == "unknown"}
    local_repo = next((r for r in state["repositories"] if r["path"] == dep["local_path"]), None)
    if local_repo:
        dep["current_commit"] = local_repo.get("commit", "")
        dep["current_branch"] = local_repo.get("branch", "")
    match, conflict = confirmed_match(dep, records)
    if conflict:
        pending(state, dep["id"] + "_confirmed", "核对 ARM 确认清单：" + dep["name"], conflict)
        result["confirmed_conflict"] = conflict
    if match:
        arm_src = match["arm_url"] not in {"", "—", "-"} and clean_source(match["arm_url"]) in {dep["source"], dep["local_path"]}
        arm_refs = re.split(r"\s*@\s*", match["arm_branch"])
        arm_ref = any(v and v in arm_refs for v in (dep["version"], dep.get("current_commit", ""), dep.get("current_branch", "")))
        already = bool(arm_src or arm_ref)
        result.update({"status": "confirmed", "confirmed": match, "already_switched": already})
        if not already:
            state["switch_list"].append({
                "dep_name": dep["name"], "arm_branch": match["arm_branch"], "arm_url": match["arm_url"],
                "current_ref": dep["version"] or dep.get("current_commit") or dep.get("current_branch") or "未知",
                "reference_status": reference, "switch_action": "由阶段 3 确认后切换；" + match["notes"],
                "source": "kunpeng_confirmed.md",
            })
        dep["compatibility"] = result
        return
    check_binaries(state, dep, root, result, ask=True)
    arches = {a for c in result["binary_checks"] for a in c.get("architectures", [])}
    arches.update(a for c in result["binary_checks"] for e in c.get("binaries", []) for a in e["architectures"])
    if arches & {"x86", "x86_64", "arm32"}:
        result["status"] = "architecture_bound"
        result["source_trace"] = source_trace(dep, state, root, files)
        pending(state, dep["id"] + "_arch", "确认 x86 预编译二进制替代方案：" + dep["name"],
                "%s 含 %s 架构二进制 (%s)" % (dep["name"], ", ".join(sorted(arches)), ", ".join(dep["binary_paths"][:3])),
                options=[{"id": "rebuild_from_source", "label": "从源码重新编译"}, {"id": "provide_arm_pkg", "label": "提供鲲鹏版本包路径"}, {"id": "disable", "label": "禁用该模块"}])
        dep["compatibility"] = result
        return
    if arches == {"aarch64"}:
        result["status"] = "arm_binary"
        result["evidence"].append("本地二进制已为 aarch64 架构")
        dep["compatibility"] = result
        return
    if dep["kind"] in {"system", "system_package"} or is_standard_compatible(dep):
        result["status"] = "system_compatible"
        result["evidence"].append("主流 Linux ARM 发行版标准兼容依赖")
        dep["compatibility"] = result
        return
    local = root / dep["local_path"] if dep["local_path"] else None
    if local and local.is_dir():
        src_files = [p for p in files if inside(p, local) and p.suffix in SOURCE_SUFFIXES]
        x86_only = []
        for p in src_files[:200]:
            try:
                txt = read_text(p)
            except (OSError, ValueError):
                continue
            has_x86 = bool(re.search(r"__x86_64__|__i386__|_mm(?:256|512)?_|[<\"](?:immintrin|xmmintrin|emmintrin)\.h", txt))
            has_arm = bool(re.search(r"__aarch64__|__arm__|arm_neon\.h|SIMDE", txt, re.I))
            if has_x86 and not has_arm:
                x86_only.append(relative(p, root))
        if src_files and not x86_only:
            result["status"] = "source_compatible"
            result["evidence"].append("具备完整源码或已有 ARM 宏分支，可直接参与编译")
            dep["compatibility"] = result
            return
        if x86_only:
            result["status"] = "needs_source_migration"
            result["architecture_clues"] = x86_only[:10]
            result["evidence"].append("内嵌源码含 x86 线索，交阶段 4 源码扫描与适配处理")
            dep["compatibility"] = result
            return
    if dep["kind"] in {"git", "submodule"}:
        host = source_host(dep["source"])
        result["source_visibility"] = "public_platform" if host in PUBLIC_HOSTS else "private_or_unknown"
        if host in PUBLIC_HOSTS or is_standard_compatible(dep):
            result["status"] = "public_compatible"
            result["evidence"].append("公开平台开源仓库，支持从源码编译")
            dep["compatibility"] = result
            return
        branches = []
        if not offline and safe_git_source(dep["source"]):
            probe = git_probe(["ls-remote", "--heads", dep["source"]], root, timeout, work_dir / "logs" / "dependencies")
            if probe["returncode"] == 0:
                branches = [line for line in probe.get("output", "").splitlines() if ARM_PATTERN.search(line)][:10]
        result["arm_branches"] = branches
        result["status"] = "private_repo_review"
        pending(state, dep["id"] + "_private", "确认私有依赖仓库 ARM 适配版本：" + dep["name"],
                "私有来源 %s%s" % (dep["source"], ("，发现候选分支：" + ", ".join(branches[:3])) if branches else "，未检测到显式 ARM 分支"),
                priority="P1",
                options=[{"id": "use_current", "label": "当前分支已支持 ARM，直接编译"}, {"id": "switch_branch", "label": "指定 ARM 分支或版本"}, {"id": "skip", "label": "跳过/禁用"}])
    elif dep.get("package_mode") == "prebuilt" or dep["kind"] == "binary":
        result["status"] = "architecture_bound"
        pending(state, dep["id"] + "_prebuilt", "确认预编译依赖包 ARM 替代方案：" + dep["name"], dep["source"] or dep["local_path"])
    else:
        result["status"] = "source_rebuild_candidate"
    dep["compatibility"] = result


def analyze_compatibility(state, root, work_dir, files, environment, timeout, offline):
    confirmed_path = work_dir / "kunpeng_confirmed.md"
    if not confirmed_path.exists():
        tpl = Path(__file__).resolve().parent.parent / "assets" / "kunpeng_confirmed_template.md"
        if tpl.is_file():
            atomic_write_text(confirmed_path, read_text(tpl))
    records = parse_confirmed(read_text(confirmed_path)) if confirmed_path.is_file() else {}
    state["switch_list"] = []
    for repo in state["repositories"]:
        loc = root / repo["path"]
        if not (loc / ".git").exists():
            continue
        for field, cmd in (("remote", ["config", "--get", "remote.origin.url"]), ("branch", ["rev-parse", "--abbrev-ref", "HEAD"]), ("commit", ["rev-parse", "HEAD"])):
            probe = git_probe(cmd, loc, timeout, work_dir / "logs" / "dependencies")
            if probe["returncode"] == 0:
                val = probe.get("output", "").strip()
                repo[field] = clean_source(val) if field == "remote" else val
    for dep in state["dependencies"]:
        try:
            check_dependency(state, dep, records, root, work_dir, files, timeout, offline)
        except Exception as exc:
            dep["compatibility"] = {"status": "unknown", "error": str(exc)}
    for item in state["warnings"]:
        if item["code"] == "mkl":
            pending(state, "dep_mkl_strategy", "Intel 数学库 MKL 在 ARM 如何替代？", item["path"] + ":" + str(item["line"]),
                    priority="P1",
                    options=[{"id": "kml", "label": "使用鲲鹏数学库 KML 替代 MKL"}, {"id": "openblas", "label": "使用 OpenBLAS 替代 MKL"}, {"id": "disable", "label": "禁用"}])
    return state


def should_omit_from_report(dep):
    """按 dependency-analysis.md 4.1 报告精简规则，必定兼容项从报告正文中省略。"""
    status = dep.get("compatibility", {}).get("status", "")
    return status in {"system_compatible", "source_compatible", "public_compatible"}


def report_markdown(state, root, system):
    rows = [
        "# " + root.name + " 依赖分析报告", "",
        "> 分析时间：" + utc_now(),
        "> 项目路径：`" + markdown_cell(root) + "`",
        "> 构建系统：" + (system or "待确认"), "",
    ]
    visible_deps = [d for d in state["dependencies"] if not should_omit_from_report(d)]
    omitted_count = len(state["dependencies"]) - len(visible_deps)
    rows += [
        "## 1. 分析概览", "",
        "- 选定目标：" + markdown_cell(", ".join(state["reference_scope"]["targets"]) or "全量目标"),
        "- 构建配置：" + markdown_cell(state["reference_scope"]["build_config"] or "默认"),
        "- 识别依赖总数：%d（其中 %d 项为标准系统库/纯源码兼容项，按精简规则省略）" % (len(state["dependencies"]), omitted_count),
        "- 待用户确认项：%d" % len(state["pending_items"]),
        "- 命中免检待切换项：%d" % len(state["switch_list"]), "",
    ]
    if visible_deps:
        rows += ["## 2. 需关注依赖与引用核实清单", "", "| 名称 | 类型 | 来源/路径 | 版本 | 引用状态 | 兼容性状态 |", "|---|---|---|---|---|---|"]
        for dep in visible_deps:
            vals = [dep["name"], dep["kind"], dep["source"] or dep["local_path"] or "—", dep["version"] or "—",
                    dep["reference"]["status"], dep.get("compatibility", {}).get("status", "unknown")]
            rows.append("| " + " | ".join(markdown_cell(v) for v in vals) + " |")
        rows.append("")
    unused_deps = [d for d in state["dependencies"] if d["reference"]["status"] == "unused"]
    if unused_deps:
        rows += ["## 3. 声明但未实际引用的依赖（源码与构建图证据）", "", "| 依赖名称 | 声明位置 | 核实结论 |", "|---|---|---|"]
        for dep in unused_deps:
            decl = dep["declarations"][0] if dep["declarations"] else {"path": "—", "line": 0}
            ev = dep["reference"]["evidence"][0]["detail"] if dep["reference"]["evidence"] else "目标可达图中未链接且未包含"
            rows.append("| %s | `%s:%s` | %s（不构成移植风险） |" % (markdown_cell(dep["name"]), markdown_cell(decl["path"]), decl["line"], markdown_cell(ev)))
        rows.append("")
    if state["warnings"]:
        rows += ["## 4. 构建标志与架构约束提示（交阶段 4/5 处理）", ""]
        for item in state["warnings"][:15]:
            rows.append("- `%s:%s`：%s" % (markdown_cell(item["path"]), item["line"], markdown_cell(item["detail"])))
        rows.append("")
    rows += ["## 5. 待用户手动确认清单", ""]
    if state["pending_items"]:
        for item in state["pending_items"]:
            rows.append("- **%s**：%s" % (markdown_cell(item["question"]), markdown_cell(item["context"])))
    else:
        rows.append("无待确认项。")
    return "\n".join(rows) + "\n"


def write_reports(state, root, work_dir):
    reports = work_dir / "reports"
    name = re.sub(r"[^\w.-]", "_", root.name)
    report_path = reports / ("dependency_analysis_" + name + ".md")
    pending_path = reports / "stage_2_pending_items.md"
    switch_path = reports / "stage_2_switch_list.md"
    atomic_write_text(report_path, report_markdown(state, root, state["reference_scope"]["build_system"]))
    atomic_write_text(pending_path, pending_markdown(state["pending_items"], "依赖分析"))
    lines = ["# 阶段 2 待切换清单", ""]
    if state["switch_list"]:
        for item in state["switch_list"]:
            lines.append("```yaml")
            for k, v in item.items():
                lines.append(("- " if k == "dep_name" else "  ") + k + ": " + json.dumps(v, ensure_ascii=False))
            lines += ["```", ""]
    else:
        lines.append("无待切换项。")
    atomic_write_text(switch_path, "\n".join(lines) + "\n")
    state["output_files"] = {
        "result": str(reports / "dependency_result.json"),
        "report": str(report_path),
        "pending": str(pending_path),
        "switch_list": str(switch_path),
    }


def perform(args):
    root, work_dir = validate_paths(args.project_root, args.work_dir)
    try:
        return analyze_project(args, root, work_dir)
    except Exception as exc:
        atomic_write_json(work_dir / "reports" / "dependency_result.json", {
            "project_root": str(root), "execution_status": "failed", "error": str(exc), "previous_reports_valid": False,
        })
        raise


def analyze_project(args, root, work_dir):
    if args.timeout <= 0 or (args.max_files is not None and args.max_files <= 0):
        raise ValueError("--timeout and --max-files must be positive")
    env_path = work_dir / "reports" / "environment_result.json"
    files = list(iter_files(root, max_files=args.max_files))
    if env_path.is_file():
        environment = load_json(env_path)
        if not isinstance(environment.get("project_root"), str) or Path(environment["project_root"]).resolve() != root:
            raise ValueError("The environment report belongs to a different project")
        if environment.get("execution_status") != "completed":
            raise ValueError("Environment check has not completed")
    else:
        systems = []
        for s_name, markers in (("blade", {"BLADE_ROOT"}), ("bazel", {"WORKSPACE", "WORKSPACE.bazel", "MODULE.bazel"}),
                                ("cmake", {"CMakeLists.txt"}), ("make", {"Makefile", "makefile", "GNUmakefile"}), ("scons", {"SConstruct"})):
            if any((root / m).is_file() for m in markers):
                systems.append(s_name)
        if "blade" in systems and "scons" in systems:
            systems.remove("scons")
        if len(systems) > 1 and "cmake" in systems and "bazel" not in systems and "blade" not in systems:
            selected = "cmake"
        else:
            selected = systems[0] if len(systems) == 1 else None
        environment = {"project_root": str(root), "build_system": {"selected": selected, "candidates": systems}, "tools": {}, "fallback": True}
    if args.build_system:
        environment.setdefault("build_system", {})["selected"] = args.build_system
    state = {
        "project_root": str(root),
        "inputs": {"project_root": str(root), "targets": args.targets, "build_config": args.build_config,
                   "include_tests": args.include_tests, "offline": args.offline},
        "execution_status": "running",
    }
    state.update(collect_dependencies(root, files, environment))
    analyze_references(state, root, files, environment, args.targets, args.build_config, args.include_tests)
    analyze_compatibility(state, root, work_dir, files, environment, args.timeout, args.offline)
    write_reports(state, root, work_dir)
    # 报告生成后移除内部构建图，再写入结果文件。
    state.pop("graph", None)
    state.pop("cmake_subdirectories", None)
    state.pop("global_includes", None)
    state["execution_status"] = "completed"
    counts = {name: sum(d["reference"]["status"] == name for d in state["dependencies"]) for name in ("referenced", "unused", "unknown")}
    unused_names = [d["name"] for d in state["dependencies"] if d["reference"]["status"] == "unused"]
    ready = len(state["pending_items"]) == 0
    state["summary"] = {
        "execution_status": "completed",
        "stage_complete": ready,
        "needs_detail": not ready,
        "dependency_count": len(state["dependencies"]),
        "reference_counts": counts,
        "unused_dependencies": unused_names,
        "pending_count": len(state["pending_items"]),
        "switch_count": len(state["switch_list"]),
        "major_issues": [item["question"] for item in state["pending_items"][:5]],
        "incomplete_reasons": state["reference_scope"].get("incomplete_reasons", [])[:3],
        "next_action": "依赖分析完成，无待确认项；输出引用统计、分析范围限制及报告位置。" if ready else "存在待确认依赖项；完整内容见 stage_2_pending_items.md，交阶段 3 统一确认。",
        "output_files": state["output_files"],
    }
    atomic_write_json(work_dir / "reports" / "dependency_result.json", state)
    return state["summary"]


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = JsonArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--build-system", choices=("bazel", "blade", "cmake", "make", "scons"))
    parser.add_argument("--targets", nargs="+", default=[])
    parser.add_argument("--build-config", default="")
    parser.add_argument("--include-tests", action="store_true")
    parser.add_argument("--timeout", type=int, default=10)
    parser.add_argument("--max-files", type=int, default=None)
    parser.add_argument("--offline", action="store_true")
    try:
        print(json.dumps(perform(parser.parse_args(argv)), ensure_ascii=False))
        return 0
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        print(json.dumps({"execution_status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2
    except Exception as exc:
        print(json.dumps({"execution_status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
