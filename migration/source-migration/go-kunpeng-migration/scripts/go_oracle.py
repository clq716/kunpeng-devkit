#!/usr/bin/env python3
"""三档预言机调度与有界修复主循环：选对照、跑差分、出回执，失败时收缩出最小反例并按失败类别分流。

三档预言机依次降级（全程目标机原生执行，不依赖任何 x86 模拟器）：
1. `pure-go`：有通过准入、与入口不同名的纯 Go 参考时，在目标机同一进程里对拍候选入口与参考；
2. `baseline-golden`：提供 `--baseline-tree`（如未修改的 `$SOURCE_ROOT` 原生 ARM64/纯 Go 树，借助 `go test -overlay`
   零写入导出）或与候选不同的 `--baseline-tags`（如 `purego`/`noasmtest`）时，在目标机原生导出基线黄金输入输出，
   再对候选树回放比对；导出失败即降到第 3 档；
3. `pkg-tests-only`：只跑仓内既有 `go test` 与不变式核对，结论记为等待人工签收，由状态门禁拦截。

输出允许与原实现不同的入口（压缩、编码一类）用 `--round-trip` 代替上面三档：核实包内测试能用标准库把输出还原成输入，
规则见 `go_round_trip.py`。

每次 `verify` 按差分矩阵生成临时差分驱动 `<入口>_oracle_test.go`，跑完即删除；同一包同时只保留一个驱动。
失败类别三种：`local_boundary_or_alias` 修补守卫或指针分支，`compile_or_lowering` 换 ACLE 写法或降档，
`whole_semantic_mismatch` 退回通道 C 复查。同一入口的失败尝试默认最多 3 次，用尽即停机转人工。
差分驱动自己编译不过（编译诊断全部指向驱动文件）时候选没有被测到：结论是 `environment`，`error_kind` 为 `oracle_driver`，不计尝试次数。

用法：
  python3 -B go_oracle.py verify --work-dir "$WORK_DIR" --tree "$PROJECT_ROOT" --package <包> \\
      --signature "<Go 签名>" [--reference <参考函数> [--reference-method] [--reference-import <路径>]] \\
      [--baseline-tree "$SOURCE_ROOT"] [--baseline-tags <标签>] \\
      [--context <上下文包>] [--function-json <function.json>] [--invariant "<Go 布尔表达式>"] \\
      [--asm-file <候选汇编> ...] [--preflight reports/preflight.json] [--oracle-mode <档>] \\
      [--max-attempts 3]
  python3 -B go_oracle.py verify --work-dir "$WORK_DIR" --tree "$PROJECT_ROOT" --package <包> \\
      --signature "<Go 签名>" --asm-file <候选汇编> --round-trip <包内测试> <标准库解码包> "<输出可以不同的理由，含文件:行>"
  python3 -B go_oracle.py cutoff --work-dir "$WORK_DIR" --tree "$PROJECT_ROOT" --package <包> \\
      --signature "<Go 签名>" --reference <同签名的 Go 函数>
  python3 -B go_oracle.py counterexample --receipt <oracle.json> --work-dir "$WORK_DIR" [--dry-run]

退出码：0 有运行期预言机并通过，或只有包单测而等待人工签收（`status` 为 `needs-signoff`）；1 参数或环境错误；
2 候选有失败并已记录最小反例；3 尝试次数用尽，停机转人工。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import go_diff_matrix  # noqa: E402
from asset_registry import CROSS_BUILD  # noqa: E402
from go_verify_gate import PLACEHOLDER_RE, SKILL_DIR, build_go_env, run_step  # noqa: E402
from script_common import (  # noqa: E402
    RUNTIME_ORACLES,
    atomic_write_json,
    classify_go_infra_error,
    hash_file_sha256,
    now_iso,
    slugify,
)

ORACLE_SCHEMA = 1
ORACLE_TEMPLATE = SKILL_DIR / "assets" / "plan9-arm64" / "tests" / "oracle_test.go.tmpl"
TIERS = ("pure-go", "baseline-golden", "pkg-tests-only")
PKG_TESTS_ONLY = "pkg-tests-only"
ROUND_TRIP = "round-trip"
FAILURE_CLASSES = ("local_boundary_or_alias", "compile_or_lowering", "whole_semantic_mismatch")
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_TIMEOUT = 600
# 长度阈值的实测点，短输入一侧取得密。
CUTOFF_LENGTHS = (1, 2, 4, 6, 8, 10, 12, 16, 20, 24, 32, 40, 48, 64, 80, 96, 128, 192, 256)
DRIVER_ADDRESS_SPACE = 8 << 30  # 差分驱动各进程的虚拟内存上限；Go 运行时预留的地址空间约 1 到 2 GiB
# 常规规模用例：`bulk` 长度，或任何不小于这个长度的用例。常规规模通过而别的用例失败才是局部边界问题。
# 差异字节占比不超过这个值的失败算稀疏：只有末尾、守卫区或个别元素不对，是局部边界问题。
SPARSE_SHARE = 0.05
_SIGNAL_TEXT = re.compile(
    r"\bSIGILL\b|\bSIGSEGV\b|\bSIGBUS\b|\bSIGTRAP\b|illegal instruction|segmentation violation|"
    r"invalid opcode|uncaught target signal"
)
_BUILD_FAIL_TEXT = re.compile(
    r"\[build failed\]|cannot find package|undefined: |syntax error|too many errors|setup failed|build constraints exclude"
)
# 编译器和 vet 的诊断行：带列号，测试日志和调用栈里的文件位置没有列号。
_DIAGNOSTIC = re.compile(r"^(\S+\.go):\d+:\d+: ")
# 工具链自身的问题（找不到模块、缺 go.sum、权限）不是候选的失败。
_RUNTIME_CRASH = re.compile(r"fatal error:|panic: |goroutine \d+ \[running\]", re.M)
_TOOL_FAIL_TEXT = re.compile(
    r"^go: |go\.mod file not found|missing go\.sum entry|cannot find module|no required module provides|"
    r"permission denied|executable file not found", re.M
)
_KIND_ORDER = {"length": 0, "misaligned": 1, "overlap": 2, "extreme": 3, "planted": 3, "text": 3, "crash": 4, "process": 5}
_IDENTIFIER = re.compile(r"^[A-Za-z_]\w*$")
_QUALIFIED = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?$")
_PACKAGE_LINE = re.compile(r"^package\s+([A-Za-z_]\w*)\s*$", re.M)
# Go 导入路径禁止的字符（go/parser 的 isValidImport），再加反斜杠：转义序列不能混进字符串字面量。
_IMPORT_ILLEGAL = frozenset("!\"#$%&'()*,:;<=>?[\\]^{|}`\ufffd")
ACTIONS = {
    "local_boundary_or_alias": "Patch the C/ACLE guard or the pointer branch for the failing case; keep the algorithm.",
    "compile_or_lowering": "Switch the ACLE formulation or drop a tier (SVE to NEON to scalar); do not change the algorithm.",
    "whole_semantic_mismatch": "Stop vector-level tuning; return to channel C and re-check scalar.c or the baseline consistency.",
}
STOP_ACTION = "Attempts exhausted: stop and hand the entry over to a human; raising --max-attempts is the human's decision."
# 与候选无关的结论：不写尝试历史，档位循环遇到即停，各有自己的处理提示。
DRIVER_ERROR = "oracle_driver"
ENVIRONMENT_ACTIONS = {
    "network_timeout": (
        "Go module network timeout: check `go_verify_gate.py go-env` for the resolved GOPROXY/GOMODCACHE "
        "and retry; do not consume a candidate attempt"
    ),
    "dependency_auth": (
        "Private repository authentication failed: ask for a local checkout path and point the dependency "
        "to it with a replace directive before retrying"
    ),
    DRIVER_ERROR: (
        "The differential driver did not compile, so the candidate was not tested and no attempt was counted. "
        "Do not change the C source. The diagnostics name what the driver could not use: check the entry signature, "
        "--reference, --invariant and --numeric-type, and that the entry and the reference are declared under the build "
        "tags in use; if those are right, report the diagnostics to the user."
    ),
}
CROSS_BUILD_REASON = (
    "the cross-build twin shares the entry's Go name; run baseline-golden (--baseline-tree / --baseline-tags) "
    "or the cross-build tag differential (go_dual_build_diff.py) instead of an in-process comparison"
)


# ---------------------------------------------------------------- 渲染差分驱动

def test_name_for(entry: str) -> str:
    """差分驱动的测试函数名。`go vet` 要求 `Test` 后第一个字母不能是小写，未导出入口的首字母升为大写。"""
    return f"Test{entry[0].upper()}{entry[1:]}Oracle"


def _go_bool(value: bool) -> str:
    return "true" if value else "false"


def _case_lines(cases: Sequence[Dict[str, Any]]) -> str:
    return "".join(
        '\t{Name: "%s", Kind: "%s", Length: %d, Residue: %d, Overlap: "%s", Pair: %d, Shift: %d, Seed: %d, '
        "Extreme: %d, InContract: %s, Plant: %d, Variant: %d, Uneven: %d},\n" % (
            case["name"], case["kind"], case["length"], case["residue"], case["overlap"], case["pair"], case["shift"],
            case["seed"], case["extreme"], _go_bool(case["in_contract"]), case.get("plant", -1), case.get("variant", 0),
            case.get("uneven", -1),
        )
        for case in cases
    )


def _call_text(name: str, params: Sequence[Dict[str, Any]], results: Sequence[Dict[str, Any]], *, method: bool) -> str:
    """按参数位置拼出调用：变参展开，结果按位置赋给 `out.R<n>`；方法调用以首参数为接收者。"""
    arguments = [f"a.P{p['index']}..." if p.get("variadic") else f"a.P{p['index']}" for p in params]
    call = f"a.P0.{name}({', '.join(arguments[1:])})" if method else f"{name}({', '.join(arguments)})"
    if not results:
        return f"\t\t{call}\n"
    return "\t\t%s = %s\n" % (", ".join(f"out.R{r['index']}" for r in results), call)


def _import_line(reference: Optional[Dict[str, Any]]) -> str:
    """参考在别的包里时渲染一行 Go 导入；没有导入路径返回空串。

    限定名与路径末段不同时显式起别名（`--reference-alias`）。路径按 Go 的导入路径规则校验，限定名须是 Go 标识符：
    两者都进源码的字符串字面量与选择子，不能靠转义混进别的内容。方法调用写不成包限定名，不能与导入同用。
    """
    path = (reference or {}).get("import") or ""
    if not path:
        return ""
    if reference.get("method"):
        raise ValueError("--reference-method cannot be combined with --reference-import: a method is called on its receiver")
    qualifier = str(reference.get("name") or "").split(".", 1)[0]
    if qualifier == "_" or not _IDENTIFIER.match(qualifier):
        raise ValueError(f"--reference-alias must be a Go identifier other than _: {qualifier!r}")
    if any(not char.isprintable() or char.isspace() or char in _IMPORT_ILLEGAL for char in path):
        raise ValueError(f"--reference-import is not a Go import path: {path!r}")
    alias = "" if qualifier == path.rstrip("/").rsplit("/", 1)[-1] else qualifier + " "
    return f'\t{alias}{json.dumps(path, ensure_ascii=False)}\n'


def render_driver(
    matrix: Dict[str, Any], *, package: str, entry: str, test_name: str,
    reference: Optional[Dict[str, Any]] = None, invariant: Optional[str] = None,
) -> str:
    """用差分矩阵填出差分驱动的 Go 源码。没有参考时参考调用与候选调用相同，供导出黄金数据。"""
    params, results = matrix["params"], matrix["results"]
    candidate = _call_text(entry, params, results, method=False)
    reference_call = _call_text(reference["name"], params, results, method=bool(reference.get("method"))) if reference else candidate
    kinds = "".join('\t"%s",\n' % slot["kind"] for slot in params) or '\t"scalar",\n'
    values = {
        "PACKAGE": package,
        "ENTRY": entry,
        "COMPARISON": matrix["comparison"],
        "ULP_TOLERANCE": str(int(matrix.get("ulp_tolerance") or 0)),
        "PARAM_KINDS": kinds,
        "PARAM_LANES": "".join("\t{%d, oracleReflect.TypeOf((*%s)(nil)).Elem()},\n" % (slot["lanes"], slot["elem"]) if slot.get("lanes")
                               else "\t{},\n" for slot in params),
        "CASES": _case_lines(matrix["cases"]),
        "PAIRS": "".join("\t{Written: %d, Other: %d},\n" % (pair["written"], pair["other"]) for pair in matrix["alias_pairs"]),
        "ARGS_FIELDS": "".join("\tP%d %s\n" % (slot["index"], "[]%s" % slot["elem"] if slot.get("variadic") else slot["type"])
                               for slot in params),
        "OUT_FIELDS": "".join("\tR%d %s\n" % (slot["index"], slot["type"]) for slot in results),
        "CALL_CANDIDATE": candidate,
        "CALL_REFERENCE": reference_call,
        "ROUND_TRIP": '\t\treturn (%s), %s\n' % (invariant, json.dumps(invariant)) if invariant else '\t\treturn true, ""\n',
        "TEST_NAME": test_name,
        "VOCABULARIES": "".join("\t%s,\n" % json.dumps(item, ensure_ascii=False) for item in matrix.get("vocabularies") or []),
        "EXTRA_IMPORTS": _import_line(reference),
    }
    rendered = PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], ORACLE_TEMPLATE.read_text(encoding="utf-8"))
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"unresolved template placeholders: {leftover}")
    return rendered


def go_package_name(package_dir: Path) -> str:
    """从包内非测试源文件读 Go 包名；读不到时用目录名。"""
    for source in sorted(package_dir.glob("*.go")):
        if source.name.endswith("_test.go"):
            continue
        match = _PACKAGE_LINE.search(source.read_text(encoding="utf-8", errors="ignore"))
        if match:
            return match.group(1)
    return slugify(package_dir.name, "pkg")


# ---------------------------------------------------------------- 调度

def _admitted(consistency: Optional[Dict[str, Any]]) -> bool:
    return bool(consistency) and consistency.get("admission") == "admitted"


def _cross_build(consistency: Optional[Dict[str, Any]]) -> bool:
    return bool(consistency) and consistency.get("kind") == CROSS_BUILD


def _normalize_tags(raw: Optional[Sequence[str]]) -> List[str]:
    out: List[str] = []
    for item in raw or ():
        for part in str(item).split(","):
            tok = part.strip()
            if tok and tok not in out:
                out.append(tok)
    return out


def baseline_spec(
    tree: Path, tags: Sequence[str] = (), *, baseline_tree: Optional[Path] = None,
    baseline_tags: Sequence[str] = (),
) -> Optional[Dict[str, Any]]:
    """解析原生 ARM64 / 纯 Go 基线对照；与候选同树同标签时视为无有效基线并返回 None。"""
    cand_tree = Path(tree).resolve()
    cand_tags = _normalize_tags(tags)
    base_tags = _normalize_tags(baseline_tags)
    if baseline_tree is None and not base_tags:
        return None
    if baseline_tree is not None:
        resolved = Path(baseline_tree).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError(f"--baseline-tree is not a directory: {resolved}")
        if resolved == cand_tree and set(base_tags) == set(cand_tags):
            return None
        return {"tree": str(resolved), "tags": base_tags, "source": "baseline-tree"}
    if set(base_tags) == set(cand_tags):
        return None
    return {"tree": str(cand_tree), "tags": base_tags, "source": "baseline-tags"}


def _baseline_ready(baseline: Optional[Dict[str, Any]]) -> bool:
    return bool(baseline) and bool(baseline.get("tree"))


def schedule(
    consistency: Optional[Dict[str, Any]], baseline: Optional[Dict[str, Any]] = None, *, reference: bool = False,
    forced: Optional[str] = None,
) -> List[Dict[str, str]]:
    """返回按尝试顺序排列的档位；跳过的档位以 `skipped` 记录原因。指定档位时只跑该档，前提不满足直接报错。"""
    if forced:
        if forced not in TIERS:
            raise ValueError(f"--oracle-mode must be one of {', '.join(TIERS)}: {forced!r}")
        if forced == "pure-go" and _cross_build(consistency):
            raise ValueError(f"pure-go does not apply to a {CROSS_BUILD} reference: {CROSS_BUILD_REASON}")
        if forced == "pure-go" and not reference:
            raise ValueError("pure-go needs the pure-Go reference: --reference, or a context package with an admitted one")
        if forced == "baseline-golden" and not _baseline_ready(baseline):
            raise ValueError(
                "baseline-golden needs a distinct ARM64/pure-Go baseline via --baseline-tree or --baseline-tags"
            )
        return [{"mode": forced}]
    plan: List[Dict[str, str]] = []
    if _cross_build(consistency):
        plan.append({"skipped": "pure-go", "reason": CROSS_BUILD_REASON})
    elif _admitted(consistency) and reference:
        plan.append({"mode": "pure-go"})
    else:
        plan.append({"skipped": "pure-go", "reason": "no pure-Go reference was given" if not reference
                     else "the reference did not pass oracle_consistency admission"})
    if _baseline_ready(baseline):
        plan.append({"mode": "baseline-golden"})
    else:
        plan.append({
            "skipped": "baseline-golden",
            "reason": "no distinct ARM64/pure-Go baseline was given (--baseline-tree or --baseline-tags)",
        })
    plan.append({"mode": PKG_TESTS_ONLY})
    return plan


# ---------------------------------------------------------------- 结论与归因

def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def driver_fault(text: str, driver: str) -> Optional[str]:
    """编译失败且诊断全部指向差分驱动文件时给出原因，否则为 None。

    只认编译器和 vet 的写法 `<路径>:<行>:<列>: <说明>`；测试日志的 `<文件>:<行>: ` 和调用栈的 `<文件>:<行> +0x..`
    没有列号，不算。别的文件也有诊断时候选树自己就编译不过，仍按候选的失败处理。输出只留末尾，
    被截断的只可能是第一行，所以第一行按文件名的结尾比较，其余各行的文件名必须就是驱动。
    """
    if not _BUILD_FAIL_TEXT.search(text):
        return None
    found = []
    for index, line in enumerate(text.splitlines()):
        match = _DIAGNOSTIC.match(line.strip())
        if not match:
            continue
        name = re.split(r"[/\\]", match.group(1))[-1]
        if name != driver and not (index == 0 and driver.endswith(name)):
            return None
        found.append(line.strip())
    if not found:
        return None
    return "the oracle driver did not compile: " + "; ".join(list(dict.fromkeys(found))[:4])


def outcome(step: Dict[str, Any], result_path: Path, driver: Optional[str] = None) -> Dict[str, Any]:
    """把一步执行的返回码、输出和结果文件归成一种结论。

    完整的结果文件给出 `passed`、`mismatch`（契约内有失败）或 `environment`（驱动自身报错）。结果不完整时：
    超时、信号、编译失败各归其类，其余非零退出只要不是工具链报错就按 `crashed` 处理，因为进程死在候选里。
    给出 `driver`（候选树里的驱动文件名）时，诊断全部指向它的编译失败归 `environment`，不算候选的失败。
    """
    result = _read_json(result_path)
    text = step.get("output_tail") or ""
    infra = classify_go_infra_error(text, timed_out=bool(step.get("timed_out")))
    if infra:
        return {
            "status": "environment",
            "error_kind": infra,
            "result": result,
            "reason": f"Go module {infra}: " + text[-600:],
        }
    if step.get("timed_out"):
        return {"status": "timed-out", "result": result}
    if result and result.get("complete"):
        if result.get("passed"):
            return {"status": "passed", "result": result}
        if result.get("in_contract_failed"):
            return {"status": "mismatch", "result": result}
        errors = "; ".join(item.get("detail", "") for item in result.get("cases") or [] if item.get("status") == "error")
        return {"status": "environment", "result": result, "reason": ("the driver reported errors: " + errors)[:600]}
    text = step.get("output_tail") or ""
    rc = int(step.get("rc") or 0)
    if rc == 0 and result is None:
        return {"status": "environment", "result": None, "reason": "exit code 0 without a result file"}
    if _BUILD_FAIL_TEXT.search(text):
        fault = driver_fault(text, driver) if driver else None
        if fault:
            return {"status": "environment", "error_kind": DRIVER_ERROR, "result": result, "reason": fault}
        return {"status": "build-failed", "result": result}
    if _TOOL_FAIL_TEXT.search(text) and result is None and rc == 1:
        return {"status": "environment", "result": None, "reason": text[-600:]}
    if _SIGNAL_TEXT.search(text) or rc < 0 or rc >= 128 or result is not None or _RUNTIME_CRASH.search(text):
        return {"status": "crashed", "result": result}
    return {"status": "environment", "result": None, "reason": text[-600:] or f"exit code {rc} without a result file"}


def _sparse(case: Dict[str, Any]) -> bool:
    compared = int(case.get("compared_bytes") or 0)
    return compared > 0 and int(case.get("diff_bytes") or 0) <= SPARSE_SHARE * compared


def failure_class(verdict: Dict[str, Any]) -> str:
    """`mismatch` 之外的失败都是进程级问题，归 `compile_or_lowering`。

    `mismatch` 时先看常规规模用例（`bulk` 长度，没有就取最长的长度用例）：它通过而别的用例失败是
    `local_boundary_or_alias`。否则看最长的失败长度用例：它的差异稀疏（占比不超过 5%）是局部问题，
    大面积不一致才是 `whole_semantic_mismatch`。短用例的切片外守卫区会稀释占比，所以不用它们判断。
    """
    if verdict.get("status") != "mismatch":
        return "compile_or_lowering"
    cases = (verdict.get("result") or {}).get("cases") or []
    seeded = [case for case in cases if case.get("kind") == "length" and case.get("extreme", -1) < 0]
    bulk = next((case for case in seeded if case.get("length") == go_diff_matrix.BULK_LENGTH), None)
    regular = bulk or (max(seeded, key=lambda case: int(case.get("length", 0))) if seeded else None)
    if regular is not None and regular.get("status") == "passed":
        return "local_boundary_or_alias"
    failing = [case for case in seeded if case.get("status") == "failed"]
    if not failing:
        return "local_boundary_or_alias"
    return "local_boundary_or_alias" if _sparse(max(failing, key=lambda case: int(case.get("length", 0)))) else "whole_semantic_mismatch"


def _rank(case: Dict[str, Any]) -> Tuple[int, int, int, int, int, str]:
    shrunk = case.get("shrunk") or {}
    return (
        int(shrunk.get("length", case.get("length", 0))), int(case.get("overlap", "none") != "none"),
        int(case.get("residue", 0) != 0), int(case.get("extreme", -1) >= 0),
        _KIND_ORDER.get(case.get("kind"), 9), str(case.get("name", "")),
    )


def minimal_counterexample(verdict: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """从失败用例里收缩出最小的一个：长度最短，其次无重叠、对齐、非极值；驱动二分出的更短长度优先。

    进程死在某个用例上时取那个用例的输入；编译失败或超时没有任何用例输出。
    """
    cases = (verdict.get("result") or {}).get("cases") or []
    failed = [case for case in cases if case.get("status") == "failed"]
    if not failed:
        running = next((case for case in cases if case.get("status") == "running"), None) if kind == "compile_or_lowering" else None
        if running is None:
            return _counterexample("process", case=None)
        return _counterexample("crash", case=running, input_hex=running.get("input_hex", ""))
    best = min(failed, key=_rank)
    record = _counterexample(best.get("kind", ""), case=best, input_hex=best.get("input_hex", ""),
                             expected_hex=best.get("expected_hex", ""), actual_hex=best.get("actual_hex", ""),
                             first_diff_offset=int(best.get("first_diff_offset", -1)), detail=best.get("detail", ""))
    shrunk = best.get("shrunk") or {}
    if shrunk and int(shrunk.get("length", record["length"])) < record["length"]:
        record.update(
            length=int(shrunk["length"]), input_hex=shrunk.get("input_hex", ""), expected_hex=shrunk.get("expected_hex", ""),
            actual_hex=shrunk.get("actual_hex", ""), first_diff_offset=int(shrunk.get("first_diff_offset", -1)),
            shrunk_from=best.get("length"),
        )
    return record


def _counterexample(
    case_kind: str, *, case: Optional[Dict[str, Any]], input_hex: str = "", expected_hex: str = "", actual_hex: str = "",
    first_diff_offset: int = -1, detail: str = "",
) -> Dict[str, Any]:
    return {
        "case_kind": case_kind, "case": (case or {}).get("name"), "length": int((case or {}).get("length", 0)),
        "overlap": (case or {}).get("overlap", "none"), "residue": int((case or {}).get("residue", 0)),
        "seed": int((case or {}).get("seed", 0)), "input_hex": input_hex, "expected_hex": expected_hex,
        "actual_hex": actual_hex, "first_diff_offset": first_diff_offset,
        "compared_bytes": int((case or {}).get("compared_bytes") or 0), "diff_bytes": int((case or {}).get("diff_bytes") or 0),
        "part_layout": (case or {}).get("part_layout") or [], "detail": detail, "shrunk_from": None,
    }


# ---------------------------------------------------------------- 尝试历史

def history_path(out_dir: Path, package: str, entry: str) -> Path:
    return out_dir / f"{slugify(package)}__{entry}.counterexample.json"


def load_history(path: Path, package: str, entry: str) -> Dict[str, Any]:
    """一个入口的失败尝试历史：`attempts` 按时间排列，每条带 `attempt` 序号。"""
    document = _read_json(path) or {}
    return {
        "schema_version": ORACLE_SCHEMA, "entry": entry, "package": package,
        "max_attempts": int(document.get("max_attempts") or DEFAULT_MAX_ATTEMPTS),
        "attempts": list(document.get("attempts") or []), "resolved_at": document.get("resolved_at"),
    }


def attempts_exhausted(history: Dict[str, Any], max_attempts: int) -> bool:
    attempts = history.get("attempts") or []
    return bool(attempts) and int(attempts[-1].get("attempt") or 0) >= max_attempts


def _fingerprint(record: Dict[str, Any]) -> Tuple[Any, ...]:
    return (record.get("failure_class"), record.get("case"), record.get("first_diff_offset"), record.get("detail"))


def record_attempt(
    history: Dict[str, Any], counterexample: Dict[str, Any], candidate: List[Dict[str, Any]], max_attempts: int,
) -> Dict[str, Any]:
    """把一次失败记入历史并给出尝试序号。

    候选与失败特征都没变时只刷新最后一条，不消耗次数；候选变了才记新的一次。是否停机由调用方按序号判断。
    """
    attempts = history.setdefault("attempts", [])
    last = attempts[-1] if attempts else None
    history["max_attempts"] = max_attempts
    history.pop("resolved_at", None)
    counterexample = dict(counterexample, candidate=candidate, at=now_iso(), max_attempts=max_attempts)
    if last and last.get("candidate") == candidate and _fingerprint(last) == _fingerprint(counterexample):
        counterexample["attempt"] = int(last.get("attempt") or 0)
        last.update(counterexample)
        return last
    counterexample["attempt"] = int(last.get("attempt") or 0) + 1 if last else 1
    attempts.append(counterexample)
    return counterexample


def counterexample_from_verdict(
    verdict: Dict[str, Any], *, entry: str, oracle_mode: Optional[str], candidate: List[Dict[str, Any]],
    history: Dict[str, Any], record: bool = True,
) -> Dict[str, Any]:
    """由一轮差分的结论归因并收缩出最小反例；`record` 时写入尝试历史。"""
    kind = failure_class(verdict)
    counterexample = dict(
        entry=entry, oracle_mode=oracle_mode, failure_class=kind, next_action=ACTIONS[kind],
        **minimal_counterexample(verdict, kind),
    )
    counterexample["detail"] = counterexample["detail"] or verdict.get("reason") or ""
    if not record:
        return counterexample
    return record_attempt(history, counterexample, candidate, history.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)


# ---------------------------------------------------------------- 执行

class _Context:
    """一轮验证共用的路径与环境。"""

    def __init__(self, spec: Dict[str, Any], matrix: Dict[str, Any], entry: str, test: str, out_dir: Path, stem: str,
                 baseline: Optional[Dict[str, Any]], invariant: Optional[str],
                 preflight_path: Optional[Path] = None):
        self.work_dir = Path(spec["work_dir"]).resolve()
        self.tree = Path(spec["tree"]).resolve(strict=True)
        self.package = str(spec["package"] or ".")
        self.package_dir = self.tree / self.package
        self.pkg_arg = "." if self.package in ("", ".") else "./" + self.package
        self.entry, self.test, self.out_dir, self.stem = entry, test, out_dir, stem
        self.driver_name = f"{entry}_oracle_test.go"
        self.go = str(spec.get("go") or "go")
        self.timeout = int(spec.get("timeout") or DEFAULT_TIMEOUT)
        cand_tags = _normalize_tags(spec.get("tags"))
        self.tag_args = ["-tags", ",".join(cand_tags)] if cand_tags else []
        self.preflight_path = preflight_path
        self.native_env, self.go_module_env = build_go_env(
            self.work_dir, preflight=preflight_path, return_meta=True
        )
        self.baseline, self.matrix, self.invariant = baseline, matrix, invariant


def _run_go(
    ctx: _Context, arguments: List[str], env: Dict[str, str], timeout: int, name: str, *, cwd: Optional[Path] = None, driver: bool = False,
) -> Dict[str, Any]:
    """`driver` 表示运行差分驱动：随机计数可能让参考无限追加，须限制内存。项目自己的包测试不限。"""
    return run_step(name, [ctx.go, *arguments], cwd or ctx.tree, env, timeout, tail_chars=6000,
                    address_space=DRIVER_ADDRESS_SPACE if driver else 0)


def _driver_run(ctx: _Context, mode: str, *, golden: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """原生跑一次差分驱动，返回结论、步骤记录和附加信息。"""
    result_path = ctx.out_dir / f"{ctx.stem}.{mode}.result.json"
    result_path.unlink(missing_ok=True)
    env = {
        **ctx.native_env, "KP_ORACLE_MODE": mode, "KP_ORACLE_RESULT": str(result_path),
        **({"KP_ORACLE_GOLDEN": str(golden)} if golden else {}),
    }
    step = _run_go(ctx, ["test", "-count=1", f"-timeout={ctx.timeout}s", "-run", f"^{ctx.test}$", *ctx.tag_args, ctx.pkg_arg],
                   env, ctx.timeout + 30, f"oracle-{mode}", driver=True)
    return outcome(step, result_path, ctx.driver_name), step, {"result_path": result_path}


_EXPORT_REASONS = {
    "crashed": "the baseline entry crashed while exporting the golden file",
    "timed-out": "the golden export timed out",
    "build-failed": "the baseline test binary failed to build",
    "mismatch": "the baseline reference failed while exporting the golden file",
}


def _export_problem(step: Dict[str, Any], export_result: Path, golden_path: Path, expected_cases: int) -> Optional[str]:
    """导出步骤须正常退出并写出完整、通过的黄金文件，否则给出降级原因。"""
    verdict = outcome(step, export_result)
    if verdict["status"] != "passed":
        reason = _EXPORT_REASONS.get(verdict["status"], "the golden export did not produce a usable result")
        tail = (step.get("output_tail") or "").strip()[-300:]
        return f"{reason}: {verdict.get('reason') or tail}"
    golden = _read_json(golden_path)
    if not golden or not golden.get("complete"):
        return "the golden file is missing or incomplete"
    if not golden.get("passed"):
        return "the baseline reference failed while exporting the golden file"
    if len(golden.get("cases") or []) != expected_cases:
        return f"the golden file holds {len(golden.get('cases') or [])} cases, the matrix has {expected_cases}"
    return None


def _run_baseline_golden(ctx: _Context) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """在目标机原生运行 ARM64 / 纯 Go 基线（经 `go test -overlay` 零写入导出黄金数据），再对候选树原生回放比对。"""
    baseline = ctx.baseline or {}
    base_tree = Path(baseline["tree"]).resolve()
    base_pkg_dir = base_tree / ctx.package
    if not base_pkg_dir.is_dir():
        return {
            "status": "environment", "result": None,
            "reason": f"baseline package directory not found: {base_pkg_dir}",
        }, {}, {}
    step, golden, export_result = export_golden(ctx, base_tree, baseline.get("tags") or [])
    problem = _export_problem(step, export_result, golden, len(ctx.matrix["cases"]))
    if problem:
        verdict: Dict[str, Any] = {"status": "environment", "result": _read_json(export_result), "reason": problem}
        infra = classify_go_infra_error(step.get("output_tail") or "", timed_out=bool(step.get("timed_out")))
        if infra:
            verdict["error_kind"] = infra
        return verdict, step, {}
    verdict, replay_step, extra = _driver_run(ctx, "replay", golden=golden)
    extra.update(baseline_export=step, golden=golden)
    return verdict, replay_step, extra


def export_golden(ctx: _Context, base_tree: Path, base_tags: Sequence[str], *, reference: Optional[Dict[str, Any]] = None,
                  hide_tests: bool = False) -> Tuple[Dict[str, Any], Path, Path]:
    """在基线树里原生运行参考并导出每例的输入与期望；驱动经 `go test -overlay` 注入，基线树不落文件。

    `reference` 缺省时调用与入口同名的函数。`hide_tests` 屏蔽包内已有的测试文件，避免只有测试才用到的依赖拖累编译。
    """
    base_pkg_dir = base_tree / ctx.package
    golden = ctx.out_dir / f"{ctx.stem}.golden.json"
    export_result = ctx.out_dir / f"{ctx.stem}.export.result.json"
    base_driver = ctx.out_dir / f"{ctx.stem}.baseline_oracle_test.go"
    overlay_path = ctx.out_dir / f"{ctx.stem}.baseline_overlay.json"
    golden.unlink(missing_ok=True)
    export_result.unlink(missing_ok=True)
    base_driver.write_text(
        render_driver(ctx.matrix, package=go_package_name(base_pkg_dir), entry=(reference or {}).get("name") or ctx.entry,
                      test_name=ctx.test, reference=reference, invariant=ctx.invariant),
        encoding="utf-8",
    )
    replaced = {str(path): "" for path in base_pkg_dir.glob("*_test.go")} if hide_tests else {}
    replaced[str(base_pkg_dir / f"{ctx.entry}_oracle_test.go")] = str(base_driver)
    atomic_write_json(overlay_path, {"Replace": replaced})
    base_tag_args = ["-tags", ",".join(base_tags)] if base_tags else []
    env = {
        **ctx.native_env, "KP_ORACLE_MODE": "export", "KP_ORACLE_RESULT": str(export_result),
        "KP_ORACLE_GOLDEN": str(golden),
    }
    step = _run_go(
        ctx,
        ["test", "-overlay", str(overlay_path), "-vet=off", "-count=1", f"-timeout={ctx.timeout}s",
         "-run", f"^{ctx.test}$", *base_tag_args, ctx.pkg_arg],
        env, ctx.timeout + 30, "oracle-baseline-export", cwd=base_tree, driver=True,
    )
    return step, golden, export_result


def _candidate_digests(tree: Path, names: Sequence[str]) -> List[Dict[str, str]]:
    """受测候选文件的摘要。路径按项目根解析；越出项目树或不是普通文件时报错，不去别处找。"""
    candidate = []
    for name in names:
        path = (tree / name).resolve()
        if not path.is_relative_to(tree) or not path.is_file():
            raise ValueError(f"--asm-file must name a regular file inside the project tree, project relative: {name}")
        candidate.append({"file": name, "sha256": hash_file_sha256(path)})
    return candidate


def _run_pkg_tests(ctx: _Context) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """只跑仓内既有测试；比对方式是往返不变量且有表达式时一并核对不变式。

    不变量不过与候选不一致、进程崩溃同样算失败：包单测通过不能替它放行，结论原样透传给最小反例与归因。
    """
    step = _run_go(ctx, ["test", "-count=1", f"-timeout={ctx.timeout}s", *ctx.tag_args, ctx.pkg_arg], ctx.native_env,
                   ctx.timeout + 30, "oracle-pkg-tests")
    extra: Dict[str, Any] = {"pkg_tests_passed": step["passed"]}
    verdict: Dict[str, Any] = {"status": "passed" if step["passed"] else "environment", "result": None}
    if not step["passed"]:
        infra = step.get("error_kind") or classify_go_infra_error(
            step.get("output_tail") or "", timed_out=bool(step.get("timed_out"))
        )
        if infra:
            verdict["error_kind"] = infra
            verdict["reason"] = f"Go module {infra}: " + (step.get("output_tail") or "")[-600:]
            return verdict, step, extra
        # 驱动文件就放在包目录里：它编译不过，包测试也跟着编译不过，这不是候选的失败。
        fault = driver_fault(step.get("output_tail") or "", ctx.driver_name)
        if fault:
            verdict.update(error_kind=DRIVER_ERROR, reason=fault)
            return verdict, step, extra
    reasons = [] if step["passed"] else ["the package tests failed"]
    if ctx.invariant:
        measured, invariant_step, invariant_extra = _driver_run(ctx, "invariant")
        extra.update(invariant_passed=measured["status"] == "passed", result_path=invariant_extra.get("result_path"))
        if not extra["invariant_passed"]:
            reasons.append("the round-trip invariant failed: " + str(measured.get("reason") or "see the invariant result"))
            if measured["status"] in ("mismatch", "crashed"):
                verdict.update({key: measured[key] for key in ("status", "result")})
            else:
                verdict.update({"status": "environment", "result": None})
                if measured.get("error_kind"):
                    verdict["error_kind"] = measured["error_kind"]
        step = {"pkg_tests": step, "invariant": invariant_step}
    verdict["reason"] = "; ".join(reasons)
    return verdict, step, extra


def _run_tier(ctx: _Context, mode: str) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    if mode == "pure-go":
        return _driver_run(ctx, "in-process")
    if mode == "baseline-golden":
        return _run_baseline_golden(ctx)
    if mode == PKG_TESTS_ONLY:
        return _run_pkg_tests(ctx)
    raise ValueError(f"unknown oracle mode {mode!r}")


def _admission(consistency: Optional[Dict[str, Any]], reference: Optional[Dict[str, Any]]) -> Optional[str]:
    """参考的准入来源：上下文包里的静态准入，或命令行直接给出的参考。"""
    if _admitted(consistency):
        return "admitted"
    if consistency:
        return "rejected"
    return "operator-forced" if reference else None


def _reference_spec(spec: Dict[str, Any], consistency: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """参考调用：命令行给出时按命令行，否则取上下文包里通过准入的参考函数。"""
    name = spec.get("reference")
    method, imported = bool(spec.get("reference_method")), spec.get("reference_import") or ""
    # 跨构建孪生与入口同名：它不是同进程对照，只有命令行明确给出的参考才按参考调用。
    if not name and _admitted(consistency) and not _cross_build(consistency):
        reference = consistency.get("reference") or {}
        name, method = reference.get("function") or "", bool(reference.get("receiver"))
    if not name:
        return None, False
    if not _QUALIFIED.match(name):
        raise ValueError(f"--reference must be a Go function name such as sumGeneric or pkg.Name: {name!r}")
    if imported and "." not in name:
        name = f"{spec.get('reference_alias') or imported.rstrip('/').rsplit('/', 1)[-1]}.{name}"
    return {"name": name, "method": method, "import": imported}, True


def _stopped(history: Dict[str, Any], history_file: Path, entry: str, max_attempts: int) -> Dict[str, Any]:
    return {
        "status": "stopped", "stop": True, "passed": False, "entry": entry, "oracle_mode": None,
        "attempts": history["attempts"][-1]["attempt"], "max_attempts": max_attempts, "next_action": STOP_ACTION,
        "history": str(history_file),
    }


def _verify_round_trip(spec: Dict[str, Any]) -> Dict[str, Any]:
    """`--round-trip`：不生成差分矩阵，由包内的往返测试给出结论。回执、失败次数与停机规则同其他档位。"""
    from go_round_trip import LIMITS, verify_round_trip

    given = [name for name in ("reference", "invariant", "oracle_mode", "baseline_tags") if spec.get(name)]
    if given:
        raise ValueError(f"--round-trip replaces the comparison with another implementation; drop --{given[0].replace('_', '-')}")
    match = re.match(r"\s*func\s+(\w+)", spec.get("signature") or "")
    entry = str(spec.get("entry") or (match[1] if match else "")).lstrip("·")
    if not _IDENTIFIER.match(entry):
        raise ValueError("--round-trip needs --entry or --signature")
    if not spec.get("asm_files"):
        raise ValueError("--round-trip needs --asm-file: the check that the test notices a wrong entry replaces its TEXT")
    work_dir = Path(spec["work_dir"]).resolve()
    out_dir = work_dir / str(spec.get("out_dir") or "build/verify/oracle")
    out_dir.mkdir(parents=True, exist_ok=True)
    preflight = Path(spec["preflight"]) if spec.get("preflight") else work_dir / "reports" / "preflight.json"
    package, max_attempts = str(spec["package"] or "."), int(spec.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)
    history_file = history_path(out_dir, package, entry)
    history, stem = load_history(history_file, package, entry), history_file.name[: -len(".counterexample.json")]
    if attempts_exhausted(history, max_attempts):
        return _stopped(history, history_file, entry, max_attempts)
    ctx = _Context(spec, {}, entry, "", out_dir, stem, None, None, preflight_path=preflight)

    def run(name: str, arguments: List[str], timeout: int) -> Tuple[Dict[str, Any], str]:
        step = run_step(name, [ctx.go, *arguments], ctx.tree, ctx.native_env, timeout, tail_chars=2000, keep_full_output=True)
        return step, step.pop("full_output")

    receipt: Dict[str, Any] = {
        "schema_version": ORACLE_SCHEMA, "entry": entry, "symbol": entry, "package": package,
        "function_ids": sorted(set(spec.get("function_ids") or [])), "comparison": ROUND_TRIP, "limits": LIMITS,
        "candidate": _candidate_digests(ctx.tree, spec["asm_files"]), "go_module_env": ctx.go_module_env, "generated_at": now_iso(),
    }
    verdict, step, extra = verify_round_trip(
        spec["round_trip"], tree=ctx.tree, package_dir=ctx.package_dir, pkg_arg=ctx.pkg_arg, tag_args=ctx.tag_args, entry=entry,
        asm_files=spec["asm_files"], out_dir=out_dir, stem=stem, timeout=ctx.timeout, run=run)
    receipt.update(oracle_mode=ROUND_TRIP, passed=verdict["status"] == "passed", result=None,
                   tiers=[{"mode": ROUND_TRIP, "status": verdict["status"], "reason": verdict["reason"], "step": step, **extra}],
                   verdict={key: value for key, value in verdict.items() if key != "result"})
    return _finish(receipt, verdict, history, history_file, work_dir, out_dir, stem, max_attempts)


def verify(spec: Dict[str, Any]) -> Dict[str, Any]:
    """跑一轮三档预言机：生成矩阵与驱动，按档位尝试，写回执；失败时记录最小反例并判断是否停机。

    `spec` 的键对应命令行参数（`function_json`、`context`、`preflight` 是路径）。返回的字典多出 `status`、
    `stop`、`receipt_path`、`counterexample` 与 `next_action`。
    """
    if spec.get("round_trip"):
        return _verify_round_trip(spec)
    work_dir = Path(spec["work_dir"]).resolve()
    out_dir = work_dir / str(spec.get("out_dir") or "build/verify/oracle")
    out_dir.mkdir(parents=True, exist_ok=True)
    evidence = go_diff_matrix.load_evidence(spec.get("function_json"), spec.get("context"))
    signature = spec.get("signature") or evidence["signature"]
    if not signature:
        raise ValueError("pass --signature, or --context (the context package carries the entry signature)")
    matrix = go_diff_matrix.build_matrix(
        signature, evidence["optimization"], evidence["consistency"],
        max_length=int(spec.get("max_length") or 4096), vector_bytes=spec.get("vector_bytes"),
        no_partial_overlap=str(spec.get("no_partial_overlap") or "").strip(), no_overlap=str(spec.get("no_overlap") or "").strip(),
        guaranteed=spec.get("guaranteed") or (),
        aliases={**evidence["numeric_types"], **go_diff_matrix.numeric_types(spec.get("numeric_type"))},
    )
    entry = str(spec.get("entry") or matrix["entry"]).lstrip("·")
    if not entry or not _IDENTIFIER.match(entry):
        raise ValueError("the signature names no entry; pass --entry <Go function name>")
    invariant = spec.get("invariant")
    if matrix["comparison"] == "round-trip" and not invariant:
        raise ValueError('the comparison is round-trip: pass --invariant "<Go boolean expression over a and candidate>"')
    if invariant and matrix["comparison"] != "round-trip":
        raise ValueError("--invariant applies only when the comparison is round-trip")
    reference, has_reference = _reference_spec(spec, evidence["consistency"])
    preflight_path = Path(spec["preflight"]) if spec.get("preflight") else work_dir / "reports" / "preflight.json"
    baseline = baseline_spec(
        Path(spec["tree"]), spec.get("tags") or (),
        baseline_tree=spec.get("baseline_tree"), baseline_tags=spec.get("baseline_tags") or (),
    )
    plan = schedule(evidence["consistency"], baseline, reference=has_reference, forced=spec.get("oracle_mode"))
    max_attempts = DEFAULT_MAX_ATTEMPTS if spec.get("max_attempts") is None else int(spec["max_attempts"])
    if max_attempts < 1:
        raise ValueError("--max-attempts must be at least 1")
    package = str(spec["package"] or ".")
    history_file = history_path(out_dir, package, entry)
    history = load_history(history_file, package, entry)
    if attempts_exhausted(history, max_attempts):
        return _stopped(history, history_file, entry, max_attempts)
    stem = history_file.name[: -len(".counterexample.json")]
    test = test_name_for(entry)
    matrix_path = out_dir / f"{stem}.matrix.json"
    atomic_write_json(matrix_path, matrix)
    tree = Path(spec["tree"]).resolve(strict=True)
    driver = tree / package / f"{entry}_oracle_test.go"
    if driver.exists():
        raise ValueError(f"{driver} already exists; keep one oracle driver per package at a time (remove it first)")
    candidate = _candidate_digests(tree, spec.get("asm_files") or [])
    receipt: Dict[str, Any] = {
        "schema_version": ORACLE_SCHEMA, "entry": entry, "symbol": entry, "package": package,
        "function_ids": sorted({*(spec.get("function_ids") or []), *([evidence["function_id"]] if evidence["function_id"] else [])}),
        "comparison": matrix["comparison"], "reference": reference, "admission": _admission(evidence["consistency"], reference),
        "candidate": candidate, "baseline": baseline, "matrix": str(matrix_path.relative_to(work_dir)), "matrix_counts": matrix["counts"],
        "tiers": [], "downgrades": [], "generated_at": now_iso(),
    }
    ctx = _Context(spec, matrix, entry, test, out_dir, stem, baseline, invariant, preflight_path=preflight_path)
    receipt["go_module_env"] = ctx.go_module_env
    driver.write_text(render_driver(matrix, package=go_package_name(ctx.package_dir), entry=entry, test_name=test,
                                    reference=reference, invariant=invariant), encoding="utf-8")
    verdict: Dict[str, Any] = {"status": "environment", "result": None, "reason": "no oracle tier was run"}
    last_mode: Optional[str] = None
    try:
        for tier in plan:
            if "skipped" in tier:
                receipt["tiers"].append(tier)
                continue
            last_mode = tier["mode"]
            verdict, step, extra = _run_tier(ctx, tier["mode"])
            receipt["tiers"].append({
                "mode": tier["mode"], "status": verdict["status"], "reason": verdict.get("reason", ""), "step": step,
                **{key: (str(value) if isinstance(value, Path) else value) for key, value in extra.items()},
            })
            if (
                verdict["status"] in ("passed", "mismatch", "crashed", "build-failed", "timed-out")
                or verdict.get("error_kind") in ENVIRONMENT_ACTIONS
            ):
                break
            # 其余结论说明这一档在当前环境里得不到对照，降到下一档。
            receipt["downgrades"].append({"from": tier["mode"], "reason": verdict.get("reason") or verdict["status"]})
    finally:
        if not spec.get("keep_driver"):
            driver.unlink(missing_ok=True)
    receipt.update(
        oracle_mode=last_mode, passed=bool(last_mode) and verdict["status"] == "passed",
        result=_relative(extra.get("result_path"), work_dir) if last_mode else None,
        verdict={key: value for key, value in verdict.items() if key != "result"},
    )
    return _finish(receipt, verdict, history, history_file, work_dir, out_dir, stem, max_attempts)


def cutoff_from(points: Sequence[Dict[str, Any]]) -> Optional[int]:
    """从哪个实测长度起汇编一直不慢于 Go；每个长度都不慢时为 0，最长的长度仍更慢时为 None。噪声下限与性能对比一致。"""
    from plan9_verify_entries import ABS_NOISE_FLOOR_NS, NOISE_BAND

    ordered = sorted(points, key=lambda point: point["length"])
    slower = [index for index, point in enumerate(ordered) if point["candidate_ns"] > point["reference_ns"] * (1 + NOISE_BAND)
              and point["candidate_ns"] - point["reference_ns"] > ABS_NOISE_FLOOR_NS]
    if not slower:
        return 0
    return ordered[slower[-1] + 1]["length"] if slower[-1] + 1 < len(ordered) else None


def measure_cutoff(spec: Dict[str, Any]) -> Dict[str, Any]:
    """同一进程里按长度给汇编入口与 Go 实现计时，返回分派阈值与各长度的耗时。输入与差分矩阵用同一套生成规则。"""
    work_dir = Path(spec["work_dir"]).resolve()
    out_dir = work_dir / "build" / "verify" / "cutoff"
    out_dir.mkdir(parents=True, exist_ok=True)
    matrix = go_diff_matrix.build_matrix(spec["signature"], aliases=go_diff_matrix.numeric_types(spec.get("numeric_type")))
    if not any(slot["kind"] in ("slice", "string") for slot in matrix["params"]):
        raise ValueError("the entry has no slice or string parameter whose length could be varied")
    # 标记放在末尾之后：查找类函数不会提前返回，其余函数不受影响。
    matrix["cases"] = [go_diff_matrix._case("planted", length, plant=length) for length in CUTOFF_LENGTHS]
    entry = str(spec.get("entry") or matrix["entry"]).lstrip("·")
    test, stem = test_name_for(entry), slugify(f"{spec['package']}__{entry}", "entry")
    preflight = Path(spec["preflight"]) if spec.get("preflight") else work_dir / "reports" / "preflight.json"
    ctx = _Context(spec, matrix, entry, test, out_dir, stem, None, None, preflight_path=preflight)
    driver = ctx.package_dir / f"{entry}_oracle_test.go"
    if driver.exists():
        raise ValueError(f"{driver} already exists; keep one oracle driver per package at a time (remove it first)")
    beside = ctx.package_dir / Path(spec["test_file"]).name if spec.get("test_file") else None
    if beside and beside.exists():
        raise ValueError(f"{beside} already exists; remove it first")
    try:
        driver.write_text(render_driver(matrix, package=go_package_name(ctx.package_dir), entry=entry, test_name=test,
                                        reference={"name": spec["reference"]}), encoding="utf-8")
        if beside:
            beside.write_text(Path(spec["test_file"]).read_text(encoding="utf-8"), encoding="utf-8")
        verdict, step, extra = _driver_run(ctx, "timing")
    finally:
        driver.unlink(missing_ok=True)
        if beside:
            beside.unlink(missing_ok=True)
    points = (_read_json(extra["result_path"]) or {}).get("timing") or []
    if verdict["status"] != "passed" or len(points) != len(CUTOFF_LENGTHS):
        raise ValueError(f"the timing run did not finish: {verdict.get('reason') or (step.get('output_tail') or '').strip()[-800:]}")
    return {"entry": entry, "reference": spec["reference"], "length": cutoff_from(points), "points": points,
            "result": str(extra["result_path"].relative_to(work_dir))}


def _relative(path: Optional[Path], work_dir: Path) -> Optional[str]:
    return str(Path(path).relative_to(work_dir)) if path else None


def _finish(
    receipt: Dict[str, Any], verdict: Dict[str, Any], history: Dict[str, Any], history_file: Path, work_dir: Path,
    out_dir: Path, stem: str, max_attempts: int,
) -> Dict[str, Any]:
    """写回执与尝试历史：通过即清空历史，失败记一次最小反例并判断是否停机；与候选无关的结论不记。"""
    mode = receipt.get("oracle_mode")
    infra = verdict.get("error_kind")
    if infra in ENVIRONMENT_ACTIONS:
        receipt["error_kind"] = infra
        receipt["go_module_env"] = receipt.get("go_module_env") or {}
    verified = bool(receipt.get("passed")) and mode in RUNTIME_ORACLES
    receipt.update(verification_status="verified" if verified else "needs-human-signoff",
                   review_required=not verified, scalar_verified=verified)
    receipt_path = out_dir / f"{stem}.oracle.json"
    atomic_write_json(receipt_path, receipt)
    summary: Dict[str, Any] = dict(receipt, receipt_path=str(receipt_path.relative_to(work_dir)))
    if receipt.get("passed"):
        # 只有包单测时等价性未被证明：结论是等待签收，不是通过。
        summary["status"] = "passed" if verified else "needs-signoff"
        if history["attempts"]:
            history.update(attempts=[], resolved_at=now_iso())
            atomic_write_json(history_file, history)
        return dict(summary, stop=False, counterexample=None, next_action=None, history=str(history_file),
                    **({} if verified else {"note": "no runtime oracle ran: the gate blocks this entry until a human signs it off"}))
    if infra in ENVIRONMENT_ACTIONS:
        return dict(summary, status="environment", error_kind=infra, stop=False, counterexample=None,
                    history=str(history_file), next_action=ENVIRONMENT_ACTIONS[infra])
    history["max_attempts"] = max_attempts
    counterexample = counterexample_from_verdict(
        verdict, entry=receipt["entry"], oracle_mode=mode, candidate=receipt.get("candidate") or [], history=history,
    )
    atomic_write_json(history_file, history)
    stop = attempts_exhausted(history, max_attempts)
    shown = {key: value for key, value in counterexample.items() if key not in ("input_hex", "expected_hex", "actual_hex")}
    return dict(summary, status="stopped" if stop else "failed", stop=stop, counterexample=shown, history=str(history_file),
                next_action=STOP_ACTION if stop else counterexample["next_action"])


# ---------------------------------------------------------------- 命令行

def _add_verify_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--tree", required=True, type=Path, help="working copy that holds the candidate (PROJECT_ROOT)")
    parser.add_argument("--package", required=True, help="project-relative Go package directory of the entry")
    parser.add_argument("--signature", help="Go signature of the candidate entry")
    parser.add_argument("--entry", help="entry symbol (default: the name in the signature)")
    parser.add_argument("--no-partial-overlap", metavar="EVIDENCE",
                        help="why callers never pass partly overlapping slices (file:line); forward and backward overlap cases are then only counted")
    parser.add_argument("--no-overlap", metavar="EVIDENCE",
                        help="why callers always pass separate slices (file:line); every overlap case is then only counted")
    parser.add_argument("--guaranteed", nargs=2, action="append", default=[], metavar=("GUARD", "EVIDENCE"),
                        help="condition every caller satisfies, such as 'n <= len(p)' or 'len(p) >= 16', and where (file:line); "
                             "cases outside it are then only counted (repeatable)")
    parser.add_argument("--numeric-type", action="append", default=[],
                        help="underlying type of a named numeric type in the signature, <name>=<basic type> (repeatable; --context carries them)")
    parser.add_argument("--reference", help="pure-Go reference: a Go function name, or a method name with --reference-method")
    parser.add_argument("--reference-method", action="store_true", help="the reference is a method called on the first parameter")
    parser.add_argument("--reference-import", help="import path of the reference package")
    parser.add_argument("--reference-alias", help="package qualifier when it differs from the import path's last element")
    parser.add_argument("--context", type=Path, help="channel B context package (oracle_consistency, signature, reference)")
    parser.add_argument("--function-json", type=Path, help="analysis/<tag>/.../function.json (reads optimization)")
    parser.add_argument("--invariant", help='round-trip comparison: a Go boolean expression over a (inputs) and candidate (results)')
    parser.add_argument("--round-trip", nargs=3, action="append", default=[], metavar=("TEST", "DECODER", "REASON"),
                        help="for entries whose output may differ from the original: a test of this package that restores the input, the standard library "
                             "package it decodes with, and why the output may differ (file:line); replaces the comparison with another implementation")
    parser.add_argument("--asm-file", action="append", default=[], help="candidate assembly file, project relative (repeatable)")
    parser.add_argument("--function-id", action="append", default=[],
                        help="analyzer function ID this entry verifies (repeatable; channel C entries have no context package)")
    parser.add_argument("--go", default="go")
    parser.add_argument("--preflight", type=Path, help="preflight.json (default: <work-dir>/reports/preflight.json)")
    parser.add_argument("--baseline-tree", type=Path,
                        help="read-only ARM64/pure-Go baseline tree (e.g. SOURCE_ROOT) for baseline-golden export via go test -overlay")
    parser.add_argument("--baseline-tags", action="append", default=[],
                        help="Go build tags selecting the pure-Go/ARM64 baseline for baseline-golden (repeatable, e.g. purego, noasmtest)")
    parser.add_argument("--oracle-mode", choices=list(TIERS), help="run one tier only (default: try the tiers in order)")
    parser.add_argument("--tags", action="append", default=[], help="Go build tags of the project (repeatable)")
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS, help="failed attempts before stopping (default: 3)")
    parser.add_argument("--max-length", type=int, default=4096, help="drop matrix cases longer than this (default: 4096)")
    parser.add_argument("--vector-bytes", type=int, help="source vector width in bytes (default: unroll_hints)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="per step, seconds (default: 600)")
    parser.add_argument("--out-dir", default="build/verify/oracle", help="work-dir relative output directory")
    parser.add_argument("--keep-driver", action="store_true", help="leave <entry>_oracle_test.go in the package for debugging")


def cmd_verify(args: argparse.Namespace) -> int:
    """一轮验证：输出结论 JSON；退出码 0 通过、2 失败、3 停机。"""
    spec = {key: getattr(args, key) for key in (
        "work_dir", "tree", "package", "signature", "entry", "reference", "reference_method", "reference_import",
        "reference_alias", "context", "function_json", "invariant", "asm_file", "function_id", "go", "preflight",
        "baseline_tree", "baseline_tags", "oracle_mode", "tags", "max_attempts", "max_length", "vector_bytes",
        "timeout", "out_dir", "keep_driver", "numeric_type", "no_partial_overlap", "no_overlap", "guaranteed", "round_trip",
    )}
    spec["asm_files"] = spec.pop("asm_file")
    spec["function_ids"] = spec.pop("function_id")
    result = verify(spec)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return {"passed": 0, "needs-signoff": 0, "environment": 1, "failed": 2, "stopped": 3}[result["status"]]


def cmd_cutoff(args: argparse.Namespace) -> int:
    """实测长度阈值，输出 JSON。"""
    print(json.dumps(measure_cutoff({key: value for key, value in vars(args).items() if key != "command"}), ensure_ascii=False, indent=2))
    return 0


def cmd_counterexample(args: argparse.Namespace) -> int:
    """从已有回执重新归因；不重跑差分，`--dry-run` 时不记入尝试历史。"""
    receipt = _read_json(Path(args.receipt))
    if not receipt or "verdict" not in receipt:
        raise ValueError(f"--receipt must be a receipt written by go_oracle.py verify: {args.receipt}")
    if receipt["verdict"].get("error_kind") in ENVIRONMENT_ACTIONS:
        raise ValueError(f"the receipt records an environment problem ({receipt['verdict']['error_kind']}), not a candidate failure; "
                         "there is no counterexample to derive")
    work_dir = Path(args.work_dir).resolve()
    package, entry = str(receipt.get("package") or ""), str(receipt.get("entry") or "")
    history_file = history_path(Path(args.receipt).parent, package, entry)
    history = load_history(history_file, package, entry)
    result_path = work_dir / str(receipt.get("result") or "") if receipt.get("result") else None
    verdict = dict(receipt["verdict"], result=_read_json(result_path) if result_path else None)
    counterexample = counterexample_from_verdict(
        verdict, entry=entry, oracle_mode=receipt.get("oracle_mode"), candidate=receipt.get("candidate") or [],
        history=history, record=not args.dry_run,
    )
    if not args.dry_run:
        atomic_write_json(history_file, history)
    stop = attempts_exhausted(history, counterexample.get("max_attempts") or DEFAULT_MAX_ATTEMPTS) if not args.dry_run else None
    print(json.dumps(dict(counterexample, history=str(history_file), stop=stop), ensure_ascii=False, indent=2, default=str))
    return 0


def main() -> int:
    """命令行入口：`verify` 跑一轮预言机，`cutoff` 实测长度阈值，`counterexample` 从回执重新归因。"""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    _add_verify_arguments(sub.add_parser("verify"))
    cutoff = sub.add_parser("cutoff", help="measure from which input length the assembly entry is at least as fast as a Go function")
    cutoff.add_argument("--work-dir", required=True, type=Path)
    cutoff.add_argument("--tree", required=True, type=Path, help="working copy that holds both functions")
    cutoff.add_argument("--package", required=True, help="project-relative Go package directory")
    cutoff.add_argument("--signature", required=True, help="Go signature shared by both functions")
    cutoff.add_argument("--entry", help="assembly entry (default: the name in the signature)")
    cutoff.add_argument("--reference", required=True, help="Go function used for short inputs")
    cutoff.add_argument("--test-file", type=Path, help="Go test file placed in the package during the run, for a reference the build does not contain")
    cutoff.add_argument("--numeric-type", action="append", default=[], help="<type>=[N]<element> for named layouts (repeatable)")
    cutoff.add_argument("--go", default="go")
    cutoff.add_argument("--preflight", type=Path)
    cutoff.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    counter = sub.add_parser("counterexample")
    counter.add_argument("--receipt", required=True, type=Path, help="oracle receipt written by go_oracle.py verify")
    counter.add_argument("--work-dir", required=True, type=Path, help="to locate the result file named by the receipt")
    counter.add_argument("--dry-run", action="store_true", help="print the counterexample without recording an attempt")
    args = parser.parse_args()
    try:
        return {"counterexample": cmd_counterexample, "cutoff": cmd_cutoff, "verify": cmd_verify}[args.command](args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
