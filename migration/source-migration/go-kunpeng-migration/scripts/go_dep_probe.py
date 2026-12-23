#!/usr/bin/env python3
"""只读探测项目外部 Go 依赖在 linux/arm64 下的可用性（零下载、零编译、零外网）。

用法：
  go_dep_probe.py --project-root <PROJECT_ROOT> [--work-dir <WORK_DIR>]
                  [--gomodcache <目录>] [--go-bin <go 可执行文件>] [--output <JSON 路径>]

判定分四档：arm64-blocked、arm64-pure-go-fallback、arm64-supported、unknown；本地找不到
源码时标 source-unavailable。本模块只读：只解析 go.mod、import 与已存在的本地源码目录，
不调用 go get / go mod download / go list / go build，不访问网络，不创建任何目录。
退出码：0 成功，2 参数或项目目录无效。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import extract_build_tags, resolve_gomodcache, run_process_group  # noqa: E402

SCHEMA_VERSION = 1

STATUS_BLOCKED = "arm64-blocked"
STATUS_FALLBACK = "arm64-pure-go-fallback"
STATUS_SUPPORTED = "arm64-supported"
STATUS_UNKNOWN = "unknown"
STATUS_NO_SOURCE = "source-unavailable"

# 模块级聚合优先级：blocked > fallback > unknown > supported。
_STATUS_RANK = {STATUS_BLOCKED: 0, STATUS_FALLBACK: 1, STATUS_UNKNOWN: 2, STATUS_SUPPORTED: 3}

_SKIP_DIRS = frozenset({".git", "vendor", "testdata", "node_modules"})

_KNOWN_GOOS = frozenset({
    "aix", "android", "darwin", "dragonfly", "freebsd", "hurd", "illumos", "ios", "js",
    "linux", "nacl", "netbsd", "openbsd", "plan9", "solaris", "wasip1", "windows", "zos",
})
_KNOWN_GOARCH = frozenset({
    "386", "amd64", "amd64p32", "arm", "arm64", "arm64be", "loong64", "mips", "mips64",
    "mips64le", "mips64p32", "mips64p32le", "mipsle", "ppc", "ppc64", "ppc64le", "riscv",
    "riscv64", "s390", "s390x", "sparc", "sparc64", "wasm",
})
_UNIX_GOOS = frozenset({
    "aix", "android", "darwin", "dragonfly", "freebsd", "hurd", "illumos", "ios", "linux",
    "netbsd", "openbsd", "solaris",
})
_NEGATIVE_TAGS = frozenset({"noasm", "purego", "nounsafe", "noasmtest", "ignore"})
_COMPILER_TAGS = frozenset({"gc", "gccgo"})

_MAX_HOPS = 3
_MAX_PACKAGES = 32
_HEADER_BYTES = 65536

# 反引号原始字符串整体屏蔽（其中不可能出现 import 语句），其余字符串保留以便读取导入路径。
_GO_TOKEN_RE = re.compile(
    r"`[^`]*`|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)"
)
_IMPORT_BLOCK_RE = re.compile(r"(?m)^\s*import\s*\(([^)]*)\)")
_IMPORT_SINGLE_RE = re.compile(r'(?m)^\s*import\s+(?:[A-Za-z_.][\w.]*\s+)?"([^"]+)"')
_IMPORT_SPEC_RE = re.compile(r'(?:[A-Za-z_.][\w.]*\s+)?"([^"]+)"')
_MODULE_RE = re.compile(r"(?m)^\s*module\s+(\S+)")


def _mask_go_comments(text: str) -> str:
    """把 Go 注释与反引号原始字符串替换为空白（保留行数），字符串字面量原样保留。"""
    def replace(match: "re.Match[str]") -> str:
        token = match.group(0)
        if token.startswith(("`", "//", "/*")):
            return " " + "\n" * token.count("\n")
        return token

    return _GO_TOKEN_RE.sub(replace, text)


def _read_text(path: Path, limit: Optional[int] = None) -> str:
    """只读读取文件文本；limit 给定时只读前 limit 字节，读取失败返回空串。"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read() if limit is None else handle.read(limit)
    except OSError:
        return ""


def _walk_dirs(root: Path) -> Iterator[Tuple[Path, List[str]]]:
    """按目录产出 (目录, 文件名列表)，跳过排除目录与以 `.`/`_` 开头的目录。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith((".", "_")))
        yield Path(dirpath), sorted(filenames)


def _iter_gomod_files(root: Path) -> List[Path]:
    """列出项目内全部 go.mod（根模块与子目录模块），按路径排序。"""
    found = [dirpath / "go.mod" for dirpath, names in _walk_dirs(root) if "go.mod" in names]
    return sorted(found)


def _iter_go_files(root: Path) -> Iterator[Path]:
    """产出项目全部非测试生产 .go 文件，跳过以 `.`/`_` 开头的文件名。"""
    for dirpath, names in _walk_dirs(root):
        for name in names:
            if name.startswith((".", "_")) or not name.endswith(".go") or name.endswith("_test.go"):
                continue
            yield dirpath / name


def _imports_from_text(text: str) -> Set[str]:
    """从 Go 源码文本解析单行 import 与 import 块中的全部导入路径。"""
    masked = _mask_go_comments(text)
    found: Set[str] = set(_IMPORT_SINGLE_RE.findall(masked))
    for body in _IMPORT_BLOCK_RE.findall(masked):
        found.update(_IMPORT_SPEC_RE.findall(body))
    return found


def _is_stdlib(pkg: str) -> bool:
    """首段不含 `.` 的导入路径视为标准库。"""
    return "." not in pkg.split("/", 1)[0]


def _belongs_to(pkg: str, prefixes: Sequence[str]) -> bool:
    return any(pkg == prefix or pkg.startswith(prefix + "/") for prefix in prefixes)


def _own_module_prefixes(root: Path) -> List[str]:
    """读取项目内全部 go.mod 的 module 声明，作为项目自身模块前缀。"""
    prefixes: List[str] = []
    for gomod in _iter_gomod_files(root):
        match = _MODULE_RE.search(_read_text(gomod))
        if match and match.group(1) not in prefixes:
            prefixes.append(match.group(1))
    return prefixes


def collect_project_imports(project_root: Path) -> Set[str]:
    """收集项目实际 import 的外部包集合：剥离注释后解析 import，过滤标准库与自身模块。"""
    root = Path(project_root)
    own = _own_module_prefixes(root)
    imports: Set[str] = set()
    for path in _iter_go_files(root):
        for pkg in _imports_from_text(_read_text(path)):
            if _is_stdlib(pkg) or _belongs_to(pkg, own):
                continue
            imports.add(pkg)
    return imports


def _split_gomod_line(line: str) -> Tuple[str, str]:
    """拆出 go.mod 行正文与行尾注释（用于识别 `// indirect`）。"""
    if "//" in line:
        body, comment = line.split("//", 1)
        return body.strip(), comment.strip()
    return line.strip(), ""


def _parse_replace(left: str, right: str) -> Dict[str, str]:
    """解析 replace 左右两侧的 `<模块> [版本]`。"""
    lparts, rparts = left.split(), right.split()
    return {
        "old_module": lparts[0] if lparts else "",
        "old_version": lparts[1] if len(lparts) > 1 else "",
        "new_module": rparts[0] if rparts else "",
        "new_version": rparts[1] if len(rparts) > 1 else "",
    }


def _is_local_path(target: str) -> bool:
    """replace 右侧为文件系统路径（`./`、`../` 或绝对路径）时返回 True。"""
    return target.startswith(("./", "../", "/"))


def _subpkg_of(pkg: str, module_path: str) -> Optional[str]:
    """把导入路径还原为模块内子包相对路径，根包记 `.`，不属于该模块返回 None。"""
    if pkg == module_path:
        return "."
    if pkg.startswith(module_path + "/"):
        return pkg[len(module_path) + 1:]
    return None


def collect_gomod_deps(project_root: Path, imported_pkgs: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """解析全仓 go.mod 的 require 与 replace，并按最长模块前缀归属项目实际引用的子包。

    imported_pkgs 缺省时内部调用 collect_project_imports；未被项目 import 的子包不进 used_subpkgs。
    """
    root = Path(project_root)
    if imported_pkgs is None:
        imported_pkgs = collect_project_imports(root)
    entries: Dict[Tuple[str, str], Dict[str, Any]] = {}
    pending_replaces: List[Tuple[str, Dict[str, str]]] = []
    for gomod in _iter_gomod_files(root):
        rel = gomod.relative_to(root).as_posix()
        block = ""
        for raw in _read_text(gomod).splitlines():
            body, comment = _split_gomod_line(raw)
            if not body:
                continue
            if block:
                if body == ")":
                    block = ""
                    continue
                if block == "require":
                    parts = body.split()
                    if len(parts) >= 2:
                        key = (rel, parts[0])
                        entries.setdefault(key, {
                            "module": parts[0], "version": parts[1], "gomod_path": rel,
                            "direct": "indirect" not in comment, "replaces": [], "used_subpkgs": [],
                        })
                    continue
                if "=>" in body:
                    left, right = body.split("=>", 1)
                    pending_replaces.append((rel, _parse_replace(left.strip(), right.strip())))
                continue
            if re.match(r"^require\s*\($", body):
                block = "require"
                continue
            if re.match(r"^replace\s*\($", body):
                block = "replace"
                continue
            if body.startswith("require "):
                parts = body[len("require "):].split()
                if len(parts) >= 2:
                    key = (rel, parts[0])
                    entries.setdefault(key, {
                        "module": parts[0], "version": parts[1], "gomod_path": rel,
                        "direct": "indirect" not in comment, "replaces": [], "used_subpkgs": [],
                    })
                continue
            if body.startswith("replace ") and "=>" in body:
                left, right = body[len("replace "):].split("=>", 1)
                pending_replaces.append((rel, _parse_replace(left.strip(), right.strip())))

    for rel, replace in pending_replaces:
        _attach_replace(entries, rel, replace)

    # 最长前缀优先；同长度按字典序补齐为全序，避免集合迭代顺序影响归属结果。
    module_paths = sorted({entry["module"] for entry in entries.values()}, key=lambda item: (-len(item), item))
    used: Dict[str, Set[str]] = {}
    for pkg in imported_pkgs:
        owner = next((m for m in module_paths if _subpkg_of(pkg, m) is not None), None)
        if owner is None:
            continue
        used.setdefault(owner, set()).add(_subpkg_of(pkg, owner) or ".")
    for entry in entries.values():
        entry["used_subpkgs"] = sorted(used.get(entry["module"], set()))
    return [entries[key] for key in sorted(entries)]


def _attach_replace(entries: Dict[Tuple[str, str], Dict[str, Any]], rel: str, replace: Dict[str, str]) -> None:
    """把 replace 记录挂到同 go.mod 下匹配的 require 条目（版本精确优先，否则按模块匹配）。"""
    candidates = [entry for (gomod, module), entry in entries.items()
                  if gomod == rel and module == replace["old_module"]]
    if not candidates:
        return
    exact = [e for e in candidates if e["version"] == replace["old_version"]]
    for entry in exact or candidates:
        if replace not in entry["replaces"]:
            entry["replaces"].append(replace)


def _escape_module_cache(text: str) -> str:
    """按 Go module cache 转义规则把大写 ASCII 字母编码为 `!小写`。"""
    return "".join("!" + ch.lower() if "A" <= ch <= "Z" else ch for ch in text)


def _host_gomodcache(go_bin: Optional[str]) -> Optional[Path]:
    """只读获取宿主机原有 module cache：`go env GOMODCACHE`（GOTOOLCHAIN=local）或 `~/go/pkg/mod`。"""
    if go_bin:
        env = dict(os.environ)
        env["GOTOOLCHAIN"] = "local"
        env["GOPROXY"] = "off"
        try:
            rc, out, _err, _timed_out = run_process_group(
                [go_bin, "env", "GOMODCACHE"], env=env, timeout=10, merge_stderr=False
            )
        except OSError:
            rc, out = 1, ""
        value = out.strip()
        if rc == 0 and value and Path(value).is_dir():
            return Path(value)
    home = Path(os.path.expanduser("~")) / "go" / "pkg" / "mod"
    return home if home.is_dir() else None


def locate_module_source(
    module: str,
    version: str,
    project_root: Path,
    *,
    gomod_path: Optional[str] = None,
    replaces: Optional[Sequence[Dict[str, str]]] = None,
    gomodcache: Optional[Path] = None,
    work_dir: Optional[Path] = None,
    go_bin: Optional[str] = None,
) -> Tuple[Optional[Path], str]:
    """只读定位模块本地源码目录，返回 (source_dir, source_origin)；找不到时返回 (None, "none")。

    优先级：go.mod 本地路径 replace > 项目 vendor/<module> > 显式或解析出的已有 module cache
    > 宿主机只读缓存。全程不创建目录、不下载模块。
    """
    root = Path(project_root)
    for replace in replaces or ():
        target = replace.get("new_module", "")
        if not target or not _is_local_path(target):
            continue
        base = root / gomod_path if gomod_path else root
        candidate = Path(target) if Path(target).is_absolute() else (base.parent / target)
        if candidate.is_dir():
            return candidate.resolve(), "replace"

    vendor = root / "vendor" / module
    if vendor.is_dir():
        return vendor.resolve(), "vendor"

    if not version:
        return None, "none"
    leaf = f"{_escape_module_cache(module)}@{_escape_module_cache(version)}"
    caches: List[Tuple[Path, str]] = []
    if gomodcache is not None:
        caches.append((Path(gomodcache), "gomodcache"))
    else:
        try:
            resolved, _source = resolve_gomodcache(work_dir if work_dir is not None else root, create=False)
            caches.append((Path(resolved), "gomodcache"))
        except (OSError, ValueError):
            pass
    host = _host_gomodcache(go_bin)
    if host is not None:
        caches.append((host, "host-cache"))
    for cache, origin in caches:
        candidate = cache / leaf
        if candidate.is_dir():
            return candidate.resolve(), origin
    return None, "none"


def _suffix_tags(filename: str) -> Tuple[Optional[str], Optional[str]]:
    """按 Go 文件名后缀规则提取 `_GOOS` / `_GOARCH` 约束。"""
    stem = filename
    for suffix in (".go", ".s"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    parts = stem.split("_")
    goarch = goos = None
    if len(parts) >= 2 and parts[-1] in _KNOWN_GOARCH:
        goarch = parts[-1]
        parts = parts[:-1]
    if len(parts) >= 2 and parts[-1] in _KNOWN_GOOS:
        goos = parts[-1]
    return goos, goarch


def _tag_value(tag: str, target_os: str, target_arch: str) -> Optional[bool]:
    """三值求值单个构建标签：已知生效 True、已知不生效 False、未知业务标签 None。"""
    if tag in (target_os, target_arch, "gc"):
        return True
    if tag == "unix":
        return target_os in _UNIX_GOOS
    if tag in _KNOWN_GOOS or tag in _KNOWN_GOARCH or tag in _NEGATIVE_TAGS or tag in _COMPILER_TAGS:
        return False
    return None


def _and(left: Optional[bool], right: Optional[bool]) -> Optional[bool]:
    if left is False or right is False:
        return False
    return True if (left is True and right is True) else None


def _or(left: Optional[bool], right: Optional[bool]) -> Optional[bool]:
    if left is True or right is True:
        return True
    return False if (left is False and right is False) else None


def _not(value: Optional[bool]) -> Optional[bool]:
    return None if value is None else (not value)


class _ParseError(Exception):
    """构建约束表达式语法错误。"""


def _tokenize(expr: str) -> Optional[List[str]]:
    tokens: List[str] = []
    pos = 0
    while pos < len(expr):
        if expr[pos].isspace():
            pos += 1
            continue
        for op in ("&&", "||", "!", "(", ")"):
            if expr.startswith(op, pos):
                tokens.append(op)
                pos += len(op)
                break
        else:
            match = re.match(r"[A-Za-z0-9_.]+", expr[pos:])
            if not match:
                return None
            tokens.append(match.group(0))
            pos += len(match.group(0))
    return tokens


def _eval_new_expr(expr: str, target_os: str, target_arch: str) -> Optional[bool]:
    """递归下降求值 `//go:build` 表达式（`||`、`&&`、`!` 与括号），无法确定时返回 None。"""
    tokens = _tokenize(expr)
    if not tokens:
        return None
    pos = 0

    def parse_or() -> Optional[bool]:
        nonlocal pos
        value = parse_and()
        while pos < len(tokens) and tokens[pos] == "||":
            pos += 1
            value = _or(value, parse_and())
        return value

    def parse_and() -> Optional[bool]:
        nonlocal pos
        value = parse_unary()
        while pos < len(tokens) and tokens[pos] == "&&":
            pos += 1
            value = _and(value, parse_unary())
        return value

    def parse_unary() -> Optional[bool]:
        nonlocal pos
        if pos >= len(tokens):
            raise _ParseError
        token = tokens[pos]
        if token == "!":
            pos += 1
            return _not(parse_unary())
        if token == "(":
            pos += 1
            value = parse_or()
            if pos >= len(tokens) or tokens[pos] != ")":
                raise _ParseError
            pos += 1
            return value
        if token in ("&&", "||", ")"):
            raise _ParseError
        pos += 1
        return _tag_value(token, target_os, target_arch)

    try:
        value = parse_or()
    except _ParseError:
        return None
    return value if pos == len(tokens) else None


def _eval_legacy_line(line: str, target_os: str, target_arch: str) -> Optional[bool]:
    """求值单行旧式 `// +build`：空格为或、逗号为与、`!` 取反。"""
    options = line.split()
    if not options:
        return None
    value: Optional[bool] = False
    for option in options:
        term_value: Optional[bool] = True
        for term in option.split(","):
            negate = term.startswith("!")
            tag = term[1:] if negate else term
            item = _tag_value(tag, target_os, target_arch)
            term_value = _and(term_value, _not(item) if negate else item)
        value = _or(value, term_value)
    return value


def eval_file_active(filename: str, header_text: str, target_os: str, target_arch: str) -> Optional[bool]:
    """判定文件在目标平台是否生效：先按文件名后缀，再按 `//go:build`（优先）或 `// +build`。

    返回 True/False；遇到未知业务自定义标签等无法确定的情况返回 None，不静默当作生效或失效。
    """
    goos, goarch = _suffix_tags(filename)
    if goos is not None and goos != target_os:
        return False
    if goarch is not None and goarch != target_arch:
        return False
    tag_lines = extract_build_tags(header_text)
    new_expr = next((line[len("//go:build"):].strip() for line in tag_lines if line.startswith("//go:build")), None)
    if new_expr:
        return _eval_new_expr(new_expr, target_os, target_arch)
    legacy = [line.split("+", 1)[1][len("build"):].strip() for line in tag_lines if re.match(r"^//\s*\+build\s+", line)]
    if not legacy:
        return True
    value: Optional[bool] = True
    for line in legacy:
        value = _and(value, _eval_legacy_line(line, target_os, target_arch))
    return value


def _package_stats(pkg_dir: Path, source_dir: Path) -> Dict[str, Any]:
    """统计单个子包内非测试 .go 与 .s 在 linux/amd64 与 linux/arm64 下的生效数量。"""
    stats: Dict[str, Any] = {
        "amd64_go": 0, "arm64_go": 0, "amd64_s": 0, "arm64_s": 0,
        "unknown_files": 0, "amd64_only_go": 0, "amd64_asm_files": [],
    }
    for path in sorted(pkg_dir.iterdir()):
        name = path.name
        if not path.is_file() or name.startswith((".", "_")) or name.endswith("_test.go"):
            continue
        if not (name.endswith(".go") or name.endswith(".s")):
            continue
        header = _read_text(path, _HEADER_BYTES)
        amd = eval_file_active(name, header, "linux", "amd64")
        arm = eval_file_active(name, header, "linux", "arm64")
        if amd is None or arm is None:
            stats["unknown_files"] += 1
            continue
        if name.endswith(".go"):
            stats["amd64_go"] += int(amd)
            stats["arm64_go"] += int(arm)
            if amd and not arm:
                stats["amd64_only_go"] += 1
        else:
            stats["amd64_s"] += int(amd)
            stats["arm64_s"] += int(arm)
            if amd:
                stats["amd64_asm_files"].append(path.relative_to(source_dir).as_posix())
    return stats


def _classify(stats: Dict[str, Any]) -> str:
    """按方案四档规则给单个子包定档。"""
    if stats["arm64_go"] == 0 and stats["unknown_files"] == 0 and (stats["amd64_go"] > 0 or stats["amd64_only_go"] > 0):
        return STATUS_BLOCKED
    if stats["arm64_go"] > 0 and stats["arm64_s"] == 0 and stats["amd64_s"] > 0:
        return STATUS_FALLBACK
    if stats["arm64_go"] > 0 and (stats["arm64_s"] > 0 or stats["amd64_s"] == 0):
        return STATUS_SUPPORTED
    return STATUS_UNKNOWN


def _trace_packages(source_dir: Path, module_path: str, seeds: Sequence[str]) -> Tuple[List[str], List[str]]:
    """从 used_subpkgs 出发做同模块内部 import 追踪（最多 3 跳、上限 32 个子包）。

    只跟进在 linux/amd64 或 linux/arm64 下可能生效的 .go 文件，避免把仅服务其他平台的子包拉进判定。
    """
    seen: List[str] = []
    missing: List[str] = []
    frontier = list(seeds)
    for _hop in range(_MAX_HOPS + 1):
        nxt: List[str] = []
        for rel in frontier:
            if rel in seen or rel in missing:
                continue
            if len(seen) >= _MAX_PACKAGES:
                break
            pkg_dir = source_dir if rel == "." else source_dir / rel
            if not pkg_dir.is_dir():
                missing.append(rel)
                continue
            seen.append(rel)
            for path in sorted(pkg_dir.iterdir()):
                name = path.name
                if not path.is_file() or name.startswith((".", "_")) or not name.endswith(".go") or name.endswith("_test.go"):
                    continue
                text = _read_text(path)
                header = text[:_HEADER_BYTES]
                if eval_file_active(name, header, "linux", "amd64") is False and eval_file_active(name, header, "linux", "arm64") is False:
                    continue
                # 集合迭代顺序随 PYTHONHASHSEED 变化，必须排序后再入队，保证追踪顺序与定档跨进程确定。
                for pkg in sorted(_imports_from_text(text)):
                    sub = _subpkg_of(pkg, module_path)
                    if sub and sub not in seen and sub not in nxt and sub not in missing:
                        nxt.append(sub)
        frontier = nxt
        if not frontier:
            break
    return seen, missing


def _probe_module(entry: Dict[str, Any], source_dir: Path, module_path: str, used_subpkgs: Sequence[str]) -> None:
    """对已定位模块做子包追踪、逐包定档与模块级聚合，结果写回 entry。"""
    if used_subpkgs:
        packages, missing = _trace_packages(source_dir, module_path, used_subpkgs)
    else:
        # 间接依赖没有项目实际引用的子包：只检根目录，不做内部追踪（根目录无 .go 时按 unknown 处理）。
        packages, missing = (["."] if source_dir.is_dir() else []), []
    evidence: List[Dict[str, Any]] = []
    for rel in packages:
        pkg_dir = source_dir if rel == "." else source_dir / rel
        stats = _package_stats(pkg_dir, source_dir)
        status = _classify(stats)
        evidence.append({
            "subpkg": rel, "status": status,
            "amd64_go": stats["amd64_go"], "arm64_go": stats["arm64_go"],
            "amd64_s": stats["amd64_s"], "arm64_s": stats["arm64_s"],
            "unknown_files": stats["unknown_files"], "amd64_only_go": stats["amd64_only_go"],
        })
        if status == STATUS_BLOCKED:
            entry["blocked_packages"].append(rel)
        elif status == STATUS_FALLBACK:
            entry["fallback_packages"].append(rel)
        entry["amd64_asm_files"].extend(stats["amd64_asm_files"])
    entry["evidence"] = {"packages": evidence, "missing_subpkgs": missing}
    statuses = [item["status"] for item in evidence]
    entry["status"] = min(statuses, key=lambda item: _STATUS_RANK[item]) if statuses else STATUS_UNKNOWN


def probe_project_dependencies(
    project_root: Path,
    *,
    work_dir: Optional[Path] = None,
    gomodcache: Optional[Path] = None,
    go_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """只读探测项目外部 Go 依赖的 arm64 可用性，返回 schema_version/checked_modules/counts/modules。"""
    root = Path(project_root)
    imported = collect_project_imports(root)
    deps = collect_gomod_deps(root, imported)
    modules: List[Dict[str, Any]] = []
    for dep in deps:
        source_dir, origin = locate_module_source(
            dep["module"], dep["version"], root,
            gomod_path=dep["gomod_path"], replaces=dep["replaces"],
            gomodcache=gomodcache, work_dir=work_dir, go_bin=go_bin,
        )
        entry: Dict[str, Any] = {
            "module": dep["module"], "version": dep["version"], "gomod_path": dep["gomod_path"],
            "direct": dep["direct"], "status": STATUS_NO_SOURCE, "source_origin": origin,
            "source_dir": str(source_dir) if source_dir is not None else None,
            "used_subpkgs": list(dep["used_subpkgs"]),
            "blocked_packages": [], "fallback_packages": [], "amd64_asm_files": [],
            "evidence": {},
        }
        if source_dir is None:
            entry["evidence"] = {"reason": "source-unavailable"}
        else:
            _probe_module(entry, source_dir, dep["module"], dep["used_subpkgs"])
        modules.append(entry)
    counts = {STATUS_BLOCKED: 0, STATUS_FALLBACK: 0, STATUS_SUPPORTED: 0, STATUS_NO_SOURCE: 0, STATUS_UNKNOWN: 0}
    for entry in modules:
        counts[entry["status"]] += 1
    return {
        "schema_version": SCHEMA_VERSION,
        "checked_modules": len(modules),
        "counts": counts,
        "modules": modules,
    }


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project-root", required=True, type=Path, help="Go 项目根目录（必填）")
    ap.add_argument("--work-dir", type=Path, default=None, help="迁移工作目录，仅用于只读解析已有 GOMODCACHE")
    ap.add_argument("--gomodcache", type=Path, default=None, help="已存在的 Go module cache 目录（只读）")
    ap.add_argument("--go-bin", default=None, help="go 可执行文件路径，仅用于只读查询 go env GOMODCACHE")
    ap.add_argument("--output", type=Path, default=None, help="JSON 报告落盘路径（父目录须已存在）")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    """解析参数、只读探测并输出 JSON；参数或项目目录无效返回 2。"""
    args = _build_parser().parse_args(argv)
    if not args.project_root.is_dir():
        sys.stderr.write(f"go_dep_probe: ERROR: project root is not a directory: {args.project_root}\n")
        return 2
    if args.gomodcache is not None and not args.gomodcache.is_dir():
        sys.stderr.write(f"go_dep_probe: ERROR: --gomodcache is not a directory: {args.gomodcache}\n")
        return 2
    if args.output is not None and not args.output.parent.is_dir():
        sys.stderr.write(f"go_dep_probe: ERROR: output parent directory does not exist: {args.output.parent}\n")
        return 2
    doc = probe_project_dependencies(
        args.project_root, work_dir=args.work_dir, gomodcache=args.gomodcache, go_bin=args.go_bin
    )
    payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if args.output is not None:
        try:
            args.output.write_text(payload, encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(f"go_dep_probe: ERROR: cannot write {args.output}: {exc}\n")
            return 2
    sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
