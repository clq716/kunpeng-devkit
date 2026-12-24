#!/usr/bin/env python3
"""Plan 9 算子候选入口的功能验证、同入口 ABBA 性能评测与报告生成器。

支持五个子命令：
- `scaffold`：从工作树克隆纯 Go 基线与各候选树，生成 `entries.json`；
- `run`：按 `screen` 或 `final` 档位执行功能检查与成对轮转基准，产出 `results.json`；
- `quick-verify`：单步串联 `scaffold` 与 `final` 自适应评测；
- `merge`：合并多个并行 worker 的 `results.json`；
- `feedback`：为落选候选生成定向调优诊断摘要。

纯标准库，Python 3.9+。
"""

import argparse
from collections import defaultdict
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from migration_workspace import EXCLUDED_DIRS  # noqa: E402
from script_common import (  # noqa: E402
    atomic_write_json,
    build_project_go_env,
    hash_file_sha256,
    run_process_group,
)

_ACTIVE_WORK_DIR = None
_ACTIVE_PREFLIGHT = None

NAME = re.compile(r"[A-Za-z0-9_.-]+")
TEST = re.compile(r"Test[A-Z0-9_]\w*(?:/[\w.-]+)*")
BENCH = re.compile(r"Benchmark[A-Z0-9_]\w*(?:/[\w.=-]+)*")
RESULT = re.compile(r"^(Benchmark\S+?)(?:-\d+)?\s+\d+\s+([\d.eE+-]+)\s+ns/op(?:\s|$)")
NOISE_BAND = 0.03
ABS_NOISE_FLOOR_NS = 2.0
TIERS = ("scalar", "neon", "sve")
SPEC_NAME = "entries.json"
BASELINE_ID = "go-base"
CANDIDATE_SUFFIXES = (".s", ".S", ".go")
MODE_DEFAULTS = {
    "screen": {"rounds": 3, "benchtime": "50ms", "budget": 30.0, "min_rounds": 2, "max_rounds": 20, "max_workloads": 6},
    "final": {"rounds": 3, "benchtime": "50ms", "budget": 45.0, "min_rounds": 2, "max_rounds": 30, "max_workloads": 6},
}
CANDIDATE_MIGRATIONS = {"asm2arm", "c2plan9", "standard-kernel", "skeleton", "playbook", "synthesized", "avo"}
# 按长度画像：从基准名读出数据长度，读不出长度的负载不进画像。
LENGTH_UNITS = {"B": 1, "KB": 1024, "KIB": 1024, "MB": 1024**2, "MIB": 1024**2, "GB": 1024**3, "GIB": 1024**3}
_LENGTH_NAME = re.compile(r"^(?:(?:size|n|len|length|bytes|count)[-_]?=?)?(\d+)([KMG]?I?B)?$", re.IGNORECASE)
# 长度写在函数名或其他段的末尾，如 `BenchmarkFind_10/asm`。
_LENGTH_SUFFIX = re.compile(r"^(?P<stem>.*[A-Za-z].*?)_(?P<size>\d+)(?P<unit>[KMG]?I?B)?$", re.IGNORECASE)
# 只看长输入的入口，低于这个长度的负载不参与裁定，只披露。64 字节是四个 NEON 向量，块循环从这里开始占主要时间。
SHORT_INPUT_BYTES = 64
LONG_INPUT = "long"
REGRESSION_SCOPES = ("whole-range", "partial", "winning", "unclear", "unknown")
TUNING_HINTS = (
    "热字段进局部标量",
    "64-bit tail64 续装",
    "ctz 移出循环",
    "核对 SVE VLA 尾循环与热循环内联/栈帧",
    "单流 4/8B 打包写回",
)


def read(path):
    """读取 UTF-8 JSON 文件并解析为 Python 对象。"""
    return json.loads(path.read_text(encoding="utf-8"))


def inside(root, name):
    """将相对路径解析到 `root` 之内，若发生路径穿越则抛 ValueError。"""
    target = (root / name).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"{name} escapes {root}")
    return target


def check(condition, message):
    """校验前置不变量，条件不满足时抛出携带诊断信息的 ValueError。"""
    if not condition:
        raise ValueError(message)


def sha(path):
    """计算文件的 SHA-256 十六进制摘要，复用公共分块哈希。"""
    return hash_file_sha256(path)


def load_variant(root, entry, row, baseline=False):
    """解析并校验单个基线或候选变体配置（源码目录、构建标签、档位与路线）。"""
    tree = (root / row["tree"]).resolve(strict=True)
    package = inside(tree, entry["package_dir"])
    options = row.get("tags", [])
    check(
        isinstance(options, list)
        and all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_.]+", s) for s in options),
        "Invalid Go build tag",
    )
    trace_tags = row.get("dispatch_tags", [])
    check(
        isinstance(trace_tags, list)
        and all(isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_.]+", t) for t in trace_tags),
        "Invalid dispatch-only Go build tag",
    )
    args = ["-tags=" + ",".join(options)] if options else []
    variant = dict(
        id=row["id"],
        package=package,
        flags=args,
        tests=row.get("dispatch_tests", []),
        migration="baseline" if baseline else row.get("migration"),
        tier=None if baseline else row.get("tier"),
        files=[] if baseline else list(row.get("files") or []),
        tree=tree,
    )
    variant["dispatch_flags"] = (
        ["-tags=" + ",".join(dict.fromkeys(options + trace_tags))] if options or trace_tags else []
    )
    check(NAME.fullmatch(variant["id"]), "Invalid candidate ID")
    check(
        variant["tier"] in (None, *TIERS),
        f"Invalid tier for candidate {variant['id']}: {variant['tier']!r} (use {'|'.join(TIERS)})",
    )
    check(
        baseline
        or row.get("migration")
        in ("compatibility", "unapplied", "asm2arm", "c2plan9", "standard-kernel", "skeleton", "playbook", "synthesized", "avo"),
        "Specify a valid migration route",
    )
    # 汇编/生成器路线默认启用同入口性能对比，除非显式声明 perf=false。
    perf_route = row.get("migration") in CANDIDATE_MIGRATIONS
    variant["perf_opt_in"] = (row.get("perf") is True) or (perf_route and row.get("perf") is not False)
    if variant["perf_opt_in"]:
        check(not baseline, "The baseline row does not declare perf")
    return variant


def prepare(root, spec):
    """校验 `entries.json` 规格并返回规整后的可执行入口任务列表。"""
    check(spec.get("schema_version") == 1, "Unsupported verification schema")
    entries = []
    seen = set()
    for e in spec["entries"]:
        key = e["package_dir"], e["entry"]
        check(key not in seen and e["entry"].strip(), "Use one record per package and real entry")
        seen.add(key)
        variants = [load_variant(root, e, v) for v in e["candidates"]]
        check(variants and len({v["id"] for v in variants}) == len(variants), "Missing or repeated candidate")
        perf = [v["id"] for v in variants if v.get("perf_opt_in")]
        base = load_variant(root, e, e["baseline"], True) if perf else None
        check(not base or base["id"] not in {v["id"] for v in variants}, "Baseline and candidate IDs collide")
        check(
            isinstance(e["tests"], list)
            and e["tests"]
            and all(
                TEST.fullmatch(t)
                for t in e["tests"] + [t for v in variants + ([base] if base else []) for t in v["tests"]]
            ),
            "Provide actual named functional tests",
        )
        benches = e.get("benchmarks", []) if perf else []
        check(
            not perf
            or (benches and len(benches) == len(set(benches)) and all(BENCH.fullmatch(b) for b in benches)),
            "Performance-compared variants require named entry benchmarks",
        )
        entries.append(
            dict(
                entry=e["entry"],
                package_dir=e["package_dir"],
                baseline=base,
                candidates=variants,
                tests=e["tests"],
                benchmarks=benches,
                performance=perf,
            )
        )
    return entries


@contextmanager
def _env_scope(work_dir, preflight):
    """在当前批次内记录工作目录与前检路径，供深层 _build_env 调用继承统一 Go 环境。"""
    global _ACTIVE_WORK_DIR, _ACTIVE_PREFLIGHT
    previous = (_ACTIVE_WORK_DIR, _ACTIVE_PREFLIGHT)
    _ACTIVE_WORK_DIR, _ACTIVE_PREFLIGHT = work_dir, preflight
    try:
        yield
    finally:
        _ACTIVE_WORK_DIR, _ACTIVE_PREFLIGHT = previous


def _infer_work_dir(output_path):
    """从输出路径向上查找含 build/ 或 reports/ 的工作区目录。"""
    if not output_path:
        return None
    resolved = Path(output_path).resolve()
    for parent in resolved.parents:
        if parent.name in ("build", "reports"):
            return parent.parent
        if (parent / "build").is_dir() or (parent / "reports").is_dir():
            return parent
    return None


def _infer_gocache(output_path):
    """从输出路径向上探测工作区的 `build/gocache` 目录以便跨候选复用编译缓存。"""
    work_dir = _infer_work_dir(output_path)
    return (Path(work_dir) / "build" / "gocache") if work_dir is not None else None


def _build_env(extra_env=None, gocache=None, work_dir=None, preflight=None):
    """构造 Go 环境变量；有工作区时继承统一代理/缓存配置，无覆写时返回 None。"""
    effective_work = work_dir if work_dir is not None else _ACTIVE_WORK_DIR
    if effective_work is not None:
        effective_preflight = preflight if preflight is not None else _ACTIVE_PREFLIGHT
        env, _ = build_project_go_env(
            effective_work,
            preflight=effective_preflight,
            gocache=gocache,
            extra_env=extra_env,
        )
        return env
    if not extra_env and not gocache:
        return None
    env = dict(os.environ)
    if gocache:
        Path(gocache).mkdir(parents=True, exist_ok=True)
        env["GOCACHE"] = str(gocache)
    if extra_env:
        env.update(extra_env)
    return env


def _pkg_source_digest(package_dir):
    """计算包目录源码与最近祖先 `go.mod` 的 SHA-256 摘要，用作功能测试缓存键。"""
    h = hashlib.sha256()
    pkg_dir = Path(package_dir)
    for fn in sorted(os.listdir(pkg_dir)):
        if not fn.endswith((".go", ".s", ".S", ".h", ".c", ".cc", ".cpp")) and fn not in ("go.mod", "go.sum"):
            continue
        p = pkg_dir / fn
        if p.is_file() and not p.is_symlink():
            h.update(fn.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    # 纳入同工作树中最近祖先 go.mod，避免依赖版本变化后误复用旧缓存。
    for parent in pkg_dir.parents:
        gm = parent / "go.mod"
        if gm.is_file():
            h.update(b"go.mod\0")
            h.update(gm.read_bytes())
            break
    return h.hexdigest()


def _functional_cache_key(variant, pkg_digest, flags, tname):
    """按结构编码，避免 flags、路径或测试名含分隔符时串用缓存。"""
    return json.dumps([variant["id"], str(Path(variant["package"]).resolve()), pkg_digest, flags, tname])


def compile_test_binary(go, variant, flags, bin_dir, log_path, extra_env=None, gocache=None, compiled_cache=None, src_digest=None):
    """编译单个变体的 `go test -c` 测试二进制，并按完整身份（包路径、源码、flags）缓存复用。

    输出文件名由本函数按完整身份派生，功能测试与基准测量共用：同 ID 同 flags 的
    不同树或不同源码内容得到不同文件，缓存命中方不会拿到他人二进制。
    """
    pkg = str(Path(variant["package"]).resolve())
    if src_digest is None:
        src_digest = _pkg_source_digest(variant["package"])
    key = (pkg, src_digest, tuple(flags))
    if compiled_cache is not None and key in compiled_cache:
        cached = compiled_cache[key]
        if Path(cached).is_file():
            return cached
    tag = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
    out_bin = Path(bin_dir) / f"{_slug(variant['id'])}_{tag}.test"
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    # 先清除同路径旧产物：构建失败时不遗留可复用二进制。
    out_bin.unlink(missing_ok=True)
    argv = [go, "test", *flags, "-c", "-o", str(out_bin), "."]
    env = _build_env(extra_env=extra_env, gocache=gocache)
    result = subprocess.run(argv, cwd=variant["package"], env=env, capture_output=True, text=True)
    if result.returncode != 0 or not out_bin.is_file():
        log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
        check(False, f"go test -c failed; see {log_path}")
    if compiled_cache is not None:
        compiled_cache[key] = str(out_bin)
    return str(out_bin)


def _run_test_bin(bin_path, package_dir, args, log_path, extra_env=None, timeout=None):
    """以独立进程组运行已编译测试二进制并落盘日志；超时强杀整组并抛 ValueError。"""
    env = _build_env(extra_env=extra_env)
    rc, stdout, stderr, timed_out = run_process_group(
        [str(bin_path), *args],
        cwd=package_dir,
        env=env,
        timeout=timeout,
        merge_stderr=False,
    )
    if timed_out:
        log_path.write_text(f"{bin_path} {' '.join(args)} timed out after {timeout}s\n", encoding="utf-8")
        check(False, f"test binary timed out after {timeout}s; see {log_path}")
    log_path.write_text(stdout + stderr, encoding="utf-8")
    check(rc == 0, f"compiled test failed; see {log_path}")
    return stdout


def _run_single_functional_test(variant, flags, bin_path, tname, idx, directory, records, test_cache, pkg_digest, extra_env):
    """逐条执行单个功能测试（支持子测试路径），校验 `--- PASS` 并在通过后写入缓存。"""
    pattern = "/".join("^" + re.escape(s) + "$" for s in tname.split("/"))
    log = directory / f"{variant['id']}-test-{idx}.log"
    item = {
        "test": tname,
        "dispatch": tname in variant["tests"] and flags == variant["dispatch_flags"],
        "flags": flags,
        "log": str(log),
        "status": "failed",
    }
    records.append(item)
    output = _run_test_bin(
        bin_path, variant["package"], ["-test.v", "-test.count=1", "-test.run", pattern],
        log, extra_env=extra_env, timeout=600,
    )
    check(
        bool(re.search(rf"(?m)^\s*---\s+PASS:\s+{re.escape(tname)}\s+\(", output)),
        f"Required test did not run to completion: {tname}; see {log}",
    )
    item["status"] = "passed"
    if test_cache is not None:
        ck = _functional_cache_key(variant, pkg_digest, flags, tname)
        test_cache[ck] = {"variant": variant["id"], "status": "passed", "test": tname}


def _run_flag_functional_group(
    go, variant, ftuple, flag_names, directory, records, test_idx,
    test_cache, pkg_digest, compiled_cache, bin_dir, extra_env, gocache,
):
    """执行同一组构建标志下的功能测试：命中缓存则跳过，未命中时优先合批执行顶层测试。"""
    flags = list(ftuple)
    uncached = []
    for name in flag_names:
        ck = _functional_cache_key(variant, pkg_digest, flags, name)
        if test_cache is not None and isinstance(test_cache.get(ck), dict) and test_cache[ck].get("status") == "passed":
            records.append({
                "test": name,
                "dispatch": name in variant["tests"] and flags == variant["dispatch_flags"],
                "flags": flags,
                "log": "cached",
                "status": "passed",
                "cached": True,
            })
        else:
            uncached.append(name)
    if not uncached:
        return test_idx

    compile_log = directory / f"{variant['id']}-compile-{test_idx}.log"
    bin_base = Path(bin_dir) if bin_dir else directory
    bin_path = compile_test_binary(
        go, variant, flags, bin_base, compile_log,
        extra_env=extra_env, gocache=gocache, compiled_cache=compiled_cache, src_digest=pkg_digest,
    )
    top_level = [n for n in uncached if "/" not in n]
    subtests = [n for n in uncached if "/" in n]

    if top_level:
        batch_pattern = "^(" + "|".join(re.escape(n) for n in top_level) + ")$"
        batch_ran = False
        if len(batch_pattern) <= 8000:
            log = directory / f"{variant['id']}-test-batch-{test_idx}.log"
            test_idx += 1
            try:
                output = _run_test_bin(
                    bin_path, variant["package"], ["-test.v", "-test.count=1", "-test.run", batch_pattern],
                    log, extra_env=extra_env, timeout=600,
                )
                if all(re.search(rf"(?m)^\s*---\s+PASS:\s+{re.escape(n)}\s+\(", output) for n in top_level):
                    batch_ran = True
                    for tname in top_level:
                        records.append({
                            "test": tname,
                            "dispatch": tname in variant["tests"] and flags == variant["dispatch_flags"],
                            "flags": flags,
                            "log": str(log),
                            "status": "passed",
                        })
                        if test_cache is not None:
                            ck = _functional_cache_key(variant, pkg_digest, flags, tname)
                            test_cache[ck] = {"variant": variant["id"], "status": "passed", "test": tname}
            except ValueError:
                pass
        if not batch_ran:
            for tname in top_level:
                _run_single_functional_test(
                    variant, flags, bin_path, tname, test_idx, directory, records, test_cache, pkg_digest, extra_env
                )
                test_idx += 1

    for tname in subtests:
        _run_single_functional_test(
            variant, flags, bin_path, tname, test_idx, directory, records, test_cache, pkg_digest, extra_env
        )
        test_idx += 1
    return test_idx


def functional(
    go,
    variant,
    names,
    directory,
    records,
    test_cache=None,
    compiled_cache=None,
    bin_dir=None,
    extra_env=None,
    gocache=None,
):
    """按构建标志分组执行单个变体的全部功能测试与分发测试，记录结果并更新缓存。"""
    tasks = [(n, variant["flags"]) for n in dict.fromkeys(names)]
    for n in dict.fromkeys(variant["tests"]):
        task = (n, variant["dispatch_flags"])
        if task not in tasks:
            tasks.append(task)

    pkg_digest = _pkg_source_digest(variant["package"])
    by_flags = defaultdict(list)
    for name, flags in tasks:
        by_flags[tuple(flags)].append(name)

    test_idx = 0
    for ftuple, flag_names in by_flags.items():
        test_idx = _run_flag_functional_group(
            go, variant, ftuple, flag_names, directory, records, test_idx,
            test_cache, pkg_digest, compiled_cache, bin_dir, extra_env, gocache,
        )


def benchmark_groups(names):
    """按斜杠路径的父级分组生成 `-test.bench` 正则，仅合并同级兄弟避免产生负载笛卡尔积。"""
    selected = set(names)
    groups = defaultdict(list)
    for name in names:
        parts = name.split("/")
        if any("/".join(parts[:i]) in selected for i in range(1, len(parts))):
            continue
        groups[tuple(parts[:-1])].append(parts[-1])
    for parent, children in groups.items():
        prefix = ["^" + re.escape(s) + "$" for s in parent]
        leaf = "^(" + "|".join(re.escape(s) for s in children) + ")$"
        yield "/".join([*prefix, leaf]), ["/".join([*parent, child]) for child in children]


def measure(variant, names, path, logs=None, benchtime=None, extra_env=None, test_bin=None):
    """使用预编译测试二进制测量指定基准集合，返回 `{负载名: ns/op}` 字典。"""
    check(bool(test_bin), "measure requires a compiled test binary")
    values = {}
    groups = list(benchmark_groups(names))
    for index, (pattern, expected) in enumerate(groups):
        log = path if len(groups) == 1 else path.with_name(f"{path.stem}-group-{index}{path.suffix}")
        if logs is not None:
            logs.append(str(log))
        args = ["-test.run", "^$", "-test.bench", pattern, "-test.count=1"]
        if benchtime:
            args.extend(["-test.benchtime", str(benchtime)])
        output = _run_test_bin(test_bin, variant["package"], args, log, extra_env=extra_env)
        observed = set()
        for line_txt in output.splitlines():
            hit = RESULT.match(line_txt.strip())
            if hit:
                # GOMAXPROCS=1 会省略末尾 CPU 核数后缀；若原名本身以 `-数字` 结尾则保留原名。
                raw_name = line_txt.split()[0]
                name = raw_name if raw_name in names else hit[1]
                chosen = [n for n in expected if name == n or name.startswith(n + "/")]
                check(len(chosen) == 1, f"Unexpected benchmark workload {name} in {log}")
                check(name not in values and float(hit[2]) > 0, f"Ambiguous/zero benchmark metric: {line_txt}")
                observed.update(chosen)
                values[name] = float(hit[2])
        check(observed == set(expected), f"Missing named benchmarks in {log}")
    check(
        all(any(k == n or k.startswith(n + "/") for k in values) for n in names),
        f"A selected workload did not produce a measurement in {path}",
    )
    return values


def _stratified_sample_list(matched_names, max_workloads):
    """按基准前缀族做确定性分层抽样，优先锚定每族首尾档位再均匀填满配额。"""
    ordered = list(dict.fromkeys(matched_names))
    if max_workloads <= 0 or len(ordered) <= max_workloads:
        return ordered
    families = defaultdict(list)
    for name in ordered:
        families[name.split("/", 1)[0]].append(name)
    fam_keys = list(families.keys())
    if len(fam_keys) >= max_workloads:
        step = len(fam_keys) / float(max_workloads)
        return [families[fam_keys[int(i * step)]][0] for i in range(max_workloads)]
    chosen = []
    chosen_set = set()
    for fam in fam_keys:
        items = families[fam]
        for idx in (0, len(items) - 1):
            nm = items[idx]
            if nm not in chosen_set and len(chosen) < max_workloads:
                chosen.append(nm)
                chosen_set.add(nm)
    remaining = max_workloads - len(chosen)
    if remaining > 0:
        pool = [n for n in ordered if n not in chosen_set]
        if len(pool) <= remaining:
            chosen.extend(pool)
        else:
            step = len(pool) / float(remaining)
            for i in range(remaining):
                nm = pool[min(len(pool) - 1, int(i * step + step * 0.5))]
                if nm not in chosen_set:
                    chosen.append(nm)
                    chosen_set.add(nm)
    return [n for n in ordered if n in chosen_set][:max_workloads]


def _resolve_sampled_benchmarks(go, variant, names, max_workloads, extra_env=None, test_bin=None, gocache=None):
    """列出实际展开的子基准名，超过 `max_workloads` 时执行分层抽样并返回抽样元信息。"""
    if not names or not max_workloads or max_workloads <= 0:
        return list(names), None
    expanded = []
    env = _build_env(extra_env=extra_env, gocache=gocache)
    for pattern, _ in benchmark_groups(names):
        cmd = (
            [str(test_bin), "-test.run", "^$", "-test.list", pattern]
            if test_bin
            else [go, "test", *variant["flags"], "-run", "^$", "-list", pattern, "."]
        )
        res = subprocess.run(cmd, cwd=variant["package"], env=env, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            return list(names), None
        for ln in (res.stdout or "").splitlines():
            s = ln.strip()
            if s.startswith("Benchmark") and s != "Benchmark":
                expanded.append(s)
    if len(expanded) <= max_workloads:
        return list(names), {"total": len(expanded), "selected": len(expanded), "sampled": False}
    sampled = _stratified_sample_list(expanded, max_workloads)
    return sampled, {"total": len(expanded), "selected": len(sampled), "sampled": True}


def _collect_perf_stat(go, variant, names, benchtime, extra_env=None, test_bin=None, gocache=None):
    """可选采集一次 `perf stat` 硬件计数（cycles、instructions、IPC、分支与指令缓存未命中）。"""
    perf_bin = shutil.which("perf")
    if not perf_bin or not names:
        return None
    sample_names = _stratified_sample_list(names, 4)
    pattern = "^(" + "|".join(re.escape(s) for s in sample_names) + ")$"
    bt = str(benchtime or "100ms")
    env = _build_env(extra_env=extra_env, gocache=gocache)
    tail_cmd = (
        [str(test_bin), "-test.run", "^$", "-test.bench", pattern, "-test.benchtime", bt, "-test.count=1"]
        if test_bin
        else [go, "test", *variant["flags"], "-run", "^$", "-bench", pattern, "-benchtime", bt, "-count=1", "."]
    )
    cmd = [perf_bin, "stat", "-x,", "-e", "cycles,instructions,L1-icache-load-misses,branch-misses", *tail_cmd]
    try:
        proc = subprocess.run(cmd, cwd=variant["package"], env=env, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    metrics = {}
    for ln in (proc.stderr or "").splitlines():
        cols = [c.strip() for c in ln.split(",")]
        if len(cols) >= 3 and cols[0] and cols[0][0].isdigit():
            try:
                metrics[cols[2]] = float(cols[0])
            except ValueError:
                pass
    if not metrics:
        return None
    if metrics.get("cycles") and "instructions" in metrics:
        metrics["ipc"] = round(metrics["instructions"] / metrics["cycles"], 3)
    return metrics


def _student_t_two_sided_p(t_abs, df):
    """用辛普森数值积分计算 Student-t 分布的双侧 p 值，免依赖 scipy。"""
    t_abs = abs(float(t_abs))
    if df <= 0 or math.isnan(t_abs) or t_abs == 0.0:
        return 1.0
    if math.isinf(t_abs) or t_abs >= 100.0:
        return 0.0
    if df == 1:
        return max(0.0, min(1.0, 1.0 - (2.0 / math.pi) * math.atan(t_abs)))
    if df == 2:
        return max(0.0, min(1.0, 1.0 - t_abs / math.sqrt(t_abs * t_abs + 2.0)))
    log_c = math.lgamma(0.5 * (df + 1.0)) - math.lgamma(0.5 * df) - 0.5 * math.log(df * math.pi)

    def pdf(x):
        """计算自由度为 df 的 t 分布概率密度函数值。"""
        return math.exp(log_c - 0.5 * (df + 1.0) * math.log1p((x * x) / df))

    n = 120
    h = t_abs / n
    total = pdf(0.0) + pdf(t_abs) + sum((4.0 if k % 2 == 1 else 2.0) * pdf(k * h) for k in range(1, n))
    cdf_half = total * (h / 3.0)
    return max(0.0, min(1.0, 1.0 - 2.0 * cdf_half))


def compare(left, right, screen_mode=False):
    """对成对基线与候选基准轮次执行符号检验 + 对数比值 Student-t 检验，叠加 3% / 2ns 噪声下限。"""
    keys = set(left[0])
    check(all(set(row) == keys for row in left + right), "Benchmark workloads changed during comparison")
    results = {}
    for key in sorted(keys):
        ratios = [r[key] / l[key] for l, r in zip(left, right)]
        wins, losses = sum(x < 1 for x in ratios), sum(x > 1 for x in ratios)
        pairs = wins + losses
        p_sign = min(1.0, 2 * sum(math.comb(pairs, i) for i in range(min(wins, losses) + 1)) / 2**pairs)
        med_base = statistics.median(x[key] for x in left)
        med_cand = statistics.median(x[key] for x in right)
        med_ratio = statistics.median(ratios)
        abs_delta = med_cand - med_base

        logs = [math.log(max(x, 1e-12)) for x in ratios]
        if len(logs) >= 2:
            mu = statistics.mean(logs)
            sd = statistics.stdev(logs)
            if abs(mu) <= 1e-12:
                p_t = 1.0
            elif sd <= 1e-12:
                p_t = 0.0
            else:
                p_t = _student_t_two_sided_p(abs(mu) / (sd / math.sqrt(len(logs))), len(logs) - 1)
        else:
            p_t = 1.0

        within_noise = False
        if screen_mode:
            p = min(p_sign, p_t)
            if wins >= losses and med_ratio < (1.0 - NOISE_BAND) and (abs_delta < -ABS_NOISE_FLOOR_NS or med_ratio <= 0.90):
                effect = "faster"
            elif losses >= wins and med_ratio > (1.0 + NOISE_BAND) and abs_delta > ABS_NOISE_FLOOR_NS:
                effect = "slower"
            else:
                effect = "unclear"
        else:
            p = (
                min(p_sign, p_t)
                if (wins == pairs or losses == pairs or (pairs >= 4 and abs(med_ratio - 1.0) > NOISE_BAND))
                else p_sign
            )
            significant = (
                (p_sign < 0.05)
                or (pairs >= 3 and (wins == pairs or losses == pairs) and p_t < 0.05)
                or (pairs >= 4 and p_t < 0.05 and abs(med_ratio - 1.0) > NOISE_BAND)
            )
            if significant and med_ratio < 1.0 and wins > losses:
                effect = "faster"
            elif significant and med_ratio > (1.0 + NOISE_BAND) and abs_delta > ABS_NOISE_FLOOR_NS and losses > wins:
                effect = "slower"
            elif significant:
                effect = "unclear"
                within_noise = True
            else:
                effect = "unclear"

        row = {
            "median_baseline_ns": med_base,
            "median_candidate_ns": med_cand,
            "paired_median_ratio": med_ratio,
            "abs_delta_ns": round(abs_delta, 4),
            "p": p,
            "effect": effect,
        }
        if within_noise:
            row["within_noise"] = True
        results[key] = row
    return results


def _is_material_regression(entry):
    """判断单条负载测量是否构成超过噪声带（>3% 且 >2ns）的实质退化。"""
    if entry.get("effect") != "slower":
        return False
    med_base = float(entry.get("median_baseline_ns", 0.0) or 0.0)
    med_cand = float(entry.get("median_candidate_ns", 0.0) or 0.0)
    ratio = float(entry.get("paired_median_ratio", 1.0) or 1.0)
    abs_delta = entry.get("abs_delta_ns")
    if abs_delta is None:
        abs_delta = med_cand - med_base
    return ratio > (1.0 + NOISE_BAND) and float(abs_delta) > ABS_NOISE_FLOOR_NS


def evaluate_candidate(results):
    """按严格占优或决定性几何均值胜出（允许孤立微输入离群）裁定候选是否通过。"""
    if not results:
        return False, "no_measurements", 1.0, []
    ratios = [float(x["paired_median_ratio"]) for x in results.values()]
    gm = _geomean(ratios)
    faster = [k for k, x in results.items() if x.get("effect") == "faster"]
    slower = sorted(k for k, x in results.items() if _is_material_regression(x))
    n = len(results)
    if faster and not slower and gm < 1.0:
        return True, "strict_win", gm, []
    if n >= 4 and gm <= 0.90 and len(faster) >= math.ceil(0.75 * n) and 0 < len(slower) <= max(1, n // 10):
        base_medians = [float(x.get("median_baseline_ns", 0.0) or 0.0) for x in results.values()]
        suite_med = statistics.median(base_medians) if base_medians else 0.0
        if suite_med > 0 and all(float(results[k].get("median_baseline_ns", 0.0) or 0.0) <= 0.25 * suite_med for k in slower):
            return True, "geomean_win_with_micro_outlier", gm, slower
    return False, "rejected", gm, slower


def dominates(results):
    """返回候选测量结果是否在 `evaluate_candidate` 规则下胜出对照方。"""
    return evaluate_candidate(results)[0]


def vector_evidence(data, winner, candidates):
    """当标量候选胜出时，补齐其对所有已测 NEON/SVE 向量的两两实测对照证据。"""
    evidence = {}
    for variant in candidates:
        if variant["id"] == winner or variant.get("tier") not in ("neon", "sve"):
            continue
        diffs = compare(data[variant["id"]], data[winner])
        evidence[variant["id"]] = {
            "tier": variant["tier"],
            "geomean_scalar_over_vector": round(_geomean([d["paired_median_ratio"] for d in diffs.values()]), 4),
            "scalar_dominates": dominates(diffs),
        }
    return evidence


def length_of(workload):
    """基准名最后一段表示的数据长度：`64B`、`16KB`、`size=1024`、`n=1000` 或纯数字；读不出返回 None。"""
    match = _LENGTH_NAME.fullmatch(str(workload).rsplit("/", 1)[-1].strip())
    if not match:
        return None
    return int(match.group(1)) * LENGTH_UNITS[(match.group(2) or "B").upper()]


def workload_lengths(workloads):
    """每个负载的 `(长度, 去掉长度后的系列名)`。

    最后一段就是长度时直接采用。长度写在别处时（`BenchmarkFind_10/asm`），名字里的数字也可能是算法名的一部分
    （`BenchmarkSum_256`），所以只在同一系列测了两个以上不同长度时采用。
    """
    found, inferred = {}, defaultdict(dict)
    for workload in workloads:
        parts = str(workload).split("/")
        length = length_of(workload)
        if length is not None:
            found[workload] = (length, "/".join(parts[:-1]))
            continue
        for index in range(len(parts) - 1, -1, -1):
            match = _LENGTH_NAME.fullmatch(parts[index].strip()) if index else None
            size, unit, stem = (match.group(1), match.group(2), "") if match else ("", "", "")
            if not match and (match := _LENGTH_SUFFIX.fullmatch(parts[index])):
                size, unit, stem = match["size"], match["unit"], match["stem"]
            if match:
                series = "/".join([*parts[:index], stem, *parts[index + 1:]])
                inferred[series][workload] = int(size) * LENGTH_UNITS[(unit or "B").upper()]
                break
    for series, lengths in inferred.items():
        if len(set(lengths.values())) > 1:
            found.update({workload: (length, series) for workload, length in lengths.items()})
    return found


def length_profile(measurements):
    """逐负载结果按长度排成画像 `[{workload, length, series, ratio, effect}]`。"""
    rows = {workload: row for workload, row in (measurements or {}).items() if isinstance(row, dict)}
    points = [
        {"workload": workload, "length": length, "series": series, "ratio": rows[workload].get("paired_median_ratio"),
         "effect": rows[workload].get("effect")}
        for workload, (length, series) in workload_lengths(rows).items()
    ]
    return sorted(points, key=lambda point: (point["length"], point["workload"]))


def affected_series(profile):
    """去掉在每个长度上都测不出差别的系列：那是基准里的对照写法，没有经过候选，不能用来找长度阈值。全都没有差别时原样返回。"""
    moved = {point.get("series") for point in profile if point["effect"] in ("faster", "slower")}
    return [point for point in profile if not moved or point.get("series") in moved]


def judged_measurements(measurements, focus):
    """裁定用的负载和只披露的短输入退化。只看长输入的入口不因短输入落选；没有测到长输入时全部参与裁定。"""
    if (focus or {}).get("value") != LONG_INPUT:
        return measurements, []
    short = {workload for workload, (length, _) in workload_lengths(measurements).items() if length < SHORT_INPUT_BYTES}
    if short == set(measurements):
        return measurements, []
    return ({workload: row for workload, row in measurements.items() if workload not in short},
            sorted(workload for workload in short if _is_material_regression(measurements[workload])))


def regression_scope(measurements):
    """候选相对基线的退化范围：每个长度都更慢是 `whole-range`，有慢有快是 `partial`，没有慢是 `winning`。"""
    profile = length_profile(measurements)
    if not profile:
        return "unknown"
    effects = {point["effect"] for point in profile}
    if "slower" in effects:
        return "partial" if "faster" in effects else ("whole-range" if effects == {"slower"} else "unclear")
    return "winning" if "faster" in effects else "unclear"


def length_segments(profile):
    """把画像按长度切成连续同结论的段 `[{from, to, effect}]`，同长度的负载结论一致才成段。"""
    by_length = defaultdict(set)
    for point in profile:
        by_length[point["length"]].add(point["effect"])
    segments = []
    for length in sorted(by_length):
        effect = next(iter(by_length[length])) if len(by_length[length]) == 1 else "mixed"
        if segments and segments[-1]["effect"] == effect:
            segments[-1]["to"] = length
        else:
            segments.append({"from": length, "to": length, "effect": effect})
    return segments


def cutoff_length(profile):
    """长度阈值：从它起每个长度都更快，且它之前存在不更快的长度；不需要切分时返回 None。"""
    profile = affected_series(list(profile or []))
    lengths = sorted({point["length"] for point in profile})
    for length in lengths[1:]:
        if (all(point["effect"] == "faster" for point in profile if point["length"] >= length)
                and any(point["effect"] != "faster" for point in profile if point["length"] < length)):
            return {"length": length, "regressed_below": sorted({p["length"] for p in profile if p["length"] < length and p["effect"] != "faster"})}
    return None


def candidate_digest(variant):
    """候选文件在受测树里的摘要，供门禁核对两次回执之间候选是否变过。"""
    files = []
    for name in variant.get("files") or []:
        path = Path(variant["tree"]) / name
        if path.is_file():
            files.append({"file": name, "sha256": sha(path)})
    return files


def _geomean(values):
    """计算正实数列表的几何均值；空列表返回 1.0。"""
    if not values:
        return 1.0
    return math.exp(sum(math.log(max(v, 1e-9)) for v in values) / len(values))


def _evaluate_adaptive_stop(data, base_id, candidate_ids, big_win=False):
    """判断全部候选是否已出现决定性胜出或决定性退化，以便提前结束后续采样轮次。"""
    win_cands = []
    reg_cands = []
    for cid in candidate_ids:
        diffs = compare(data[base_id], data[cid], screen_mode=big_win)
        ratios = [d["paired_median_ratio"] for d in diffs.values()]
        if not ratios:
            return None
        gm = _geomean(ratios)
        if big_win and gm <= 0.85 and max(ratios) <= 0.95:
            win_cands.append(cid)
        elif (not big_win) and gm <= 0.85 and max(ratios) <= 1.00:
            win_cands.append(cid)
        elif gm >= 1.05:
            reg_cands.append(cid)
    total = len(candidate_ids)
    if reg_cands and len(reg_cands) == total:
        return "decisive_regression"
    if win_cands and (len(win_cands) + len(reg_cands) == total):
        return "decisive_win"
    return None


def _measure_rounds(
    active, base_id, selected_benchmarks, directory, tested, test_bins,
    rounds, adaptive, budget_s, benchtime, extra_env, screen_mode, outcome,
):
    """按轮转顺序执行成对基准采样，支持自适应早停与挂钟预算折半降级。"""
    data = defaultdict(list)
    started = time.monotonic()
    i = 0
    while i < rounds:
        order = active[i % len(active):] + active[:i % len(active)]
        for v in order:
            data[v["id"]].append(
                measure(
                    v,
                    selected_benchmarks,
                    directory / f"{v['id']}-bench-{i}.txt",
                    tested[v["id"]]["benchmark_logs"],
                    benchtime=benchtime,
                    extra_env=extra_env,
                    test_bin=test_bins.get(v["id"]),
                )
            )
        i += 1
        stop_from = 2 if screen_mode else 3
        if adaptive and i >= stop_from:
            reason = _evaluate_adaptive_stop(data, base_id, [c["id"] for c in active[1:]], big_win=screen_mode)
            if reason:
                outcome["adaptive_stopped"] = {"after_rounds": i, "reason": reason}
                break
        # 挂钟时间预算：先折半剩余轮次，超限时立即停采而非越界阻塞。
        if budget_s is not None and budget_s > 0:
            elapsed = time.monotonic() - started
            if elapsed > budget_s * 0.7 and i < rounds:
                rounds = max(i + 1, (i + rounds) // 2)
                outcome.setdefault("budget_degraded", []).append(f"halved_to_{rounds}")
            if elapsed > budget_s:
                outcome["budget_exhausted"] = {"after_rounds": i, "elapsed_s": round(elapsed, 1)}
                break
    outcome["rounds_run"] = i
    outcome["elapsed_s"] = round(time.monotonic() - started, 1)
    return data


def _select_winner(active, base_id, data, tested, screen_mode, outcome, focus=None):
    """对比所有通过功能测试的候选与基线，按几何均值与两两占优规则选出最终胜者。"""
    contenders = []
    cand_evals = {}
    for v in active[1:]:
        ident = v["id"]
        differences = compare(data[base_id], data[ident], screen_mode=screen_mode)
        judged, short_regressions = judged_measurements(differences, focus)
        accepted, sel_reason, gm, micro_regs = evaluate_candidate(judged)
        cand_evals[ident] = (gm, sel_reason, micro_regs)
        tested[ident].update(
            performance="已测未采用",
            geomean_ratio=round(gm, 4),
            selection_reason=sel_reason,
            measurements=differences,
            regression_scope=regression_scope(differences),
            length_profile=length_profile(differences),
            # 落选的候选同样给出阈值：长输入更快、短输入更慢时，加长度分派就能胜出，不必改内核。
            cutoff=cutoff_length(length_profile(differences)),
        )
        if short_regressions:
            tested[ident]["short_regressions"] = short_regressions
        if micro_regs:
            tested[ident]["micro_regressions"] = micro_regs
        if accepted:
            contenders.append(ident)
    winner = base_id
    if contenders:
        contenders.sort(key=lambda cid: cand_evals[cid][0])
        winner = contenders[0]
        for ident in contenders[1:]:
            if dominates(compare(data[winner], data[ident], screen_mode=screen_mode)):
                winner = ident
        outcome["selection_reason"] = cand_evals[winner][1]
        if cand_evals[winner][2]:
            outcome["micro_regressions"] = cand_evals[winner][2]
    tested[base_id]["performance"] = "已采用" if winner == base_id else "已测未采用"
    tested[winner]["performance"] = "已采用"
    outcome["selected"] = winner
    if winner != base_id:
        profile = tested[winner].get("length_profile") or []
        outcome["segments"] = length_segments(profile)
        outcome["cutoff"] = cutoff_length(profile)
        if tested[winner].get("geomean_ratio"):
            outcome["geomean_speed"] = round(1 / tested[winner]["geomean_ratio"], 4)
    outcome["selected_tier"] = tested[winner].get("tier")
    if winner != base_id and tested[winner].get("tier") == "scalar":
        evidence = vector_evidence(data, winner, active[1:])
        if evidence:
            outcome["vector_vs_winner"] = evidence
    return winner


def verify(
    go,
    entry,
    directory,
    rounds,
    adaptive=False,
    budget_s=None,
    test_cache=None,
    benchtime=None,
    gomaxprocs=None,
    screen_mode=False,
    max_workloads=None,
    perf_stat=False,
    compiled_cache=None,
    bin_dir=None,
    gocache=None,
):
    """对单个入口执行全变体功能测试、预编译基准二进制、成对 ABBA 采样与胜出选型。"""
    directory.mkdir()
    base, candidates = entry["baseline"], entry["candidates"]
    tested = {}
    outcome = {
        "entry": entry["entry"],
        "package_dir": entry["package_dir"],
        "logs": str(directory),
        "baseline": base["id"] if base else None,
        "selected": None,
        "variants": tested,
    }
    if entry.get("input_focus"):
        outcome["input_focus"] = entry["input_focus"]
    if entry.get("promoted_from_screen"):
        outcome["promoted_from_screen"] = list(entry["promoted_from_screen"])

    for v in ([base] if base else []) + candidates:
        row = {k: v[k] for k in ("migration", "features", "tier") if k in v}
        if v is not base:
            row["candidate"] = candidate_digest(v)
        tested[v["id"]] = row
        row.update(tests=[], benchmark_logs=[])
        row["performance"] = "待验证" if v is base or v["id"] in entry["performance"] else "无需性能测试"
        try:
            functional(
                go, v, entry["tests"], directory, row["tests"],
                test_cache=test_cache, compiled_cache=compiled_cache, bin_dir=bin_dir, gocache=gocache,
            )
            row["functional"] = "passed"
        except (ValueError, OSError) as exc:
            row.update(functional="failed", reason=str(exc))

    if not base or tested[base["id"]]["functional"] != "passed":
        return outcome
    active = [base] + [
        v for v in candidates if v["id"] in entry["performance"] and tested[v["id"]]["functional"] == "passed"
    ]
    if len(active) == 1:
        return outcome

    extra_env = {"GOMAXPROCS": str(gomaxprocs)} if gomaxprocs else None
    bin_base = Path(bin_dir) if bin_dir else directory
    test_bins = {}
    for v in active:
        test_bins[v["id"]] = compile_test_binary(
            go, v, v["flags"], bin_base,
            directory / f"{v['id']}-bench-compile.log",
            extra_env=extra_env, gocache=gocache, compiled_cache=compiled_cache,
        )
    selected_benchmarks, sample_meta = _resolve_sampled_benchmarks(
        go, base, entry["benchmarks"], max_workloads,
        extra_env=extra_env, test_bin=test_bins.get(base["id"]), gocache=gocache,
    )
    if sample_meta is not None:
        outcome["sampled_workloads"] = sample_meta
    try:
        data = _measure_rounds(
            active, base["id"], selected_benchmarks, directory, tested, test_bins,
            rounds, adaptive, budget_s, benchtime, extra_env, screen_mode, outcome,
        )
        winner = _select_winner(active, base["id"], data, tested, screen_mode, outcome, entry.get("input_focus"))
        if perf_stat:
            ps = {}
            for pv in dict.fromkeys((base["id"], winner)):
                vobj = next((x for x in active if x["id"] == pv), None)
                if vobj:
                    st = _collect_perf_stat(
                        go, vobj, selected_benchmarks, benchtime,
                        extra_env=extra_env, test_bin=test_bins.get(pv), gocache=gocache,
                    )
                    if st is not None:
                        ps[pv] = st
            if ps:
                outcome["perf_stat"] = ps
    except (ValueError, OSError) as exc:
        outcome["reason"] = str(exc)
        for v in active:
            tested[v["id"]]["performance"] = "待验证"
    return outcome


def line(values):
    """把单元格序列拼装为转义竖线与换行的 Markdown 表格行。"""
    return "| " + " | ".join(str(v or "—").replace("|", "&#124;").replace("\n", " ") for v in values) + " |"


def _norm_pkg_dir(pkg):
    """规范化相对包目录路径，空路径或 `./` 统一为 `.`。"""
    return str(pkg or "").strip().lstrip("./").rstrip("/") or "."


def _match_status_section(results, state_doc):
    """汇总算子库匹配分布、待验证条目以及资产沉淀缺口提示。"""
    buckets = {
        "Sonic Native / asm2arm 产物": [],
        "三库算子 / c2plan9.py 生成": [],
        "avo 生成器产物": [],
        "手写 Plan 9": [],
        "豁免（hw-probe / na）": [],
    }
    targets = []
    sonic_targets = []
    if isinstance(state_doc, dict):
        targets = [t for t in (state_doc.get("required_targets") or []) if isinstance(t, dict)]
        sonic_targets = [t for t in (state_doc.get("sonic_native_targets") or []) if isinstance(t, dict)]
    for t in sonic_targets:
        sid = str(t.get("id") or "")
        if sid:
            buckets["Sonic Native / asm2arm 产物"].append(sid)

    gaps = []
    for t in targets:
        tid = str(t.get("id") or "")
        blob = f"{t.get('route', '')} {t.get('generated_by', '')}".lower()
        if t.get("asm2arm_generated") or any(k in blob for k in ("sonic", "asm2arm")):
            # Sonic Native 走独立台账与门禁：不进三库算子桶，也不提示算子沉淀缺口。
            buckets["Sonic Native / asm2arm 产物"].append(tid)
        elif t.get("status") == "na" or t.get("kernel_kind") == "hw-probe":
            buckets["豁免（hw-probe / na）"].append(tid)
        elif (
            t.get("c2plan9_generated")
            or t.get("operator_id")
            or any(k in blob for k in ("c2plan9", "standard-kernel", "skeleton"))
        ):
            buckets["三库算子 / c2plan9.py 生成"].append(tid)
            if t.get("status") == "migrated" and not t.get("operator_id"):
                gaps.append(f"`[missing-operator / missing-optimization]` `{tid}`: 未关联算子 ID，可后续补充 `operators/<id>.json` 与优化实现")
        elif "avo" in blob:
            buckets["avo 生成器产物"].append(tid)
        else:
            buckets["手写 Plan 9"].append(tid)
            if t.get("status") == "migrated" and not t.get("operator_id"):
                gaps.append(f"`[missing-operator / missing-optimization]` `{tid}`: 可抽象并沉淀为三库算子与优化实现")

    pending = []
    for entry in results.get("entries") or []:
        name = f"{entry.get('package_dir', '')}/{entry.get('entry', '')}".strip("/")
        base_id = entry.get("baseline")
        selected = entry.get("selected")
        if selected and base_id and selected == base_id:
            gaps.append(f"`[misrouted]` `{name}`: 候选性能未胜出基线，建议复查算子 `match_rules` 或 tier 选择")
        for ident, row in (entry.get("variants") or {}).items():
            row = row or {}
            if str(row.get("functional", "")) == "failed":
                continue
            if str(row.get("performance", "")) == "待验证":
                pending.append(f"{name} / {ident}")

    buckets["Sonic Native / asm2arm 产物"] = list(dict.fromkeys(buckets["Sonic Native / asm2arm 产物"]))
    lines = ["## 算子库匹配情况", ""]
    if targets or sonic_targets:
        lines += ["| 档位 | 数量 | 目标 |", "| --- | ---: | --- |"]
        for label, ids in buckets.items():
            lines.append(f"| {label} | {len(ids)} | {', '.join(f'`{i}`' for i in ids[:8]) or '-'} |")
    else:
        lines.append("未提供 `migration_state.json`，无法按目标归类；请通过 `state_manager.py render` 生成。")
    lines += ["", "## 待验证汇总", ""]
    lines += [f"- {p}" for p in sorted(set(pending))] if pending else ["- 无待验证条目"]
    lines += ["", "## 资产沉淀缺口（四分桶提示）", ""]
    lines += [f"- {g}" for g in gaps] if gaps else ["- 无明显缺口"]
    return lines


def _delivered_operator_tiers(state_doc):
    """按交付入口汇总档位。旧文件声明只在该文件没有逐入口档位时有效。"""
    if not isinstance(state_doc, dict):
        return {}
    from state_manager import _delivered_abba_names, _entry_declared_isa, _is_na_route

    registered = defaultdict(set)
    for target in state_doc.get("required_targets") or []:
        if not isinstance(target, dict) or target.get("status") != "migrated" or target.get("kernel_kind") == "hw-probe":
            continue
        pkg = _norm_pkg_dir(target.get("package"))
        mapping = target.get("symbol_map") or {}
        for name in _delivered_abba_names(target):
            if mapping:
                # 未完成任何映射时，旧格式的源名回退也不能充当已交付入口。
                item = mapping.get(name) or {}
                key = item.get("target_key") or {}
                if item.get("status") != "done" or _is_na_route(item.get("route")):
                    continue
                if (item.get("target", name) != name or key.get("symbol", name) != name
                        or _norm_pkg_dir(key.get("package", pkg)) != pkg):
                    continue
            registered[pkg, name].add(_entry_declared_isa(target, name).lower())
    return {key: next(iter(tiers)) for key, tiers in registered.items()
            if len(tiers) == 1 and tiers.issubset(TIERS)}


def _format_operator_rows(results, state_doc):
    """提取已接入算子候选与同入口实测两张 Markdown 表的行数据。"""
    registered = _delivered_operator_tiers(state_doc)
    applied, samples = [], []
    effects = {"faster": "显著加快", "slower": "显著变慢", "unclear": "差异不明确"}
    for entry in results["entries"]:
        name = entry["package_dir"] + "/" + entry["entry"]
        pkg_norm = _norm_pkg_dir(entry.get("package_dir"))
        non_base_ids = [k for k in entry["variants"] if k != entry.get("baseline")]
        declared = registered.get((pkg_norm, entry["entry"]))
        matching = [k for k in non_base_ids if declared and
                    str((entry["variants"][k] or {}).get("tier") or "").strip().lower() == declared]
        entry_has_accepted = bool(entry.get("selected") and entry.get("selected") != entry.get("baseline")) or any(
            (entry["variants"][k] or {}).get("performance") == "已采用" for k in non_base_ids
        )
        for ident, row in entry["variants"].items():
            if ident == entry.get("baseline"):
                continue
            if not (row.get("migration") in CANDIDATE_MIGRATIONS or bool(row.get("measurements"))):
                continue
            feats = ",".join(row.get("features") or [])
            rule_desc = " / ".join(filter(None, (row.get("migration"), ident, feats)))
            meas = row.get("measurements") or {}
            gm = row.get("geomean_ratio")
            sel_reason = row.get("selection_reason")
            if meas:
                if gm is None:
                    gm = _geomean([float(d["paired_median_ratio"]) for d in meas.values()])
                if not sel_reason:
                    _, sel_reason, _, _ = evaluate_candidate(meas)
                geomean_str = f"{float(gm):.3f} ({(1.0 - float(gm)) * 100:+.1f}%)"
            else:
                geomean_str = "—"
            perf_label = row.get("performance")
            if not entry_has_accepted and perf_label == "已测未采用" and matching == [ident]:
                perf_label = "已接入（强制汇编约束）"
            status = " · ".join(filter(None, (perf_label, sel_reason, row.get("reason") or entry.get("reason"))))
            applied.append(line((name, ident, rule_desc, row.get("migration"), row.get("functional"), geomean_str, status, entry.get("logs"))))
            for workload, data in meas.items():
                base, candidate = data["median_baseline_ns"], data["median_candidate_ns"]
                improvement = ((base - candidate) / base * 100) if base > 0 else 0.0
                speedup = f"{base / candidate:.3g}×" if candidate > 0 else "—"
                samples.append(
                    line((
                        name, ident, workload, entry.get("baseline"),
                        f"{base:g} → {candidate:g}", f"{improvement:+.2f}%", speedup,
                        effects.get(data["effect"], data["effect"]),
                    ))
                )
    return applied, samples


def operator_report(results, evidence, state_doc=None):
    """生成 Plan 9 算子优化与同入口实测 Markdown 报告全文。"""
    applied, samples = _format_operator_rows(results, state_doc)
    lines = ["# Plan 9 算子优化报告", "", f"阶段 4 验证记录 `{evidence}`", "", "## 已接入的算子候选", ""]
    if applied:
        lines += [
            line(("真实入口", "候选", "规则 / ISA / 范围", "发码 / 路线", "功能", "几何均值", "阶段 4 选型 / 依据", "候选清单 / 日志")),
            "|" + "---|" * 8,
            *applied,
        ]
    else:
        lines.append("验证记录中未发现已接入的算子候选。")
    lines += ["", "## 同入口实测", ""]
    if samples:
        lines += [
            "耗时改善率为（基线中位数 − 候选中位数）÷ 基线中位数。负值表示耗时增加。",
            "每行对应一个入口、候选和负载。多个算子共用该候选的入口性能结果。",
            "",
            line(("真实入口", "候选", "负载", "基线", "中位耗时 ns/op", "耗时改善率", "加速比", "实测结论")),
            "|" + "---|" * 8,
            *samples,
        ]
    else:
        lines.append("验证记录中暂无同入口性能实测。")
    lines += ["", *_match_status_section(results, state_doc)]
    return "\n".join(lines) + "\n"


def _score_discovered_entry(entry, spec_path):
    """为扫描到的入口结果打分，按通过实测 > final 档 > 候选胜出 > 负载数 > 修改时间择优。"""
    base_id = entry.get("baseline")
    variants = entry.get("variants") or {}
    cands = [v for k, v in variants.items() if k != base_id]
    has_passed_meas = int(any(v.get("functional") == "passed" and bool(v.get("measurements")) for v in cands))
    dir_l = spec_path.parent.name.lower()
    is_final = int("final" in dir_l and "screen" not in dir_l)
    is_cand_selected = int(bool(entry.get("selected") and entry.get("selected") != base_id))
    max_meas = max((len(v.get("measurements") or {}) for v in cands), default=0)
    try:
        mtime = spec_path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (has_passed_meas, is_final, is_cand_selected, max_meas, mtime)


def discover_result_entries(scan_dir):
    """递归扫描目录下所有 `results.json`，按 `(package_dir, entry)` 保留最高质量记录。"""
    root = Path(scan_dir)
    if not root.is_dir():
        return [], []
    best = {}
    for sp in sorted(root.rglob("results.json")):
        try:
            doc = read(sp)
        except (OSError, ValueError):
            continue
        if doc.get("schema_version") != 1 or not isinstance(doc.get("entries"), list):
            continue
        for entry in doc["entries"]:
            if not isinstance(entry, dict) or not entry.get("entry"):
                continue
            key = (str(entry.get("package_dir") or ""), str(entry.get("entry") or ""))
            score = _score_discovered_entry(entry, sp)
            prev = best.get(key)
            if prev is None or score > prev[0]:
                best[key] = (score, entry, sp)
    ordered = sorted(best.values(), key=lambda x: (str(x[1].get("package_dir") or ""), str(x[1].get("entry") or "")))
    entries = [item[1] for item in ordered]
    spec_paths = list(dict.fromkeys(item[2] for item in ordered))
    return entries, spec_paths


def render_operator_report_from_dir(scan_dir, out_path, state_doc=None):
    """汇总扫描目录内的最优实测记录并输出算子优化报告；无记录时返回 None。"""
    entries, spec_paths = discover_result_entries(scan_dir)
    if not entries:
        return None
    merged = {"schema_version": 1, "entries": entries}
    evidence = f"{Path(scan_dir).resolve()} ({len(spec_paths)} specs)"
    document = operator_report(merged, evidence, state_doc=state_doc)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(document, encoding="utf-8")
    return out


def _slug(text):
    """保留字母数字及 `_.-` 生成目录安全名，用于基线与候选克隆树命名。"""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text)).strip("_") or "x"


def _link_or_copy(src, dst):
    """优先硬链接文件以加速克隆树构建，跨设备或权限受限时退回 `shutil.copy2`。"""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _copy_tree(src, dst):
    """使用硬链接克隆工作树（跳过排除目录），失败时清理残留并退回完整拷贝。"""
    ignore = shutil.ignore_patterns(*sorted(EXCLUDED_DIRS))
    try:
        shutil.copytree(src, dst, symlinks=True, copy_function=_link_or_copy, ignore=ignore)
    except OSError:
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst, symlinks=True, ignore=ignore)


def _install_file(src, dst):
    """先解绑目标路径再复制候选文件，防止就地覆盖污染硬链接指向的原工作树节点。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    shutil.copy2(src, dst)


def _parse_candidate(raw):
    """解析 `--candidate <pkg>:<symbol>:<id>:<tier>:<file>[,...]` 规格并校验字段合法性。"""
    parts = str(raw).split(":")
    check(len(parts) == 5, f"--candidate expects <pkg>:<symbol>:<id>:<tier>:<file>[,<file>...], got {raw!r}")
    pkg, symbol, ident, tier, files = parts
    check(NAME.fullmatch(ident), f"Invalid candidate ID: {ident!r}")
    check(tier in TIERS, f"Invalid tier {tier!r} for candidate {ident}; use {'|'.join(TIERS)}")
    names = [f.strip() for f in files.split(",") if f.strip()]
    check(names, f"Candidate {ident} lists no files")
    for name in names:
        check(name.endswith(CANDIDATE_SUFFIXES), f"Candidate file must end with {'/'.join(CANDIDATE_SUFFIXES)}: {name}")
    return {"package_dir": _norm_pkg_dir(pkg), "entry": symbol.strip(), "id": ident, "tier": tier, "files": names}


def _list_names(go, package_dir):
    """运行 `go test -list .* .` 自动发现包内所有具名测试与基准函数。"""
    proc = subprocess.run([go, "test", "-list", ".*", "."], cwd=package_dir, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        tail = (proc.stdout + proc.stderr)[-1200:]
        raise ValueError("go test -list failed in the candidate tree; fix the compile error first:\n" + tail)
    tests, benches = [], []
    for raw_line in (proc.stdout or "").splitlines():
        name = raw_line.strip()
        if TEST.fullmatch(name):
            tests.append(name)
        elif BENCH.fullmatch(name):
            benches.append(name)
    return sorted(dict.fromkeys(tests)), sorted(dict.fromkeys(benches))


def _select_benchmarks(found, first_file, symbol):
    """包内基准超过 4 个时调用覆盖匹配器选出与目标符号最相关的紧凑子集。"""
    if len(found) <= 4:
        return list(found)
    from go_verify_gate import select_covering_benchmarks

    selected, per_target = select_covering_benchmarks([{"path": first_file, "text_symbols": [symbol]}], found)
    return list(per_target.get(first_file) or selected[:2] or found[:2])


def _parse_entry_override(raw, kind):
    """解析 `--entry-tests` / `--entry-benchmarks` 的 `PKG:SYMBOL=NAME[,NAME...]` 覆写项。"""
    check("=" in raw and ":" in raw.split("=", 1)[0], f"--entry-{kind} expects PKG:SYMBOL=NAME[,NAME...], got {raw!r}")
    key, _, names = raw.partition("=")
    pkg, symbol = key.split(":", 1)
    items = [n.strip() for n in names.split(",") if n.strip()]
    check(items, f"--entry-{kind} {raw!r} lists no names")
    pattern = TEST if kind == "tests" else BENCH
    for name in items:
        check(pattern.fullmatch(name), f"--entry-{kind} {raw!r}: invalid name {name!r}")
    return (_norm_pkg_dir(pkg), symbol.strip()), items


def parse_long_input(raw):
    """解析 `--long-input` 的 `PKG:SYMBOL=BASIS`，依据写进结果并在报告里披露。"""
    key, _, basis = str(raw).partition("=")
    check(":" in key and basis.strip(), f"--long-input expects PKG:SYMBOL=BASIS, got {raw!r}")
    pkg, symbol = key.split(":", 1)
    return (_norm_pkg_dir(pkg), symbol.strip()), {"value": LONG_INPUT, "basis": basis.strip()}


def _parse_tag_list(raw):
    """按逗号或空白切分 Go 构建标签串并校验每个标签字符合法。"""
    tags = [t.strip() for t in re.split(r"[,\s]+", str(raw or "")) if t.strip()]
    for tag in tags:
        check(re.fullmatch(r"[A-Za-z0-9_.]+", tag), f"Invalid Go build tag: {tag!r}")
    return tags


def _validate_scaffold_inputs(tree, out, candidates, entry_tests, entry_benchmarks, baseline_tags):
    """校验脚手架输入目录、候选文件存在性与逐入口覆写映射，返回规整后的分组与映射。"""
    check(not out.exists() or not any(out.iterdir()), f"Output directory already exists and is not empty: {out}")
    check(
        not out.is_relative_to(tree),
        f"Output directory must live outside the worker tree (copying {tree} into {out} would recurse)",
    )
    parsed = [_parse_candidate(raw) for raw in candidates]
    check(parsed, "scaffold needs at least one --candidate")
    groups = defaultdict(list)
    for cand in parsed:
        groups[(cand["package_dir"], cand["entry"])].append(cand)
    for key, group in groups.items():
        check(len({c["id"] for c in group}) == len(group), f"Repeated candidate id for {key[0]}/{key[1]}")
        check(inside(tree, key[0]).is_dir(), f"Package directory not found in the worker tree: {key[0]}")
    for cand in parsed:
        for name in cand["files"]:
            check(inside(tree, name).is_file(), f"Candidate file not found in the worker tree: {name}")
    tests_map = dict(_parse_entry_override(raw, "tests") for raw in (entry_tests or []))
    benches_map = dict(_parse_entry_override(raw, "benchmarks") for raw in (entry_benchmarks or []))
    known = ", ".join(f"{p}/{s}" for p, s in sorted(groups))
    for label, mapping in (("--entry-tests", tests_map), ("--entry-benchmarks", benches_map)):
        for key in mapping:
            check(key in groups, f"{label} names unknown entry {key[0]}/{key[1]} (known: {known})")
    baseline_tag_list = _parse_tag_list(baseline_tags) if baseline_tags else []
    return parsed, groups, tests_map, benches_map, baseline_tag_list


def _build_scaffold_entry(
    tree, trees_root, base_tree, base_name, baseline_id, baseline_tag_list,
    package_dir, entry, group, go, tests, benchmarks, tests_map, benches_map, perf,
):
    """为单个 `(package_dir, entry)` 克隆候选树、确定测试与基准集合并组装规格条目。"""
    rows = []
    first_tree = None
    for cand in group:
        tree_name = f"{_slug(package_dir)}___{_slug(entry)}__{cand['id']}"
        cand_tree = trees_root / tree_name
        _copy_tree(base_tree, cand_tree)
        for name in cand["files"]:
            _install_file(tree / name, cand_tree / name)
        first_tree = first_tree or cand_tree
        rows.append({"id": cand["id"], "tree": f"trees/{tree_name}", "migration": "c2plan9", "tier": cand["tier"],
                     "files": list(cand["files"])})

    override_tests = tests_map.get((package_dir, entry))
    override_benches = benches_map.get((package_dir, entry))
    discovered = None
    if override_tests is None and tests is None or override_benches is None and benchmarks is None:
        found_tests, found_benches = _list_names(go, inside(first_tree, package_dir))
        discovered = (found_tests, _select_benchmarks(found_benches, group[0]["files"][0], entry))

    chosen_tests = list(override_tests) if override_tests is not None else (list(tests) if tests is not None else list(discovered[0]))
    chosen_benches = list(override_benches) if override_benches is not None else (list(benchmarks) if benchmarks is not None else list(discovered[1]))

    check(chosen_tests, f"No Go tests found for {package_dir}/{entry}; pass --tests with the real test names")
    if len(chosen_tests) > 20:
        sys.stderr.write(
            f"plan9_verify_entries: WARNING: {len(chosen_tests)} tests selected for {package_dir}/{entry}; "
            "pass --tests to narrow the functional surface\n"
        )
    compare_perf = bool(perf and chosen_benches)
    check(
        perf is False or chosen_benches,
        f"No Go benchmarks found for {package_dir}/{entry}; run go_verify_gate.py render-bench first, "
        "or pass --benchmarks, or pass --no-perf for functional-only verification",
    )
    for row in rows:
        row["perf"] = compare_perf
    baseline_row = {"id": baseline_id, "tree": f"trees/{base_name}"}
    if baseline_tag_list:
        baseline_row["tags"] = baseline_tag_list
    return {
        "package_dir": package_dir,
        "entry": entry,
        "tests": chosen_tests,
        "benchmarks": chosen_benches if compare_perf else [],
        "baseline": baseline_row,
        "candidates": rows,
    }


def scaffold(
    tree,
    out,
    candidates,
    baseline_id=BASELINE_ID,
    go="go",
    tests=None,
    benchmarks=None,
    perf=True,
    entry_tests=None,
    entry_benchmarks=None,
    baseline_tags=None,
    long_input=None,
):
    """从工作树构建纯 Go 基线树与各候选隔离树，并写出经过校验的 `entries.json` 规格。"""
    tree = Path(tree).resolve(strict=True)
    out = Path(out).resolve()
    parsed, groups, tests_map, benches_map, baseline_tag_list = _validate_scaffold_inputs(
        tree, out, candidates, entry_tests, entry_benchmarks, baseline_tags
    )
    out.mkdir(parents=True, exist_ok=True)
    trees_root = out / "trees"
    trees_root.mkdir()
    base_name = _slug(baseline_id)
    base_tree = trees_root / base_name
    _copy_tree(tree, base_tree)
    if not baseline_tag_list:
        # 未指定 --baseline-tags 时从基线树移除候选文件以编译纯 Go 回退；指定标签时保留文件避免破坏双架构互斥。
        for cand in parsed:
            for name in cand["files"]:
                target = inside(base_tree, name)
                if target.is_symlink() or target.exists():
                    target.unlink()

    entries = [
        _build_scaffold_entry(
            tree, trees_root, base_tree, base_name, baseline_id, baseline_tag_list,
            package_dir, entry, group, go, tests, benchmarks, tests_map, benches_map, perf,
        )
        for (package_dir, entry), group in sorted(groups.items())
    ]
    focuses = dict(parse_long_input(raw) for raw in long_input or [])
    unknown = sorted(set(focuses) - set(groups))
    check(not unknown, f"--long-input names entries without a candidate: {', '.join(':'.join(key) for key in unknown)}")
    for item in entries:
        if (item["package_dir"], item["entry"]) in focuses:
            item["input_focus"] = focuses[item["package_dir"], item["entry"]]
    doc = {"schema_version": 1, "entries": entries}
    spec = out / SPEC_NAME
    spec.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    prepare(out, doc)
    return {
        "spec": str(spec),
        "baseline_tree": str(base_tree),
        "perf": bool(perf),
        "entries": [
            {
                "package_dir": e["package_dir"],
                "entry": e["entry"],
                "tests": e["tests"],
                "benchmarks": e["benchmarks"],
                "candidates": [{"id": r["id"], "tier": r["tier"], "tree": str(out / r["tree"])} for r in e["candidates"]],
            }
            for e in entries
        ],
    }


def merge_results(inputs, output):
    """合并多个同模式同轮次的 `results.json`，同一入口按修改时间保留最新记录。"""
    docs = []
    for raw in inputs:
        path = Path(raw)
        doc = read(path)
        check(doc.get("schema_version") == 1 and isinstance(doc.get("entries"), list), f"Not a results.json document: {path}")
        docs.append((path, doc))
    check(docs, "merge needs at least one --input")
    modes = {str(doc.get("mode") or "") for _, doc in docs}
    check(len(modes) == 1, f"Cannot merge results from different modes: {sorted(modes)}")
    rounds_set = {doc.get("rounds") for _, doc in docs}
    benchtime_set = {doc.get("benchtime") for _, doc in docs}
    check(len(rounds_set) == 1, f"Cannot merge results measured with different rounds: {sorted(map(str, rounds_set))}")
    check(len(benchtime_set) == 1, f"Cannot merge results measured with different benchtime: {sorted(map(str, benchtime_set))}")
    spec_shas = sorted({str(doc.get("spec_sha256") or "") for _, doc in docs if doc.get("spec_sha256")})
    best = {}
    for path, doc in docs:
        mtime = path.stat().st_mtime
        for entry in doc.get("entries") or []:
            if not isinstance(entry, dict) or not entry.get("entry"):
                continue
            key = (str(entry.get("package_dir") or ""), str(entry["entry"]))
            if key not in best or mtime >= best[key][0]:
                best[key] = (mtime, entry)
    first = docs[0][1]
    merged = {
        "schema_version": 1,
        "mode": first.get("mode"),
        "rounds": first.get("rounds"),
        "benchtime": first.get("benchtime"),
        "merged": True,
        "merged_from": [str(path) for path, _ in docs],
        "entries": [best[key][1] for key in sorted(best)],
    }
    if len(spec_shas) == 1:
        merged["spec_sha256"] = spec_shas[0]
    elif spec_shas:
        merged["spec_sha256_list"] = spec_shas
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return merged


def feedback_text(doc, entry_filter=None):
    """根据 `results.json` 为功能正确但未胜出的落选候选生成定向调优反馈文本。"""
    lines = []
    for entry in doc.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        name = f"{entry.get('package_dir', '')}/{entry.get('entry', '')}".strip("/")
        if entry_filter and entry_filter not in (name, entry.get("entry")):
            continue
        base, selected = entry.get("baseline"), entry.get("selected")
        losers = [
            (ident, row)
            for ident, row in (entry.get("variants") or {}).items()
            if ident != base and ident != selected and isinstance(row, dict) and row.get("measurements")
        ]
        if not losers:
            continue
        lines.append(f"## {name}")
        if selected == base:
            lines.append("全部候选落选，纯 Go 基线被保留。强制 ARM64 汇编改造下必须继续调优，不得回退纯 Go。")
        for ident, row in losers:
            measurements = row["measurements"]
            faster = sum(1 for m in measurements.values() if m.get("effect") == "faster")
            slower = sum(1 for m in measurements.values() if _is_material_regression(m))
            lines.append(f"### 候选 {ident}（{row.get('selection_reason') or 'rejected'}，geomean {row.get('geomean_ratio')}）")
            lines.append(f"- 负载 {len(measurements)} 个：更快 {faster}，更慢 {slower}，未决 {len(measurements) - faster - slower}")
            worst = sorted(measurements.items(), key=lambda kv: float(kv[1].get("paired_median_ratio") or 0), reverse=True)[:3]
            for workload, m in worst:
                lines.append(
                    f"- 最慢 {workload}: 比值 {m.get('paired_median_ratio')}"
                    f"（候选 {m.get('median_candidate_ns')} ns 对基线 {m.get('median_baseline_ns')} ns，p={m.get('p')}）"
                )
            if row.get("micro_regressions"):
                lines.append("- 微输入退化: " + ", ".join(str(x) for x in row["micro_regressions"]))
            if row.get("cutoff"):
                lines.append(f"- 从长度 {row['cutoff']['length']} 起每个长度都更快，退化只在 {row['cutoff']['regressed_below']}：先加长度分派"
                             "（`plan9_deliver.py run --cutoff <源函数名>`），不必先改内核")
            counters = (entry.get("perf_stat") or {}).get(ident) or {}
            shown = [f"{k}={counters[k]}" for k in ("ipc", "branch-misses", "L1-icache-load-misses") if k in counters]
            if shown:
                lines.append("- perf stat: " + ", ".join(shown))
        lines.append("- 可尝试: " + "；".join(TUNING_HINTS))
        lines.append("")
    return "\n".join(lines) if lines else "No rejected candidates in the given results.\n"


def _apply_from_screen(entries, screen_path):
    """依据 screen 阶段结果精简候选：仅晋级胜出候选；若标量胜出则附带最快向量候选以保留对照证据。"""
    screen_doc = read(screen_path)
    screen_by_key = {
        (_norm_pkg_dir(se.get("package_dir")), str(se.get("entry") or "")): se
        for se in (screen_doc.get("entries") or [])
        if isinstance(se, dict)
    }
    for e in entries:
        se = screen_by_key.get((_norm_pkg_dir(e.get("package_dir")), str(e.get("entry") or "")))
        if not se:
            continue
        winner_id = se.get("selected")
        base_id = se.get("baseline") or e["baseline"]["id"]
        if not winner_id or winner_id == base_id:
            continue
        cand_map = {c["id"]: c for c in e["candidates"]}
        if winner_id not in cand_map:
            continue
        keep_ids = [winner_id]
        if cand_map[winner_id].get("tier") == "scalar":
            vec_rows = []
            for vid, vrow in (se.get("variants") or {}).items():
                if vid == winner_id or vid not in cand_map or not isinstance(vrow, dict):
                    continue
                if vrow.get("tier") in ("neon", "sve") and vrow.get("measurements"):
                    gm_val = vrow.get("geomean_ratio")
                    vec_rows.append((float(gm_val) if gm_val is not None else 999.0, vid))
            if vec_rows:
                vec_rows.sort()
                keep_ids.append(vec_rows[0][1])
        e["candidates"] = [cand_map[cid] for cid in keep_ids]
        e["performance"] = [cid for cid in keep_ids if cid in e["performance"]]
        e["promoted_from_screen"] = keep_ids


def _run_verify_batch(
    args, parser, entries, spec_path, out_dir, mode, adaptive,
    *, from_screen=None, create_out_dir=False, print_output=False,
):
    """共享的 `run` / `quick-verify` 批量评测主循环：校验轮次、逐入口验证并原子刷新 `results.json`。"""
    cfg = MODE_DEFAULTS[mode]
    rounds = cfg["rounds"] if args.rounds is None else args.rounds
    benchtime = cfg["benchtime"] if args.benchtime is None else args.benchtime
    budget_s = cfg["budget"] if args.budget is None else (None if args.budget <= 0 else args.budget)
    max_workloads = cfg["max_workloads"] if args.max_workloads is None else args.max_workloads
    if create_out_dir:
        check(
            out_dir and cfg["min_rounds"] <= rounds <= cfg["max_rounds"],
            f"run ({mode}) needs --output and {cfg['min_rounds']}–{cfg['max_rounds']} paired samples",
        )
        if from_screen:
            _apply_from_screen(entries, from_screen)
        out_dir.mkdir(parents=True, exist_ok=False)
    else:
        check(
            cfg["min_rounds"] <= rounds <= cfg["max_rounds"],
            f"quick-verify needs {cfg['min_rounds']}–{cfg['max_rounds']} paired samples",
        )
    if getattr(args, "retune_of", None):
        # 来历先核对：上一轮对不上就不开始测量。
        retune_lineage(args.retune_of, entries)
    gocache_dir = args.gocache or _infer_gocache(out_dir)
    work_dir = getattr(args, "work_dir", None) or _infer_work_dir(out_dir)
    preflight = getattr(args, "preflight", None)
    cache_doc = read(args.test_cache) if (args.test_cache and args.test_cache.exists()) else {}
    results = []
    output = out_dir / "results.json"
    compiled_cache = {}
    spec_hash = sha(spec_path)
    with _env_scope(work_dir, preflight), tempfile.TemporaryDirectory(prefix="abba-bins-", dir=out_dir) as bin_tmp:
        for i, e in enumerate(entries):
            results.append(
                verify(
                    args.go, e, out_dir / f"entry-{i}", rounds,
                    adaptive=adaptive, budget_s=budget_s, test_cache=cache_doc,
                    benchtime=benchtime, gomaxprocs=args.gomaxprocs,
                    screen_mode=(mode == "screen"), max_workloads=max_workloads,
                    perf_stat=args.perf_stat, compiled_cache=compiled_cache,
                    bin_dir=bin_tmp, gocache=gocache_dir,
                )
            )
            document = {
                "schema_version": 1,
                "spec_sha256": spec_hash,
                "mode": mode,
                "rounds": rounds,
                "benchtime": benchtime,
                "entries": results,
            }
            if getattr(args, "retune_of", None):
                document["retune_of"] = retune_lineage(args.retune_of, entries)
            atomic_write_json(output, document)
    if args.test_cache and cache_doc is not None:
        args.test_cache.parent.mkdir(parents=True, exist_ok=True)
        args.test_cache.write_text(json.dumps(cache_doc, ensure_ascii=False, indent=1), encoding="utf-8")
    failed = any(
        v["functional"] == "failed" or v["performance"] == "待验证"
        for entry in results
        for v in entry["variants"].values()
    )
    if failed:
        parser.exit(1, f"See functional or performance gaps in {output}\n")
    if print_output:
        print(str(output))
    return 0


def _build_parser():
    """构建算子入口验证脚本的命令行参数解析器。"""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "scaffold", "merge", "feedback", "quick-verify"])
    p.add_argument("--spec", type=Path, help="Verification spec/results JSON (run/feedback)")
    p.add_argument("--output", type=Path, help="run/quick-verify: new result directory; scaffold: scaffold directory; merge: merged results.json")
    p.add_argument("--go", default="go")
    p.add_argument("--mode", choices=["screen", "final"], default="final", help="screen: 3 rounds/50ms/30s filter; final: 3 rounds/50ms/45s lightweight verification (default)")
    p.add_argument("--from-screen", type=Path, default=None, help="run --mode final: read screen results.json and promote only winning candidate(s) vs baseline")
    p.add_argument("--gocache", type=Path, default=None, help="Shared GOCACHE directory reused across all candidate trees")
    p.add_argument("--work-dir", type=Path, default=None, help="Migration work dir for unified Go proxy/cache environment (inferred from --output when omitted)")
    p.add_argument("--preflight", type=Path, default=None, help="Optional preflight.json for Go module proxy/cache environment")
    p.add_argument("--rounds", type=int, default=None)
    p.add_argument("--benchtime", default=None, help="Override go test -benchtime (e.g. 150ms, 300ms)")
    p.add_argument("--rounds-adaptive", action="store_true", help="Stop benchmarks early on decisive geomean win or decisive regression after probe rounds")
    p.add_argument("--budget", type=float, default=None, metavar="SECONDS", help="Wall-clock budget for benchmark sampling (pass 0 to disable)")
    p.add_argument("--gomaxprocs", type=int, default=None, help="Pin GOMAXPROCS during benchmark measurement (e.g. 1)")
    p.add_argument("--max-workloads", type=int, default=None, help="Cap expanded benchmark count via stratified sampling (default: 6; 0 disables)")
    p.add_argument("--perf-stat", action="store_true", help="Collect optional single-pass perf stat PMU counters on baseline vs winner")
    p.add_argument("--test-cache", type=Path, default=None, help="Read/write functional test conclusions per entry; passed tests are recorded for reuse")
    p.add_argument("--tree", type=Path, help="Worker tree to copy candidate trees from (scaffold)")
    p.add_argument("--candidate", action="append", default=[], metavar="PKG:SYMBOL:ID:TIER:FILES", help="scaffold: <pkg>:<symbol>:<id>:<tier>:<file>[,<file>...], tier is scalar|neon|sve (repeatable)")
    p.add_argument("--baseline-id", default=BASELINE_ID, help="scaffold: baseline row id (default go-base)")
    p.add_argument("--tests", nargs="*", default=None, help="scaffold: named Go tests to use instead of discovery")
    p.add_argument("--benchmarks", nargs="*", default=None, help="scaffold: named Go benchmarks to use instead of discovery")
    p.add_argument("--entry-tests", action="append", default=[], metavar="PKG:SYMBOL=NAMES", help="scaffold/quick-verify: per-entry Go tests (comma separated), overrides --tests for that entry (repeatable)")
    p.add_argument("--entry-benchmarks", action="append", default=[], metavar="PKG:SYMBOL=NAMES", help="scaffold/quick-verify: per-entry Go benchmarks (comma separated), overrides --benchmarks for that entry (repeatable)")
    p.add_argument("--long-input", action="append", default=[], metavar="PKG:SYMBOL=BASIS",
                   help=f"scaffold/quick-verify: this entry only processes bulk data, so workloads below {SHORT_INPUT_BYTES} bytes are disclosed instead of judged; "
                        "state why (repeatable)")
    p.add_argument("--baseline-tags", default="", help="scaffold/quick-verify: build tags for the baseline row (e.g. noasmtest); keeps the candidate files in the baseline tree instead of stripping them")
    p.add_argument("--no-perf", action="store_true", help="scaffold: functional-only verification (candidates get perf=false)")
    p.add_argument("--input", action="append", default=[], type=Path, help="merge: results.json to merge (repeatable)")
    p.add_argument("--retune-of", type=Path, default=None,
                   help="run/quick-verify: results.json of the round before this retune; recorded for the gate to verify")
    p.add_argument("--entry", help="feedback: only this entry (package_dir/entry or entry name)")
    return p


def retune_lineage(path, entries):
    """核对上一轮回执：同为 final、含本轮每个入口，返回写入 `results.json` 的来历记录。"""
    if not path:
        return None
    previous = read(Path(path))
    check(previous.get("mode") == "final" and isinstance(previous.get("entries"), list),
          f"--retune-of must point at a final results.json: {path}")
    known = {(str(e.get("package_dir") or ""), str(e.get("entry") or "")) for e in previous["entries"] if isinstance(e, dict)}
    missing = [f"{e['package_dir']}/{e['entry']}" for e in entries if (e["package_dir"], e["entry"]) not in known]
    check(not missing, f"--retune-of {path} has no previous round for: {', '.join(missing)}")
    return {"receipt": str(Path(path).resolve()), "sha256": sha(Path(path))}


def main():
    """命令行入口：分发到 `quick-verify` / `scaffold` / `merge` / `feedback` / `run` 子命令。"""
    p = _build_parser()
    a = p.parse_args()
    try:
        if a.action == "quick-verify":
            check(a.tree and a.candidate and a.output, "quick-verify requires --tree, --output and at least one --candidate")
            check(not a.spec, "quick-verify does not take --spec")
            out_dir = a.output.resolve()
            check(not out_dir.exists() or not any(out_dir.iterdir()), f"Output directory already exists and is not empty: {out_dir}")
            sc_dir = out_dir / "_scaffold"
            scaffold(
                a.tree, sc_dir, a.candidate, baseline_id=a.baseline_id, go=a.go,
                tests=a.tests, benchmarks=a.benchmarks, perf=not a.no_perf,
                entry_tests=a.entry_tests, entry_benchmarks=a.entry_benchmarks, baseline_tags=a.baseline_tags, long_input=a.long_input,
            )
            spec_path = sc_dir / SPEC_NAME
            entries = prepare(sc_dir, read(spec_path))
            return _run_verify_batch(a, p, entries, spec_path, out_dir, "final", adaptive=True, print_output=True)
        if a.action == "scaffold":
            check(a.tree and a.candidate and a.output, "scaffold requires --tree, --output and at least one --candidate")
            check(not a.spec, "scaffold does not take --spec")
            summary = scaffold(
                a.tree, a.output, a.candidate, baseline_id=a.baseline_id, go=a.go,
                tests=a.tests, benchmarks=a.benchmarks, perf=not a.no_perf,
                entry_tests=a.entry_tests, entry_benchmarks=a.entry_benchmarks, baseline_tags=a.baseline_tags, long_input=a.long_input,
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
            return 0
        if a.action == "merge":
            check(a.input and a.output, "merge requires --input (repeatable) and --output <results.json>")
            merge_results(a.input, a.output)
            print(str(a.output))
            return 0
        if a.action == "feedback":
            check(a.spec is not None, "feedback requires --spec <results.json>")
            sys.stdout.write(feedback_text(read(a.spec), a.entry))
            return 0
        check(a.spec is not None, "--spec is required for run")
        spec_path = a.spec
        entries = prepare(spec_path.resolve().parent, read(spec_path))
        return _run_verify_batch(
            a, p, entries, spec_path, a.output, a.mode, adaptive=a.rounds_adaptive,
            from_screen=a.from_screen, create_out_dir=True, print_output=False,
        )
    except (ValueError, OSError, TypeError, KeyError) as exc:
        p.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
