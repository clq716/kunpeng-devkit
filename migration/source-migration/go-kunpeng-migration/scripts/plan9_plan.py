#!/usr/bin/env python3
"""校验模型提出的实现计划，并从已校验的计划生成受控的编译输入。

计划把每个 ARM64 入口对应到若干源汇编函数的区域，并写明每个区域的实现来源：库内核、骨架、
原语、项目参考或局部自写。模型只负责选择与适配；脚本核对区域引用、证据指令、签名、ISA 条件、
被绕过的已适用资产是否有依据、自写区域是否列明读写范围与独立检查，再把连接结果写成
`c2plan9.py --batch` 的输入清单。

子命令：
  validate     读取摘要、CPG、计划与资产契约，输出逐区域判断、冲突和待补信息
  materialize  从已校验的计划生成批次清单，并用 Clang AST 核对绑定资产在 C 源中的实际使用
  usage        判断若干符号在一份 C 源里是未引用、只包含、调用后丢弃还是结果被消费

失败时返回非零退出码，按入口与区域列出预期、实测或缺失项及证据位置。
纯标准库 + 同目录共享模块，Python 3.9+。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from asset_registry import (  # noqa: E402
    compare_go_signatures,
    default_assets_dir,
    load_registry,
    parse_go_signature,
    primitive_applicability,
)

SCHEMA_VERSION = 1
SOURCES = ("kernel", "skeleton", "primitive", "project-reference", "self-written")
LIBRARY_SOURCES = ("kernel", "skeleton", "primitive")
IDENTIFIER = re.compile(r"^[A-Za-z_]\w*$")
# 资产特性名到 `-march` 关键字的归一表：内核档位的 requires 与骨架头文件的 __ARM_FEATURE_ 守卫都按它核对。
FEATURE_TOKENS = {
    "crc": "crc", "pmull": "crypto", "simd": "simd", "sve": "sve", "dotprod": "dotprod", "aes": "aes",
    "sha2": "sha2", "sha3": "sha3", "sm4": "sm4", "bf16": "bf16", "i8mm": "i8mm", "fp16": "fp16",
}
ASSET_SUFFIXES = (".json", ".h", ".c")


class PlanError(ValueError):
    """计划无法读取或结构不合法。"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise PlanError(f"file not found: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise PlanError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise PlanError(f"expected a JSON object: {path}")
    return doc


def registry_digest(base: Optional[Path] = None) -> str:
    """对三库资产文件的内容取摘要；资产变化后旧计划与旧生成记录即失效。"""
    root = Path(base or default_assets_dir())
    hasher = hashlib.sha256()
    for suffix in ASSET_SUFFIXES:
        for path in sorted(root.rglob(f"*{suffix}")):
            hasher.update(path.relative_to(root).as_posix().encode("utf-8"))
            hasher.update(hashlib.sha256(path.read_bytes()).digest())
    return hasher.hexdigest()


def _instruction_ids(function: Dict[str, Any]) -> Set[str]:
    """返回函数内全部指令的短 ID（`块/序号`），用于核对计划引用的证据位置。"""
    prefix = function["id"] + "/"
    return {
        ins["id"][len(prefix):]
        for block in function["blocks"] for ins in block["instructions"]
        if ins.get("id", "").startswith(prefix)
    }


def _slice_instructions(row: Dict[str, Any], operation: str) -> Set[str]:
    return {
        ident for fact in row["operations"] if fact["operation"] == operation
        for piece in fact.get("slices", []) for ident in piece["instructions"]
    }


def _march_features(march: str) -> Set[str]:
    return {feature for feature, token in FEATURE_TOKENS.items() if re.search(rf"(^|\+){token}($|\+)", march.lower())}


def _fact_keys(facts: List[Dict[str, Any]]) -> Set[str]:
    return {str(fact.get("operation")) for fact in facts}


class _Validator:
    """逐入口、逐区域核对计划，收集失败项。"""

    def __init__(self, work_dir: Path, plan: Dict[str, Any]):
        self.work_dir = work_dir
        self.plan = plan
        self.failures: List[Dict[str, Any]] = []
        self.reports: List[Dict[str, Any]] = []

    def fail(self, entry: str, region: str, source: str, expected: str, actual: Any, evidence: Any = None) -> None:
        self.failures.append({
            "entry": entry, "region": region, "source": source, "expected": expected,
            "actual": actual, "evidence": evidence,
        })

    def check_plan_shape(self) -> None:
        plan = self.plan
        if plan.get("schema_version") != SCHEMA_VERSION:
            raise PlanError(f"plan schema_version must be {SCHEMA_VERSION}")
        for key in ("package", "briefs", "cpg", "entries"):
            if not plan.get(key):
                raise PlanError(f"plan is missing `{key}`")
        for key in ("briefs", "cpg"):
            if not (self.work_dir / plan[key]).is_file():
                raise PlanError(f"plan {key} not found under the work dir: {plan[key]}")
        package = Path(plan["package"])
        if package.is_absolute() or ".." in package.parts:
            raise PlanError(f"package must be a project-relative directory: {plan['package']}")
        if not isinstance(plan["entries"], list):
            raise PlanError("plan entries must be a list")

    def run(self) -> Dict[str, Any]:
        self.check_plan_shape()
        briefs_path = self.work_dir / self.plan["briefs"]
        cpg_path = self.work_dir / self.plan["cpg"]
        briefs = _read_json(briefs_path)
        cpg = _read_json(cpg_path)
        rows = {row["function_id"]: row for row in briefs.get("briefs") or []}
        functions = {fn["id"]: fn for fn in cpg.get("functions") or []}
        registry = load_registry()
        self.registry = registry
        for entry in self.plan["entries"]:
            self.check_entry(entry, rows, functions)

        # 每个需要迁移的源函数都要有入口认领；被归为冗余 x86 档位的变体除外。
        claimed = {source for entry in self.plan["entries"] for source in entry.get("sources") or []}
        for function_id, row in rows.items():
            if row.get("variant_role") == "redundant-x86-tier":
                continue
            if function_id not in claimed:
                self.fail("-", "-", row["symbol"], "an entry claims the source symbol", "no entry lists it as a source")
        inputs = {
            "briefs_sha256": _sha256(briefs_path), "cpg_sha256": _sha256(cpg_path), "registry_sha256": registry_digest(),
        }
        return {
            "schema_version": SCHEMA_VERSION,
            "passed": not self.failures,
            "package": self.plan["package"],
            "plan_digest": digest_of({"plan": self.plan, "inputs": inputs}),
            "inputs": inputs,
            "entries": self.reports,
            "failures": self.failures,
        }

    def check_entry(self, entry: Dict[str, Any], rows: Dict[str, Dict[str, Any]], functions: Dict[str, Dict[str, Any]]) -> None:
        target = entry.get("target") or {}
        name = str(target.get("symbol") or entry.get("c_func") or "<entry>")
        if not IDENTIFIER.fullmatch(str(target.get("symbol") or "")):
            self.fail(name, "-", "target", "a valid Go symbol name", target.get("symbol"))
            return
        asm_file = str(target.get("asm_file") or "")
        package = self.plan["package"]
        # 目标文件必须落在计划声明的包里，避免把入口写进别的包。
        if not asm_file or Path(asm_file).parent.as_posix() != package:
            self.fail(name, "-", "target", f"asm_file directly under {package}", asm_file)
        target_sig = str(target.get("go_sig") or "")
        if parse_go_signature(target_sig) is None:
            self.fail(name, "-", "target", "go_sig is a single Go signature", target_sig[:80])
        sources = [str(source) for source in entry.get("sources") or []]
        if not sources:
            self.fail(name, "-", "sources", "at least one source function", "none")
        # 入口直接替换源函数时签名必须一致；经由 Go 包装层适配时，包装层必须在计划里声明。
        wrapper = entry.get("wrapper") or {}
        adapted = bool(wrapper.get("file") and wrapper.get("function"))
        for source in sources:
            row = rows.get(source)
            if row is None:
                self.fail(name, "-", "sources", "a function_id from the briefs", source)
                continue
            signature = compare_go_signatures((row.get("go_host") or {}).get("signature"), target_sig)
            if signature["verdict"] != "compatible" and not adapted:
                self.fail(
                    name, "-", source, "target go_sig compatible with the source signature, or a declared wrapper",
                    signature["detail"], row["go_host"].get("signature"),
                )
        self.reports.append({"entry": name, "sources": sources, "wrapper": wrapper, "regions": []})
        for region in entry.get("regions") or []:
            self.check_region(name, entry, region, sources, rows, functions)

    def check_region(
        self, name: str, entry: Dict[str, Any], region: Dict[str, Any], sources: List[str],
        rows: Dict[str, Dict[str, Any]], functions: Dict[str, Dict[str, Any]],
    ) -> None:
        region_id = str(region.get("region") or "")
        source_kind = str(region.get("source") or "")
        label = region_id or "<region>"
        if source_kind not in SOURCES:
            self.fail(name, label, "source", f"one of {', '.join(SOURCES)}", source_kind)
            return
        applied = [str(item) for item in (region.get("functions") or sources)]
        march = str((entry.get("target") or {}).get("march") or "")
        features = _march_features(march)
        asset = str(region.get("asset") or "")
        operation = str(region.get("operation") or "")
        for source in applied:
            row = rows.get(source)
            if row is None:
                continue
            known = {item["id"] for item in row["regions"]} | {f"slice-{key}" for key in _fact_keys(row["operations"])}
            if region_id not in known:
                self.fail(name, label, source, "a region or slice id from the brief", region_id, sorted(known)[:12])
                continue
            instructions = _instruction_ids(functions[source])
            evidence = [str(item) for item in (region.get("evidence") or [])]
            missing = [item for item in evidence if item not in instructions]
            if not evidence:
                self.fail(name, label, source, "at least one evidence instruction", "none")
            elif missing:
                self.fail(name, label, source, "evidence instructions that exist in the function", missing)
            summary = next(item for item in self.reports if item["entry"] == name)
            verdict = {"region": region_id, "source": source, "kind": source_kind, "asset": asset, "applicability": "ok", "notes": []}
            if source_kind in LIBRARY_SOURCES:
                self.check_library_binding(name, label, source, row, region, operation, evidence, features, verdict)
            else:
                self.check_own_code(name, label, source, row, region, operation, verdict, functions.get(source))
            summary["regions"].append(verdict)

    def _region_record(self, row: Dict[str, Any], region_id: str) -> Optional[Dict[str, Any]]:
        return next((item for item in row["regions"] if item["id"] == region_id), None)

    def check_library_binding(
        self, name: str, label: str, source: str, row: Dict[str, Any], region: Dict[str, Any], operation: str,
        evidence: List[str], features: Set[str], verdict: Dict[str, Any],
    ) -> None:
        asset = str(region.get("asset") or "")
        kind = region["source"]
        if not asset:
            self.fail(name, label, source, "an asset id", "none")
            return
        if kind == "primitive":
            header, _, function = asset.partition(".")
            facts = row["operations"]
            outcome = primitive_applicability(header, function, facts, self.registry)
            verdict["notes"] = outcome["conflicts"] + outcome["unchecked"]
            if outcome["applicability"] == "incompatible":
                self.fail(name, label, source, "a primitive compatible with the extracted operation", outcome["conflicts"], evidence[:4])
            elif outcome["applicability"] != "partial":
                self.fail(name, label, source, "operation evidence for the primitive", outcome["unchecked"], evidence[:4])
            self.check_evidence_in_fact(name, label, source, row, operation or None, evidence)
            self.check_result_usage(name, label, region)
            return
        candidate = next((item for item in row["candidates"] if item["id"] == asset), None)
        wanted = "full" if kind == "kernel" else ("partial", "full")
        if candidate is None:
            self.fail(name, label, source, f"a {kind} recalled for the function", asset)
            return
        if candidate["applicability"] not in wanted:
            self.fail(
                name, label, source, f"a {kind} whose applicability is {wanted}", candidate["applicability"],
                candidate.get("conflicts") or candidate.get("unchecked"),
            )
        if kind == "skeleton":
            # 骨架头文件里被 #if !defined 守卫的 ARM 特性必须由目标的 -march 提供。
            header = _skeleton_header(self.registry, asset)
            guarded = re.findall(r"!\s*defined\s*\(\s*__ARM_FEATURE_([A-Z0-9_]+)\s*\)", header.read_text(encoding="utf-8", errors="ignore")) if header else []
            lacking = sorted(_target_features(set(guarded)) - features)
            if lacking:
                self.fail(name, label, source, "march providing the skeleton header features", lacking, guarded)

    def check_evidence_in_fact(self, name: str, label: str, source: str, row: Dict[str, Any], operation: Optional[str], evidence: List[str]) -> None:
        """引用的证据必须落在所声称操作的数据流切片里。"""
        if not operation:
            return
        facts = [fact for fact in row["operations"] if fact["operation"] == operation]
        if not facts:
            self.fail(name, label, source, f"an operation extracted from the function: {operation}", sorted(_fact_keys(row["operations"])))
            return
        cited = set(evidence)
        covered = cited & (_slice_instructions(row, operation) | {item for fact in facts for item in fact.get("evidence", [])})
        if not covered:
            self.fail(
                name, label, source, f"evidence inside the {operation} data-flow slice", sorted(cited),
                sorted(_slice_instructions(row, operation))[:8],
            )

    def check_result_usage(self, name: str, label: str, region: Dict[str, Any]) -> None:
        for key in ("result", "consumer"):
            if not str(region.get(key) or "").strip():
                self.fail(name, label, "bindings", f"`{key}` naming where the bound asset's result goes", "missing")

    def check_own_code(
        self, name: str, label: str, source: str, row: Dict[str, Any], region: Dict[str, Any], operation: str,
        verdict: Dict[str, Any], function: Optional[Dict[str, Any]] = None,
    ) -> None:
        """项目参考或局部自写：读写范围、理由、独立检查与循环携带值必须列明，绕过已适用资产要有依据。"""
        kind = region["source"]
        for key in ("reason", "reads", "writes", "checks"):
            value = region.get(key)
            if not value or not isinstance(value, (list, str)):
                self.fail(name, label, source, f"`{key}` listed for {kind} code", value)
        record = self._region_record(row, str(region.get("region") or ""))
        if record:
            if record["loop_carried"] and not region.get("carried"):
                self.fail(
                    name, label, source, "`carried` values kept across iterations", "missing",
                    record["loop_carried"][:8],
                )
            if record["state_writes"] and not region.get("writes"):
                self.fail(name, label, source, "`writes` covering the region's state writes", "missing", record["state_writes"])
        if record is None and label.startswith("slice-") and not region.get("writes"):
            facts = [fact for fact in row["operations"] if f"slice-{fact['operation']}" == label]
            if any(fact.get("write_back") == "store" for fact in facts) and not region.get("writes"):
                self.fail(name, label, source, "`writes` covering the slice's store", "missing")
        # 摘要里已有可用的库实现时，自写代码必须说明为什么不能绑定它。
        applicable = [
            item for item in row["candidates"]
            if item["kind"] in ("kernel", "primitive", "skeleton") and item["applicability"] in ("partial", "full")
            and (not operation or any(str(reason) == f"operation:{operation}" for reason in item.get("recall") or []))
        ]
        override = region.get("override") or {}
        if applicable:
            cited = [str(item) for item in (override.get("evidence") or [])]
            unknown = [item for item in cited if item not in _instruction_ids(function)] if function else cited
            if not (override.get("asset") and str(override.get("basis") or "").strip() and cited) or unknown:
                self.fail(
                    name, label, source,
                    "`override` with asset, basis and existing evidence instructions when not binding an applicable asset",
                    {"override": override, "unknown_evidence": unknown} if cited else "missing",
                    [item["id"] for item in applicable],
                )


def digest_of(value: Any) -> str:
    """对规范化 JSON 取摘要，用于计划与生成记录之间的失效判断。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def validate(work_dir: Path, plan_path: Path) -> Dict[str, Any]:
    """校验一份计划，返回包含逐区域结论与失败项的结果。"""
    return _Validator(work_dir, _read_json(plan_path)).run()


# ---------------------------------------------------------------------------
# 资产使用情况：用 Clang AST 判断绑定符号是否真的被消费
# ---------------------------------------------------------------------------

def asset_usage(
    c_file: Path, symbols: List[str], clang: str, march: str,
    include_dirs: List[str] = (), defines: List[str] = (),
) -> Dict[str, Any]:
    """判断每个符号在 C 源里的使用方式：not-referenced、included-only、result-discarded 或 consumed。

    调用结果被丢弃、或存入一个再未被读取的变量，都算 result-discarded；只有结果进入表达式、
    下标、返回值或后续语句的才算 consumed。Clang 无法解析时给出 unknown 与诊断文本。
    """
    text = Path(c_file).read_text(encoding="utf-8", errors="replace")
    usage: Dict[str, Any] = {symbol: {"usage": "not-referenced", "sites": 0, "notes": []} for symbol in symbols}
    if not symbols:
        return {"symbols": usage, "diagnostics": ""}
    import c2plan9

    # 与 c2plan9 一致：内置原语头目录总是可用。
    primitives = c2plan9._default_primitives_cflag()
    cflags = ([primitives] if primitives else []) + [f"-I{directory}" for directory in include_dirs] + list(defines)
    command = c2plan9._build_clang_base_cmd(clang, march, "O3", cflags, allow_local_calls=True) + [
        "-fsyntax-only", "-Xclang", "-ast-dump=json", str(c_file),
    ]
    try:
        proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        for symbol in symbols:
            usage[symbol]["usage"] = "unknown"
            usage[symbol]["notes"].append(str(exc))
        return {"symbols": usage, "diagnostics": str(exc)}
    if proc.returncode != 0 or not proc.stdout.strip():
        for symbol in symbols:
            if re.search(rf"\b{re.escape(symbol)}\b", text):
                usage[symbol]["usage"] = "unknown"
            usage[symbol]["notes"].append((proc.stderr or proc.stdout).strip()[-400:])
        return {"symbols": usage, "diagnostics": (proc.stderr or proc.stdout).strip()[-800:]}
    tree = json.loads(proc.stdout)
    parents: Dict[int, Dict[str, Any]] = {}
    nodes: Dict[int, Dict[str, Any]] = {}
    references: Dict[str, int] = {}

    def walk(node: Dict[str, Any]) -> None:
        node_id = node.get("id")
        if node_id is not None:
            nodes[node_id] = node
        for child in node.get("inner") or []:
            if node_id is not None and child.get("id") is not None:
                parents[child["id"]] = node
            if child.get("kind") == "DeclRefExpr":
                name = (child.get("referencedDecl") or {}).get("name")
                references[name] = references.get(name, 0) + 1
            walk(child)

    walk(tree)
    for node in nodes.values():
        if node.get("kind") != "CallExpr":
            continue
        callee = node.get("inner") or []
        target = callee[0] if callee else {}
        while target.get("kind") in ("ImplicitCastExpr", "ParenExpr") and target.get("inner"):
            target = target["inner"][0]
        symbol = (target.get("referencedDecl") or {}).get("name")
        if symbol not in usage:
            continue
        usage[symbol]["sites"] += 1
        if _call_consumed(node, parents, references):
            usage[symbol]["usage"] = "consumed"
        elif usage[symbol]["usage"] != "consumed":
            usage[symbol]["usage"] = "result-discarded"
    for symbol, item in usage.items():
        if item["usage"] == "not-referenced" and re.search(rf"\b{re.escape(symbol)}\b", text):
            item["usage"] = "included-only"
    return {"symbols": usage, "diagnostics": proc.stderr.strip()[-800:]}


def _call_consumed(call: Dict[str, Any], parents: Dict[int, Dict[str, Any]], references: Dict[str, int]) -> bool:
    """沿父节点判断一次调用的结果是否被使用。"""
    node = call
    seen = 0
    while node["id"] in parents and seen < 8:
        node = parents[node["id"]]
        seen += 1
        kind = node.get("kind")
        if kind in ("CompoundStmt", "DefaultStmt", "CaseStmt"):
            return False  # 表达式语句：结果直接丢弃
        if kind == "VarDecl":
            name = node.get("name")
            return references.get(name, 0) > 0  # 存入变量后从未读取等同于丢弃
        if kind in ("ReturnStmt", "BinaryOperator", "ArraySubscriptExpr", "InitListExpr", "ConditionalOperator",
                    "CallExpr", "CompoundAssignOperator", "UnaryOperator", "ForStmt", "IfStmt", "WhileStmt", "DoStmt",
                    "SwitchStmt", "DeclStmt"):
            return kind != "DeclStmt"
    return True


# ---------------------------------------------------------------------------
# 物化：生成受控的编译输入
# ---------------------------------------------------------------------------

def _functions_defined(header_text: str) -> Set[str]:
    """粗略提取头文件里带函数体的函数名，用于核对骨架是否被调用。"""
    return set(re.findall(r"(\b[A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", header_text))


def _feature_token(name: str) -> Optional[str]:
    """把资产写的特性名（crc32、pmull、__ARM_FEATURE_CRYPTO 等）归一到 `-march` 里的关键字。"""
    lowered = name.lower().removeprefix("__arm_feature_")
    return next((token for key, token in FEATURE_TOKENS.items() if lowered.startswith(key)), None)


def _kernel_source(registry: Dict[str, Any], kernel: str, tier: Optional[str]) -> Tuple[Optional[Path], Dict[str, Any]]:
    """返回内核某个档位的 C 源路径与档位信息；未指定档位时取默认档位。"""
    meta = ((registry.get("optimizations") or {}).get("kernels") or {}).get(kernel) or {}
    tiers = meta.get("tiers") or {}
    chosen = tier or meta.get("default_tier") or next(iter(sorted(tiers)), None)
    info = tiers.get(chosen) or {}
    if not info.get("src"):
        return None, {}
    path = Path(registry["base_dir"]) / (meta.get("_dir") or f"optimizations/kernels/{kernel}") / info["src"]
    return path, {**info, "name": chosen}


def _skeleton_header(registry: Dict[str, Any], skeleton: str) -> Optional[Path]:
    meta = ((registry.get("optimizations") or {}).get("skeletons") or {}).get(skeleton) or {}
    if not meta.get("header"):
        return None
    return Path(registry["base_dir"]) / (meta.get("_dir") or f"optimizations/skeletons/{skeleton}") / meta["header"]


def _target_features(provided: Set[str]) -> Set[str]:
    return {token for token in (_feature_token(name) for name in provided) if token}


def _materialize_entry(
    entry: Dict[str, Any], plan: Dict[str, Any], registry: Dict[str, Any], work_dir: Path, out_dir: Path,
    project_root: Path, clang: str, rows: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """把一个入口整理成批次变体：核对绑定资产在 C 源里的实际使用，返回变体、资产使用记录或问题列表。"""
    target = entry["target"]
    name = target["symbol"]
    regions = entry.get("regions") or []
    problems: List[Dict[str, Any]] = []
    assets_used: List[Dict[str, Any]] = []
    defines = entry.get("defines") or {}
    define_flags = [f"-D{key}" if value is True else f"-D{key}={value}" for key, value in defines.items()]
    include_dirs = [
        str(Path(directory).resolve()) if not Path(directory).is_absolute() else str(Path(directory))
        for directory in plan.get("include_dirs") or []
    ]
    kernel_regions = [region for region in regions if region.get("source") == "kernel"]
    if kernel_regions:
        # 整核替换与局部自写不能混在同一个入口：一个入口只由一个 C 函数生成。
        if len(kernel_regions) != len(regions) or len({region["asset"] for region in kernel_regions}) != 1:
            problems.append({
                "entry": name, "expected": "every region bound to the same kernel, or none",
                "actual": sorted({str(region.get("source")) for region in regions}),
            })
            return {"problems": problems}
        source, tier = _kernel_source(registry, kernel_regions[0]["asset"], target.get("tier"))
        if source is None:
            problems.append({"entry": name, "expected": "kernel tier source", "actual": kernel_regions[0]["asset"]})
            return {"problems": problems}
        text = source.read_text(encoding="utf-8", errors="replace")
        if not re.search(rf"\b{re.escape(str(entry['c_func']))}\s*\(", text):
            problems.append({"entry": name, "expected": "c_func defined by the kernel source", "actual": entry["c_func"]})
            return {"problems": problems}
        lacking = sorted(_target_features(set(tier.get("requires") or [])) - _march_features(target["march"]))
        if lacking:
            problems.append({"entry": name, "expected": "march providing the kernel tier features", "actual": lacking})
            return {"problems": problems}
        assets_used.append({"entry": name, "asset": kernel_regions[0]["asset"], "usage": "compiled-whole", "tier": tier["name"]})
        return {
            "variant": {"input": source, "c_func": entry["c_func"], "go_sig": target["go_sig"], "march": target["march"], "defines": defines},
            "assets_used": assets_used, "files": [source],
        }

    c_file = Path(entry["c_file"])
    c_file = c_file if c_file.is_absolute() else work_dir / c_file
    if not c_file.is_file():
        problems.append({"entry": name, "expected": "an existing C source", "actual": str(c_file)})
        return {"problems": problems}
    text = c_file.read_text(encoding="utf-8", errors="replace")
    primitives: Dict[str, str] = {}
    skeletons: Dict[str, Path] = {}
    for region in regions:
        asset = str(region.get("asset") or "")
        if region.get("source") == "primitive":
            primitives[asset.partition(".")[2]] = asset
        elif region.get("source") == "skeleton":
            header = _skeleton_header(registry, asset)
            if header is None:
                problems.append({"entry": name, "region": region.get("region"), "expected": "skeleton header", "actual": asset})
            else:
                skeletons[asset] = header
    if primitives:
        usage = asset_usage(c_file, sorted(primitives), clang, target["march"], include_dirs, define_flags)
        for symbol, item in usage["symbols"].items():
            if item["usage"] != "consumed":
                problems.append({
                    "entry": name, "expected": f"primitive {primitives[symbol]} with its result consumed",
                    "actual": item["usage"], "evidence": item["notes"][:2],
                })
            else:
                assets_used.append({"entry": name, "asset": primitives[symbol], "usage": "consumed", "sites": item["sites"]})
    for asset, header in sorted(skeletons.items()):
        called = sorted(function for function in _functions_defined(header.read_text(encoding="utf-8", errors="ignore")) if re.search(rf"\b{re.escape(function)}\s*\(", text))
        if header.name not in text or not called:
            problems.append({
                "entry": name, "expected": f"skeleton {asset} included and called",
                "actual": {"included": header.name in text, "called": called},
            })
        else:
            assets_used.append({"entry": name, "asset": asset, "usage": "consumed", "functions": called[:6]})
    if problems:
        return {"problems": problems}
    return {
        "variant": {"input": c_file, "c_func": entry["c_func"], "go_sig": target["go_sig"], "march": target["march"], "defines": defines},
        "assets_used": assets_used, "files": [c_file],
    }


def materialize(work_dir: Path, plan_path: Path, project_root: Path, clang: str) -> Dict[str, Any]:
    """校验计划后按输出文件生成批次清单；绑定资产未被实际消费或来源不一致时中止，不写出整核。"""
    result = validate(work_dir, plan_path)
    if not result["passed"]:
        return {"status": "rejected", "validation": result}
    plan = _read_json(plan_path)
    registry = load_registry()
    package = plan["package"]
    out_dir = Path(plan.get("csrc_dir") or Path("build/csrc") / package)
    out_dir = out_dir if out_dir.is_absolute() else work_dir / out_dir
    rows = {row["function_id"]: row for row in _read_json(work_dir / plan["briefs"])["briefs"]}
    problems: List[Dict[str, Any]] = []
    outputs: Dict[str, Dict[str, Any]] = {}
    include_dirs = [
        directory if Path(directory).is_absolute() else str(work_dir / directory)
        for directory in plan.get("include_dirs") or []
    ]
    for entry in plan["entries"]:
        outcome = _materialize_entry(entry, plan, registry, work_dir, out_dir, project_root, clang, rows)
        problems.extend(outcome.get("problems") or [])
        if "variant" not in outcome:
            continue
        group = outputs.setdefault(entry["target"]["asm_file"], {"variants": [], "assets_used": [], "files": []})
        group["variants"].append(outcome["variant"])
        group["assets_used"].extend(outcome["assets_used"])
        group["files"].extend(path for path in outcome["files"] if path not in group["files"])
    if problems:
        return {"status": "rejected", "validation": result, "problems": problems}
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "_", Path(package).name or "root")
    manifests = []
    for asm_file, group in sorted(outputs.items()):
        manifest_path = out_dir / f"{slug}__{Path(asm_file).stem}_batch.json"
        manifest = {
            "schema_version": 1, "output_s": os.path.relpath(project_root / asm_file, out_dir),
            "package": Path(package).name, "build_tags": plan.get("build_tags") or "arm64 && !noasmtest",
            "include_dirs": [os.path.relpath(directory, out_dir) for directory in include_dirs],
            "plan_digest": result["plan_digest"], "briefs_digest": result["inputs"]["briefs_sha256"],
            "registry_digest": result["inputs"]["registry_sha256"],
            "variants": [
                {**variant, "input": os.path.relpath(variant["input"], out_dir)} for variant in group["variants"]
            ],
        }
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifests.append({
            "asm_file": asm_file, "manifest": str(manifest_path), "manifest_sha256": _sha256(manifest_path),
            "entries": [variant["go_sig"] for variant in group["variants"]], "assets_used": group["assets_used"],
        })
    record = {
        "schema_version": SCHEMA_VERSION, "plan_digest": result["plan_digest"], "outputs": manifests,
        "files": [{"path": str(path), "sha256": _sha256(path)} for group in outputs.values() for path in group["files"]],
        "inputs": result["inputs"],
    }
    (out_dir / "materialize.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "materialized", "validation": result, "outputs": manifests}


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_val = sub.add_parser("validate", help="Validate a plan against briefs, CPG evidence and asset contracts")
    p_val.add_argument("--work-dir", required=True, type=Path)
    p_val.add_argument("--plan", required=True, type=Path)
    p_mat = sub.add_parser("materialize", help="Generate the c2plan9 batch manifest from a validated plan")
    p_mat.add_argument("--work-dir", required=True, type=Path)
    p_mat.add_argument("--plan", required=True, type=Path)
    p_mat.add_argument("--project-root", required=True, type=Path)
    p_mat.add_argument("--clang", default="clang")
    p_use = sub.add_parser("usage", help="Classify how symbols are used in one C file")
    p_use.add_argument("--c-file", required=True, type=Path)
    p_use.add_argument("--symbol", action="append", required=True)
    p_use.add_argument("--march", default="armv8-a+crc+simd")
    p_use.add_argument("-I", "--include-dir", action="append", default=[])
    p_use.add_argument("-D", "--define", action="append", default=[])
    p_use.add_argument("--clang", default="clang")
    args = parser.parse_args()
    # 相对路径的计划与 C 源都按任务目录解析，与 Skill 约定的 `$WORK_DIR` 相对写法一致。
    if getattr(args, "plan", None) is not None and not args.plan.is_absolute():
        args.plan = args.work_dir.resolve() / args.plan
    try:
        if args.cmd == "validate":
            result = validate(args.work_dir.resolve(), args.plan)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["passed"] else 1
        if args.cmd == "materialize":
            result = materialize(args.work_dir.resolve(), args.plan, args.project_root.resolve(), args.clang)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "materialized" else 1
        print(json.dumps(asset_usage(args.c_file, args.symbol, args.clang, args.march, args.include_dir, args.define), ensure_ascii=False, indent=2))
        return 0
    except (PlanError, OSError, ValueError, KeyError) as exc:
        sys.stderr.write(f"plan9_plan: ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(_main())
