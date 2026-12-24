#!/usr/bin/env python3
"""用对拍结果认定库内核：把签名接得上的内核逐个与 Go 参考比对，通过且最快的一个写成入口的 C 实现。

`shapes` 只列每个入口接得上的内核，不编译，任何平台可用。`run` 须在 ARM64 目标机执行：经 `go test -overlay`
导出 Go 参考在差分矩阵上的结果，把候选内核编译成共享库逐例比对，再给通过的档位计时。采用的内核写到
`build/csrc/<包>/<入口>.c`，回执写到 `build/adopt/<包>__<入口>/adopt.json`，`--plan` 同时更新实现计划。

对拍只说明在这组用例上一致，采用后仍须走计划校验、`go_oracle.py verify`、包门禁与 ABBA。

用法：
  python3 -B plan9_adopt.py shapes --briefs matching/<tag>/migration-briefs.json
  python3 -B plan9_adopt.py run --work-dir "$WORK_DIR" --briefs matching/<tag>/migration-briefs.json \\
      --tree "$SOURCE_ROOT" --go "$PROJECT_GO" --clang <clang> [--march <march>] [--plan build/csrc/<包>/plan.json] \\
      [--entry <入口>]... [--reference <Go 函数>] [--reference-tags <标签>]...

退出码：0 已处理（结论见输出），1 输入或环境错误。
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import math
import mmap
import os
from pathlib import Path
import pickle
import platform
import signal
import statistics
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import plan9_views  # noqa: E402
from asset_registry import CROSS_BUILD, default_assets_dir, load_registry, tier_role  # noqa: E402
from plan9_binding import registry_digest  # noqa: E402
from script_common import atomic_write_json, hash_file_sha256, now_iso, slugify  # noqa: E402

ADOPT_SCHEMA = 1
OUT_DIR = "build/adopt"
DEFAULT_MARCH = "armv8-a+simd"
# 与多数用例结果不同的用例至少要有这么多，否则一致说明不了问题。
MIN_VARIED_CASES = 8
MAX_FAILURES = 10
TIMING_LENGTHS = (16, 64, 257, 1000)
TIMING_TARGET_NS = 300_000
TIMING_REPEATS = 7
CASE_SECONDS = 20
READ_ONLY = ("read-only", "no-memory-writes", "none")
# 部分重叠时逐块处理与逐元素处理的结果不同，属于调用契约；同址覆盖仍须一致。
PARTIAL_OVERLAPS = ("forward", "backward")
IN_PLACE = "overlap-same"  # 两个切片同址的用例名前缀
SIMILAR_SHOWN = 8  # 没有获准参考时最多列出几个同签名函数
# 缓冲区约束 -> 哪类缓冲区与参考不同，以及正式差分里对应的选项
ALIAS_RULES = {"exact-or-disjoint": ("partly overlapping", "--no-partial-overlap"), "disjoint": ("overlapping or identical", "--no-overlap")}
EVIDENCE = "<file:line>"
STATUSES = ("adopted", "no-match", "inconclusive", "no-reference", "skipped")


# ---------------------------------------------------------------- 召回

def kernel_catalogue(registry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """可参与试跑的内核：签名能展开成数值形状，每个档位登记了函数符号。"""
    listed = []
    for name, meta in sorted(registry["optimizations"]["kernels"].items()):
        try:
            shape = plan9_views.shape_of(meta["go_sig"])
        except plan9_views.Unsupported:
            continue
        contract = (registry["operators"].get(meta.get("operator_id") or name) or {})
        shape["constants"] = {key: plan9_views.constant_values(rule) for key, rule in (meta.get("constants") or {}).items()}
        semantics = contract.get("semantic_contract") or {}
        shape["shares"] = int(semantics.get("alias") != "disjoint")
        shape["writes"] = bool(semantics.get("effects")) and semantics["effects"] not in READ_ONLY
        tiers = {tier: info for tier, info in meta["tiers"].items() if info.get("symbol")}
        if tiers:
            listed.append({
                "id": name, "shape": shape, "tiers": tiers, "default": meta["default_tier"], "meta": meta,
                "read_only": semantics.get("effects") in READ_ONLY,
                "tier_role": tier_role(contract),
            })
    return listed


def skip_reason(row: Dict[str, Any]) -> Optional[str]:
    """不试跑的入口：不在范围、已有直出内核、调用其他函数或写 GC 指针。"""
    if row.get("scope_status", "in-scope") != "in-scope":
        return f"scope status is {row.get('scope_status')}"
    if row.get("skipped"):
        return row.get("skip_reason") or "skipped by the matcher"
    if row.get("channel") == "A":
        return "a library kernel is already selected"
    if (row.get("fingerprints") or {}).get("has_calls") or row.get("unknown_calls"):
        return "the function calls other functions"
    if row.get("gc_pointer_writes"):
        return "the function writes Go pointers"
    return None


def trial_summary(row: Dict[str, Any], kernels: Sequence[Dict[str, Any]], views: Dict[str, Any]) -> Dict[str, Any]:
    """摘要里的试跑提示：参数接得上的内核名单，或不试跑的原因。"""
    found = recall(row, kernels, views)
    return {"kernels": [item["kernel"]["id"] for item in found["kernels"]], "skipped": found.get("skipped", "")}


def recall(row: Dict[str, Any], kernels: Sequence[Dict[str, Any]], views: Dict[str, Any]) -> Dict[str, Any]:
    """列出入口接得上的内核与参数绑定；只看签名，名称与指令特征不参与取舍。"""
    host = row.get("go_host") or {}
    found: Dict[str, Any] = {"entry": str(host.get("name") or row["symbol"]).lstrip("·"), "function_id": row["function_id"], "kernels": []}
    reason = skip_reason(row)
    if reason is None and not host.get("signature"):
        reason = "no Go declaration"
    if reason is None:
        try:
            found["shape"] = plan9_views.shape_of(host["signature"], host.get("numeric_types"))
        except plan9_views.Unsupported as exc:
            reason = f"unsupported signature: {exc}"
    if reason is not None:
        return {**found, "skipped": reason}
    for kernel in kernels:
        mode = kernel["tiers"].get(kernel["default"], {}).get("slice_mode", "ptr-len")
        options = plan9_views.bindings(found["shape"], kernel["shape"], views, mode)
        if options:
            found["kernels"].append({"kernel": kernel, "bindings": options, "slice_mode": mode})
    return found


# ---------------------------------------------------------------- 参考与期望

def reference_for(row: Dict[str, Any], entry: str, args: argparse.Namespace) -> Tuple[Optional[Dict[str, Any]], str]:
    """定位可调用的 Go 参考：命令行优先，其次是通过准入的同族参考或跨构建同名实现。"""
    tags = list(args.reference_tags or [])
    chosen = {name: function for name, _, function in (item.rpartition("=") for item in args.reference or [])}
    if entry in chosen or "" in chosen:
        return {"name": chosen.get(entry) or chosen[""], "tags": tags, "origin": "command line"}, ""
    record = row.get("oracle_consistency") or {}
    if record.get("admission") != "admitted":
        similar = ", ".join(((row.get("go_host") or {}).get("same_signature") or [])[:SIMILAR_SHOWN])
        return None, "no admitted Go reference; " + (
            f"Go functions with the same signature in this package: {similar}. Pass --reference {entry}=<function> if one computes the same thing"
            if similar else "verify a scalar C first, then pass --tree <project root> --reference <entry>")
    reference = record.get("reference") or {}
    if reference.get("receiver"):
        return None, f"the reference {reference.get('function')} is a method; pass --reference with a plain function"
    name = entry if record.get("kind") == CROSS_BUILD else reference.get("function")
    if not name:
        return None, "the admitted reference names no function"
    if not tags and "GOARCH=arm64" not in (reference.get("conditions") or ["GOARCH=arm64"]):
        tags = [text.split(" ", 1)[1] for text in reference["conditions"] if text.startswith("tags ")][:1]
    return {"name": name, "tags": tags, "origin": record.get("kind"), "ref": reference.get("ref")}, ""


def export_expected(row: Dict[str, Any], entry: str, reference: Dict[str, Any], out_dir: Path, args: argparse.Namespace,
                    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]:
    """运行 Go 参考导出每例的输入与期望，返回（矩阵，黄金数据，失败原因）。"""
    import go_diff_matrix
    import go_oracle

    host = row["go_host"]
    signature = plan9_views.as_function(host["signature"]).replace("func", f"func {entry}", 1) if "func(" in host["signature"] else host["signature"]
    try:
        matrix = go_diff_matrix.build_matrix(
            signature, row.get("optimization"), row.get("oracle_consistency"), max_length=args.max_length, selection=True, seed=args.seed,
            aliases=host.get("numeric_types"),
        )
    except ValueError as exc:
        return None, None, str(exc)
    if matrix["comparison"] == "round-trip":
        return matrix, None, "the reference is only comparable through a round-trip invariant"
    package = Path(row["file"]).parent.as_posix()
    spec = {"work_dir": args.work_dir, "tree": args.tree, "package": package, "go": args.go, "timeout": args.timeout}
    context = go_oracle._Context(spec, matrix, entry, go_oracle.test_name_for(entry), out_dir, slugify(entry, "entry"), None, None,
                                 preflight_path=args.preflight)
    step, golden_path, _ = go_oracle.export_golden(
        context, Path(args.tree).resolve(), reference["tags"], reference={"name": reference["name"]}, hide_tests=True)
    golden = go_oracle._read_json(golden_path)
    if not golden or not golden.get("complete"):
        return matrix, None, "the reference did not run: " + (step.get("output_tail") or "")[-600:].strip()
    return matrix, golden, ""


def load_cases(matrix: Dict[str, Any], golden: Dict[str, Any], shape: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把黄金数据整理成可直接装入内存的用例；契约之外和参考自身异常的用例去掉。"""
    recorded = {item["name"]: item for item in golden["cases"]}
    cases = []
    for case in matrix["cases"]:
        record = recorded.get(case["name"])
        advisory = case["kind"] == "boundary" or case["overlap"] in PARTIAL_OVERLAPS
        if record is None or record.get("panicked") or not (case["in_contract"] or advisory):
            continue
        inputs = [bytes.fromhex(part["hex"]) for part in record["inputs"]]
        expected = {part["name"]: part for part in record["expected"]}
        pair = matrix["alias_pairs"][case["pair"]] if case["overlap"] != "none" else None
        memory, words = [], []
        for index, param in enumerate(shape["params"]):
            if param["kind"] == "scalar":
                words.append(("word", int.from_bytes(inputs[index].ljust(8, b"\0"), "little")))
                continue
            size, offset, home = param["bits"] // 8 * param["lanes"], 0, index
            count = param["array"] or 1
            if param["kind"] in ("slice", "string"):
                count = case["length"] + (case["shift"] if case["uneven"] == index else 0)
                if pair and index in (pair["written"], pair["other"]):
                    home = min(pair["written"], pair["other"])
                    shifted = {"forward": pair["written"], "backward": pair["other"]}.get(case["overlap"])
                    offset = case["shift"] * size if shifted == index else 0
            if home == index:
                part = expected.get(f"out.p{index}") or {"hex": record["inputs"][index]["hex"]}
                memory.append({"home": index, "before": inputs[index], "after": bytes.fromhex(part["hex"]),
                               "data": len(inputs[index]) if pair and index in (pair["written"], pair["other"]) else count * size,
                               "float": part.get("float_bits", 0)})
            words.append(("address", home, offset))
            if param["kind"] in ("slice", "string"):
                words.append(("word", count))
        results, position = [], 0
        for index, item in enumerate(shape["results"]):
            part = expected[f"out.r{index}"]
            position = (position + item["bits"] // 8 - 1) // (item["bits"] // 8) * (item["bits"] // 8)
            results.append((position, bytes.fromhex(part["hex"]), part.get("float_bits", 0)))
            position += item["bits"] // 8
        cases.append({
            "name": case["name"], "kind": case["kind"], "advisory": advisory, "length": case["length"], "residue": case["residue"],
            "plant": case["plant"], "words": words, "memory": memory, "shared": pair is not None,
            "results": results,
        })
    return cases


def written_parameters(cases: Iterable[Dict[str, Any]]) -> List[int]:
    return sorted({item["home"] for case in cases for item in case["memory"] if item["before"] != item["after"]})


def variation(cases: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """期望值的变化程度：不同结果的个数，以及与最常见结果不同的用例数。"""
    effects = Counter(
        (tuple(case["results"]), tuple(item["after"] if item["before"] != item["after"] else b"" for item in case["memory"])) for case in cases)
    common = effects.most_common(1)[0][1] if effects else 0
    return {"distinct": len(effects), "varied": len(cases) - common}


# ---------------------------------------------------------------- 编译

def _harness(shape: Dict[str, Any], index: int, entry_name: str) -> str:
    """统一调用口：参数从 64 位字数组取，结果写回缓冲区；另给一个循环调用的计时口。"""
    loads = [f"({ctype})a[{slot}]" if ctype.endswith("*") else f"*(const {ctype} *)&a[{slot}]"
             for slot, (ctype, _) in enumerate(plan9_views.entry_parameters(shape))]
    call = f"{entry_name}({', '.join(loads)})"
    result = plan9_views.result_type(shape)
    store = f"{result} value = {call}; *({result} *)r = value;" if shape["results"] else f"(void)r; {call};"
    return (f"__attribute__((visibility(\"default\"))) void kp_call_{index}(const uint64_t *a, void *r) {{ {store} }}\n"
            f"__attribute__((visibility(\"default\"))) void kp_loop_{index}(const uint64_t *a, void *r, uint64_t n)\n"
            f"{{ for (uint64_t i = 0; i < n; i++) {{ {store} __asm__ volatile(\"\" ::: \"memory\"); }} }}\n")


def tier_includes(base: Path, kernel: Dict[str, Any], tier: str) -> List[Path]:
    """内核档位的头文件目录：内核自己的目录加登记的原语头所在目录。"""
    import c2plan9

    folder = base / "optimizations" / "kernels" / kernel["id"]
    folders = [folder, base / "atoms" / "primitives"]
    folders += [header.parent for header in c2plan9.kernel_headers(base, kernel["meta"], kernel["tiers"][tier])]
    return list(dict.fromkeys(folders))


def implementation(base: Path, shape: Dict[str, Any], kernel: Dict[str, Any], tier: str, choice: Dict[str, Any], name: str,
                   segment: bool = False) -> str:
    """交付用的 C：内核原文加一个按入口签名书写的适配函数；循环段的适配函数强制内联，供入口的 C 包含后调用。"""
    info = kernel["tiers"][tier]
    source = base / "optimizations" / "kernels" / kernel["id"] / info["src"]
    prefix = "static inline __attribute__((always_inline)) " if segment else ""
    return plan9_views.adapter_source(source.read_text(encoding="utf-8"), f"kernel {kernel['id']} tier {tier}",
                                      [prefix + plan9_views.adapter_function(shape, name, info["symbol"], choice["arguments"])],
                                      plan9_views.result_declaration(shape))


class Builder:
    """编译内核与适配层。内核目标文件按资产摘要缓存，同一工作目录里的入口共用。"""

    def __init__(self, base: Path, cache: Path, clang: str):
        self.base, self.cache, self.clang = base, cache, clang
        cache.mkdir(parents=True, exist_ok=True)

    def _run(self, arguments: List[str], output: Path) -> str:
        """先写临时文件再改名，并发编译同一目标时不会读到半成品；返回错误文本，成功时为空。"""
        partial = output.with_name(f"{output.name}.{os.getpid()}.{threading.get_ident()}")
        done = subprocess.run([*arguments, "-w", "-o", str(partial)], capture_output=True, text=True, timeout=300)
        if done.returncode:
            partial.unlink(missing_ok=True)
            return done.stderr[-400:] or f"clang exited with {done.returncode}"
        partial.replace(output)
        return ""

    def _flags(self, info: Dict[str, Any], includes: Iterable[Path]) -> List[str]:
        import c2plan9

        variant = {"no_vectorize": info.get("no_vectorize"),
                   "cflags": ["-ffp-model=strict", "-ffp-contract=off"] if info.get("strict_fp") else []}
        command = c2plan9._build_clang_base_cmd(self.clang, info["march"], "O3", c2plan9._variant_cflags([], variant))
        return [*command, "-fPIC", *(f"-I{folder}" for folder in includes)]

    def kernel(self, kernel: Dict[str, Any], tier: str) -> Tuple[Optional[Path], str]:
        """编译一个内核档位，编译参数与 c2plan9 一致。"""
        info = kernel["tiers"][tier]
        output = self.cache / f"{kernel['id']}.{tier}.o"
        if not output.is_file():
            source = self.base / "optimizations" / "kernels" / kernel["id"] / info["src"]
            error = self._run([*self._flags(info, tier_includes(self.base, kernel, tier)), "-c", str(source)], output)
            if error:
                return None, error
        return output, ""

    def adapters(self, shape: Dict[str, Any], calls: Sequence[Dict[str, Any]], objects: Dict[Tuple[str, str], Path], output: Path) -> Path:
        """把一批（内核，档位，绑定）的适配函数编译成一个共享库。"""
        prototypes, functions = {}, []
        declared = {plan9_views.result_declaration(item) for item in (shape, *(call["kernel"]["shape"] for call in calls))}
        for index, call in enumerate(calls):
            symbol = call["kernel"]["tiers"][call["tier"]]["symbol"]
            prototypes[symbol] = plan9_views.kernel_prototype(call["kernel"]["shape"], symbol, call["slice_mode"])
            functions.append("static " + plan9_views.adapter_function(shape, f"kp_entry_{index}", symbol, call["binding"]["arguments"])
                             + _harness(shape, index, f"kp_entry_{index}"))
        source = output.with_suffix(".c")
        source.write_text("#include <stdint.h>\n" + "".join(sorted(declared)) + "".join(prototypes.values()) + "\n".join(functions), encoding="utf-8")
        linked = sorted({str(objects[call["kernel"]["id"], call["tier"]]) for call in calls})
        error = self._run([*self._flags({"march": "armv8-a"}, ()), "-shared", str(source), *linked], output)
        if error:
            raise RuntimeError(f"cannot build the adapters {source}: {error}")
        return output

    def delivered(self, shape: Dict[str, Any], kernel: Dict[str, Any], tier: str, c_file: Path, c_func: str, output: Path) -> Path:
        """把交付用的 C 原样编译成共享库，供最后一遍复核。"""
        source = output.with_suffix(".c")
        source.write_text(f'#include "{c_file}"\n' + _harness(shape, 0, c_func), encoding="utf-8")
        error = self._run([*self._flags(kernel["tiers"][tier], tier_includes(self.base, kernel, tier)), "-shared", str(source)], output)
        if error:
            raise RuntimeError(f"cannot build {c_file}: {error}")
        return output


# ---------------------------------------------------------------- 试跑（子进程）

class _Arena:
    """两端各有一页不可访问的缓冲区，越界读写会立即触发异常。"""

    def __init__(self, size: int):
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
        libc.mprotect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        page = mmap.PAGESIZE
        body = (size + 256 + page - 1) // page * page
        base = libc.mmap(None, body + 2 * page, mmap.PROT_READ | mmap.PROT_WRITE, mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS, -1, 0)
        if base in (None, ctypes.c_void_p(-1).value) or libc.mprotect(base, page, 0) or libc.mprotect(base + page + body, page, 0):
            raise OSError(ctypes.get_errno(), "cannot map a guarded buffer")
        self.low, self.high = base + page, base + page + body


def _float_distance(left: bytes, right: bytes, bits: int) -> float:
    """两个浮点映像的最大 ULP 距离；非数与非数视为相同，其余特殊值不同即无穷大。"""
    code, size, sign = ("<%df", 4, 1 << 31) if bits == 32 else ("<%dd", 8, 1 << 63)
    count = len(left) // size
    worst = 0
    for a, b, x, y in zip(struct.unpack(code % count, left), struct.unpack(code % count, right),
                          struct.unpack(f"<{count}{'I' if size == 4 else 'Q'}", left), struct.unpack(f"<{count}{'I' if size == 4 else 'Q'}", right)):
        if a == b or (a != a and b != b):
            continue
        if not (math.isfinite(a) and math.isfinite(b)):
            return math.inf
        worst = max(worst, abs((-(x ^ sign) if x & sign else x) - (-(y ^ sign) if y & sign else y)))
    return worst


def _same(actual: bytes, expected: bytes, bits: int, tolerance: int) -> bool:
    return actual == expected or bool(bits and tolerance and _float_distance(actual, expected, bits) <= tolerance)


def _place(case: Dict[str, Any], arenas: Dict[int, _Arena], where: str) -> Tuple[Any, List[Tuple[int, bytes, int]]]:
    """按放置方式装入一例，返回参数字数组与须核对的（地址，期望，浮点位宽）。"""
    address, checks = {}, []
    for item in case["memory"]:
        arena = arenas[item["home"]]
        before, after = item["before"], item["after"]
        if where == "high":
            before, after = before[: item["data"]], after[: item["data"]]
            target = arena.high - len(before)
        else:
            target = arena.low + (64 + case["residue"] if where == "inside" else 0)
        ctypes.memmove(target, before, len(before))
        address[item["home"]] = target
        checks.append((target, after, item["float"]))
    words = (ctypes.c_uint64 * max(len(case["words"]), 1))()
    for slot, word in enumerate(case["words"]):
        words[slot] = word[1] & 0xFFFFFFFFFFFFFFFF if word[0] == "word" else address[word[1]] + word[2]
    return words, checks


def _evaluate(library: Any, index: int, job: Dict[str, Any], arenas: Dict[int, _Arena]) -> Dict[str, Any]:
    call = getattr(library, f"kp_call_{index}")
    result = ctypes.create_string_buffer(16)
    passed, failures, notes = 0, [], []
    for case in job["cases"]:
        places = ("inside",) if case["shared"] or case["kind"] == "misaligned" else (
            ("high", "low") if case["kind"] in ("length", "planted") else ("high",))
        problem = ""
        for where in places:
            words, checks = _place(case, arenas, where)
            call(words, result)
            wrong = [(result.raw[at:at + len(want)], want) for at, want, bits in case["results"]
                     if not _same(result.raw[at:at + len(want)], want, bits, job["tolerance"])]
            if wrong:
                problem = f"result {wrong[0][0].hex()} instead of {wrong[0][1].hex()}"
            elif any(not _same(ctypes.string_at(target, len(after)), after, bits, job["tolerance"]) for target, after, bits in checks):
                problem = "memory differs"
            if problem:
                break
        if problem and (case["advisory"] or index in job["separate"] and case["name"].startswith(IN_PLACE)):
            notes.append(case["name"])
        elif problem:
            failures.append({"case": case["name"], "detail": problem})
            if len(failures) >= MAX_FAILURES:
                break
        else:
            passed += 1
    timing = {}
    if job.get("timing") and not failures:
        loop = getattr(library, f"kp_loop_{index}")
        for case in job["cases"]:
            if case["name"] not in job["timing"]:
                continue
            words, _ = _place(case, arenas, "inside")
            count = ctypes.c_uint64(1)
            while True:
                started = time.perf_counter_ns()
                loop(words, result, count)
                spent = time.perf_counter_ns() - started
                if spent >= TIMING_TARGET_NS or count.value > 1 << 30:
                    break
                count = ctypes.c_uint64(max(count.value * 2, int(count.value * TIMING_TARGET_NS / max(spent, 1))))
            samples = []
            for _ in range(TIMING_REPEATS):
                started = time.perf_counter_ns()
                loop(words, result, count)
                samples.append((time.perf_counter_ns() - started) / count.value)
            timing[case["name"]] = round(statistics.median(samples), 2)
    return {"passed": passed, "total": len(job["cases"]), "failures": failures, "boundary_differences": [name for name in notes if not name.startswith("overlap-")],
            "overlap_differences": [name for name in notes if name.startswith("overlap-")], "timing_ns": timing}


def cmd_worker(args: argparse.Namespace) -> int:
    """逐个绑定派生子进程试跑，子进程异常退出只算这个绑定失败。"""
    with open(args.job, "rb") as stream:
        job = pickle.load(stream)
    job["separate"] = set(args.separate)
    library = ctypes.CDLL(str(args.library))
    sizes: Dict[int, int] = {}
    for case in job["cases"]:
        for item in case["memory"]:
            sizes[item["home"]] = max(sizes.get(item["home"], 0), len(item["before"]))
    def start(index: int) -> Tuple[int, int]:
        reader, writer = os.pipe()
        child = os.fork()
        if child:
            os.close(writer)
            return child, reader
        os.close(reader)
        signal.alarm(CASE_SECONDS)
        arenas = {home: _Arena(size) for home, size in sizes.items()}
        outcome = json.dumps(_evaluate(library, index, job, arenas)).encode()
        with os.fdopen(writer, "wb") as stream:
            stream.write(outcome)
        os._exit(0)

    def finish(child: int, reader: int) -> Dict[str, Any]:
        with os.fdopen(reader, "rb") as stream:
            data = stream.read()
        _, status = os.waitpid(child, 0)
        if data:
            return json.loads(data)
        name = signal.Signals(os.WTERMSIG(status)).name if os.WIFSIGNALED(status) else f"exit {os.waitstatus_to_exitcode(status)}"
        return {"passed": 0, "total": len(job["cases"]), "failures": [{"case": "process", "detail": name}], "timing_ns": {}}

    outcomes, running = [], []
    for index in range(args.count):
        if len(running) == args.jobs:
            outcomes.append(finish(*running.pop(0)))
        running.append(start(index))
    outcomes += [finish(*item) for item in running]
    print(json.dumps(outcomes))
    return 0


def _try(library: Path, job: Path, kernels: Sequence[Dict[str, Any]], in_place: bool, jobs: int = 1) -> List[Dict[str, Any]]:
    """试跑一个动态库；`kernels` 与库里的入口逐个对应，契约要求缓冲区互不重叠的内核，
    同址差别只提示；`in_place` 表示调用方会传入同一缓冲区，同址差别一律算失败。"""
    count, separate = len(kernels), [str(index) for index, kernel in enumerate(kernels) if not in_place and not kernel["shape"]["shares"]]
    done = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "worker", "--library", str(library), "--job", str(job),
                           "--count", str(count), "--jobs", str(jobs), *(["--separate", *separate] if separate else [])],
                          capture_output=True, text=True, timeout=CASE_SECONDS * count + 120)
    if done.returncode:
        raise RuntimeError(f"trial worker failed for {library.name}: {done.stderr[-400:]}")
    return json.loads(done.stdout)


# ---------------------------------------------------------------- 认定

def usable_tiers(kernel: Dict[str, Any], march: str) -> List[str]:
    """目标 `-march` 能编译的档位，默认档位排在最前。"""
    from plan9_plan import tier_fits

    names = [name for name, info in kernel["tiers"].items() if tier_fits(info, march)]
    return sorted(names, key=lambda name: (name != kernel["default"], name == "scalar", name))


def _alias_rule(outcome: Dict[str, Any]) -> str:
    """采用这个内核时调用方须满足的缓冲区约束；空串表示任意重叠都与参考一致。"""
    names = outcome.get("overlap_differences") or []
    return "disjoint" if any(name.startswith(IN_PLACE) for name in names) else "exact-or-disjoint" if names else ""


def _score(timing: Dict[str, float]) -> float:
    """各长度耗时的几何平均，避免只由最长的一档决定。"""
    return math.exp(sum(math.log(max(value, 0.01)) for value in timing.values()) / len(timing)) if timing else math.inf


def _write_job(path: Path, cases: List[Dict[str, Any]], tolerance: int, timing: Sequence[str] = ()) -> Path:
    with path.open("wb") as stream:
        pickle.dump({"cases": cases, "tolerance": tolerance, "timing": list(timing)}, stream)
    return path


def adopt(row: Dict[str, Any], found: Dict[str, Any], builder: Builder, args: argparse.Namespace, pool: ThreadPoolExecutor) -> Dict[str, Any]:
    """处理一个入口：导出期望、逐内核对拍、给通过的档位计时，返回回执。"""
    entry, shape, base = found["entry"], found["shape"], builder.base
    segment = row.get("segment_of")
    package = segment or Path(row["file"]).parent.as_posix()
    stem = f"{slugify(package, 'root')}__{'segment__' if segment else ''}{slugify(entry, 'entry')}"
    out_dir = args.work_dir / OUT_DIR / stem
    out_dir.mkdir(parents=True, exist_ok=True)
    receipt: Dict[str, Any] = {
        "schema_version": ADOPT_SCHEMA, "entry": entry, "package": package, "function_id": row["function_id"],
        "signature": shape["signature"], "march": args.march, "registry_sha256": registry_digest(), "generated_at": now_iso(),
        "recalled": {item["kernel"]["id"]: len(item["bindings"]) for item in found["kernels"]},
        **({"segment": True} if segment else {}),
    }

    def finish(status: str, reason: str = "", **extra: Any) -> Dict[str, Any]:
        receipt.update(status=status, reason=reason, **extra)
        path = out_dir / "adopt.json"
        atomic_write_json(path, receipt)
        return dict(receipt, receipt=str(path.relative_to(args.work_dir)))

    if not found["kernels"]:
        return finish("no-match", "no library kernel accepts these parameters")
    reference, why = reference_for(row, entry, args)
    if reference is None:
        return finish("no-reference", why)
    receipt["reference"] = reference
    matrix, golden, why = export_expected(row, entry, reference, out_dir, args)
    if golden is None:
        return finish("no-reference", why)
    cases = load_cases(matrix, golden, shape)
    # 切片长短不一的用例只在试跑里有，参考在那里 panic 说明它要求等长，不需要向正式差分声明守卫。
    formal = {case["name"] for case in matrix["cases"] if case["in_contract"] and case["kind"] != "uneven"}
    panics = formal.intersection(item["name"] for item in golden["cases"] if item.get("panicked"))
    if panics:
        # 参考在这些输入上 panic，内核没有对照；调用方是否会传入由人或模型核对。
        receipt["reference_panics"] = sorted(panics)
    written, varied = written_parameters(cases), variation([case for case in cases if not case["advisory"]])
    receipt.update(comparison=matrix["comparison"], written_parameters=[shape["params"][index]["name"] for index in written],
                   cases={"total": len(matrix["cases"]), "compared": len(cases), **varied})
    if varied["varied"] < MIN_VARIED_CASES:
        return finish("inconclusive", "the reference returns almost the same result for every case")
    job = _write_job(out_dir / "trial.pickle", cases, int(matrix["ulp_tolerance"]))
    # 随机输入会让查找类提前退出，标记落在末尾之后的用例才走完整个长度，两类都计时。
    timed = [case["name"] for case in cases if case["length"] in TIMING_LENGTHS
             and (case["kind"] == "length" or case["kind"] == "planted" and case["plant"] == case["length"])]
    timed = timed or [case["name"] for case in cases if case["kind"] == "extreme"][:1]
    timing_job = _write_job(out_dir / "timing.pickle", cases, int(matrix["ulp_tolerance"]), timed)

    # 入口会改内存而内核声明只读时，不必编译就能排除。
    calls, failed = [], {}
    for item in found["kernels"]:
        tiers = usable_tiers(item["kernel"], args.march)
        if written and item["kernel"]["read_only"]:
            continue
        if not tiers:
            failed[item["kernel"]["id"]] = f"no tier compiles for {args.march}"
            continue
        calls += [{"kernel": item["kernel"], "tier": tiers[0], "slice_mode": item["slice_mode"], "binding": binding} for binding in item["bindings"]]

    def prepare(wanted: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[Tuple[str, str], Path]]:
        """编译用到的内核档位；编译不了的内核记下原因并去掉。"""
        targets = list({(call["kernel"]["id"], call["tier"]): call for call in wanted}.items())
        built = {}
        for (key, _), (path, error) in zip(targets, pool.map(lambda pair: builder.kernel(pair[1]["kernel"], pair[1]["tier"]), targets)):
            if path is None:
                failed[key[0]] = error
            else:
                built[key] = path
        return [call for call in wanted if (call["kernel"]["id"], call["tier"]) in built], built

    calls, objects = prepare(calls)
    receipt.update(tried=len({call["kernel"]["id"] for call in calls}), bindings=len(calls), not_compiled=failed)
    if not calls:
        return finish("no-match", "no candidate kernel can be tried")
    outcomes = _try(builder.adapters(shape, calls, objects, out_dir / "trial.so"), job, [call["kernel"] for call in calls], args.in_place, args.jobs)
    near = [{"kernel": call["kernel"]["id"], "arguments": call["binding"]["arguments"], "passed": outcome["passed"], "total": outcome["total"],
             "first_failure": outcome["failures"][0]} for call, outcome in zip(calls, outcomes) if outcome["failures"] and outcome["passed"]]
    receipt["closest"] = sorted(near, key=lambda item: -item["passed"])[:5]
    # 同一内核的几组绑定都通过时取代价最低的一组：差别只在契约内看不出来的长度来源。
    best: Dict[str, Dict[str, Any]] = {}
    same: Dict[str, List[Dict[str, int]]] = {}
    for call, outcome in zip(calls, outcomes):
        if not outcome["failures"]:
            best.setdefault(call["kernel"]["id"], call)
            tried = same.setdefault(call["kernel"]["id"], [])
            if call["binding"]["constants"] not in tried:
                tried.append(call["binding"]["constants"])
    if not best:
        return finish("no-match", "every kernel with matching parameters disagrees with the reference")
    finals, objects = prepare([{**call, "tier": tier} for call in best.values() for tier in usable_tiers(call["kernel"], args.march)])
    outcomes = _try(builder.adapters(shape, finals, objects, out_dir / "tiers.so"), timing_job, [call["kernel"] for call in finals], args.in_place)
    results: Dict[str, Dict[str, Any]] = {}
    for call, outcome in zip(finals, outcomes):
        item = results.setdefault(call["kernel"]["id"], {
            "kernel": call["kernel"]["id"], "arguments": call["binding"]["arguments"], "views": call["binding"]["views"],
            "constants": call["binding"]["constants"], "tiers": {}})
        item["tiers"][call["tier"]] = {
            "passed": not outcome["failures"], "timing_ns": outcome["timing_ns"], "boundary_differences": outcome.get("boundary_differences") or [],
            "overlap_differences": outcome.get("overlap_differences") or [],
            **({"first_failure": outcome["failures"][0]} if outcome["failures"] else {})}
    receipt["matched"] = list(results.values())
    # 任何档位都不要求缓冲区分开的内核优先，其余按耗时。
    separate = {call["kernel"]["id"] for call, outcome in zip(finals, outcomes) if _alias_rule(outcome) == "disjoint"}
    options = sorted((finals[index]["kernel"]["id"] in separate, _score(outcome["timing_ns"]), index)
                     for index, outcome in enumerate(outcomes) if not outcome["failures"])
    if not options:
        return finish("no-match", "no tier of the matching kernels passes on this machine")
    chosen, outcome = finals[options[0][-1]], outcomes[options[0][-1]]
    kernel, tier = chosen["kernel"], chosen["tier"]
    info = kernel["tiers"][tier]
    c_func = f"kp_{'segment_' if segment else ''}{slugify(entry, 'entry')}".replace("-", "_").replace(".", "_")
    c_file = args.work_dir / "build" / "csrc" / package / (f"segments/{slugify(entry, 'entry')}.h" if segment else f"{slugify(entry, 'entry')}.c")
    c_file.parent.mkdir(parents=True, exist_ok=True)
    c_file.write_text(implementation(base, shape, kernel, tier, chosen["binding"], c_func, bool(segment)), encoding="utf-8")
    final = _try(builder.delivered(shape, kernel, tier, c_file, c_func, out_dir / "delivered.so"), job, [kernel], args.in_place)[0]
    if final["failures"]:
        return finish("no-match", f"the generated C disagrees with the reference: {final['failures'][0]}")
    return finish("adopted", boundary_differences=outcome["boundary_differences"], overlap_differences=outcome["overlap_differences"],
                  requires=[_alias_rule(outcome)] if outcome["overlap_differences"] else [], selected={
        "asset": kernel["id"], "tier": tier, "march": info["march"], "c_file": str(c_file.relative_to(args.work_dir)), "c_func": c_func,
        "c_sha256": hash_file_sha256(c_file), "arguments": chosen["binding"]["arguments"], "strict_fp": bool(info.get("strict_fp")),
        "no_vectorize": bool(info.get("no_vectorize")), "constants": chosen["binding"]["constants"],
        "ambiguous_constants": same[kernel["id"]] if len(same[kernel["id"]]) > 1 else [],
    })


def entry_signature(receipt: Dict[str, Any]) -> str:
    """带入口名的签名；摘要里的宿主签名可能省略名字。"""
    signature = receipt["signature"]
    return f"func {receipt['entry']}{signature[4:]}" if signature.startswith("func(") else signature


def reference_arguments(row: Dict[str, Any], receipt: Dict[str, Any], tree: Path) -> List[str]:
    """正式差分 `go_oracle.py verify` 里由回执确定的参数：签名、参考与具名类型。"""
    reference = receipt["reference"]
    arguments = ["--package", receipt["package"], "--signature", entry_signature(receipt)]
    if reference["name"] == receipt["entry"]:
        arguments += ["--oracle-mode", "baseline-golden", "--baseline-tree", str(tree)]
        arguments += [text for tag in reference["tags"] for text in ("--baseline-tags", tag)]
    else:
        arguments += ["--oracle-mode", "pure-go", "--reference", reference["name"]]
    for name, layout in ((row.get("go_host") or {}).get("numeric_types") or {}).items():
        arguments += ["--numeric-type", f"{name}={layout}"]
    return arguments


def verify_arguments(row: Dict[str, Any], receipt: Dict[str, Any], tree: Path) -> List[str]:
    """正式差分除目录与工具外的全部参数；调用方证据要逐个核对，留成尖括号占位。"""
    arguments = reference_arguments(row, receipt, tree)
    for rule in receipt["requires"]:
        arguments += [ALIAS_RULES[rule][1], EVIDENCE]
    return arguments + (["--guaranteed", "<guard>", EVIDENCE] if receipt.get("reference_panics") else [])


def target_asm_file(source: str) -> str:
    """源端汇编对应的 ARM64 输出：同目录、同名，架构后缀换成 `_arm64`。"""
    path = Path(source)
    return (path.parent / (path.name.replace("_amd64", "").removesuffix(".s") + "_arm64.s")).as_posix()


def plan_entry(row: Dict[str, Any], receipt: Dict[str, Any]) -> Dict[str, Any]:
    """采用结果对应的计划条目：整个入口由一个 `adopted-kernel` 区域认领。

    回执里需要核对的事项写成空白字段，填上依据后 `plan9_deliver.py` 才继续。
    """
    selected = receipt["selected"]
    entry = {
        "target": {"symbol": receipt["entry"], "asm_file": target_asm_file(row["file"]), "go_sig": entry_signature(receipt), "march": receipt["march"]},
        "sources": [row["function_id"]], "c_file": selected["c_file"], "c_func": selected["c_func"],
        "regions": [{
            "id": "whole", "region": "function", "source": "adopted-kernel", "asset": selected["asset"], "tier": selected["tier"],
            "receipt": receipt["receipt"], "evidence": [item["instruction"] for item in (row.get("observable") or {}).get("exits") or []][:4],
        }],
    }
    if receipt["requires"]:
        # 留空时计划校验不通过：调用方是否传入部分重叠的缓冲区要由人或模型给出位置。
        entry["regions"][0]["caller_evidence"] = ""
    if receipt.get("reference_panics"):
        entry["differential"] = {"guaranteed": [["", ""]]}
    confirm = {name: "" for name, found in (("boundary_differences", receipt["boundary_differences"]),
                                            ("ambiguous_constants", selected["ambiguous_constants"])) if found}
    if confirm:
        entry["confirm"] = confirm
    if selected["strict_fp"]:
        entry["strict_fp"] = True
    return entry


def segment_rows(args: argparse.Namespace) -> List[Dict[str, Any]]:
    """把独立的 Go 段文件放进临时模块，每个 `--signature` 对应其中一个函数，它既是入口也是参考。"""
    import go_diff_matrix

    args.tree = args.work_dir / OUT_DIR / "segments" / slugify(args.package, "root") / args.source.stem
    args.tree.mkdir(parents=True, exist_ok=True)
    version = subprocess.run([args.go, "env", "GOVERSION"], capture_output=True, text=True, timeout=60, check=True).stdout.strip()
    release = ".".join(version.removeprefix("go").split(".")[:2])
    (args.tree / "go.mod").write_text(f"module segments\n\ngo {release}\n", encoding="utf-8")
    (args.tree / "segments.go").write_bytes((args.work_dir / args.source).read_bytes())
    rows = []
    for signature in args.signature:
        name = go_diff_matrix.describe(signature)["entry"]
        rows.append({
            "function_id": f"segment:{args.package}:{name}", "symbol": name, "file": "segments.go", "segment_of": args.package,
            "go_host": {"name": name, "signature": signature}, "oracle_consistency": {"admission": "admitted", "kind": CROSS_BUILD},
        })
    return rows


def plan_region(receipt: Dict[str, Any]) -> Dict[str, Any]:
    """循环段的计划区域模板；`region` 与 `evidence` 由使用它的入口填写。"""
    selected = receipt["selected"]
    return {"id": receipt["entry"], "region": "", "source": "adopted-kernel", "asset": selected["asset"], "tier": selected["tier"],
            "receipt": receipt["receipt"], "evidence": [], **({"caller_evidence": ""} if receipt["requires"] else {})}


def update_plan(path: Path, package: str, briefs: str, entries: List[Dict[str, Any]]) -> None:
    """把采用的入口写进计划：替换同名或来源相同的入口（汇编入口可能已改名），其余入口保留。"""
    tag = Path(briefs).parent.relative_to("matching").as_posix()
    plan = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {
        "schema_version": 2, "package": package, "briefs": briefs, "cpg": f"analysis/{tag}/cpg.json", "entries": []}
    if plan["package"] != package or plan["briefs"] != briefs:
        raise ValueError(f"{path} belongs to another package or analysis: {plan['package']}, {plan['briefs']}")
    names, sources = {entry["target"]["symbol"] for entry in entries}, {source for entry in entries for source in entry["sources"]}
    plan["entries"] = [entry for entry in plan["entries"] if (entry.get("target") or {}).get("symbol") not in names
                       and not sources & set(entry.get("sources") or [])] + entries
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, plan)


# ---------------------------------------------------------------- 命令行

def _rows(args: argparse.Namespace, briefs: Path) -> List[Dict[str, Any]]:
    document = json.loads(briefs.read_text(encoding="utf-8"))
    wanted = {name.lstrip("·") for name in args.entry}
    rows = [row for row in document["briefs"]
            if (not args.package or Path(row["file"]).parent.as_posix() == args.package)
            and (not wanted or str((row.get("go_host") or {}).get("name") or row["symbol"]).lstrip("·") in wanted)]
    if not rows:
        raise ValueError("no function in the briefs matches --package and --entry")
    return rows


def cmd_shapes(args: argparse.Namespace) -> int:
    base = default_assets_dir()
    kernels, views = kernel_catalogue(load_registry(base)), plan9_views.load_views(base)
    listed = []
    for row in _rows(args, args.briefs):
        found = recall(row, kernels, views)
        listed.append({
            "entry": found["entry"], "function_id": found["function_id"], "skipped": found.get("skipped"),
            "kernels": [{"id": item["kernel"]["id"], "bindings": len(item["bindings"]), "cost": item["bindings"][0]["cost"]}
                        for item in sorted(found["kernels"], key=lambda item: (item["bindings"][0]["cost"], item["kernel"]["id"]))],
        })
    print(json.dumps({"kernels": len(kernels), "entries": listed}, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """`run` 与 `segment` 共用：两者只差入口从哪里来、认定后写成整函数条目还是循环段区域。"""
    if platform.machine() != "aarch64":
        raise ValueError(f"{args.command} must be executed on the ARM64 target; use `shapes` elsewhere")
    args.work_dir = args.work_dir.resolve()
    if args.preflight is None:
        args.preflight = args.work_dir / "reports" / "preflight.json"
    base = default_assets_dir()
    kernels, views = kernel_catalogue(load_registry(base)), plan9_views.load_views(base)
    segment = args.command == "segment"
    rows, summary, adopted = segment_rows(args) if segment else _rows(args, args.work_dir / args.briefs), [], []
    builder = Builder(base, args.work_dir / OUT_DIR / "kernels" / registry_digest()[:12], args.clang)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for row in rows:
            started = time.monotonic()
            found = recall(row, kernels, views)
            if found.get("skipped"):
                summary.append({"entry": found["entry"], "status": "skipped", "reason": found["skipped"]})
                continue
            receipt = adopt(row, found, builder, args, pool)
            line = {key: receipt.get(key) for key in ("entry", "status", "reason", "receipt", "cases")}
            line.update(recalled=len(receipt["recalled"]), seconds=round(time.monotonic() - started, 1))
            if receipt["status"] == "adopted":
                line["selected"] = {key: receipt["selected"][key] for key in ("asset", "tier", "c_file")}
                if receipt["boundary_differences"]:
                    line["note"] = ("differs from the Go reference where values reach the limits of their type: "
                                    "compare with the source assembly before accepting " + ", ".join(receipt["boundary_differences"][:4]))
                if receipt.get("reference_panics"):
                    line["not_compared"] = ("the Go reference panics on these inputs: check that no caller passes them, then state the guard with "
                                            "go_oracle.py verify --guaranteed: " + ", ".join(receipt["reference_panics"][:4]))
                if receipt["requires"]:
                    kind, option = ALIAS_RULES[receipt["requires"][0]]
                    line["requires"] = (f"{kind} buffers give another result than the Go reference: fill caller_evidence in the plan "
                                        f"region and pass the same text to go_oracle.py verify {option}")
                if segment:
                    header = Path(receipt["selected"]["c_file"])
                    line.update(include=f"{header.parent.name}/{header.name}", c_func=receipt["selected"]["c_func"], plan_region=plan_region(receipt))
                else:
                    line["verify"] = verify_arguments(row, receipt, args.tree.resolve())
                    line["plan_entry"] = plan_entry(row, receipt)
                    adopted.append((receipt["package"], line["plan_entry"]))
            elif receipt.get("closest"):
                line["closest"] = receipt["closest"][:2]
            summary.append(line)
    if args.plan and adopted:
        packages = {package for package, _ in adopted}
        if len(packages) != 1:
            raise ValueError("--plan holds one package; pass --package")
        update_plan(args.work_dir / args.plan, packages.pop(), args.briefs, [entry for _, entry in adopted])
    counts = Counter(item["status"] for item in summary)
    print(json.dumps({"counts": {status: counts.get(status, 0) for status in STATUSES}, "entries": summary}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    """命令行入口：`shapes` 列出接得上的内核，`run` 在目标机上对拍认定整函数，`segment` 认定一段循环。"""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    shapes = sub.add_parser("shapes", help="list the library kernels each entry can call (no compilation)")
    shapes.add_argument("--briefs", required=True, type=Path)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--work-dir", required=True, type=Path)
    common.add_argument("--go", default="go")
    common.add_argument("--clang", default="clang")
    common.add_argument("--march", default=DEFAULT_MARCH, help=f"target -march; tiers needing more are not selected (default: {DEFAULT_MARCH})")
    common.add_argument("--seed", type=int, default=1, help="input set to draw (default: 1; the formal differential uses 0)")
    common.add_argument("--max-length", type=int, default=1000, help="longest slice in the trial cases (default: 1000)")
    common.add_argument("--timeout", type=int, default=300, help="seconds for running the reference (default: 300)")
    common.add_argument("--in-place", action="store_true",
                     help="callers pass the same buffer for input and output: reject kernels that need separate buffers")
    common.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1))
    run = sub.add_parser("run", parents=[common], help="compare the kernels with the Go reference on the ARM64 target and adopt one")
    segment = sub.add_parser("segment", parents=[common], help="adopt kernels for loops written as standalone Go functions")
    segment.add_argument("--package", required=True, help="project-relative package directory of the entry that uses the loops")
    segment.add_argument("--source", required=True, type=Path, help="Go file with the loop functions (standard library only), relative to the work dir")
    segment.add_argument("--signature", required=True, action="append", help='Go signature of one loop function, "func name(params) result" (repeatable)')
    segment.set_defaults(reference=[], reference_tags=[], plan=None, preflight=None)
    run.add_argument("--briefs", required=True, help="migration-briefs.json, relative to the work dir")
    run.add_argument("--tree", required=True, type=Path, help="tree that holds the Go reference (SOURCE_ROOT; PROJECT_ROOT for a verified scalar)")
    run.add_argument("--reference", action="append", default=[],
                     help="Go function to compare with, <entry>=<function> or one name for every entry (repeatable; default: the admitted reference in the briefs)")
    run.add_argument("--reference-tags", action="append", default=[], help="build tag that selects the reference (repeatable)")
    run.add_argument("--plan", help="plan.json to create or update, relative to the work dir")
    run.add_argument("--preflight", type=Path, help="preflight.json (default: <work-dir>/reports/preflight.json)")
    for command in (shapes, run):
        command.add_argument("--package", help="project-relative package directory")
        command.add_argument("--entry", action="append", default=[], help="entry name (repeatable; default: every function in scope)")
    worker = sub.add_parser("worker")
    worker.add_argument("--library", required=True, type=Path)
    worker.add_argument("--job", required=True, type=Path)
    worker.add_argument("--count", required=True, type=int)
    worker.add_argument("--jobs", type=int, default=1)
    worker.add_argument("--separate", type=int, nargs="*", default=[])
    args = parser.parse_args()
    try:
        return {"shapes": cmd_shapes, "run": cmd_run, "segment": cmd_run, "worker": cmd_worker}[args.command](args)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "message": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
