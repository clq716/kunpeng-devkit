#!/usr/bin/env python3
"""Go 鲲鹏迁移分层验证门禁与测试脚手架生成器。

提供确定性的包级与全仓正交验证命令，以及按需测试模板渲染能力：
- `pkg`：阶段 4 单包快验/全验（双架构 build+vet、`-short` 单测、负向标签构建、`.abi0` 符号核验）；
- `repo`：阶段 5 全仓单次正交回归（按内存分级 `-p`、OOM 自动 `-p 1` 重试、可选旧版 `compat_go` 兼容构建）；
- `profile`：阶段 4 覆盖式基准采样与 pprof 热点映射；
- `render-guard` / `render-bench` / `render-diff` / `render-float-diff`：生成保护页越界、分档基准与差分测试（每个驱动独立成文件）。

纯标准库，Python 3.9+。
"""

from __future__ import annotations

import argparse
from collections import Counter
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
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from build_receipts import (  # noqa: E402
    ORIGIN_ACTIONS, PENDING_FILE, failure_origin, input_digests, pending_items, plan9_packages, receipt_path, reusable_early,
)
from go_toolchain import probe_go_version, select_compat_go  # noqa: E402
import go_vet_baseline  # noqa: E402
from migration_workspace import EXCLUDED_DIRS  # noqa: E402
from script_common import (
    amd64_target_state,  # noqa: E402
    KILL_GRACE_SEC,
    build_project_go_env,
    classify_go_infra_error,
    hash_file_sha256,
    inspect_asm_header,
    load_json_dict,
    now_iso,
    prepend_go_to_path,
    required_go_version,
    run_process_group,
    slugify,
)

SKILL_DIR = Path(__file__).resolve().parent.parent
GUARD_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "guard_page_test.go.tmpl"
BENCH_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "benchmark_test.go.tmpl"
FLOAT_DIFF_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "differential_float_test.go.tmpl"
DIFF_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "differential_test.go.tmpl"
WRITABLE_STATES_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "writable_states.go.tmpl"
WRITABLE_CALLS_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "writable_calls.go.tmpl"
CASES_JSON = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "cases.json"
DIFF_HELPERS_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "differential_helpers_test.go.tmpl"
GUARD_DEFAULT_LENGTHS = (0, 1, 2, 3, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 255, 257, 4095, 4096)
PAGE_BOUNDARY_LENGTHS = (4095, 4096, 4097)
DEFAULT_DIFF_SIZES = (16, 64, 1024, 65536, 262144, 1048576)
RECOGNIZED_NEG_TAGS = ("noasmtest", "noasm", "purego", "nounsafe")
VALID_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PLACEHOLDER_RE = re.compile(r"{{\s*([A-Z0-9_]+)\s*}}")
DIGEST_SUFFIXES = (".go", ".s", ".S", ".h", ".c", ".cc", ".cpp", ".cxx")
DIGEST_NAMES = ("go.mod", "go.sum")
DIGEST_SKIP_DIRS = frozenset({"testdata", "vendor"})
GO_TOO_OLD_RE = re.compile(r"[^\n]*requires go >= [^\n]*\(running go [^\n]*")
CGO_INCONCLUSIVE = "a dependency may need cgo, and x86_64-linux-gnu-gcc is missing"
TOKEN_STOPWORDS = frozenset({
    "amd64", "arm64", "asm", "avx", "avx2", "avx512", "sse", "sse2", "sse4",
    "bmi", "bmi2", "scalar", "neon", "sve", "generic", "other", "purego",
    "noasm", "noasmtest", "go", "func", "main", "loop", "test", "benchmark",
    "internal", "fast", "safe",
})
TOKEN_SYNONYMS = {
    "dec": ("dec", "decode", "decompress", "uncompress"),
    "decode": ("dec", "decode", "decompress", "uncompress"),
    "decompress": ("dec", "decode", "decompress", "uncompress"),
    "enc": ("enc", "encode", "compress"),
    "encode": ("enc", "encode", "compress"),
    "compress": ("enc", "encode", "compress"),
    "sum": ("sum", "sum64", "hash", "digest"),
    "hash": ("hash", "sum", "sum64", "digest"),
    "match": ("match", "matchlen", "prefix", "diff"),
    "crc": ("crc", "crc32", "crc32c"),
    "utf": ("utf", "utf8", "ascii", "valid"),
    "copy": ("copy", "move", "memcpy"),
    "xor": ("xor", "mask"),
}


def normalize_pkg_spec(pkg: str) -> str:
    """规整单包路径为 `.` 或 `./sub/pkg` 形式，禁止传入 `./...` 通配符。"""
    raw = (pkg or "").strip()
    if "..." in raw:
        raise ValueError(
            "Single-package gate `pkg` forbids ./... wildcard; pass a single package path like `.` or `pkg/sub`"
        )
    if raw in ("", ".", "./"):
        return "."
    cleaned = raw.lstrip("/")
    return cleaned if cleaned.startswith("./") else f"./{cleaned}"


def package_source_digest(project_root: Path, pkg_spec: str) -> Dict[str, Any]:
    """计算目标包生产源码（排除 `_test.go`、testdata、vendor 与排除目录）的确定性摘要，用于回执新鲜度校验。

    有意跳过测试文件：阶段 4 临时增删探针或基准测试不应使未改动生产代码的包回执失效。
    """
    root = Path(project_root).resolve()
    rel = normalize_pkg_spec(pkg_spec).lstrip("./") or "."
    pkg_dir = root if rel == "." else (root / rel).resolve()
    if not pkg_dir.is_dir():
        raise ValueError(f"Package directory not found for source digest: {pkg_spec}")
    rows: List[Tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(pkg_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and d not in DIGEST_SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith("_test.go"):
                continue
            if not (name.endswith(DIGEST_SUFFIXES) or name in DIGEST_NAMES):
                continue
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            rows.append((path.relative_to(root).as_posix(), hash_file_sha256(path)))
    digest = hashlib.sha256()
    for rel_path, file_hash in sorted(rows):
        digest.update(rel_path.encode("utf-8") + b"\0" + file_hash.encode("ascii") + b"\r\n")
    return {"digest": digest.hexdigest(), "files": len(rows)}


def compute_safe_parallel(max_cap: int = 4, gb_per_worker: int = 4) -> int:
    """结合 CPU 核数与 `/proc/meminfo` 可用内存计算防 OOM 的 `go test -p` 并发上限。"""
    cpus = os.cpu_count() or 1
    mem_gb = 8
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        txt = meminfo.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"(?m)^MemAvailable:\s+(\d+)\s+kB", txt) or re.search(r"(?m)^MemTotal:\s+(\d+)\s+kB", txt)
        if m:
            mem_gb = max(1, int(m.group(1)) // (1024 * 1024))
    return max(1, min(max_cap, cpus, max(1, mem_gb // max(1, gb_per_worker))))


def compute_repo_parallelism(override: Optional[int] = None) -> Tuple[int, int]:
    """返回阶段 5 全仓测试的 `(全量并发度, short/race 并发度)`；传正整数 override 时两者统一。"""
    if override is not None and override > 0:
        val = int(override)
        return val, val
    return (
        compute_safe_parallel(max_cap=4, gb_per_worker=6),
        compute_safe_parallel(max_cap=4, gb_per_worker=3),
    )


def detect_oom_killed_packages(output: str) -> List[str]:
    """识别仅因 OS OOM（`signal: killed` 且无测试失败或编译失败）中断的 Go 包列表。"""
    text = output or ""
    low = text.lower()
    if "signal: killed" not in low:
        return []
    if "--- FAIL:" in text or "[build failed]" in low or "[setup failed]" in low:
        return []
    pkgs: List[str] = []
    seen = set()
    for m in re.finditer(r"(?m)^FAIL\t([^\s]+)", text):
        pkg = m.group(1).strip()
        if pkg and pkg not in seen:
            seen.add(pkg)
            pkgs.append(pkg)
    return pkgs


def _build_oom_retry_cmd(cmd: List[str], killed_pkgs: List[str]) -> Optional[List[str]]:
    """将并发度 `-p > 1` 的 `./...` 测试命令改写为仅针对 OOM 包的 `-p 1` 串行重试命令。"""
    if not killed_pkgs or not cmd or cmd[-1] != "./..." or "test" not in cmd:
        return None
    test_idx = cmd.index("test")
    # 仅在 `go test` 子命令之后的独立选项位查找 `-p N` 或 `-p=N`，避免误改其他标志的值。
    i = test_idx + 1
    p_flag_idx: Optional[int] = None
    p_inline = False
    p_val: Optional[int] = None
    while i < len(cmd) - 1:
        tok = cmd[i]
        if tok == "-p" and i + 1 < len(cmd) - 1:
            try:
                p_val = int(cmd[i + 1])
            except ValueError:
                return None
            p_flag_idx = i
            break
        if tok.startswith("-p="):
            try:
                p_val = int(tok.split("=", 1)[1])
            except ValueError:
                return None
            p_flag_idx = i
            p_inline = True
            break
        # 跳过带独立参数值的常见 go test 标志，避免把其值误当成 -p 标志。
        if tok in ("-timeout", "-tags", "-run", "-bench", "-benchtime", "-ldflags", "-gcflags", "-o"):
            i += 2
            continue
        i += 1
    if p_flag_idx is None or p_val is None or p_val <= 1:
        return None
    retry = list(cmd)
    if p_inline:
        retry[p_flag_idx] = "-p=1"
    else:
        retry[p_flag_idx + 1] = "1"
    return retry[:-1] + list(killed_pkgs)


def resolve_auto_compat_go(preflight_path: Optional[Path]) -> Optional[str]:
    """从 preflight.json 选出最旧的可执行兼容 Go（>=1.16、<项目 Go、>=go.mod 要求）。"""
    doc = load_json_dict(preflight_path)
    if not doc:
        return None
    installs = [i for i in (doc.get("host", {}).get("tools", {}).get("go_installations") or []) if isinstance(i, dict)]
    return select_compat_go(installs, required_go_version(doc.get("project") or {}), check_executable=True)


def extract_semantic_tokens(name: str) -> List[str]:
    """按驼峰与分隔符拆解标识符并剔除停用词与纯数字，提取用于匹配基准的语义词元。"""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    raw_parts = re.split(r"[^A-Za-z0-9]+", spaced.lower())
    out: List[str] = []
    seen = set()
    for p in raw_parts:
        if len(p) < 2 or p in TOKEN_STOPWORDS or p.isdigit():
            continue
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _expand_tokens(tokens: List[str]) -> set:
    """基于同义词表与词干前缀/后缀扩展语义词元集合，提高目标符号与基准函数的召回率。"""
    expanded = set(tokens)
    for t in tokens:
        if t in TOKEN_SYNONYMS:
            expanded.update(TOKEN_SYNONYMS[t])
        for stem, syns in TOKEN_SYNONYMS.items():
            if len(stem) >= 3 and (t.startswith(stem) or t.endswith(stem) or stem.startswith(t)):
                expanded.add(stem)
                expanded.update(syns)
    return expanded


def select_covering_benchmarks(
    targets_in_pkg: List[Dict[str, Any]],
    all_benchmarks: List[str],
    max_per_pkg: int = 8,
) -> Tuple[List[str], Dict[str, List[str]]]:
    """为同一包内的全部汇编目标挑选紧凑且覆盖各功能面的基准子集，返回 `(总选集, 按目标映射)`。"""
    if not all_benchmarks:
        return [], {str(t.get("path", "")): [] for t in targets_in_pkg}

    bench_tokens = {b: _expand_tokens(extract_semantic_tokens(b)) for b in all_benchmarks}
    selected: List[str] = []
    selected_set = set()
    per_target: Dict[str, List[str]] = {}

    def add_bench(bname: str) -> bool:
        """在不超过单包上限的前提下把基准名加入总选集。"""
        if bname in selected_set or len(selected) >= max_per_pkg:
            return False
        selected_set.add(bname)
        selected.append(bname)
        return True

    for t in targets_in_pkg:
        tid = str(t.get("path") or t.get("id") or "")
        raw_sources = [Path(tid).stem] + [str(s).lstrip("·") for s in (t.get("text_symbols") or [])]
        t_toks = _expand_tokens([tok for s in raw_sources for tok in extract_semantic_tokens(s)])
        scored: List[Tuple[int, int, str]] = []
        for b in all_benchmarks:
            bt = bench_tokens[b]
            overlap = len(t_toks & bt)
            substr_hits = sum(
                1 for tt in t_toks for btok in bt
                if len(tt) >= 4 and len(btok) >= 4 and (tt in btok or btok in tt)
            )
            score = overlap * 3 + substr_hits
            if score > 0:
                scored.append((score, -len(b), b))
        scored.sort(reverse=True)
        chosen: List[str] = []
        for _, _, bname in scored:
            chosen.append(bname)
            add_bench(bname)
            if len(chosen) >= 2:
                break
        if not chosen:
            for bname in all_benchmarks[:2]:
                chosen.append(bname)
                add_bench(bname)
        per_target[tid] = chosen

    return selected, per_target


def parse_coverprofile(cov_text: str) -> Dict[str, Tuple[int, int]]:
    """解析 `go test -coverprofile` 输出，按源文件汇总 `(命中语句数, 总语句数)`。"""
    stats: Dict[str, List[int]] = {}
    for raw in (cov_text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("mode:"):
            continue
        parts = line.split()
        if len(parts) < 3 or ":" not in parts[0]:
            continue
        file_part = parts[0].split(":", 1)[0]
        try:
            stmts = int(parts[1])
            count = int(parts[2])
        except ValueError:
            continue
        entry = stats.setdefault(file_part, [0, 0])
        entry[1] += stmts
        if count > 0:
            entry[0] += stmts
    return {k: (v[0], v[1]) for k, v in stats.items()}


def parse_pprof_top(pprof_text: str) -> List[Dict[str, Any]]:
    """解析 `go tool pprof -top` 文本表，提取热点函数的 flat%/cum% 占比。"""
    rows: List[Dict[str, Any]] = []
    pat = re.compile(r"^\s*\S+\s+([0-9.]+)%\s+[0-9.]+%\s+\S+\s+([0-9.]+)%\s+(\S+)")
    for raw in (pprof_text or "").splitlines():
        m = pat.match(raw)
        if not m:
            continue
        try:
            rows.append({"flat_pct": float(m.group(1)), "cum_pct": float(m.group(2)), "func": m.group(3)})
        except ValueError:
            continue
    return rows


def detect_negative_tags(preflight_path: Optional[Path], extra_tags: Optional[List[str]] = None) -> List[str]:
    """汇总 preflight.json 识别的纯 Go 负向回退标签（排除 appengine）与命令行附加标签。"""
    ordered: List[str] = []
    seen = set()

    def add_tag(tag: str) -> None:
        """校验标签字符合法性后去重追加。"""
        t = tag.strip()
        if not t or t in seen:
            return
        if not VALID_TAG_RE.fullmatch(t):
            raise ValueError(f"Invalid build tag: {t!r}")
        seen.add(t)
        ordered.append(t)

    if preflight_path and preflight_path.is_file():
        doc = json.loads(preflight_path.read_text(encoding="utf-8"))
        btags = doc.get("project", {}).get("build_tags", {})
        detected = btags.get("detected_negative_tags")
        if isinstance(detected, list) and detected:
            for t in detected:
                if isinstance(t, str) and t != "appengine":
                    add_tag(t)
        else:
            for group_key in ("negative_fallback_files", "missing_arm64_accel_files"):
                for item in btags.get(group_key, []):
                    blob = " ".join(item.get("tags") or [])
                    for nt in RECOGNIZED_NEG_TAGS:
                        if re.search(rf"\b{re.escape(nt)}\b", blob):
                            add_tag(nt)

    for t in extra_tags or []:
        add_tag(t)
    return ordered


def build_go_env(
    work_dir: Path,
    goos: Optional[str] = None,
    goarch: Optional[str] = None,
    strip_goroot: bool = False,
    preflight: Optional[Any] = None,
    state: Optional[Any] = None,
    return_meta: bool = False,
    create: bool = True,
) -> Union[Dict[str, str], Tuple[Dict[str, str], Dict[str, Any]]]:
    """构造统一的 Go 命令环境变量字典；return_meta=True 时同时返回精简摘要。"""
    env, meta = build_project_go_env(
        work_dir,
        preflight=preflight,
        state=state,
        goos=goos,
        goarch=goarch,
        strip_goroot=strip_goroot,
        create=create,
    )
    return (env, meta) if return_meta else env


def _step_result(
    name: str,
    cmd: List[str],
    env: Dict[str, str],
    rc: int,
    elapsed: float,
    out: str,
    timed_out: bool,
    tail_chars: int = 1500,
) -> Dict[str, Any]:
    """构造单步构建或测试的标准化回执字典。"""
    return {
        "name": name,
        "cmd": cmd,
        "goos": env.get("GOOS", ""),
        "goarch": env.get("GOARCH", ""),
        "rc": rc,
        "elapsed_s": elapsed,
        "passed": (rc == 0) and not timed_out,
        "timed_out": timed_out,
        "output_tail": (out or "").strip()[-tail_chars:],
    }


def run_step(
    name: str,
    cmd: List[str],
    cwd: Path,
    env: Dict[str, str],
    timeout_sec: int,
    tail_chars: int = 1500,
    keep_full_output: bool = False,
    address_space: int = 0,
) -> Dict[str, Any]:
    """以独立进程组执行单条 Go 门禁命令，超时强杀整组并自动标记被 OOM 杀死的包。

    `keep_full_output` 时在步骤字典附带 `full_output`（本次完整输出），供基线 vet 对比
    复用第一次输出；调用方须在写回执前弹出该键，普通回执不保存冗余输出。
    """
    started = time.monotonic()
    rc, full_out, _, timed_out = run_process_group(
        cmd, cwd=cwd, env=env, timeout=timeout_sec, merge_stderr=True, kill_grace=KILL_GRACE_SEC, address_space=address_space
    )
    elapsed = round(time.monotonic() - started, 3)
    step = _step_result(name, cmd, env, rc, elapsed, full_out, timed_out, tail_chars)
    if not step["passed"]:
        error_kind = classify_go_infra_error(full_out, timed_out=timed_out)
        if error_kind:
            step["error_kind"] = error_kind
            step["go_module_env"] = {
                key: env.get(key, "")
                for key in ("GOPROXY", "GOSUMDB", "GOMODCACHE", "GOTOOLCHAIN")
            }
    if not step["passed"] and not timed_out:
        oom_pkgs = detect_oom_killed_packages(full_out)
        if oom_pkgs:
            step["oom_killed_pkgs"] = oom_pkgs
        if "signal: killed" in full_out.lower():
            step["killed"] = True
        too_old = GO_TOO_OLD_RE.search(full_out)
        if too_old:
            step["go_too_old"] = too_old.group(0).strip()
    if keep_full_output:
        step["full_output"] = full_out
    return step


def _inspect_asm_headers(asm_path: Path) -> Tuple[bool, bool, bool, List[str]]:
    """读取汇编文件头注释与导出 TEXT 符号（无行数截断上限），返回 `(双标签, c2plan9, asm2arm, 符号列表)`。"""
    info = inspect_asm_header(asm_path.read_text(encoding="utf-8", errors="ignore"))
    return (
        bool(info["dual_tags_ok"]),
        bool(info["c2plan9_generated"]),
        bool(info["asm2arm_generated"]),
        list(info["text_symbols"]),
    )


def _nm_failure(
    step: Dict[str, Any],
    dual_tags_ok: bool = False,
    c2plan9_generated: bool = False,
    asm2arm_generated: bool = False,
) -> Dict[str, Any]:
    """构造 `verify_asm_and_nm` 失败早退时的统一返回字典。"""
    return {
        "step": step,
        "abi0_verified": False,
        "dual_tags_ok": dual_tags_ok,
        "c2plan9_generated": c2plan9_generated,
        "asm2arm_generated": asm2arm_generated,
        "asm_results": {},
    }


def _locate_nm_target(
    go_bin: str,
    project_root: Path,
    pkg_spec: str,
    env: Dict[str, str],
    timeout_sec: int,
    out_bin: Path,
) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    """编译包测试二进制（无测试时退回 `go list -export` 归档）作为 `go tool nm` 检查目标。"""
    compile_step = run_step(
        "nm_compile_testbin",
        [go_bin, "test", "-c", "-o", str(out_bin), pkg_spec],
        project_root,
        env,
        timeout_sec,
    )
    if not compile_step["passed"]:
        return None, compile_step
    if out_bin.is_file():
        return out_bin, None
    list_step = run_step(
        "nm_list_export",
        [go_bin, "list", "-export", "-f", "{{.Export}}", pkg_spec],
        project_root,
        env,
        timeout_sec,
    )
    exp = list_step["output_tail"].strip().splitlines()[-1] if list_step["output_tail"].strip() else ""
    if exp and Path(exp).is_file():
        return Path(exp), None
    return None, None


def _run_go_nm(
    go_bin: str,
    target_obj: Path,
    project_root: Path,
    env: Dict[str, str],
) -> Tuple[str, Dict[str, Any]]:
    """单次调用 `go tool nm` 获取完整符号表 stdout 并构造对应步骤回执。"""
    nm_cmd = [go_bin, "tool", "nm", str(target_obj)]
    nm_started = time.monotonic()
    nm_timed_out = False
    try:
        nm_proc = subprocess.run(
            nm_cmd, cwd=str(project_root), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        full_nm, nm_rc = nm_proc.stdout or "", nm_proc.returncode
        nm_out = full_nm + (nm_proc.stderr or "")
    except subprocess.TimeoutExpired:
        full_nm, nm_out, nm_rc, nm_timed_out = "", "", -9, True
    # 仅调用一次 nm：完整 stdout 用于符号检索，步骤回执保留合并尾部日志。
    nm_step = _step_result("nm_abi0", nm_cmd, env, nm_rc, round(time.monotonic() - nm_started, 3), nm_out, nm_timed_out)
    return full_nm, nm_step


def verify_asm_and_nm(
    go_bin: str,
    project_root: Path,
    work_dir: Path,
    pkg_spec: str,
    asm_file: Union[None, Path, Sequence[Path]],
    expect_symbols: List[str],
    timeout_sec: int,
    preflight: Optional[Any] = None,
) -> Dict[str, Any]:
    """核验生成 `*_arm64.s` 的双构建标签、生成器溯源标记，并通过单次 `go tool nm` 验证 `.abi0` 导出符号。"""
    if asm_file is None:
        asm_list: List[Path] = []
    elif isinstance(asm_file, (str, Path)):
        asm_list = [Path(asm_file)]
    else:
        asm_list = [Path(p) for p in asm_file if p]

    asm_meta: List[Tuple[str, bool, bool, bool, List[str]]] = []
    for raw_p in asm_list:
        ap = raw_p if raw_p.is_absolute() else (project_root / raw_p)
        if not ap.is_file():
            return _nm_failure({
                "name": "nm_abi0", "cmd": [go_bin, "tool", "nm"], "rc": 1,
                "elapsed_s": 0.0, "passed": False, "timed_out": False,
                "output_tail": f"Missing asm file: {ap}",
            })
        rel_key = _asm_rel_key(raw_p, project_root)
        d_ok, c2p_ok, a2a_ok, parsed_syms = _inspect_asm_headers(ap)
        asm_meta.append((rel_key, d_ok, c2p_ok, a2a_ok, parsed_syms))

    dual_tags_ok = bool(asm_meta) and all(d for _, d, _, _, _ in asm_meta)
    c2plan9_generated = bool(asm_meta) and all(c for _, _, c, _, _ in asm_meta)
    asm2arm_generated = bool(asm_meta) and all(a for _, _, _, a, _ in asm_meta)
    if len(asm_meta) == 1 and expect_symbols:
        symbols = list(dict.fromkeys(expect_symbols))
    else:
        symbols = list(dict.fromkeys(list(expect_symbols) + [s for _, _, _, _, psyms in asm_meta for s in psyms]))

    env = build_go_env(work_dir, "linux", "arm64", preflight=preflight)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="nm-gate-", dir=work_dir / "build" if (work_dir / "build").is_dir() else None) as td:
        target_obj, err_step = _locate_nm_target(go_bin, project_root, pkg_spec, env, timeout_sec, Path(td) / "pkg.test")
        if err_step is not None:
            return _nm_failure(err_step, dual_tags_ok, c2plan9_generated, asm2arm_generated)
        if target_obj is None:
            return _nm_failure({
                "name": "nm_abi0", "cmd": [go_bin, "tool", "nm"], "rc": 1,
                "elapsed_s": round(time.monotonic() - started, 3), "passed": False, "timed_out": False,
                "output_tail": "Neither test binary nor package export archive was produced for nm inspection",
            }, dual_tags_ok, c2plan9_generated, asm2arm_generated)

        full_nm, nm_step = _run_go_nm(go_bin, target_obj, project_root, env)
        if not nm_step["passed"]:
            return _nm_failure(nm_step, dual_tags_ok, c2plan9_generated, asm2arm_generated)

        # 链接后的静态 TEXT 为小写 t 和裸名，Go 归档则保留对象前缀与本地版本号。
        # 同名辅助函数可属于不同汇编文件，单个命中不能替另一个文件通过。
        static_needed = Counter(s[:-2] for *_, names in asm_meta for s in names if s.endswith("<>"))
        static_found: Counter[str] = Counter()
        if any(s.endswith("<>") for s in symbols):
            if target_obj == Path(td) / "pkg.test":
                pattern = r"^[ \t]*[0-9a-fA-F]+[ \t]+t[ \t]+(\S+)[ \t]*$"
            else:
                pattern = r"^.*\([^)]+\.o\):[ \t]*[0-9a-fA-F]+[ \t]+t[ \t]+(\S+)<[1-9][0-9]*>[ \t]*$"
            static_found.update(re.findall(pattern, full_nm, re.MULTILINE))

        def _sym_present(sym: str) -> bool:
            """静态符号按本地文本核对，其余入口允许包前缀和可选的 .abi0。"""
            if sym.endswith("<>"):
                name = sym[:-2]
                return static_found[name] >= max(1, static_needed[name])
            return bool(re.search(rf"(?m)\s[Tt]\s+(?:[^\s]*[./·])?{re.escape(sym)}(?:\.abi0)?$", full_nm))

        asm_results: Dict[str, Dict[str, Any]] = {}
        for key, d_ok, c2p_ok, a2a_ok, psyms in asm_meta:
            f_check = list(dict.fromkeys(expect_symbols)) if (len(asm_meta) == 1 and expect_symbols) else list(psyms)
            f_missing = [sym for sym in f_check if not _sym_present(sym)]
            asm_results[key] = {
                "abi0_verified": bool(f_check) and not f_missing,
                "dual_tags_ok": d_ok,
                "c2plan9_generated": c2p_ok,
                "asm2arm_generated": a2a_ok,
                "checked_symbols": f_check,
                "missing_symbols": f_missing,
            }

        missing = [sym for sym in symbols if not _sym_present(sym)]
        # 无任何 TEXT 符号的汇编文件不可视为通过 abi0 核验。
        passed = bool(symbols) and not missing and all(v["abi0_verified"] for v in asm_results.values())
        nm_step["passed"] = passed
        if not passed:
            nm_step["rc"] = 1
            nm_step["output_tail"] = (
                f"Missing symbols in go tool nm: {missing}" if missing else "no TEXT symbols to verify"
            )
        return {
            "step": nm_step,
            "abi0_verified": passed,
            "dual_tags_ok": dual_tags_ok,
            "c2plan9_generated": c2plan9_generated,
            "asm2arm_generated": asm2arm_generated,
            "checked_symbols": symbols,
            "missing_symbols": missing,
            "asm_results": asm_results,
        }


def build_pkg_plan(
    go_bin: str,
    pkg_spec: str,
    neg_tags: List[str],
    timeout_sec: int,
    stage: str = "quick",
    test_run: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """按 quick / fast / full 档位生成单包验证的命令执行计划。"""
    # main 包默认在项目根写同名可执行文件，可能覆盖源码或与目录冲突。保留编译和链接校验，丢弃输出。
    build = [go_bin, "build", "-o", os.devnull]
    if stage == "quick":
        short_to = min(60, timeout_sec)
        q_cmd = [go_bin, "test", *(["-run", test_run] if test_run else ["-short"]), "-count=1", "-timeout", f"{short_to}s", pkg_spec]
        return [
            {"name": "arm64_build", "goos": "linux", "goarch": "arm64", "cmd": [*build, pkg_spec], "timeout": timeout_sec},
            {"name": "amd64_build", "goos": "linux", "goarch": "amd64", "cmd": [*build, pkg_spec], "timeout": timeout_sec},
            {"name": "arm64_test_short", "goos": "linux", "goarch": "arm64", "cmd": q_cmd, "timeout": short_to + 15},
        ]

    plan: List[Dict[str, Any]] = [
        {"name": "arm64_build", "goos": "linux", "goarch": "arm64", "cmd": [*build, pkg_spec], "timeout": timeout_sec},
        {"name": "arm64_vet", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", pkg_spec], "timeout": timeout_sec},
        {"name": "amd64_build", "goos": "linux", "goarch": "amd64", "cmd": [*build, pkg_spec], "timeout": timeout_sec},
        {"name": "amd64_vet", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "vet", pkg_spec], "timeout": timeout_sec},
    ]
    if stage == "fast":
        fast_to = min(60, timeout_sec)
        fast_cmd = [go_bin, "test", *(["-run", test_run] if test_run else ["-short"]), "-count=1", "-timeout", f"{fast_to}s", pkg_spec]
        plan.append({"name": "arm64_test_fast", "goos": "linux", "goarch": "arm64", "cmd": fast_cmd, "timeout": fast_to + 10})
        return plan

    # 全量单测与 -race 留给阶段 5 repo 门禁一次性跑完，单包 full 仅保留 -short 与负向标签构建检查。
    short_to = min(300, timeout_sec)
    plan.append({
        "name": "arm64_test_short", "goos": "linux", "goarch": "arm64",
        "cmd": [go_bin, "test", "-short", "-count=1", "-timeout", f"{short_to}s", pkg_spec],
        "timeout": short_to + 15,
    })
    neg_to = min(90, timeout_sec)
    for tag in neg_tags:
        plan.extend([
            {"name": f"neg_{tag}_build", "goos": "linux", "goarch": "arm64", "cmd": [*build, "-tags", tag, pkg_spec], "timeout": neg_to},
            {"name": f"neg_{tag}_vet", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "-tags", tag, pkg_spec], "timeout": neg_to},
        ])
    return plan


def build_repo_plan(
    go_bin: str,
    neg_tags: List[str],
    parallel: int,
    timeout_sec: int,
    compat_go: Optional[str] = None,
    full_parallel: Optional[int] = None,
    all_neg_tests: bool = False,
) -> List[Dict[str, Any]]:
    """生成阶段 5 全仓一次性正交回归计划（双架构 build/vet、全量与 race 单测、负向标签与旧版兼容构建）。"""
    fp = full_parallel if (full_parallel and full_parallel > 0) else parallel
    race_to = timeout_sec
    neg_to = min(600 if parallel == 1 else 300, timeout_sec)
    plan: List[Dict[str, Any]] = [
        {"name": "arm64_build_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "./..."], "timeout": 180},
        {"name": "arm64_vet_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "./..."], "timeout": 180},
        {"name": "amd64_build_all", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "build", "./..."], "timeout": 180},
        {"name": "amd64_vet_all", "goos": "linux", "goarch": "amd64", "cmd": [go_bin, "vet", "./..."], "timeout": 180},
        {
            "name": "arm64_test_full_norace", "goos": "linux", "goarch": "arm64",
            "cmd": [go_bin, "test", "-count=1", "-p", str(fp), "-timeout", f"{timeout_sec}s", "./..."],
            "timeout": timeout_sec + 30,
        },
        {
            "name": "arm64_test_short_race", "goos": "linux", "goarch": "arm64",
            "cmd": [go_bin, "test", "-short", "-race", "-count=1", "-p", str(parallel), "-timeout", f"{race_to}s", "./..."],
            "timeout": race_to + 30,
        },
    ]
    for idx, tag in enumerate(neg_tags):
        plan.extend([
            {"name": f"neg_{tag}_build_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "build", "-tags", tag, "./..."], "timeout": 180},
            {"name": f"neg_{tag}_vet_all", "goos": "linux", "goarch": "arm64", "cmd": [go_bin, "vet", "-tags", tag, "./..."], "timeout": 180},
        ])
        if idx == 0 or all_neg_tests:
            plan.append({
                "name": f"neg_{tag}_test_short_all", "goos": "linux", "goarch": "arm64",
                "cmd": [go_bin, "test", "-short", "-count=1", "-p", str(parallel), "-timeout", f"{neg_to}s", "-tags", tag, "./..."],
                "timeout": neg_to + 30,
            })
    if compat_go:
        plan.append({
            "name": "compat_go_build_all", "goos": "linux", "goarch": "arm64",
            "strip_goroot": True, "cmd": [compat_go, "build", "./..."], "timeout": 180,
        })
    return plan


def _asm_rel_key(p: Path, project_root: Path) -> str:
    """将汇编路径规范化为与 `verify_asm_and_nm` 回执一致的项目相对 POSIX 键名。"""
    ap = p if p.is_absolute() else project_root / p
    if not p.is_absolute():
        return p.as_posix().lstrip("./")
    try:
        return ap.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        return ap.as_posix()


def vl_lengths(vl: Optional[int]) -> List[int]:
    """根据宿主机 SVE 向量字节长度生成边界测试长度集合（VL±1、2VL±1、3VL）。"""
    if not vl or vl <= 0:
        return []
    return sorted({n for n in (vl - 1, vl, vl + 1, 2 * vl - 1, 2 * vl, 2 * vl + 1, 3 * vl) if n >= 0})


def resolve_vl(vl: Optional[int], preflight: Optional[Path]) -> Optional[int]:
    """按 `--vl > preflight.json > procfs` 顺序解析目标机 SVE 向量长度（字节）。"""
    if vl:
        return int(vl)
    if preflight:
        doc = json.loads(Path(preflight).read_text(encoding="utf-8"))
        host = doc.get("host") or {}
        caps = host.get("capabilities") or host.get("isa_caps") or {}
        value = caps.get("sve_vl_bytes")
        if value:
            return int(value)
    vl_proc = Path("/proc/sys/abi/sve_default_vector_length")
    if vl_proc.is_file():
        try:
            v = int(vl_proc.read_text(encoding="utf-8").strip())
            if v > 0:
                return v
        except (OSError, ValueError):
            pass
    return None


def validate_diff_manifest(
    path: Path, diff_mode: str = "stream", expected_symbols: Optional[List[str]] = None
) -> Dict[str, Any]:
    """读取并校验由差分测试写出的清单（支持 stream / fixed-size / float-ulp），按需核对每个入口的命中次数。"""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"name": "diff_ladder", "mode": diff_mode, "passed": False, "elapsed_s": 0.0, "detail": f"unreadable diff manifest: {exc}"}
    ok, detail = check_diff_manifest_doc(doc, diff_mode, expected_symbols)
    return {"name": "diff_ladder", "mode": diff_mode, "passed": ok, "elapsed_s": 0.0, "detail": detail}


def _is_manifest_count(value: Any) -> bool:
    """JSON 计数只接受非负整数，排除布尔、浮点、显式 null 和字符串。"""
    return type(value) is int and value >= 0


def _entry_hit_problems(doc: Dict[str, Any], expected_symbols: Optional[List[str]]) -> List[str]:
    """核对 entries 结构与每个期望符号的唯一有效命中；对所有差分模式统一生效。

    每个符号只能有一条记录且 hits 为非负整数；期望符号的命中必须严格为正。
    布尔、字符串、数组、小数、负数、重复条目、空条目与非对象条目一律不得转成有效命中。
    """
    problems: List[str] = []
    if "entries" not in doc:
        if expected_symbols:
            problems.append("manifest has no per-entry hit record; declare it with render-diff --entry or render-float-diff --entry")
        return problems
    entries = doc["entries"]
    if not isinstance(entries, list):
        problems.append(f"entries must be a list of symbol/hit objects, got {type(entries).__name__}")
        return problems
    seen: Dict[str, int] = {}
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            problems.append(f"entries[{idx}] must be an object with symbol and hits, got {item!r}")
            continue
        symbol = item.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            problems.append(f"entries[{idx}].symbol must be a non-empty string, got {symbol!r}")
            continue
        hits = item.get("hits")
        if not _is_manifest_count(hits):
            problems.append(f"entry {symbol}: hits must be a non-negative integer count, got {hits!r}")
            continue
        if symbol in seen:
            problems.append(f"entry {symbol} is declared more than once; keep exactly one record per symbol")
            continue
        seen[symbol] = hits
    for symbol in expected_symbols or []:
        if symbol not in seen:
            problems.append(f"entry {symbol} is missing from the manifest")
        elif seen[symbol] <= 0:
            problems.append(f"entry {symbol} was never executed")
    return problems


def check_diff_manifest_doc(
    doc: Dict[str, Any], diff_mode: str = "stream", expected_symbols: Optional[List[str]] = None
) -> Tuple[bool, str]:
    """按指定差分模式对已加载的清单对象执行统一校验。

    三种模式共用同一套入口命中验收：每个 `--expect-symbol` 必须对应清单里唯一的有效符号条目，
    且命中次数为严格正整数。有效用例、未执行用例、空输出误判对所有模式生效；尺寸阶梯只看去重
    后的正尺寸，零长度保留为边界样本，不计入阶梯也不导致拒绝。float-ulp 的旧 schema 1 清单
    不强加字节输出与未执行字段，相关计数字段缺省按 0 处理；非法 JSON 结构与计数返回可读失败。
    """
    if not isinstance(doc, dict):
        return False, "diff manifest must be a JSON object with string keys"
    problems = _entry_hit_problems(doc, expected_symbols)
    counts: Dict[str, int] = {}
    for field in ("cases_passed", "cases_failed", "cases_not_executed", "empty_output_mismatches", "nonempty_outputs"):
        value = doc.get(field, 0)
        if not _is_manifest_count(value):
            return False, f"invalid diff manifest counter: {field} must be a non-negative integer count, got {value!r}"
        counts[field] = value
    sizes = doc.get("sizes")
    if not isinstance(sizes, list) or not all(_is_manifest_count(s) for s in sizes):
        return False, "sizes must be a list of non-negative integers"
    unique = sorted(set(sizes))
    boundary = [s for s in unique if s == 0]
    positive = [s for s in unique if s > 0]
    cases_passed = counts["cases_passed"]
    cases_failed = counts["cases_failed"]
    not_executed = counts["cases_not_executed"]
    empty_mismatches = counts["empty_output_mismatches"]
    nonempty_outputs = counts["nonempty_outputs"]
    if doc.get("passed") is not True:
        problems.append("passed is not true")
    if cases_failed:
        problems.append(f"{cases_failed} failed case(s)")
    if cases_passed <= 0:
        problems.append("no valid case passed")
    if not_executed:
        problems.append(f"{not_executed} case(s) were skipped or aborted before producing a verdict")
    if empty_mismatches:
        problems.append(f"{empty_mismatches} case(s) returned empty output where the reference produced output")
    if diff_mode != "float-ulp" and nonempty_outputs <= 0:
        problems.append("no case compared a non-empty reference output")
    has_sizes = bool(positive)
    ladder = (
        has_sizes
        and len(positive) >= 5
        and min(positive) <= 64
        and any(65536 <= s < 1048576 for s in positive)
        and max(positive) >= 1048576
    )
    shown = positive[:12]
    counted = f"cases passed/failed/not run: {cases_passed}/{cases_failed}/{not_executed}, boundary sizes: {boundary}, sizes: {shown}"
    if diff_mode == "fixed-size":
        if cases_passed < 8 or not has_sizes:
            problems.append("fixed-size mode requires passed=true, cases_failed=0, cases_passed>=8 and at least one size")
        return not problems, f"fixed-size mode {counted}" + (" | " + "; ".join(problems) if problems else "")
    if diff_mode == "float-ulp":
        ulp_tol = doc.get("ulp_tolerance")
        max_ulp = doc.get("max_observed_ulp")
        ulp_ok = True
        for field, value in (("ulp_tolerance", ulp_tol), ("max_observed_ulp", max_ulp)):
            if not _is_manifest_count(value):
                problems.append(f"{field} must be a non-negative integer count, got {value!r}")
                ulp_ok = False
        if not ulp_ok or max_ulp > ulp_tol or not ladder:
            problems.append("float-ulp requires max_observed_ulp<=ulp_tolerance and a full size ladder")
        return not problems, f"float-ulp cases {counted}, ulp={max_ulp}/{ulp_tol}" + (" | " + "; ".join(problems) if problems else "")
    if not ladder:
        problems.append("stream ladder must cover >=5 distinct positive sizes with min<=64B, mid [64KB,1MiB), max>=1MiB")
    return not problems, f"{counted}" + (" | " + "; ".join(problems) if problems else "")


def _pkg_build_records(args: argparse.Namespace, project_root: Path, pkg_spec: str) -> List[Dict[str, Any]]:
    """把本次指定的生成记录与同包待验汇编逐一对应，不扫描可能残留的旧记录。"""
    paths = getattr(args, "build_record", None) or []
    if not paths:
        return []
    from state_manager import verify_generation_record

    expected = {(project_root / p).resolve() for p in args.asm_file}
    package = (project_root / pkg_spec).resolve()
    records = {}
    for path in paths:
        path = path.resolve()
        doc = load_json_dict(path)
        output = doc.get("output")
        entries = doc.get("entries")
        if not isinstance(output, dict) or not output.get("asm") or not isinstance(entries, list) or not entries:
            raise ValueError(f"invalid --build-record: {path}")
        asm = (project_root / output["asm"]).resolve()
        if asm not in expected or asm.parent != package or not asm.is_relative_to(project_root):
            raise ValueError(f"--build-record {path} does not match a package --asm-file: {asm}")
        key = asm.relative_to(project_root).as_posix()
        if key in records:
            raise ValueError(f"multiple build records for {key}")
        if any(not isinstance(e, dict) or not e.get("go_name") for e in entries):
            raise ValueError(f"invalid entry in --build-record: {path}")
        symbols = sorted({e["go_name"] for e in entries})
        # 共用登记时的整份记录核验。各入口的来源与资产在登记时再独立核对。
        info = verify_generation_record(path, asm, symbols[0])
        # entries 只列 Go 入口。已核对完整汇编摘要，去重后的本地 TEXT 名以同一输出文件为准。
        local = sorted(s for s in _inspect_asm_headers(asm)[3] if s.endswith("<>"))
        records[key] = {"path": str(path), "sha256": info["sha256"], "asm_file": key, "symbols": symbols}
        if local:
            records[key]["local_symbols"] = local
    return [records[key] for key in sorted(records)]


def _check_record_coverage(records: List[Dict[str, Any]], results: Dict[str, Any]) -> None:
    """有记录时只为本次实际核验的生成文件和符号签发回执。"""
    if not records:
        return
    generated = {key for key, result in results.items() if result["c2plan9_generated"]}
    if generated != {r["asm_file"] for r in records}:
        raise ValueError("supply exactly one --build-record for each verified c2plan9 --asm-file")
    for record in records:
        checked = set(results[record["asm_file"]]["checked_symbols"])
        entries = set(record["symbols"])
        if not checked.intersection(entries) or checked - entries - set(record.get("local_symbols", ())):
            raise ValueError(f"checked symbols do not match --build-record {record['path']}")
        if hash_file_sha256(Path(record["path"])) != record["sha256"]:
            raise ValueError(f"--build-record changed during verification: {record['path']}")


def _try_reuse_receipt(
    reuse_from: Path,
    args: argparse.Namespace,
    project_root: Path,
    pkg_spec: str,
    stage: str,
    neg_tags: List[str],
    source: Dict[str, Any],
    diff_step: Optional[Dict[str, Any]],
    out_path: Path,
    records: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """检查同包历史回执的阶段、源码摘要、标签、文件新鲜度与符号覆盖；全匹配则返回复用回执。"""
    reuse_p = Path(reuse_from)
    old: Optional[Dict[str, Any]] = None
    reuse_mtime: Optional[float] = None
    try:
        loaded = json.loads(reuse_p.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            old = loaded
            reuse_mtime = reuse_p.stat().st_mtime
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"go_verify_gate: cannot read --reuse-receipt ({exc}); running the plan\r\n")
        return None
    if old and old.get("dry_run"):
        sys.stderr.write("go_verify_gate: dry_run receipt cannot be reused; running the plan\r\n")
        return None
    if not (old and old.get("passed") and old.get("stage") == stage):
        return None

    current_keys = {_asm_rel_key(p, project_root) for p in (args.asm_file or [])}
    old_keys = {str(k).lstrip("./") for k in (old.get("asm_results") or {})}
    stale_asm = any(
        (p if p.is_absolute() else (project_root / p)).is_file()
        and reuse_mtime is not None
        and (p if p.is_absolute() else (project_root / p)).stat().st_mtime > reuse_mtime
        for p in (args.asm_file or [])
    )
    old_symbols = {
        s for v in (old.get("asm_results") or {}).values() if isinstance(v, dict)
        for s in (v.get("checked_symbols") or [])
    }
    unchecked = sorted(set(args.expect_symbol or []) - old_symbols)
    reason = ""
    if old.get("pkg") != pkg_spec:
        reason = "pkg mismatch"
    elif old.get("source_digest") != source["digest"]:
        reason = "package sources changed since the receipt"
    elif (old.get("build_records") or []) != (records or []):
        reason = "build records changed since the receipt"
    elif stale_asm:
        reason = "asm file newer than receipt"
    elif old.get("neg_tags") != neg_tags:
        reason = "negative tags differ from the receipt"
    elif unchecked:
        reason = f"symbols not checked by the receipt: {unchecked}"
    elif not (current_keys and current_keys <= old_keys):
        reason = "missing --asm-file coverage"
    if reason:
        sys.stderr.write(f"go_verify_gate: reuse receipt skipped ({reason}); running the plan\r\n")
        return None

    receipt = dict(old)
    receipt.update({
        "receipt_path": str(out_path),
        "reused": True,
        "reused_from": str(reuse_p),
        "total_elapsed_s": 0.0,
        "source_digest": source["digest"],
        "source_files": source["files"],
    })
    if diff_step is not None:
        receipt["diff_ladder"] = diff_step
        # 去重旧回执中已有的 diff_ladder 步骤，避免多次复用时叠加重复条目。
        kept_steps = [s for s in (old.get("steps") or []) if not (isinstance(s, dict) and s.get("name") == "diff_ladder")]
        receipt["steps"] = kept_steps + [diff_step]
    return receipt


def cmd_pkg(args: argparse.Namespace) -> int:
    """执行 `pkg` 子命令：运行阶段 4 单包构建、单测、可选差分阶梯与 nm 符号核验并签发回执。"""
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    pkg_spec = normalize_pkg_spec(args.pkg)
    stage = getattr(args, "stage", "quick") or "quick"
    test_run = getattr(args, "test_run", None)
    neg_tags = detect_negative_tags(args.preflight, args.neg_tag)
    plan = build_pkg_plan(args.go, pkg_spec, neg_tags, args.timeout_sec, stage=stage, test_run=test_run)

    out_path = args.out or (work_dir / "build" / "verify" / f"pkg_{slugify(pkg_spec)}_gate.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = package_source_digest(project_root, pkg_spec)
    except ValueError:
        source = {"digest": None, "files": 0}

    if args.dry_run:
        receipt = {
            "schema_version": 1, "mode": "pkg", "stage": stage, "dry_run": True,
            "pkg": pkg_spec, "neg_tags": neg_tags, "passed": False,
            "abi0_verified": False, "dual_tags_ok": False, "c2plan9_generated": False, "asm2arm_generated": False,
            "asm_files": [p.as_posix() for p in (args.asm_file or [])], "asm_results": {},
            "source_digest": source["digest"], "source_files": source["files"], "planned_steps": plan,
        }
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    started = time.monotonic()
    diff_step: Optional[Dict[str, Any]] = None
    diff_mode = getattr(args, "diff_mode", "stream") or "stream"
    if getattr(args, "diff_manifest", None) is not None:
        diff_step = validate_diff_manifest(args.diff_manifest, diff_mode=diff_mode, expected_symbols=args.expect_symbol or [])
        if not diff_step["passed"]:
            receipt = {
                "schema_version": 1, "mode": "pkg", "stage": stage, "pkg": pkg_spec,
                "passed": False, "total_elapsed_s": 0.0,
                "abi0_verified": False, "dual_tags_ok": False, "c2plan9_generated": False, "asm2arm_generated": False,
                "asm_files": [p.as_posix() for p in (args.asm_file or [])], "asm_results": {},
                "source_digest": source["digest"], "source_files": source["files"],
                "diff_ladder": diff_step, "receipt_path": str(out_path), "steps": [diff_step],
            }
            out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            return 1

    records = _pkg_build_records(args, project_root, pkg_spec)
    reuse_from = getattr(args, "reuse_receipt", None)
    if reuse_from:
        reused = _try_reuse_receipt(reuse_from, args, project_root, pkg_spec, stage, neg_tags, source, diff_step, out_path, records)
        if reused is not None:
            _check_record_coverage(records, reused["asm_results"])
            out_path.write_text(json.dumps(reused, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
            print(json.dumps(reused, ensure_ascii=False, indent=2))
            return 0

    steps: List[Dict[str, Any]] = [diff_step] if diff_step is not None else []
    all_ok = True
    for item in plan:
        env = build_go_env(
            work_dir, item["goos"], item["goarch"], preflight=getattr(args, "preflight", None)
        )
        res = run_step(item["name"], item["cmd"], project_root, env, item["timeout"])
        steps.append(res)
        if not res["passed"]:
            all_ok = False
            break

    abi0_verified = dual_tags_ok = c2plan9_generated = asm2arm_generated = False
    asm_results: Dict[str, Any] = {}
    if all_ok and (args.asm_file or args.expect_symbol):
        nm_info = verify_asm_and_nm(
            args.go, project_root, work_dir, pkg_spec, args.asm_file, args.expect_symbol or [], args.timeout_sec,
            preflight=getattr(args, "preflight", None),
        )
        steps.append(nm_info["step"])
        abi0_verified = bool(nm_info["abi0_verified"])
        dual_tags_ok = bool(nm_info["dual_tags_ok"])
        c2plan9_generated = bool(nm_info.get("c2plan9_generated", False))
        asm2arm_generated = bool(nm_info["asm2arm_generated"])
        asm_results = dict(nm_info.get("asm_results") or {})
        if not nm_info["step"]["passed"]:
            all_ok = False

    if all_ok:
        _check_record_coverage(records, asm_results)
    receipt = {
        "schema_version": 1, "mode": "pkg", "stage": stage, "pkg": pkg_spec, "passed": all_ok,
        "build_records": records if all_ok else [],
        "total_elapsed_s": round(time.monotonic() - started, 3),
        "abi0_verified": abi0_verified, "dual_tags_ok": dual_tags_ok,
        "c2plan9_generated": c2plan9_generated, "asm2arm_generated": asm2arm_generated,
        "asm_results": asm_results, "neg_tags": neg_tags,
        "source_digest": source["digest"], "source_files": source["files"],
        "diff_ladder": diff_step, "receipt_path": str(out_path), "steps": steps,
    }
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def cmd_repo(args: argparse.Namespace) -> int:
    """执行 `repo` 子命令：运行阶段 5 全仓回归、OOM `-p 1` 自动重试并写出 `repo_gate_receipt.json`。

    `--compare-baseline-vet`（仅 repo 阶段）在 vet 步骤实际失败时复跑原始源树做多重集对比；
    命中遗留问题也不改判，继续跑完其余步骤并在回执 `baseline_vet` 中单列证据。
    """
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    neg_tags = detect_negative_tags(args.preflight, args.neg_tag)
    full_parallel, short_parallel = compute_repo_parallelism(args.parallel)
    if args.compat_go:
        compat_go: Optional[str] = str(args.compat_go)
    elif getattr(args, "no_compat_go", False):
        compat_go = None
    else:
        compat_go = resolve_auto_compat_go(args.preflight)
    plan = build_repo_plan(
        args.go, neg_tags, short_parallel, args.timeout_sec,
        compat_go=compat_go, full_parallel=full_parallel,
        all_neg_tests=bool(getattr(args, "all_neg_tests", False)),
    )

    if getattr(args, "race_subbuilds", False):
        for item in plan:
            if item["cmd"][1] == "test" and "-race" in item["cmd"]:
                item["race_subbuilds"] = True
    out_path = args.out or (work_dir / "reports" / "repo_gate_receipt.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.dry_run:
        receipt = {
            "schema_version": 1, "mode": "repo", "dry_run": True,
            "parallel": short_parallel, "full_parallel": full_parallel, "short_parallel": short_parallel,
            "compat_go": compat_go, "neg_tags": neg_tags, "passed": False, "planned_steps": plan,
        }
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    started_at = now_iso()
    # 重跑会覆盖同一份回执；保留首次运行的开始时间，阶段 5 的起点才不会被推后。
    previous = load_json_dict(out_path)
    first_started_at = str(previous.get("first_started_at") or previous.get("started_at") or started_at)
    started = time.monotonic()
    steps: List[Dict[str, Any]] = []
    all_ok = True
    oom_recovered = False
    compare_vet = bool(getattr(args, "compare_baseline_vet", False))
    baseline_compared: List[Dict[str, Any]] = []
    for item in plan:
        env = build_go_env(
            work_dir, item["goos"], item["goarch"], strip_goroot=bool(item.get("strip_goroot")),
            preflight=getattr(args, "preflight", None),
        )
        # Plugins loaded into a race binary must use the same runtime instrumentation.
        if item.get("race_subbuilds"):
            env["GOFLAGS"] = (env.get("GOFLAGS", "") + " -race").strip()
        res = run_step(item["name"], item["cmd"], project_root, env, item["timeout"],
                       keep_full_output=compare_vet and item["cmd"][1] == "vet")
        if item.get("race_subbuilds"):
            res["race_subbuilds"] = True
        steps.append(res)
        full_output = res.pop("full_output", "")
        if not res["passed"]:
            oom_pkgs = res.get("oom_killed_pkgs") or []
            retry_cmd = _build_oom_retry_cmd(item["cmd"], oom_pkgs) if (not res["timed_out"] and oom_pkgs) else None
            if retry_cmd is not None:
                retry_res = run_step(f"oom_retry_{item['name']}", retry_cmd, project_root, env, item["timeout"])
                steps.append(retry_res)
                if retry_res["passed"]:
                    res["oom_recovered"] = True
                    res["passed"] = True
                    oom_recovered = True
                    continue
            if not go_vet_baseline.eligible(item, res, compare_vet):
                all_ok = False
                break
            # vet 步骤真实失败：即使判定为基线遗留问题也不得改判，仅继续收集其余步骤证据。
            comparison = go_vet_baseline.compare_baseline_vet_step(item, res, full_output, project_root, work_dir, env)
            baseline_compared.append(comparison)
            all_ok = False
            if comparison["status"] != "matched":
                break
            continue

    receipt = {
        "schema_version": 1, "mode": "repo", "first_started_at": first_started_at,
        "started_at": started_at, "finished_at": now_iso(),
        "parallel": short_parallel, "full_parallel": full_parallel, "short_parallel": short_parallel,
        "compat_go": compat_go, "oom_recovered": oom_recovered, "neg_tags": neg_tags,
        "passed": all_ok, "total_elapsed_s": round(time.monotonic() - started, 3),
        "receipt_path": str(out_path), "steps": steps,
    }
    if baseline_compared:
        receipt["baseline_vet"] = go_vet_baseline.summarize_baseline_vet(baseline_compared, steps)
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def _render_template(template_path: Path, values: Dict[str, str], label: str) -> str:
    """读取 Go 测试模板文件并替换全部 `{{KEY}}` 占位符，存在遗留占位符时抛 ValueError。"""
    if not template_path.is_file():
        raise FileNotFoundError(f"{label} not found: {template_path}")
    raw = template_path.read_text(encoding="utf-8")
    rendered = PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], raw)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved template placeholders: {leftover}")
    return rendered


def _emit_rendered(rendered: str, out_path: Optional[Path]) -> int:
    """将渲染完成的测试源码写入 `--out`（并打印路径）或直接输出到 stdout。"""
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(str(out_path))
    else:
        sys.stdout.write(rendered)
    return 0


def render_guard_source(package: str, test_name: str, call_guarded: str, lengths: Optional[Sequence[int]] = None) -> str:
    """渲染带 `PROT_NONE` 尾部保护页的 Go 越界测试源码。"""
    return _render_template(
        GUARD_TEMPLATE,
        {
            "PACKAGE": package.strip(),
            "TEST_NAME": test_name.strip(),
            "CALL_GUARDED": call_guarded.strip(),
            "LENGTHS": "{" + ", ".join(str(n) for n in (GUARD_DEFAULT_LENGTHS if lengths is None else lengths)) + "}",
        },
        "Guard template",
    )


def cmd_render_guard(args: argparse.Namespace) -> int:
    """执行 `render-guard` 子命令，按宿主机 SVE VL 补齐边界长度后输出保护页测试源码。"""
    vl = resolve_vl(args.vl, args.preflight)
    lengths = list(GUARD_DEFAULT_LENGTHS)
    if vl:
        lengths = sorted(set(lengths) | set(vl_lengths(vl)) | set(PAGE_BOUNDARY_LENGTHS))
    sys.stderr.write(f"go_verify_gate: guard lengths ({len(lengths)}): {lengths}\r\n")
    return _emit_rendered(render_guard_source(args.package, args.test_name, args.call, lengths), args.out)


def render_bench_source(package: str, bench_name: str, prepare_expr: str, sizes: List[int]) -> str:
    """渲染多输入档位微基准 Go 测试源码。"""
    workload_lines = [
        f'\t\t{{name: "{f"{sz // 1024}KB" if sz >= 1024 and sz % 1024 == 0 else f"{sz}B"}", length: {sz}, seed: {idx}}},'
        for idx, sz in enumerate(sizes, 1)
    ]
    return _render_template(
        BENCH_TEMPLATE,
        {
            "PACKAGE": package.strip(),
            "BENCH_NAME": bench_name.strip(),
            "PREPARE": prepare_expr.strip(),
            "WORKLOADS": "\r\n".join(workload_lines),
        },
        "Benchmark template",
    )


def cmd_render_bench(args: argparse.Namespace) -> int:
    """执行 `render-bench` 子命令，合并 VL 长度档位后输出微基准测试源码。"""
    sizes = [int(x.strip()) for x in args.sizes.split(",") if x.strip()]
    if not sizes:
        raise ValueError("At least one benchmark size is required")
    vl = resolve_vl(args.vl, args.preflight)
    if vl:
        sizes = list(dict.fromkeys(sizes + vl_lengths(vl)))
    sys.stderr.write(f"go_verify_gate: benchmark sizes ({len(sizes)}): {sizes}\r\n")
    return _emit_rendered(render_bench_source(args.package, args.bench_name, args.prepare, sizes), args.out)


def _diff_helpers(test_name: str, entries: Sequence[str], cases: str) -> str:
    """将驱动共用的命中计数和清单写入逻辑嵌入测试函数，避免同包重名。"""
    if any(not isinstance(symbol, str) or not symbol.strip() for symbol in entries):
        raise ValueError("--entry must be a non-empty symbol")
    return _render_template(
        DIFF_HELPERS_TEMPLATE,
        {
            "TEST_NAME": test_name.strip(),
            "CASES": cases,
            "ENTRIES": ", ".join(json.dumps(symbol, ensure_ascii=False) for symbol in dict.fromkeys(entries)),
        },
        "Differential helpers",
    ).rstrip()


def render_float_diff_source(
    package: str,
    test_name: str,
    cases_code: str,
    calls_code: str,
    ulp_tolerance: int = 8,
    storage_imports: str = "",
    pass_marker: str = "",
    entries: Sequence[str] = (),
) -> str:
    """渲染带 ULP 容差检查的浮点差分 Go 测试源码。"""
    if not _is_manifest_count(ulp_tolerance) or ulp_tolerance >= 1 << 64:
        raise ValueError("ulp_tolerance must be a non-negative integer fitting uint64")
    return _render_template(
        FLOAT_DIFF_TEMPLATE,
        {
            "PACKAGE": package.strip(),
            "STORAGE_IMPORTS": storage_imports,
            "TEST_NAME": test_name.strip(),
            "ULP_TOLERANCE": str(ulp_tolerance),
            "DIFF_HELPERS": _diff_helpers(test_name, entries, cases_code),
            "CALLS": calls_code,
            "PASS_MARKER": pass_marker,
        },
        "Float differential template",
    )


def _trailing_newline(text: Optional[str]) -> str:
    """确保嵌入第 0 列的代码片段非空时以换行符结尾，防止粘连模板后续行。"""
    value = text or ""
    return value if (not value or value.endswith("\r\n")) else value + "\r\n"


def cmd_render_float_diff(args: argparse.Namespace) -> int:
    """执行 `render-float-diff` 子命令并输出浮点差分测试源码。"""
    rendered = render_float_diff_source(
        package=args.package,
        test_name=args.test_name,
        cases_code=args.cases,
        calls_code=args.calls,
        ulp_tolerance=args.ulp_tolerance,
        storage_imports=_trailing_newline(args.storage_imports),
        pass_marker=_trailing_newline(args.pass_marker),
        entries=args.entry,
    )
    return _emit_rendered(rendered, args.out)


def diff_case_rows(
    suite: Dict[str, Any],
    sizes: Sequence[int],
    vl: Optional[int] = None,
    seeds: int = 1,
) -> List[Tuple[str, str, int, int]]:
    """将 cases.json 中的测试套件展开为具体的 `(用例ID, 场景, 字节长度, 随机种子)` 行列表。"""
    element_bytes = max(1, int((suite.get("selectors") or {}).get("element_bits") or 8) // 8)
    ladder = sorted({int(s) for s in sizes} | set(vl_lengths(vl)) | set(PAGE_BOUNDARY_LENGTHS))
    rows: List[Tuple[str, str, int, int]] = []
    seed = 0
    for case in suite.get("cases") or []:
        category = str(case.get("lengths") or "")
        if category == "empty":
            lengths = [0]
        elif category == "single":
            lengths = [element_bytes]
        elif category == "at-least-two":
            lengths = [n for n in ladder if n >= 2]
        elif category == "nonempty":
            lengths = [n for n in ladder if n >= 1]
        else:
            raise ValueError(f"Unknown lengths category {category!r} in case {case.get('id')!r}")
        for length in lengths:
            for _ in range(max(1, int(seeds))):
                seed += 1
                rows.append((str(case.get("id")), str(case.get("scenario")), length, seed))
    if not rows:
        raise ValueError(f"Suite {suite.get('family')!r} produced no rows")
    return rows


def writable_fragment(mode: str, reference: str, actual: str, nan_class: bool = False) -> str:
    """渲染 `writable_states` 或 `writable_calls` 片段以填充差分模板的 `{{CALLS}}` 槽位。"""
    path = WRITABLE_STATES_TEMPLATE if mode == "states" else WRITABLE_CALLS_TEMPLATE
    rendered = _render_template(
        path,
        {"REFERENCE": reference.strip(), "ACTUAL": actual.strip(), "NAN_CLASS": "true" if nan_class else "false"},
        "Writable fragment",
    )
    return rendered.rstrip("\r\n") + "\r\n"


def render_diff_source(
    package: str,
    test_name: str,
    rows: Sequence[Tuple[str, str, int, int]],
    calls_code: str,
    storage_imports: str = "",
    pass_marker: str = "",
    seeds: int = 1,
    entries: Sequence[str] = (),
) -> str:
    """根据展开后的差分行列表渲染整数/字节流差分 Go 测试源码。"""
    case_lines = [
        f'\t\t{{name: "{f"{case_id}-{length}B" if seeds <= 1 else f"{case_id}-{length}B-s{seed}"}", scenario: "{scenario}", length: {length}, seed: {seed}}},'
        for case_id, scenario, length, seed in rows
    ]
    return _render_template(
        DIFF_TEMPLATE,
        {
            "PACKAGE": package.strip(),
            "STORAGE_IMPORTS": storage_imports,
            "TEST_NAME": test_name.strip(),
            "DIFF_HELPERS": _diff_helpers(test_name, entries, "\r\n".join(case_lines)),
            "CALLS": calls_code,
            "PASS_MARKER": pass_marker,
        },
        "Differential template",
    )


def cmd_render_diff(args: argparse.Namespace) -> int:
    """执行 `render-diff` 子命令：自检阶梯覆盖满足 `--diff-mode` 后输出差分测试源码。"""
    cases_doc = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    suites = {str(s.get("family")): s for s in cases_doc.get("suites") or []}
    if args.family not in suites:
        raise ValueError(f"Unknown family {args.family!r}; cases.json has: {', '.join(sorted(suites))}")
    sizes = [int(x.strip()) for x in args.sizes.split(",") if x.strip()]
    if not sizes:
        raise ValueError("At least one differential size is required")
    vl = resolve_vl(args.vl, args.preflight)
    rows = diff_case_rows(suites[args.family], sizes, vl, args.seeds)
    # 零长度保留在清单里作为边界样本；阶梯要求只看去重后的正尺寸。
    recorded = sorted({length for _, _, length, _ in rows})
    ok, detail = check_diff_manifest_doc(
        {"passed": True, "cases_failed": 0, "cases_passed": len(rows), "nonempty_outputs": len(rows), "sizes": recorded},
        args.diff_mode,
    )
    if not ok:
        raise ValueError(
            f"Generated cases would not satisfy --diff-mode {args.diff_mode}: {detail}; "
            "adjust --sizes / --seeds or pick the other mode"
        )
    if args.reference or args.actual:
        if not (args.reference and args.actual and args.storage_mode):
            raise ValueError("--reference and --actual need --storage-mode states|calls")
        calls_code = writable_fragment(args.storage_mode, args.reference, args.actual, args.nan_class)
        storage_imports = '\t"math"\r\n' if args.storage_imports is None else _trailing_newline(args.storage_imports)
    elif args.calls:
        calls_code = args.calls
        storage_imports = _trailing_newline(args.storage_imports) if args.storage_imports else ""
    else:
        raise ValueError("Pass --reference and --actual with --storage-mode, or pass --calls")
    rendered = render_diff_source(
        args.package, args.test_name, rows, calls_code, storage_imports, _trailing_newline(args.pass_marker), args.seeds,
        args.entry,
    )
    manifest = f"$WORK_DIR/build/verify/{args.test_name}_diff_manifest.json"
    sys.stderr.write(f"go_verify_gate: diff rows {len(rows)}, sizes {recorded}\r\n")
    sys.stderr.write(
        f"go_verify_gate: call hitCount(t, hits, \"<Symbol>\") before each candidate entry call, then run "
        f"KP_DIFF_MANIFEST={manifest} go test -run '^{args.test_name}$' -count=1 and pass "
        f"--diff-manifest {manifest} --diff-mode {args.diff_mode} to pkg --stage full\r\n"
    )
    return _emit_rendered(rendered, args.out)


def _empty_target_report(
    tid: str,
    pkg_spec: str,
    status: str,
    *,
    has_benchmarks: bool = False,
    candidate_benchmarks: Optional[List[str]] = None,
    covering_benchmarks: Optional[List[str]] = None,
    include_coverage_lists: bool = True,
) -> Dict[str, Any]:
    """构造未采样或采样跳过/失败时的目标默认 profile 报告记录。"""
    rec: Dict[str, Any] = {
        "target_id": tid,
        "pkg": pkg_spec,
        "has_benchmarks": has_benchmarks,
        "covered": False,
        "profile_status": status,
        "cpu_pct": 0.0,
    }
    if candidate_benchmarks is not None:
        rec["candidate_benchmarks"] = list(candidate_benchmarks)
    rec["covering_benchmarks"] = list(covering_benchmarks or [])
    if include_coverage_lists:
        rec["covered_fallback_files"] = []
        rec["matched_pprof_funcs"] = []
    return rec


def _score_profile_targets(
    pkg_spec: str,
    pkg_targets: List[Dict[str, Any]],
    selected_benches: List[str],
    per_t: Dict[str, List[str]],
    prof_passed: bool,
    cov_stats: Dict[str, Tuple[int, int]],
    pprof_rows: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """结合覆盖率与 pprof 热点为单个包内的各汇编目标计算覆盖状态与 CPU 占比。"""
    pkg_norm = pkg_spec.lstrip("./")
    results: Dict[str, Dict[str, Any]] = {}
    for t in pkg_targets:
        tid = str(t.get("path", ""))
        fb_files = list(t.get("go_fallback_files") or [])
        base_stem = re.sub(r"_(?:amd64|asm)$", "", Path(tid).stem)

        covered_fbs: List[str] = []
        for cov_path, (hit_stmts, _) in cov_stats.items():
            if hit_stmts <= 0:
                continue
            bname = Path(cov_path).name
            if bname in fb_files or (base_stem and base_stem in bname and not bname.endswith("_test.go")):
                covered_fbs.append(bname)

        raw_sources = [base_stem] + [str(s).lstrip("·") for s in (t.get("text_symbols") or [])]
        t_toks = _expand_tokens([tok for s in raw_sources for tok in extract_semantic_tokens(s)])
        matched_funcs: List[Dict[str, Any]] = []
        for row in pprof_rows:
            fn_full = row["func"]
            if pkg_norm and pkg_norm != "." and pkg_norm not in fn_full:
                continue
            fn_short = fn_full.rsplit("/", 1)[-1]
            if t_toks & _expand_tokens(extract_semantic_tokens(fn_short)):
                matched_funcs.append(row)

        cpu_pct = round(min(100.0, max((r["cum_pct"] for r in matched_funcs), default=0.0)), 2)
        is_covered = bool(prof_passed and (covered_fbs or matched_funcs))
        results[tid] = {
            "target_id": tid,
            "pkg": pkg_spec,
            "has_benchmarks": True,
            "covered": is_covered,
            "profile_status": "covered" if is_covered else "unprofiled-zero-coverage",
            "cpu_pct": cpu_pct,
            "covering_benchmarks": selected_benches if is_covered else per_t.get(tid, []),
            "covered_fallback_files": sorted(set(covered_fbs)),
            "matched_pprof_funcs": matched_funcs[:10],
        }
    return results


def _build_static_skip_profile(
    by_pkg: Dict[str, List[Dict[str, Any]]],
    total_actionable: int,
    min_targets: int,
    max_benches: int,
) -> Dict[str, Any]:
    """当项目目标数较少或仅涉及单包时跳过真实采样，仅返回静态基准匹配清单。"""
    pkg_reports: Dict[str, Any] = {}
    target_reports: Dict[str, Any] = {}
    for pkg_spec, pkg_targets in sorted(by_pkg.items()):
        all_benches = sorted({b for t in pkg_targets for b in (t.get("pkg_benchmarks") or [])})
        sel, per_t = select_covering_benchmarks(pkg_targets, all_benches)
        if max_benches > 0 and len(sel) > max_benches:
            sel = sel[:max_benches]
        pkg_reports[pkg_spec] = {"status": "static-rank-skipped", "benchmarks_total": len(all_benches), "selected_benchmarks": sel}
        for t in pkg_targets:
            tid = str(t.get("path", ""))
            cand_benches = list(per_t.get(tid, []))
            if max_benches > 0 and len(cand_benches) > max_benches:
                cand_benches = cand_benches[:max_benches]
            target_reports[tid] = _empty_target_report(
                tid, pkg_spec, "static-rank-skipped",
                has_benchmarks=bool(all_benches), candidate_benchmarks=cand_benches,
                covering_benchmarks=cand_benches, include_coverage_lists=False,
            )
    return {
        "schema_version": 1,
        "dry_run": False,
        "profile_skipped": True,
        "skip_reason": f"total_actionable={total_actionable} (< {min_targets}) or packages={len(by_pkg)} (<= 1); skipped bench sampling (pass --force to run)",
        "packages": pkg_reports,
        "targets": target_reports,
    }


def _profile_asm_files(preflight: Dict[str, Any]) -> List[Dict[str, Any]]:
    """profile 采集的汇编清单：与确认台账同准入（amd64_target_state 单一判定）。

    只收两端完整 (T,F) 的迁移对象；历史 arm64/unknown/名义 amd64 与部分字段条目
    不参与采集（不得充当 profile）；hw-probe 不属于 profile 采集口径。
    """
    return [
        f for f in preflight.get("project", {}).get("plan9_asm", {}).get("files", [])
        if amd64_target_state(f) == "target" and not f.get("has_sibling_arm64")
        and f.get("kernel_kind") != "hw-probe" and f.get("path")
    ]


def cmd_profile(args: argparse.Namespace) -> int:
    """执行 `profile` 子命令：按包筛选基准并采集 coverprofile 与 cpuprofile 热点。"""
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    preflight = json.loads(args.preflight.read_text(encoding="utf-8"))
    asm_files = _profile_asm_files(preflight)
    pkg_filter = {normalize_pkg_spec(p) for p in (args.pkg or [])}

    by_pkg: Dict[str, List[Dict[str, Any]]] = {}
    for f in asm_files:
        rel = str(f.get("path", ""))
        pkg_spec = normalize_pkg_spec(Path(rel).parent.as_posix() if "/" in rel else ".")
        if pkg_filter and pkg_spec not in pkg_filter:
            continue
        by_pkg.setdefault(pkg_spec, []).append(f)

    out_path = args.out or (work_dir / "reports" / "profile_coverage.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prof_dir = work_dir / "build" / "profile"
    prof_dir.mkdir(parents=True, exist_ok=True)
    env = build_go_env(work_dir, "linux", "arm64", preflight=getattr(args, "preflight", None))

    total_actionable = sum(len(v) for v in by_pkg.values())
    min_targets = max(1, int(getattr(args, "min_targets", 4)))
    max_benches = max(0, int(getattr(args, "max_benches", 6)))
    if (not getattr(args, "force", False)) and (not args.dry_run) and (total_actionable < min_targets or len(by_pkg) <= 1):
        report = _build_static_skip_profile(by_pkg, total_actionable, min_targets, max_benches)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    pkg_reports: Dict[str, Any] = {}
    target_reports: Dict[str, Any] = {}
    for pkg_spec, pkg_targets in sorted(by_pkg.items()):
        if args.dry_run:
            all_benches = sorted({b for t in pkg_targets for b in (t.get("pkg_benchmarks") or [])})
            sel, per_t = select_covering_benchmarks(pkg_targets, all_benches)
            pkg_reports[pkg_spec] = {"dry_run": True, "benchmarks_total": len(all_benches), "selected_benchmarks": sel}
            for t in pkg_targets:
                tid = str(t.get("path", ""))
                target_reports[tid] = _empty_target_report(
                    tid, pkg_spec, "dry-run" if all_benches else "unprofiled-no-benchmarks",
                    has_benchmarks=bool(all_benches), candidate_benchmarks=per_t.get(tid, []),
                    include_coverage_lists=False,
                )
            continue

        list_step = run_step(
            f"list_bench_{slugify(pkg_spec)}", [args.go, "test", "-list", "^Benchmark", pkg_spec],
            project_root, env, min(60, args.timeout_sec), tail_chars=10**9,
        )
        all_benches = [ln.strip() for ln in list_step.get("output_tail", "").splitlines() if ln.strip().startswith("Benchmark")]
        if not list_step["passed"] or not all_benches:
            status = "error-list-failed" if not list_step["passed"] else "unprofiled-no-benchmarks"
            pkg_reports[pkg_spec] = {"benchmarks_total": 0, "selected_benchmarks": [], "status": status}
            if not list_step["passed"]:
                pkg_reports[pkg_spec]["error_tail"] = list_step.get("output_tail", "")
            for t in pkg_targets:
                tid = str(t.get("path", ""))
                target_reports[tid] = _empty_target_report(tid, pkg_spec, status)
            continue

        selected_benches, per_t = select_covering_benchmarks(pkg_targets, all_benches)
        if max_benches > 0 and len(selected_benches) > max_benches:
            selected_benches = selected_benches[:max_benches]
        bench_regex = "^(?:" + "|".join(re.escape(b) for b in selected_benches) + ")$"
        cov_file = prof_dir / f"{slugify(pkg_spec)}.cover"
        cpu_file = prof_dir / f"{slugify(pkg_spec)}.cpu.pprof"
        prof_step = run_step(
            f"profile_{slugify(pkg_spec)}",
            [args.go, "test", "-run", "^$", "-bench", bench_regex, "-benchtime", args.benchtime, "-count=1",
             "-coverprofile", str(cov_file), "-cpuprofile", str(cpu_file), pkg_spec],
            project_root, env, args.timeout_sec,
        )
        cov_stats = parse_coverprofile(cov_file.read_text(encoding="utf-8", errors="ignore")) if cov_file.is_file() else {}
        pprof_rows: List[Dict[str, Any]] = []
        if cpu_file.is_file():
            try:
                pp = subprocess.run(
                    [args.go, "tool", "pprof", "-top", "-nodecount=120", str(cpu_file)],
                    cwd=str(project_root), env=env, capture_output=True, text=True, check=False, timeout=60,
                )
                if pp.returncode == 0:
                    pprof_rows = parse_pprof_top(pp.stdout)
            except subprocess.TimeoutExpired:
                pass
        pkg_reports[pkg_spec] = {
            "benchmarks_total": len(all_benches), "selected_benchmarks": selected_benches,
            "bench_passed": prof_step["passed"], "elapsed_s": prof_step["elapsed_s"], "pprof_samples": len(pprof_rows),
        }
        target_reports.update(_score_profile_targets(pkg_spec, pkg_targets, selected_benches, per_t, prof_step["passed"], cov_stats, pprof_rows))

    report = {"schema_version": 1, "dry_run": bool(args.dry_run), "packages": pkg_reports, "targets": target_reports}
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_go_env(args: argparse.Namespace) -> int:
    """执行 `go-env` 子命令：只读输出解析后的 Go 模块代理与缓存环境摘要或 shell export 行。

    shell 行另把预检选定的项目 Go 放到 PATH 首位，随后执行的裸 `go` 与门禁使用同一个 Go。
    """
    env, meta = build_project_go_env(
        args.work_dir, preflight=args.preflight, state=args.state, create=False
    )
    if args.format == "shell":
        parts = [
            f"{key}={shlex.quote(env.get(key, ''))}"
            for key in ("GOPROXY", "GOSUMDB", "GOMODCACHE", "GOCACHE", "GOTOOLCHAIN")
        ]
        preflight = load_json_dict(args.preflight or Path(args.work_dir) / "reports" / "preflight.json")
        project_go = str(((preflight.get("host") or {}).get("tools") or {}).get("project_go") or "")
        current = env.get("PATH") or ""
        path = prepend_go_to_path(project_go, current)
        if path != current:
            parts.append(f"PATH={shlex.quote(path)}")
        sys.stdout.write("export " + " ".join(parts) + "\n")
    else:
        print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


def _go_module_path(project_root: Path) -> str:
    """读取项目根 go.mod 声明的 module 路径；缺失时返回空串。"""
    gomod = project_root / "go.mod"
    if not gomod.is_file():
        return ""
    try:
        text = gomod.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    match = re.search(r"(?m)^\s*module\s+(\S+)", text)
    return match.group(1).strip().strip('"') if match else ""


def _canonical_pkg_for_dir(rel_dir: str, module_path: str) -> str:
    """将相对包目录转换为优先的包标识（有 module 路径用 import 路径，否则用 ./rel）。"""
    rel = (rel_dir or ".").strip().strip("/") or "."
    if rel == ".":
        return module_path or "."
    if module_path:
        return f"{module_path}/{rel}"
    return "./" + rel


def _dir_aliases(rel_dir: str, module_path: str) -> set:
    """生成包目录的相对路径、./ 形式与完整 import 路径别名集合。"""
    rel = (rel_dir or ".").strip().strip("/") or "."
    aliases = {rel}
    if rel == ".":
        aliases.update({"./.", "<module>"})
        if module_path:
            aliases.add(module_path)
    else:
        aliases.add("./" + rel)
        if module_path:
            aliases.add(f"{module_path}/{rel}")
    return aliases


def _pkg_aliases(name: str, module_path: str) -> set:
    """将包名（import 路径、./rel、相对目录）展开为可比较的别名集合。"""
    key = (name or "").strip()
    if not key:
        return set()
    if key in (".", "./.", "<module>"):
        return _dir_aliases(".", module_path)
    if key.startswith("./"):
        return _dir_aliases(key[2:] or ".", module_path)
    if module_path and (key == module_path or key.startswith(module_path + "/")):
        rel = "." if key == module_path else key[len(module_path) + 1:]
        return _dir_aliases(rel, module_path)
    return {key}


def _pkg_in_targets(pkg: str, targets: set, module_path: str) -> bool:
    """判断错误输出中的包名是否命中无纯 Go 回退目标包集合。"""
    return bool(_pkg_aliases(pkg, module_path) & targets)


def _has_pure_go_arm64_fallback(pkg_dir: Path) -> bool:
    """判断包目录是否存在纯 Go arm64 回退文件（arm64 标签、回退命名后缀或纯 Go 实现）。"""
    if not pkg_dir.is_dir():
        return False
    fallback_suffixes = ("_generic.go", "_other.go", "_purego.go", "_noasm.go", "_go.go", "_ref.go")
    for path in sorted(pkg_dir.glob("*.go")):
        if path.name.endswith("_test.go") or path.name.endswith("_amd64.go"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "import \"C\"" in text or "#cgo " in text:
            continue
        if path.name.endswith("_arm64.go") or path.name.endswith(fallback_suffixes):
            return True
        head = "\n".join(text.splitlines()[:12])
        for match in re.finditer(r"(?m)^//(?:go:build|\s*\+build)\s+(.+)$", head):
            expr = match.group(1)
            if re.search(r"\b(?:arm64|purego|noasm)\b", expr) and "!arm64" not in expr:
                return True
            if "!amd64" in expr and "!arm64" not in expr:
                return True
    return False


def _no_fallback_asm_target_packages(preflight: Dict[str, Any], project_root: Path) -> set:
    """收集无纯 Go 回退的 amd64 目标包别名集合（手写/avo 与 Sonic Native 两类）。"""
    module_path = _go_module_path(project_root)
    proj = preflight.get("project") or {}
    plan9 = proj.get("plan9_asm") or {}
    dirs = set()
    for entry in plan9.get("files") or []:
        if not isinstance(entry, dict):
            continue
        if amd64_target_state(entry) != "target":
            continue
        if entry.get("has_sibling_arm64") or entry.get("kernel_kind") == "hw-probe":
            continue
        if entry.get("has_go_fallback"):
            continue
        rel = str(entry.get("path") or "")
        if rel:
            dirs.add(Path(rel).parent.as_posix())
    if (proj.get("generators") or {}).get("sonic_native"):
        for entry in plan9.get("sonic_native_asm_files") or []:
            rel = str(entry.get("path") if isinstance(entry, dict) else entry or "")
            if not rel:
                continue
            asm_path = project_root / rel
            if not asm_path.is_file():
                continue
            if _has_pure_go_arm64_fallback(asm_path.parent):
                continue
            dirs.add(Path(rel).parent.as_posix())
    aliases: set = set()
    for rel_dir in dirs:
        aliases |= _dir_aliases(rel_dir, module_path)
    return aliases


def _scope_package_dirs(project_root: Path, scopes: Tuple[str, ...]) -> List[Path]:
    """列出路径含指定作用域目录段、且含非测试 Go 文件的包目录。"""
    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(project_root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS and d not in DIGEST_SKIP_DIRS]
        rel = Path(dirpath).relative_to(project_root).as_posix()
        if rel == "." or not any(part in scopes for part in rel.split("/")):
            continue
        if any(name.endswith(".go") and not name.endswith("_test.go") for name in filenames):
            found.append(Path(dirpath))
    return found


def _sonic_native_target_packages(preflight: Dict[str, Any], project_root: Path) -> set:
    """收集 Sonic Native 目标包别名：asm2arm 产物目录与 native/、loader/ 作用域内无纯 Go arm64 回退的包。"""
    proj = preflight.get("project") or {}
    if not (proj.get("generators") or {}).get("sonic_native"):
        return set()
    module_path = _go_module_path(project_root)
    dirs = set()
    for rel in (proj.get("file_ownership") or {}).get("sonic_native_asm") or []:
        rel = str(rel or "")
        asm_path = project_root / rel
        if rel and asm_path.is_file() and not _has_pure_go_arm64_fallback(asm_path.parent):
            dirs.add(Path(rel).parent.as_posix())
    for pkg_dir in _scope_package_dirs(project_root, ("native", "loader")):
        if not _has_pure_go_arm64_fallback(pkg_dir):
            dirs.add(pkg_dir.relative_to(project_root).as_posix())
    aliases: set = set()
    for rel_dir in dirs:
        aliases |= _dir_aliases(rel_dir, module_path)
    return aliases


def _rel_from_module_suffix(path_text: str, module_path: str) -> Optional[str]:
    """尝试从绝对路径中截出 module 路径之后的后缀作为相对目录。"""
    if not module_path:
        return None
    suffix = "/" + module_path.strip("/")
    idx = path_text.rfind(suffix)
    if idx == -1:
        return None
    rest = path_text[idx + len(suffix):].strip("/")
    return rest or "."


def _pkg_from_source_file(line: str, module_path: str, project_root: Optional[Path]) -> Optional[str]:
    """从 `file.go:line:col: ...` 诊断行推导所属包名。"""
    match = re.match(r"^([^\s:]+\.(?:go|s|S|c|cc|cpp)):\d+", line)
    if not match:
        return None
    source = Path(match.group(1))
    rel_dir: Optional[str] = None
    if source.is_absolute():
        if project_root is not None:
            try:
                rel_dir = source.resolve().parent.relative_to(Path(project_root).resolve()).as_posix()
            except (ValueError, OSError):
                rel_dir = None
        if rel_dir is None:
            rel_dir = _rel_from_module_suffix(str(source.parent), module_path)
    else:
        rel_dir = source.parent.as_posix()
    if rel_dir is None:
        return None
    return _canonical_pkg_for_dir(rel_dir, module_path)


def _pkg_from_abs_dir(path_text: str, module_path: str, project_root: Optional[Path]) -> Optional[str]:
    """从绝对目录路径推导所属包名。"""
    target = Path(path_text)
    if project_root is not None:
        try:
            rel = target.resolve().relative_to(Path(project_root).resolve()).as_posix()
            return _canonical_pkg_for_dir(rel, module_path)
        except (ValueError, OSError):
            pass
    rel = _rel_from_module_suffix(path_text, module_path)
    return _canonical_pkg_for_dir(rel, module_path) if rel is not None else None


def _top_level_package(line: str, module_path: str, project_root: Optional[Path]) -> str:
    """将没有 `# <pkg>` 标题的顶层诊断行归入对应包或 `<module>`。"""
    match = re.search(r"build constraints exclude all Go files in\s+(\S+)", line)
    if match:
        pkg = _pkg_from_abs_dir(match.group(1).rstrip(":,"), module_path, project_root)
        if pkg:
            return pkg
    match = re.match(r"package\s+(\S+?):", line)
    if match:
        return match.group(1)
    pkg = _pkg_from_source_file(line, module_path, project_root)
    return pkg if pkg else "<module>"


def _parse_go_build_errors_by_pkg(
    output: str, module_path: str, project_root: Optional[Path] = None
) -> Dict[str, List[str]]:
    """按 `# <pkg>` 标题归组 Go 编译诊断行，顶层行归入对应目录或 `<module>`。"""
    groups: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            current = None
            continue
        header = re.match(r"^#\s+(\S+)", line)
        if header:
            current = header.group(1).strip()
            groups.setdefault(current, [])
            continue
        if current is not None and not line.startswith("go: "):
            groups.setdefault(current, []).append(line)
            continue
        current = None
        package = _top_level_package(line, module_path, project_root)
        groups.setdefault(package, []).append(line)
    return groups


def _is_missing_asm_diag(line: str, allow_native_undefined: bool = False) -> bool:
    """判断单条诊断是否属于缺失汇编实现特征，排除混杂的语法/类型/未定义错误。

    `allow_native_undefined=True` 仅用于 Sonic Native 目标包：放行未混入
    `syntax error` / `cannot find package` / `redeclared` / `cgo:` 的 `undefined:` 诊断。
    """
    low = (line or "").lower()
    if any(marker in low for marker in ("redeclared", "cgo:")):
        return False
    if "undefined:" in low:
        return bool(allow_native_undefined) and not any(
            marker in low for marker in ("syntax error", "cannot find package")
        )
    return ("missing function body" in low) or ("build constraints exclude all go files" in low)


def _amd64_build_mode(preflight: Dict[str, Any], host_arch: str) -> str:
    """当前主机怎样执行 amd64 构建：`build` 照常构建，`skip` 跳过，`try` 构建但失败时不下结论。

    只有 arm64 主机缺交叉 C 编译器时才有后两种：项目自己有 CGO 文件就跳过；没有时 Go 交叉构建会自动关闭 CGO，
    照常能构建，失败则可能是依赖需要 CGO。
    """
    if (host_arch or "").lower() not in ("arm64", "aarch64") or shutil.which("x86_64-linux-gnu-gcc"):
        return "build"
    proj = preflight.get("project") or {}
    if (proj.get("cgo") or {}).get("files"):
        return "skip"
    return "try" if ((proj.get("plan9_asm") or {}).get("constraint_context") or {}).get("cgo") is True else "build"


def _skipped_cgo_step(name: str) -> Dict[str, Any]:
    """构造 arm64 主机缺交叉 C 编译器时跳过 amd64 构建的占位步骤。"""
    return {
        "name": name,
        "cmd": [],
        "goos": "linux",
        "goarch": "amd64",
        "rc": 0,
        "elapsed_s": 0.0,
        "passed": True,
        "timed_out": False,
        "skipped": True,
        "skip_reason": "skipped_cgo_cross",
        "output_tail": "",
    }


def _pick_error_kind(steps: Sequence[Dict[str, Any]]) -> Optional[str]:
    """从各步骤汇总基础设施故障类型，鉴权失败优先于网络超时。"""
    kinds = [str(step.get("error_kind") or "") for step in steps]
    if "dependency_auth" in kinds:
        return "dependency_auth"
    if "network_timeout" in kinds:
        return "network_timeout"
    return None


def _run_baseline_build_step(
    name: str,
    go_bin: str,
    project_root: Path,
    env: Dict[str, str],
    timeout_sec: int,
    tags: Optional[str] = None,
) -> Dict[str, Any]:
    """执行全仓 `go build ./...`（可带 tags），保留完整输出供按包解析后弹出。"""
    cmd = [go_bin, "build"]
    if tags:
        cmd += ["-tags", tags]
    cmd.append("./...")
    return run_step(name, cmd, project_root, env, timeout_sec, keep_full_output=True)


def _filter_listed_packages(output: str, targets: set, module_path: str) -> List[str]:
    """从 `go list` 输出提取合法包路径，过滤合并的 stderr 日志/警告与无回退目标包。"""
    packages: List[str] = []
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line or any(ch.isspace() for ch in line) or line.startswith(("go:", "warning:", "#")):
            continue
        if not _pkg_in_targets(line, targets, module_path):
            packages.append(line)
    return packages


def _run_non_target_build(
    name: str,
    go_bin: str,
    project_root: Path,
    env: Dict[str, str],
    timeout_sec: int,
    targets: set,
    module_path: str,
    tags: Optional[str] = None,
) -> Dict[str, Any]:
    """排除无回退目标包后编译其余业务包，确认它们真实编译通过。"""
    list_cmd = [go_bin, "list"]
    if tags:
        list_cmd += ["-tags", tags]
    list_cmd.append("./...")
    list_step = run_step(f"{name}_list", list_cmd, project_root, env, timeout_sec, keep_full_output=True)
    full = list_step.pop("full_output", "") or list_step.get("output_tail", "")
    if list_step.get("error_kind"):
        list_step["name"] = name
        return list_step
    if not list_step["passed"]:
        list_cmd = [go_bin, "list", "-e", "-f", "{{if not .Error}}{{.ImportPath}}{{end}}"]
        if tags:
            list_cmd += ["-tags", tags]
        list_cmd.append("./...")
        list_step = run_step(f"{name}_list", list_cmd, project_root, env, timeout_sec, keep_full_output=True)
        full = list_step.pop("full_output", "") or list_step.get("output_tail", "")
        if list_step.get("error_kind"):
            list_step["name"] = name
            return list_step
    packages = _filter_listed_packages(full, targets, module_path)
    if not packages:
        result: Dict[str, Any] = {
            "name": name,
            "cmd": list_step.get("cmd", []),
            "goos": env.get("GOOS", ""),
            "goarch": env.get("GOARCH", ""),
            "rc": list_step.get("rc", 0),
            "elapsed_s": list_step.get("elapsed_s", 0.0),
            "passed": bool(list_step.get("passed")),
            "timed_out": bool(list_step.get("timed_out")),
            "skipped": True,
            "skip_reason": "no_non_target_packages",
            "output_tail": list_step.get("output_tail", ""),
        }
        if list_step.get("error_kind"):
            result["error_kind"] = list_step["error_kind"]
        if list_step.get("go_module_env"):
            result["go_module_env"] = list_step["go_module_env"]
        return result
    build_cmd = [go_bin, "build"]
    if tags:
        build_cmd += ["-tags", tags]
    if len(packages) == 1:
        cmd = build_cmd + ["-o", os.devnull, packages[0]]
    else:
        cmd = build_cmd + list(packages)
    return run_step(name, cmd, project_root, env, timeout_sec, keep_full_output=True)


def _baseline_dry_run(
    args: argparse.Namespace,
    project_root: Path,
    work_dir: Path,
    preflight: Dict[str, Any],
    neg_tags: List[str],
    amd64_mode: str,
) -> int:
    """只读打印 baseline 执行计划与解析后的 Go 环境，不创建目录、不调用 go。"""
    _, meta = build_go_env(work_dir, "linux", "arm64", preflight=preflight, return_meta=True, create=False)
    planned: List[Dict[str, Any]] = []
    can_amd64 = amd64_mode != "skip"
    packages = plan9_packages(preflight)
    if args.phase in ("early", "prewarm") and not packages:
        planned.append({"name": args.phase, "skipped": True, "skip_reason": "no_plan9_target"})
    elif args.phase == "prewarm":
        planned += [{"name": name, "cmd": cmd} for name, cmd in _prewarm_commands(args.go, project_root, work_dir, packages)]
    elif args.phase in ("early", "probe"):
        if can_amd64:
            planned.append({"name": "amd64_build_all", "cmd": [args.go, "build", "./..."]})
        else:
            planned.append({"name": "amd64_build_all", "skipped": True, "skip_reason": "skipped_cgo_cross"})
        planned.append({"name": "arm64_probe_build", "cmd": [args.go, "build", "./..."]})
        if args.phase == "early":
            planned.append({"name": "arm64_test_dependencies", "cmd": _test_dependency_command(args.go, packages)})
    else:
        planned.append({"name": "arm64_build_all", "cmd": [args.go, "build", "./..."]})
        planned.append({
            "name": "arm64_non_target_build",
            "conditional": "only when all arm64 failures are expected_missing_asm",
            "cmd": [args.go, "build", "<non-target packages>"],
        })
        for tag in neg_tags:
            planned.append({"name": f"arm64_neg_{tag}_build", "cmd": [args.go, "build", "-tags", tag, "./..."]})
        if can_amd64:
            planned.append({"name": "amd64_build_all", "cmd": [args.go, "build", "./..."]})
        else:
            planned.append({"name": "amd64_build_all", "skipped": True, "skip_reason": "skipped_cgo_cross"})
        for tag in neg_tags:
            if can_amd64:
                planned.append({"name": f"amd64_neg_{tag}_build", "cmd": [args.go, "build", "-tags", tag, "./..."]})
            else:
                planned.append({"name": f"amd64_neg_{tag}_build", "skipped": True, "skip_reason": "skipped_cgo_cross"})
    plan = {
        "schema_version": 1,
        "mode": "baseline",
        "phase": args.phase,
        "dry_run": True,
        "project_root": str(project_root),
        "work_dir": str(work_dir),
        "go_module_env": meta,
        "planned_steps": planned,
    }
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


def _entry_inputs(go_bin: str, project_root: Path, env: Dict[str, str]) -> Dict[str, str]:
    """决定入口构建结果的输入：源码与依赖摘要，以及所用 Go 的版本。"""
    return {**input_digests(project_root), "go_version": probe_go_version(go_bin, env) or ""}


def _cut_short(step: Dict[str, Any]) -> bool:
    """构建因超时、内存不足或 Go 版本不够而中断：结果只反映本机条件，不能说明代码有没有问题。"""
    return bool(step.get("timed_out") or step.get("killed") or step.get("go_too_old"))


def _entry_builds(
    args: argparse.Namespace, project_root: Path, module_path: str, amd64_mode: str, proven: bool,
    env_arm64: Dict[str, str], env_amd64: Dict[str, str],
) -> Dict[str, Any]:
    """先 amd64 后 arm64 各做一次全仓构建，返回回执的构建部分；联网或鉴权故障立即停。

    `proven` 表示 amd64 在本机构建通过过。没有这个证明时，`try` 方式下的失败记为 `amd64_inconclusive`，不算不通过；
    两种架构报同一条错误说明与 CGO 无关，仍算项目自身的问题。
    """
    def build(name: str, env: Dict[str, str]) -> Tuple[Dict[str, Any], Dict[str, set]]:
        step = run_step(name, [args.go, "build", "./..."], project_root, env, args.timeout_sec, keep_full_output=True)
        output = step.pop("full_output", "") or step.get("output_tail", "")
        if step["passed"] or step.get("error_kind") or _cut_short(step):
            return step, {}
        groups = _parse_go_build_errors_by_pkg(output, module_path, project_root=project_root)
        return step, {pkg: {line.strip() for line in lines if line.strip()} for pkg, lines in groups.items() if any(line.strip() for line in lines)}

    amd_step, amd_errors = (_skipped_cgo_step("amd64_build_all"), {}) if amd64_mode == "skip" else build("amd64_build_all", env_amd64)
    steps, arm_errors = [amd_step], {}
    if not amd_step.get("error_kind"):
        arm_step, arm_errors = build("arm64_probe_build", env_arm64)
        steps.append(arm_step)
    shared = any(not _is_missing_asm_diag(line) for pkg, lines in amd_errors.items() for line in lines & arm_errors.get(pkg, set()))
    inconclusive = (amd64_mode == "try" and not proven and not shared and not amd_step["passed"]
                    and not amd_step.get("error_kind") and not _cut_short(amd_step))
    if inconclusive:
        amd_step["inconclusive"] = CGO_INCONCLUSIVE
    return {
        "amd64_mode": amd64_mode,
        "amd64_passed": bool(amd_step["passed"]),
        "amd64_verified": bool(amd_step["passed"]) and not amd_step.get("skipped"),
        "amd64_inconclusive": inconclusive,
        "amd64_error_packages": sorted(amd_errors),
        "arm64_passed": len(steps) > 1 and bool(steps[1]["passed"]),
        "arm64_error_packages": sorted(arm_errors),
        "steps": steps,
    }


def _finish_entry(receipt: Dict[str, Any], out_path: Path) -> int:
    """汇总入口构建的结论，写回执并返回退出码：0 通过，1 amd64 不通过，2 联网或鉴权故障。"""
    kind = receipt["error_kind"] = _pick_error_kind(receipt["steps"])
    receipt["passed"] = not kind and (receipt["amd64_passed"] or receipt["amd64_inconclusive"])
    if kind:
        receipt.setdefault("next_action", "Go 模块联网或鉴权失败：核对 go_verify_gate.py go-env 输出的代理与缓存配置后重试，或改用本地 GOMODCACHE 与 GOPROXY=off")
    elif not receipt["passed"] and _cut_short(receipt["steps"][0]):
        too_old = receipt["steps"][0].get("go_too_old")
        receipt["next_action"] = (
            f"当前 Go 版本不够，还没有结论：装好要求的版本并刷新预检，用新的 --go 重跑（{too_old}）" if too_old else
            "amd64 构建超时或内存不足，还没有结论：调大 --timeout-sec 或空出内存后重跑，已编译的部分有缓存"
        )
    _write_baseline_receipt(receipt, out_path)
    return 2 if kind else 0 if receipt["passed"] else 1


def _write_baseline_receipt(receipt: Dict[str, Any], out_path: Path) -> None:
    """落盘并打印一份全仓构建回执。"""
    receipt["receipt_path"] = str(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))


def _baseline_receipt(phase: str, meta: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    """各阶段回执共有的开头。"""
    return {"schema_version": 1, "mode": "baseline", "phase": phase, "passed": False, "error_kind": None, "go_module_env": meta, **fields}


def _test_dependency_command(go_bin: str, packages: Sequence[str]) -> List[str]:
    """列出目标包及其测试的全部依赖；缺少的模块在这一步下载。"""
    return [go_bin, "list", "-deps", "-test", "-f", "{{if .Error}}{{.Error}}{{end}}", *(normalize_pkg_spec(package) for package in packages)]


def _prewarm_commands(go_bin: str, project_root: Path, work_dir: Path, packages: Sequence[str]) -> List[Tuple[str, List[str]]]:
    """预编译的两条命令：源码分析工具，以及目标包的 ARM64 测试。

    测试用 `-exec true` 只编译不运行。目标包缺汇编时自己编译不过，但它依赖的包都会编译好并留在缓存里。
    """
    launcher = shutil.which(go_bin) or go_bin
    return [
        ("extractor", [sys.executable, "-B", str(_SCRIPT_DIR / "plan9-analysis" / "plan9_analyzer.py"), "prepare",
                       "--project-root", str(project_root), "--work-dir", str(work_dir), "--build-go", launcher]),
        ("arm64_test_compile", [go_bin, "test", "-vet=off", "-run", "^$", "-exec", "true", *(normalize_pkg_spec(package) for package in packages)]),
    ]


def _baseline_early(
    args: argparse.Namespace, project_root: Path, work_dir: Path, out_path: Path, module_path: str, preflight: Dict[str, Any],
    amd64_mode: str, env_arm64: Dict[str, str], env_amd64: Dict[str, str], meta: Dict[str, Any],
) -> int:
    """阶段 3 切换依赖之前的构建：有待迁移的 Plan 9 汇编才执行，失败写成待确认项，供统一提问。"""
    from preflight_scan import render_pending_items

    packages, pending = plan9_packages(preflight), work_dir / "reports" / PENDING_FILE
    pending.unlink(missing_ok=True)
    if not packages:
        _write_baseline_receipt(_baseline_receipt("early", meta, passed=True, skipped=True, skip_reason="no_plan9_target"), out_path)
        return 0
    if not shutil.which(args.go):
        _write_baseline_receipt(_baseline_receipt("early", meta, skipped=True, skip_reason="go_unavailable",
                                                  next_action="装好项目要求的 Go 后重跑 baseline --phase early"), out_path)
        return 2
    receipt = _baseline_receipt("early", meta, plan9_packages=packages, **_entry_inputs(args.go, project_root, env_arm64))
    receipt.update(_entry_builds(args, project_root, module_path, amd64_mode, False, env_arm64, env_amd64))
    if not _pick_error_kind(receipt["steps"]):
        receipt["steps"].append(run_step(
            "arm64_test_dependencies", _test_dependency_command(args.go, packages), project_root, env_arm64, args.timeout_sec))
    receipt["error_kind"] = _pick_error_kind(receipt["steps"])
    items = receipt["pending_items"] = pending_items(receipt)
    if items:
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(render_pending_items(items, "阶段 3"), encoding="utf-8")
        receipt["next_action"] = f"把 reports/{PENDING_FILE} 的问题与阶段 1、2 的待确认项一起提问，不在阶段 3 修源码"
    return _finish_entry(receipt, out_path)


def _baseline_prewarm(
    args: argparse.Namespace, project_root: Path, work_dir: Path, out_path: Path, module_path: str, preflight: Dict[str, Any],
    env_arm64: Dict[str, str], meta: Dict[str, Any],
) -> int:
    """预编译分析工具和目标包测试的依赖。只为节省后面的时间，失败不影响流程，退出码恒为 0。"""
    packages = plan9_packages(preflight)
    receipt = _baseline_receipt("prewarm", meta, plan9_packages=packages, steps=[])
    if not packages or not shutil.which(args.go):
        receipt.update(skipped=True, skip_reason="go_unavailable" if packages else "no_plan9_target")
    else:
        environments = {"extractor": dict(os.environ), "arm64_test_compile": env_arm64}
        for name, command in _prewarm_commands(args.go, project_root, work_dir, packages):
            step = run_step(name, command, project_root, environments[name], args.timeout_sec, keep_full_output=True)
            output = step.pop("full_output", "")
            if name == "arm64_test_compile" and not step["passed"]:
                receipt["test_error_packages"] = sorted(_parse_go_build_errors_by_pkg(output, module_path, project_root=project_root))
            receipt["steps"].append(step)
        receipt["error_kind"] = _pick_error_kind(receipt["steps"])
    receipt["passed"] = all(step["passed"] for step in receipt["steps"])
    _write_baseline_receipt(receipt, out_path)
    return 0


def _baseline_probe(
    args: argparse.Namespace, project_root: Path, work_dir: Path, out_path: Path, module_path: str,
    amd64_mode: str, env_arm64: Dict[str, str], env_amd64: Dict[str, str], meta: Dict[str, Any],
) -> int:
    """阶段 4 入口摸底：输入与阶段 3 的提前构建相同时直接沿用，否则重新构建，失败时说明来源。"""
    early, digests = load_json_dict(receipt_path(work_dir, "early")), _entry_inputs(args.go, project_root, env_arm64)
    receipt = _baseline_receipt("probe", meta, **digests)
    if reusable_early(early, digests, amd64_mode):
        receipt.update({key: early[key] for key in (
            "amd64_mode", "amd64_passed", "amd64_verified", "amd64_inconclusive", "amd64_error_packages", "arm64_passed", "arm64_error_packages", "steps",
        )}, reused_from=str(receipt_path(work_dir, "early")))
        return _finish_entry(receipt, out_path)
    receipt.update(_entry_builds(args, project_root, module_path, amd64_mode, bool(early.get("amd64_verified")), env_arm64, env_amd64))
    if not (receipt["amd64_passed"] or receipt["amd64_inconclusive"] or _cut_short(receipt["steps"][0]) or _pick_error_kind(receipt["steps"])):
        receipt["failure_origin"] = failure_origin(early, receipt["amd64_error_packages"], digests)
        receipt["next_action"] = ORIGIN_ACTIONS[receipt["failure_origin"]]
    return _finish_entry(receipt, out_path)


def _baseline_ready(
    args: argparse.Namespace,
    project_root: Path,
    out_path: Path,
    module_path: str,
    neg_tags: List[str],
    amd64_mode: str,
    amd64_proven: bool,
    targets: set,
    env_arm64: Dict[str, str],
    env_amd64: Dict[str, str],
    meta: Dict[str, Any],
    sonic_targets: Optional[set] = None,
) -> int:
    """执行阶段 4 适配后基线构建；遇网络超时或鉴权故障立即早停，避免多步重复超时。"""
    sonic_targets = sonic_targets or set()
    expected_found: set = set()
    expected_reasons: Dict[str, str] = {}
    unexpected_found: set = set()
    steps: List[Dict[str, Any]] = []

    def consume_failure(step: Dict[str, Any], exempt: bool = True) -> Tuple[List[str], List[str]]:
        """解析失败步骤输出并按包判定 expected_missing_asm 或 unexpected。"""
        full = step.pop("full_output", "") or step.get("output_tail", "")
        groups = _parse_go_build_errors_by_pkg(full, module_path, project_root=project_root)
        expected: List[str] = []
        unexpected: List[str] = []
        for package, lines in groups.items():
            diagnostics = [line for line in lines if line.strip()]
            if not diagnostics:
                continue
            native = exempt and _pkg_in_targets(package, sonic_targets, module_path)
            is_expected = (
                exempt
                and (native or _pkg_in_targets(package, targets, module_path))
                and all(_is_missing_asm_diag(line, allow_native_undefined=native) for line in diagnostics)
            )
            if is_expected:
                expected.append(package)
                expected_found.add(package)
                reason = (
                    "expected_missing_native_codegen"
                    if native and any("undefined:" in line.lower() for line in diagnostics)
                    else "expected_missing_asm"
                )
                if reason == "expected_missing_native_codegen" or package not in expected_reasons:
                    expected_reasons[package] = reason
            else:
                unexpected.append(package)
                unexpected_found.add(package)
        if not expected and not unexpected:
            unexpected_found.add("<unknown>")
        return expected, unexpected

    def run_arm_group(build_name: str, non_target_name: str, tag: Optional[str] = None) -> bool:
        """运行单组 arm64 构建并在全为预期缺失汇编时补跑非目标包；命中基础设施故障返回 True 早停。"""
        step = _run_baseline_build_step(
            build_name, args.go, project_root, env_arm64, args.timeout_sec, tags=tag,
        )
        if step.get("passed"):
            step.pop("full_output", None)
            steps.append(step)
            return False
        if step.get("error_kind"):
            step.pop("full_output", None)
            steps.append(step)
            return True
        exp, unexp = consume_failure(step)
        steps.append(step)
        if exp and not unexp:
            nt_step = _run_non_target_build(
                non_target_name, args.go, project_root, env_arm64,
                args.timeout_sec, targets | sonic_targets, module_path, tags=tag,
            )
            if nt_step.get("passed"):
                nt_step.pop("full_output", None)
            elif nt_step.get("error_kind"):
                nt_step.pop("full_output", None)
                steps.append(nt_step)
                return True
            else:
                consume_failure(nt_step, exempt=False)
            steps.append(nt_step)
        return False

    aborted = run_arm_group("arm64_build_all", "arm64_non_target_build")
    if not aborted:
        for tag in neg_tags:
            if run_arm_group(f"arm64_neg_{tag}_build", f"arm64_neg_{tag}_non_target_build", tag=tag):
                aborted = True
                break

    can_amd64 = amd64_mode != "skip"
    if not aborted:
        if can_amd64:
            amd_step = _run_baseline_build_step(
                "amd64_build_all", args.go, project_root, env_amd64, args.timeout_sec,
            )
            if amd_step.get("passed"):
                amd_step.pop("full_output", None)
            elif amd_step.get("error_kind"):
                amd_step.pop("full_output", None)
                aborted = True
            elif amd64_mode == "try" and not amd64_proven and not _cut_short(amd_step):
                # 本机缺交叉 C 编译器，又没有构建通过的记录：失败可能来自依赖的 CGO，按跳过处理。
                amd_step.pop("full_output", None)
                amd_step["inconclusive"] = CGO_INCONCLUSIVE
                can_amd64 = False
            else:
                consume_failure(amd_step, exempt=False)
            steps.append(amd_step)
        else:
            steps.append(_skipped_cgo_step("amd64_build_all"))

    if not aborted:
        for tag in neg_tags:
            if not can_amd64:
                steps.append(_skipped_cgo_step(f"amd64_neg_{tag}_build"))
                continue
            amd_neg = _run_baseline_build_step(
                f"amd64_neg_{tag}_build", args.go, project_root, env_amd64, args.timeout_sec, tags=tag,
            )
            if amd_neg.get("passed"):
                amd_neg.pop("full_output", None)
                steps.append(amd_neg)
            elif amd_neg.get("error_kind"):
                amd_neg.pop("full_output", None)
                steps.append(amd_neg)
                break
            else:
                consume_failure(amd_neg, exempt=False)
                steps.append(amd_neg)

    error_kind = _pick_error_kind(steps)
    passed = (error_kind is None) and not unexpected_found
    receipt = {
        "schema_version": 1,
        "mode": "baseline",
        "phase": "ready",
        "passed": passed,
        "ready_for_asm": passed,
        **input_digests(project_root),
        "error_kind": error_kind,
        "go_module_env": meta,
        "expected_missing_asm_packages": sorted(expected_found),
        "expected_missing_asm_details": [
            {"package": pkg, "reason": expected_reasons.get(pkg, "expected_missing_asm")}
            for pkg in sorted(expected_found)
        ],
        "unexpected_error_packages": sorted(unexpected_found),
        "steps": steps,
        "receipt_path": str(out_path),
    }
    if not passed:
        receipt["next_action"] = (
            "Go 模块联网或鉴权失败：核对 go_verify_gate.py go-env 输出的代理与缓存配置后重试"
            if error_kind else
            "适配后基线构建未通过：按 unexpected_error_packages 修复源码或构建约束后重跑 baseline --phase ready"
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\r\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    if error_kind:
        return 2
    return 0 if passed else 1


def cmd_baseline(args: argparse.Namespace) -> int:
    """执行 `baseline` 子命令：分发到 dry-run、阶段 3 的 early 与 prewarm、阶段 4 入口 probe 或适配后 ready。"""
    project_root = args.project_root.resolve()
    work_dir = args.work_dir.resolve()
    preflight_path = args.preflight or (work_dir / "reports" / "preflight.json")
    preflight = load_json_dict(preflight_path)
    neg_tags = detect_negative_tags(preflight_path if preflight_path.is_file() else None, args.neg_tag)
    out_path = args.out or receipt_path(work_dir, args.phase)
    # 阶段 3 的构建没有缓存可用，时限放宽。
    args.timeout_sec = args.timeout_sec or (900 if args.phase in ("early", "prewarm") else 180)
    module_path = _go_module_path(project_root)
    host_arch = str((preflight.get("host") or {}).get("arch") or platform.machine() or "")
    amd64_mode = _amd64_build_mode(preflight, host_arch)

    if args.dry_run:
        return _baseline_dry_run(args, project_root, work_dir, preflight, neg_tags, amd64_mode)

    env_arm64, meta = build_go_env(work_dir, "linux", "arm64", preflight=preflight, return_meta=True)
    env_amd64 = build_go_env(work_dir, "linux", "amd64", preflight=preflight)
    if args.phase == "early":
        return _baseline_early(args, project_root, work_dir, out_path, module_path, preflight, amd64_mode, env_arm64, env_amd64, meta)
    if args.phase == "prewarm":
        return _baseline_prewarm(args, project_root, work_dir, out_path, module_path, preflight, env_arm64, meta)
    if args.phase == "probe":
        return _baseline_probe(args, project_root, work_dir, out_path, module_path, amd64_mode, env_arm64, env_amd64, meta)
    targets = _no_fallback_asm_target_packages(preflight, project_root)
    sonic_targets = _sonic_native_target_packages(preflight, project_root)
    return _baseline_ready(
        args, project_root, out_path, module_path, neg_tags, amd64_mode,
        any(load_json_dict(receipt_path(work_dir, phase)).get("amd64_verified") for phase in ("early", "probe")),
        targets, env_arm64, env_amd64, meta,
        sonic_targets=sonic_targets,
    )


def _add_render_subparsers(sub: Any) -> None:
    """注册 `render-guard` / `render-bench` / `render-float-diff` / `render-diff` 四个模板渲染子命令。"""
    p_guard = sub.add_parser("render-guard", help="Render PROT_NONE trailing guard-page Go test from asset template")
    p_guard.add_argument("--package", required=True)
    p_guard.add_argument("--test-name", required=True)
    p_guard.add_argument("--call", required=True, help="Go expression(s) using `guarded` slice, e.g. `_ = SumU64(guarded)`")
    p_guard.add_argument("--vl", type=int, help="Host SVE vector length in bytes; adds VL-derived and page-boundary lengths")
    p_guard.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes from")
    p_guard.add_argument("--out", type=Path)

    p_bench = sub.add_parser("render-bench", help="Render standard multi-size micro-benchmark Go test from asset template")
    p_bench.add_argument("--package", required=True)
    p_bench.add_argument("--bench-name", default="BenchmarkKernelSizes")
    p_bench.add_argument("--prepare", required=True, help="Go helper expression accepting (length int, seed int64) returning (run, reset)")
    p_bench.add_argument("--sizes", default="16,64,256,1024,16384,262144")
    p_bench.add_argument("--vl", type=int, help="Host SVE vector length in bytes; appends VL-derived sizes")
    p_bench.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes from")
    p_bench.add_argument("--out", type=Path)

    p_fdiff = sub.add_parser("render-float-diff", help="Render ULP-tolerant floating-point differential Go test")
    p_fdiff.add_argument("--package", required=True)
    p_fdiff.add_argument("--test-name", default="TestFloatULPDiff")
    p_fdiff.add_argument("--ulp-tolerance", type=int, default=8,
                         help="Zero requires identical float bits, including NaN payloads and signed zero")
    p_fdiff.add_argument("--cases", default='\t\t{name: "default", scenario: "values", length: 64, seed: 1},')
    p_fdiff.add_argument("--calls", default="\t\t\tcaseULP, ok = kpWithinULP32(0, 0, ulpTol)")
    p_fdiff.add_argument("--storage-imports", help='Extra import lines before the fixed block, e.g. \'\\t"reflect"\\r\n\'')
    p_fdiff.add_argument("--pass-marker", help="Go statements appended after a passing case (must end with a newline)")
    p_fdiff.add_argument("--entry", action="append", default=[], metavar="SYMBOL",
                         help="Candidate assembly entry the driver must execute (repeatable); the manifest records hit counts per entry")
    p_fdiff.add_argument("--out", type=Path)

    p_diff = sub.add_parser("render-diff", help="Render integer differential Go test rows from a cases.json suite")
    p_diff.add_argument("--family", required=True, help="Suite family in cases.json, e.g. byte-xor")
    p_diff.add_argument("--cases", default=str(CASES_JSON), help="cases.json path (default: bundled asset)")
    p_diff.add_argument("--package", required=True)
    p_diff.add_argument("--test-name", required=True)
    p_diff.add_argument("--sizes", default=",".join(str(n) for n in DEFAULT_DIFF_SIZES))
    p_diff.add_argument("--vl", type=int, help="Host SVE vector length in bytes; adds VL-derived lengths")
    p_diff.add_argument("--preflight", type=Path, help="preflight.json to read host.capabilities.sve_vl_bytes from")
    p_diff.add_argument("--seeds", type=int, default=1, help="Rows per (case, length); raise it to reach >=8 rows in fixed-size mode")
    p_diff.add_argument("--reference", help="Adapter expression for the reference implementation")
    p_diff.add_argument("--actual", help="Adapter expression for the candidate implementation")
    p_diff.add_argument("--storage-mode", choices=["states", "calls"], help="Writable fragment: states (slices/maps/pointers) or calls (slices)")
    p_diff.add_argument("--nan-class", action="store_true", help="Treat NaN == NaN as equal for float64 state fields")
    p_diff.add_argument("--calls", help="Raw {{CALLS}} block when no writable fragment applies")
    p_diff.add_argument("--storage-imports", help='Import lines before the fixed block (default: math for writable fragments)')
    p_diff.add_argument("--pass-marker", help="Go statements appended after a passing case")
    p_diff.add_argument("--diff-mode", choices=["stream", "fixed-size"], default="stream", help="Ladder the rows must satisfy")
    p_diff.add_argument("--entry", action="append", default=[], metavar="SYMBOL",
                        help="Candidate assembly entry the driver must execute (repeatable); the manifest records hit counts per entry")
    p_diff.add_argument("--out", type=Path)


def _build_parser() -> argparse.ArgumentParser:
    """构建验证门禁工具的命令行参数解析器。"""
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pkg = sub.add_parser("pkg", help="阶段 4 single-package orthogonal verification gate")
    p_pkg.add_argument("--project-root", required=True, type=Path)
    p_pkg.add_argument("--work-dir", required=True, type=Path)
    p_pkg.add_argument("--pkg", required=True, help="Relative single Go package path (no ./...)")
    p_pkg.add_argument("--stage", choices=["quick", "fast", "full"], default="quick", help="quick: build/nm/-short sanity (default); fast: build/vet/nm/-short; full: full orthogonal gate")
    p_pkg.add_argument("--test-run", help="Optional -run regex for Go test step")
    p_pkg.add_argument("--preflight", type=Path, help="Optional preflight.json to auto-detect negative tags")
    p_pkg.add_argument("--neg-tag", action="append", default=[], help="Additional negative fallback tag (repeatable)")
    p_pkg.add_argument("--build-record", action="append", default=[], type=Path,
                       help="c2plan9 batch record for entry registration (one per generated --asm-file)")
    p_pkg.add_argument("--asm-file", action="append", default=[], type=Path, help="Generated *_arm64.s to inspect dual build tags & nm symbols (repeatable)")
    p_pkg.add_argument("--expect-symbol", action="append", default=[], help="Expected symbol in go tool nm (repeatable)")
    p_pkg.add_argument("--go", default="go")
    p_pkg.add_argument("--timeout-sec", type=int, default=180)
    p_pkg.add_argument("--diff-manifest", type=Path,
                       help="Differential manifest (written via KP_DIFF_MANIFEST); zero lengths count as boundary samples and every "
                            "--expect-symbol must map to exactly one entry with at least one hit in every --diff-mode")
    p_pkg.add_argument("--diff-mode", choices=["stream", "fixed-size", "float-ulp"], default="stream", help="stream requires <=64B, [64KB,1MiB), >=1MiB; fixed-size allows non-streaming kernels with >=8 passed cases; float-ulp verifies ULP tolerance")
    p_pkg.add_argument("--reuse-receipt", type=Path, help="Reuse a passed same-package gate receipt when it matches pkg, freshness, and covers all --asm-file entries")
    p_pkg.add_argument("--out", type=Path, help="Receipt JSON output path")
    p_pkg.add_argument("--dry-run", action="store_true", help="Emit planned commands without running go")

    p_repo = sub.add_parser("repo", help="阶段 5 full-repo once-per-migration orthogonal regression gate")
    p_repo.add_argument("--project-root", required=True, type=Path)
    p_repo.add_argument("--work-dir", required=True, type=Path)
    p_repo.add_argument("--preflight", type=Path)
    p_repo.add_argument("--neg-tag", action="append", default=[])
    p_repo.add_argument("--all-neg-tests", action="store_true", help="Run full-repo -short tests on all neg tags instead of primary tag + build/vet on all")
    p_repo.add_argument("--go", default="go")
    p_repo.add_argument("--compat-go", type=Path, help="Optional older Go binary (auto-detected from preflight if omitted)")
    p_repo.add_argument("--no-compat-go", action="store_true", help="Disable auto-detected compat_go step")
    p_repo.add_argument("--parallel", type=int, help="Override memory-safe go test -p concurrency")
    p_repo.add_argument("--timeout-sec", type=int, default=900)
    p_repo.add_argument("--race-subbuilds", action="store_true",
                        help="Propagate -race through GOFLAGS to nested Go builds only during the repo race test")
    p_repo.add_argument("--compare-baseline-vet", action="store_true",
                        help="Only for repo stage: when a go vet step genuinely fails (rc=1, no timeout/anomaly), re-run the "
                             "same command on the original tree from reports/source_baseline.json under the identical "
                             "environment; continue only if normalized diagnostics match as a multiset. The gate still "
                             "fails and legacy issues are recorded in receipt field baseline_vet")
    p_repo.add_argument("--out", type=Path, help="Receipt JSON output path")
    p_repo.add_argument("--dry-run", action="store_true")

    p_prof = sub.add_parser("profile", help="阶段 4 functional-surface-covering benchmark profiler with coverage guard")
    p_prof.add_argument("--project-root", required=True, type=Path)
    p_prof.add_argument("--work-dir", required=True, type=Path)
    p_prof.add_argument("--preflight", required=True, type=Path)
    p_prof.add_argument("--pkg", action="append", default=[], help="Optional relative package filter (repeatable)")
    p_prof.add_argument("--go", default="go")
    p_prof.add_argument("--benchtime", default="100ms")
    p_prof.add_argument("--min-targets", type=int, default=4, help="Skip benchmark profiling below this actionable target count unless --force")
    p_prof.add_argument("--max-benches", type=int, default=6, help="Max benchmarks executed per package during profile (0 disables cap)")
    p_prof.add_argument("--force", action="store_true", help="Always execute benchmark profiling regardless of target/package count")
    p_prof.add_argument("--timeout-sec", type=int, default=120)
    p_prof.add_argument("--out", type=Path)
    p_prof.add_argument("--dry-run", action="store_true")

    p_go_env = sub.add_parser("go-env", help="Print resolved Go module proxy/cache environment for project commands")
    p_go_env.add_argument("--work-dir", required=True, type=Path)
    p_go_env.add_argument("--preflight", type=Path)
    p_go_env.add_argument("--state", type=Path)
    p_go_env.add_argument("--format", choices=["json", "shell"], default="json")

    p_base = sub.add_parser("baseline", help="whole-module builds: early and prewarm in stage 3, probe and ready in stage 4")
    p_base.add_argument("--project-root", required=True, type=Path)
    p_base.add_argument("--work-dir", required=True, type=Path)
    p_base.add_argument("--preflight", type=Path)
    p_base.add_argument("--go", default="go")
    p_base.add_argument("--phase", required=True, choices=["early", "prewarm", "probe", "ready"],
                        help="early: before the dependency switch, only with Plan 9 targets; prewarm: compile the analysis tool and test dependencies "
                             "in the background; probe: entry of stage 4, reuses early when nothing changed; ready: after the source adaptation")
    p_base.add_argument("--neg-tag", action="append", default=[])
    p_base.add_argument("--timeout-sec", type=int, help="limit per build (default: 900 for early and prewarm, 180 for probe and ready)")
    p_base.add_argument("--out", type=Path)
    p_base.add_argument("--dry-run", action="store_true")

    _add_render_subparsers(sub)
    return ap


def main() -> int:
    """命令行入口：分发到对应验证或渲染子命令，出错时写 stderr 并返回退出码 2。"""
    args = _build_parser().parse_args()
    try:
        handlers = {
            "pkg": cmd_pkg,
            "repo": cmd_repo,
            "profile": cmd_profile,
            "go-env": cmd_go_env,
            "baseline": cmd_baseline,
            "render-guard": cmd_render_guard,
            "render-bench": cmd_render_bench,
            "render-float-diff": cmd_render_float_diff,
            "render-diff": cmd_render_diff,
        }
        return int(handlers[args.cmd](args) or 0)
    except (ValueError, OSError, KeyError) as exc:
        sys.stderr.write(f"go_verify_gate: ERROR: {exc}\r\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
