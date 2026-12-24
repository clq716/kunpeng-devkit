#!/usr/bin/env python3
"""校验模型提出的实现计划，并从已校验的计划生成受控的编译输入。

计划把每个 ARM64 入口对应到若干源汇编函数的区域，并写明每个区域的实现来源：库内核、骨架、
原语、项目参考或局部自写。模型只负责选择与适配；脚本核对区域引用、证据指令、签名、ISA 条件、
每个可观察写点的归属、被绕过的已适用资产是否有依据，再把连接结果写成 `c2plan9.py --batch`
的输入清单。原语调用由脚本按计划里的绑定注入，骨架与原语在 C 源里的实际引用按 Clang AST 核对。

子命令：
  suggest      从当前分析和资产契约提出可直接复核的入口草稿，列出仍需模型处理的来源
  validate     读取摘要、CPG、计划与资产契约，输出逐区域判断、覆盖明细、冲突和待补信息
  materialize  从已校验的计划生成批次清单，并用 Clang AST 核对绑定资产在 C 源中的实际使用
  usage        诊断：列出若干符号在一份 C 源里的定义、调用与结果去向

计划 schema_version 1 只供续跑读取，新的受控生成使用 2。
失败时返回非零退出码，按入口与区域列出预期、实测或缺失项及证据位置。
纯标准库 + 同目录共享模块，Python 3.9+。
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import ensure_plan9_analyzer  # noqa: E402

ensure_plan9_analyzer()

# 三库资产由 Skill 独立加载。
ASSETS_DIR = _SCRIPT_DIR.parent / "assets" / "plan9-arm64"

from asset_registry import (  # noqa: E402
    ADVISORY_INLINE,
    MANAGED_REGION,
    annotate_variant_families,
    merged_variants,
    binding_role,
    compare_go_signatures,
    entry_review,
    fn_info_from_brief_row,
    load_registry,
    loop_alignment,
    match_function,
    parse_go_signature,
    primitive_applicability,
    primitive_role,
    skeleton_site_applicability,
    skeleton_functions,
    strip_c_comments,
)
from plan9_binding import registry_digest
from plan9_api import brief, evidence, plan9_frame, plan9_regions, plan9_whole
from script_common import confirmed_build_go, oracle_receipt_problem, oracle_record_shape, signoff_complete
import clang_ast  # noqa: E402
from script_common import C_SLICE_MODES, hash_file_sha256 as _sha256  # noqa: E402

SCHEMA_VERSION = 2
# 对拍认定的内核由 plan9_adopt.py 写出 C 与回执，独占整个入口。
ADOPTED = "adopted-kernel"
SOURCES = ("kernel", "skeleton", "primitive", "project-reference", "self-written", ADOPTED)
LIBRARY_SOURCES = ("kernel", "skeleton", "primitive")
IDENTIFIER = re.compile(r"^[A-Za-z_]\w*$")
# 资产特性名到 `-march` 关键字的归一表：内核档位的 requires 与骨架头文件的 __ARM_FEATURE_ 守卫都按它核对。
FEATURE_TOKENS = {
    "crc": "crc", "pmull": "crypto", "crypto": "crypto", "simd": "simd", "sve": "sve", "dotprod": "dotprod", "aes": "aes",
    "sha2": "sha2", "sha3": "sha3", "sm4": "sm4", "bf16": "bf16", "i8mm": "i8mm", "fp16": "fp16",
}
# 原语档位名所依赖的 -march 关键字。
TIER_FEATURES = {
    "neon": {"simd"}, "sve": {"sve"}, "hw_crc32": {"crc"}, "hw_crc32_3way": {"crc", "crypto"},
    "crypto": {"crypto"}, "pmull": {"crypto"}, "dotprod": {"dotprod"},
}
# 适配 C 里的受控调用标记：脚本按计划中同 ID 的原语区域生成带类型的调用。
MARKER = re.compile(r"^([ \t]*)/\*[ \t]*@kp-call[ \t]+([A-Za-z0-9_.-]+)[ \t]*\*/[ \t]*\r?\n", re.M)
# 整个函数的区域与其余直线代码的区域。
FUNCTION_REGION, BODY_REGION = "function", "body"


class PlanError(ValueError):
    """计划无法读取或结构不合法。"""


def _read_json(path: Path, digests: Dict[Path, str]) -> Dict[str, Any]:
    """给实际解析的字节取摘要，避免核验后重新解析另一份文件。"""
    if not path.is_file():
        raise PlanError(f"file not found: {path}")
    try:
        data = path.read_bytes()
        digests[path] = hashlib.sha256(data).hexdigest()
        doc = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise PlanError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise PlanError(f"expected a JSON object: {path}")
    return doc


def digest_of(value: Any) -> str:
    """对规范化 JSON 取摘要，用于计划与生成记录之间的失效判断。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _march_features(march: str) -> Set[str]:
    base, *modifiers = march.lower().split("+")
    features = set()
    if re.fullmatch(r"armv(?:8\.[1-9]\d*|9(?:\.\d+)?)-a", base):
        features.add("crc")
    for modifier in modifiers:
        name = modifier.removeprefix("no")
        affected = {"aes", "sha2"} if name == "crypto" else {name}
        if modifier.startswith("no"):
            features.difference_update(affected)
        else:
            features.update(affected)
    if {"aes", "sha2"} <= features:
        features.add("crypto")
    return features


def _target_features(provided: Set[str]) -> Set[str]:
    """把资产写的特性名（crc32、pmull、__ARM_FEATURE_CRYPTO 等）归一到 `-march` 里的关键字。"""

    def token(name: str) -> Optional[str]:
        lowered = name.lower().removeprefix("__arm_feature_")
        return next((item for key, item in FEATURE_TOKENS.items() if lowered.startswith(key)), None)

    return {item for item in (token(name) for name in provided) if item}


def _instruction_ids(function: Optional[Dict[str, Any]]) -> Set[str]:
    """返回函数内全部指令的短 ID（`块/序号`），用于核对计划引用的证据位置。"""
    if not function:
        return set()
    prefix = function["id"] + "/"
    return {
        ins["id"][len(prefix):]
        for block in function["blocks"] for ins in block["instructions"]
        if ins.get("id", "").startswith(prefix)
    }


def _sites(row):
    return [*row["operations"], *(row.get("pattern_sites") or [])]


def _bound_sites(item):
    return {site_id for binding in item.get("bindings", [])
            for site_id in binding.get("site_ids", [binding["site_id"]])}


def _advisory_sites(item):
    """可选角色原语在当前资产下核对通过的站点；挂起和未列出的站点都不在其中。"""
    return {site_id for site in item.get("advisory_sites", [])
            for site_id in site.get("site_ids", [site["site_id"]])}


def _sites_of(row: Dict[str, Any], operation: str) -> List[Dict[str, Any]]:
    return [fact for fact in _sites(row) if fact["operation"] == operation]



def _resolve_slice(row: Dict[str, Any], region_id: str, site_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """把 `slice-<站点 ID>` 或 `slice-<操作>` 解析到一个站点；一个操作有多个站点时必须给 site_id。"""
    return plan9_regions.select_site(_sites(row), region_id[len("slice-"):], site_id)


def _primitive(registry: Dict[str, Any], asset: str) -> Tuple[str, Optional[Dict[str, Any]], Path, Optional[Path]]:
    """返回 `(函数名, 函数清单项, 原语头目录, 原语头文件)`；资产不存在时后两项为空。"""
    header, _, function = asset.partition(".")
    manifest = ((registry.get("atoms") or {}).get("primitives") or {}).get(header)
    directory = Path(registry["base_dir"]) / "atoms" / "primitives"
    entry = next((item for item in (manifest or {}).get("functions") or [] if item.get("name") == function), None)
    path = directory / str((manifest or {}).get("header") or "")
    return function, entry, directory, path if path.is_file() else None


def managed_assets(registry: Dict[str, Any], row: Dict[str, Any], blocks: Iterable[str], features: Set[str]) -> Dict[str, List[str]]:
    """列出在这些块内局部适用、目标特性也满足的受管资产及其站点位置：自写区域须绑定它或写明放弃依据。"""
    sites = [site for site in _sites(row) if site["anchor"].split("/")[0] in blocks]
    found = {}
    for item in row["candidates"]:
        if item["kind"] not in ("primitive", "skeleton") or item["applicability"] not in ("partial", "full"):
            continue
        if item["kind"] == "primitive":
            _, entry, _, _ = _primitive(registry, item["id"])
            # 受管项按区域、目标 ISA 和资产 ID 逐个核对；可选内联与普通积木不要求绕过依据。
            if not entry or TIER_FEATURES.get(entry.get("tier"), set()) - features or primitive_role(entry) != MANAGED_REGION:
                continue
            bound = _bound_sites(item)
            anchors = [site["anchor"] for site in sites if site["site_id"] in bound]
        else:
            operations = {str(reason).split(":", 1)[1] for reason in item.get("recall") or [] if str(reason).startswith("operation:")}
            anchors = [site["anchor"] for site in sites if site["operation"] in operations]
        if anchors:
            found[item["id"]] = anchors
    return found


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


def _missing_tier_features(tier, march):
    features = _march_features(march)
    required = _target_features(set(tier.get("requires") or []))
    # ARMv8-A 默认含 SIMD。只对声明依赖它的内核检查显式禁用，不改变原语的选档策略。
    if "simd" in required and re.fullmatch(r"armv[89](?:[.]\d+)?-a", march.lower().split("+")[0]):
        simd = True
        for modifier in march.lower().split("+")[1:]:
            if modifier in {"nosimd", "nofp"}:
                simd = False
            elif modifier == "simd":
                simd = True
        if simd:
            features.add("simd")
        else:
            features.discard("simd")
    return required - features


def tier_fits(tier: Dict[str, Any], march: str) -> bool:
    """目标 `-march` 是否提供内核档位声明的特性与它自己编译时用到的特性；SIMD 是 ARMv8-A 的基线。"""
    return not _missing_tier_features(tier, march) and not _march_features(tier["march"]) - _march_features(march) - {"simd"}


def _skeleton_header(registry: Dict[str, Any], skeleton: str) -> Optional[Path]:
    meta = ((registry.get("optimizations") or {}).get("skeletons") or {}).get(skeleton) or {}
    if not meta.get("header"):
        return None
    return Path(registry["base_dir"]) / (meta.get("_dir") or f"optimizations/skeletons/{skeleton}") / meta["header"]


# ---------------------------------------------------------------------------
# Go 包装层与 C 签名的轻量解析
# ---------------------------------------------------------------------------

def _matching(text: str, start: int, opening: str, closing: str) -> int:
    """返回从 `start` 处的左括号到配对右括号的下标，跳过字符串、字符字面量与注释。"""
    depth, index, size = 0, start, len(text)
    while index < size:
        char = text[index]
        if text.startswith("//", index):
            index = text.find("\n", index)
            if index < 0:
                break
        elif text.startswith("/*", index):
            index = text.find("*/", index + 2)
            if index < 0:
                break
            index += 1
        elif char in "\"'`":
            quote = char
            index += 1
            while index < size and text[index] != quote:
                index += 2 if quote != "`" and text[index] == "\\" else 1
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _go_function(text: str, name: str) -> Optional[Dict[str, Any]]:
    """在 Go 源码里找到带函数体的 `func name`，返回其参数、结果类型和函数体；无体声明返回 None。"""
    for match in re.finditer(rf"\bfunc\s+{re.escape(name)}\s*\(", text):
        close = _matching(text, match.end() - 1, "(", ")")
        if close < 0:
            continue
        body = text.find("{", close)
        # 参数表之后到函数体之间只能是返回值；出现下一个 func 说明这是无体声明。
        if body < 0 or re.search(r"\bfunc\b", text[close + 1:body]):
            continue
        end = _matching(text, body, "{", "}")
        if end < 0:
            continue
        parsed = parse_go_signature(text[match.start():body].strip())
        if not parsed:
            return None
        return {"params": parsed["params"], "results": parsed["results"], "body": text[body + 1:end],
                "line": text.count("\n", 0, match.start()) + 1}
    return None


def _argument_counts(body: str, symbol: str) -> List[int]:
    """返回函数体里每次 `symbol(` 调用的实参个数。"""
    counts = []
    for match in re.finditer(rf"(?<![\w.]){re.escape(symbol)}\s*\(", body):
        close = _matching(body, match.end() - 1, "(", ")")
        if close < 0:
            continue
        inner, depth, commas = body[match.end():close], 0, 0
        for char in inner:
            depth += char in "([{"
            depth -= char in ")]}"
            commas += char == "," and depth == 0
        counts.append(commas + 1 if inner.strip() else 0)
    return counts


def _c_signature(signature: Any) -> Optional[Dict[str, Any]]:
    """解析原语的 C 签名，返回返回类型与按顺序的 `(类型, 形参名)`。"""
    match = re.fullmatch(r"\s*(?P<ret>.+?)\b(?P<name>[A-Za-z_]\w*)\s*\((?P<args>.*)\)\s*", str(signature or ""))
    if not match:
        return None
    ret = re.sub(r"\b(?:static|inline)\b|__attribute__\s*\(\([^)]*\)\)", " ", match["ret"])
    params, depth, current = [], 0, ""
    for char in match["args"]:
        depth += char in "(["
        depth -= char in ")]"
        if char == "," and depth == 0:
            params.append(current)
            current = ""
        else:
            current += char
    if current.strip():
        params.append(current)
    parsed = []
    for param in params:
        pieces = re.findall(r"[A-Za-z_]\w*|\*|\[\s*\d*\s*\]", param)
        if len(pieces) < 2:
            return None
        parsed.append((" ".join(pieces[:-1]), pieces[-1]))
    return {"return": " ".join(ret.split()), "params": parsed}


# ---------------------------------------------------------------------------
# 按 Clang AST 核对 C 源里对资产的实际引用
# ---------------------------------------------------------------------------

# 以表达式语句形式出现的调用（结果直接丢弃）可能的直接父节点。
_STATEMENT_PARENTS = frozenset({"CompoundStmt", "IfStmt", "ForStmt", "WhileStmt", "DoStmt", "SwitchStmt", "CaseStmt", "DefaultStmt", "LabelStmt"})
# 不改变值流向的中间节点。
_TRANSPARENT = frozenset({"ImplicitCastExpr", "CStyleCastExpr", "ParenExpr", "ExprWithCleanups", "MaterializeTemporaryExpr", "ConstantExpr"})
# 调用处于这些节点之下时，是否执行取决于运行时的分支。
_CONDITIONAL = frozenset({"IfStmt", "ConditionalOperator", "SwitchStmt"})
_RESULT_LABEL = {
    "result-discarded": "the call result is discarded as an expression statement",
    "result-unread": "the result variable is never read",
    "overwritten-before-read": "the result is overwritten before being read",
    "unknown": "the use of the result cannot be decided",
}


def _preprocessor_conditions(lines: List[str]) -> Dict[int, List[str]]:
    """按行列出把它包住的预处理条件，用来识别被宏禁用的调用点。"""
    stack: List[str] = []
    inside: Dict[int, List[str]] = {}
    for number, line in enumerate(lines, start=1):
        directive = re.match(r"\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b(.*)", line)
        if directive:
            kind, rest = directive.group(1), directive.group(2).strip()
            if kind in ("if", "ifdef", "ifndef"):
                stack.append(f"#{kind} {rest}")
            elif kind == "elif" and stack:
                stack[-1] = f"#elif {rest}"
            elif kind == "else" and stack:
                stack[-1] = "#else"
            elif kind == "endif" and stack:
                stack.pop()
        inside[number] = list(stack)
    return inside


def _clang_flags(clang: str, march: str, include_dirs: List[Path], defines: List[str]) -> List[str]:
    """与 c2plan9 相同的基准编译参数：内置原语头目录总是可用，再接有序包含目录与宏。"""
    import c2plan9

    cflags = c2plan9._include_flags(include_dirs)
    cflags.extend(defines)
    return c2plan9._build_clang_base_cmd(clang, march, "O3", cflags, allow_local_calls=True)


def _clang_ast_command(clang: str, march: str, include_dirs: List[Path], defines: List[str], c_file: Path) -> List[str]:
    return _clang_flags(clang, march, include_dirs, defines) + [
        "-fsyntax-only", "-Xclang", "-ast-dump=json", str(c_file),
    ]


def _walk(root: Dict[str, Any], where: Optional[Dict[Any, Dict[str, Any]]] = None):
    """迭代遍历 AST，产出 `(节点, 祖先链)`；祖先链不含节点自身。给了节点位置表时一并带上。"""
    stack = [(root, [])]
    while stack:
        node, chain = stack.pop()
        yield node, chain, (where or {}).get(node.get("id"), {})
        for child in reversed(node.get("inner") or []):
            stack.append((child, chain + [node]))


def _ast_bodies(stream, main_file, text, decl_links):
    """逐项保留函数体的位置表。Clang 省略重复的文件名，位置状态必须跨声明延续。"""
    starts = [0] + [match.end() for match in re.finditer(r"\n", text)]
    current_file = ""
    for root in stream:
        bodies, where = [], {}
        for node, _, _ in _walk(root):
            begin = node.get("loc") or (node.get("range") or {}).get("begin") or {}
            current_file = begin.get("file") or current_file
            ident = node.get("id")
            if ident is None:
                continue
            offset, line = begin.get("offset"), begin.get("line")
            if line is None and isinstance(offset, int) and current_file == main_file and offset <= len(text):
                line = bisect.bisect_right(starts, offset)
            where[ident] = {"file": current_file, "offset": offset if isinstance(offset, int) else -1, "line": line}
            if node.get("kind") == "FunctionDecl":
                if node.get("previousDecl") is not None:
                    decl_links.append((ident, node["previousDecl"]))
                body = next((ch for ch in node.get("inner") or [] if ch.get("kind") == "CompoundStmt"), None)
                if body is not None:
                    bodies.append((node, body))
        for node, body in bodies:
            yield node, body, where


# 调用目标上不改变所指实体的包装；`*` 解引用同样按透明处理。
_CALL_TARGET_WRAPPERS = frozenset({"ImplicitCastExpr", "ParenExpr", "ConstantExpr", "ExprWithCleanups"})


def _call_target(node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """解析 CallExpr 的直接调用目标，返回被引用的 FunctionDecl；间接调用返回 None。

    只穿透隐式转换、括号与 `*` 解引用，且落到 DeclRefExpr、referencedDecl 明确是 FunctionDecl 才算直接调用。
    同名函数指针变量、成员指针与显式转型的调用都解析不到 FunctionDecl，不作为调用目标的证据。
    """
    target = (node.get("inner") or [None])[0]
    while target is not None and (
        target.get("kind") in _CALL_TARGET_WRAPPERS
        or (target.get("kind") == "UnaryOperator" and target.get("opcode") == "*")
    ):
        target = (target.get("inner") or [None])[0]
    if target is not None and target.get("kind") == "DeclRefExpr":
        referenced = target.get("referencedDecl") or {}
        if referenced.get("kind") == "FunctionDecl":
            return referenced
    return None


_DIRECT_RESULTS = frozenset({"void", "void *", "uintptr_t", "_Bool", "uint8_t", "uint16_t", "uint32_t", "uint64_t"})


def _forwards_parameters(call: Dict[str, Any], caller: Dict[str, Any]) -> bool:
    """单条同型调用须原序传入全部参数，有结果时直接返回本次调用的值。"""
    chain = call["chain"]
    result = call["node"].get("type") or {}
    raw = result.get("qualType")
    if (raw not in _DIRECT_RESULTS or len(chain[0].get("inner") or []) != 1
            or not call["callee_type"] or caller.get("type", {}).get("qualType") != call["callee_type"]):
        return False
    if raw == "void":
        if len(chain) != 2:
            return False
    elif len(chain) != 3 or chain[1].get("kind") != "ReturnStmt":
        return False
    elif raw not in ("_Bool", "void *"):
        import c2plan9

        # 函数声明可能只保留 typedef 拼写，用调用表达式的底层类型再核对符号和位宽。
        canon = result.get("desugaredQualType", "")
        if not canon.startswith("unsigned ") or c2plan9.classify_c_type(canon) != c2plan9.classify_c_type(raw):
            return False
    params = [item["id"] for item in caller["inner"] if item.get("kind") == "ParmVarDecl"]
    args = call["node"]["inner"][1:]
    if len(args) != len(params):
        return False
    for arg, param in zip(args, params):
        while arg.get("kind") == "ParenExpr" or (arg.get("kind") == "ImplicitCastExpr" and arg.get("castKind") == "LValueToRValue"):
            arg = arg["inner"][0]
        if arg.get("kind") != "DeclRefExpr" or arg["referencedDecl"].get("id") != param:
            return False
    return True


def _collect_ast_references(stream, main_file, text, symbols):
    """收集每个定义的调用边，只为主文件中待核对的调用保留结果去向证据。"""
    definitions, decl_links, calls, variable_uses = {}, [], [], {}
    graph, unconditional_edges = {}, {}
    for caller, body, where in _ast_bodies(stream, main_file, text, decl_links):
        name = caller.get("name")
        if name in definitions:
            continue
        definition = where[caller["id"]]
        definitions[name] = {**definition, "id": caller["id"]}
        for node, chain, place in _walk(body, where):
            if node.get("kind") == "DeclRefExpr":
                referenced = (node.get("referencedDecl") or {}).get("id")
                parent = chain[-1] if chain else None
                if referenced is None or parent is None:
                    continue
                first = (parent.get("inner") or [{}])[0].get("id")
                writes = (
                    parent.get("kind") == "CompoundAssignOperator"
                    or (parent.get("kind") == "UnaryOperator" and parent.get("opcode") in ("++", "--"))
                    or (parent.get("kind") == "BinaryOperator" and parent.get("opcode") == "=" and first == node.get("id"))
                )
                variable_uses.setdefault(referenced, []).append((place["offset"], "write" if writes else "read"))
            elif node.get("kind") == "CallExpr":
                # 只认直接调用；同名函数指针、成员指针与显式转型的间接调用不留作调用目标的证据。
                target_decl = _call_target(node)
                if target_decl is None:
                    continue
                callee = target_decl.get("name") or ""
                conditional = next((item["kind"] for item in chain if item.get("kind") in _CONDITIONAL
                                    or (item.get("kind") == "BinaryOperator" and item.get("opcode") in ("&&", "||"))), "")
                graph.setdefault(name, set()).add(callee)
                if not conditional:
                    unconditional_edges.setdefault(name, set()).add(callee)
                if definition["file"] != main_file or callee not in symbols:
                    continue
                call = {
                    "name": callee, "decl": target_decl.get("id"), "node": node, "chain": chain + [node],
                    "callee_type": target_decl.get("type", {}).get("qualType"),
                    "function": name, "line": place["line"], "conditional": conditional,
                }
                call["forwards_parameters"] = _forwards_parameters(call, caller)
                calls.append(call)
    return definitions, decl_links, calls, variable_uses, graph, unconditional_edges


def asset_references(
    c_file: Path, symbols: List[str], clang: str, march: str, include_dirs: List[Path] = (), defines: List[str] = (),
    entries: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """按 Clang AST 列出 C 源对若干符号的引用：定义位置、每次调用所在的函数、是否从入口可达、结果去向。

    调用只统计穿透透明包装后直指 FunctionDecl 的直接调用；`unconditional` 表示调用点与其到入口的
    整条调用路径都不在 if、三目、开关、短路之下，仅有条件路径时为假。
    结果去向分五种：`consumed`（返回值进入表达式、下标或返回）、`result-discarded`（表达式语句或强转 void）、
    `result-unread`（存入变量后变量再未被读取）、`overwritten-before-read`（存入后先被覆盖）、`unknown`。
    正文里出现却不在 AST 里的调用点记入 `disabled_sites`，并给出包住它的预处理条件。
    """
    path = Path(c_file)
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    conditions = _preprocessor_conditions(lines)
    def blank() -> Dict[str, Any]:
        """每个符号一份独立的记录；列表不能在符号之间共享。"""
        return {"definitions": [], "library_definitions": [], "calls": [], "text_sites": [], "disabled_sites": [], "macros": []}

    report: Dict[str, Any] = {"symbols": {symbol: blank() for symbol in symbols}, "diagnostics": ""}
    if not symbols:
        return report
    stripped = strip_c_comments(text)
    for symbol in symbols:
        state = report["symbols"][symbol]
        for number, line in enumerate(stripped.splitlines(), start=1):
            if re.search(rf"(?<![\w.]){re.escape(symbol)}\s*\(", line):
                state["text_sites"].append(number)
        state["macros"] = [number for number, line in enumerate(lines, start=1) if re.match(rf"\s*#\s*define\s+{re.escape(symbol)}\b", line)]
    main_file = str(path.resolve())
    command = _clang_ast_command(clang, march, list(include_dirs), list(defines), path)
    try:
        with clang_ast.captured_ast_dump(command, subprocess.run, timeout=600) as stream:
            evidence = _collect_ast_references(stream, main_file, text, report["symbols"])
    except clang_ast.AstCommandError as exc:
        report["diagnostics"] = str(exc).strip()[-800:]
        for state in report["symbols"].values():
            state["disabled_sites"] = [{"line": site, "condition": conditions[site]} for site in state["text_sites"] if conditions.get(site)]
        return report

    definitions, decl_links, calls, variable_uses, graph, unconditional_edges = evidence
    # 同一函数的多份声明经 previousDecl 连成一条链；调用目标与定义是否同一函数用链根核对，不靠名字。
    chain_root: Dict[Any, Any] = {}

    def _decl_chain_root(decl: Any) -> Any:
        while chain_root.get(decl, decl) != decl:
            decl = chain_root[decl]
        return decl

    for child, previous in decl_links:
        chain_root.setdefault(child, child)
        chain_root.setdefault(previous, previous)
        left, right = _decl_chain_root(child), _decl_chain_root(previous)
        if left != right:
            chain_root[left] = right
    # 从入口函数出发，沿适配 C 自己定义的函数做可达遍历；库里的函数视为叶子。
    # 同样的入口与边界再沿「无条件调用边」传播一遍，区分全程无条件与仅有条件路径：
    # if、三目、开关、短路（含 if(0)）之下的调用点不算无条件，环路靠已判定集合终止。
    def _walk_from(edges: Dict[str, Set[str]]) -> Set[str]:
        reached: Set[str] = set()
        # 没有给入口函数时，主文件里的每个函数都算入口；给了就只从这些入口出发。
        pending = [entry for entry in entries] if entries else [name for name, item in definitions.items() if item["file"] == main_file]
        pending = [entry for entry in pending if entry in definitions]
        while pending:
            current = pending.pop()
            if current in reached:
                continue
            reached.add(current)
            pending.extend(callee for callee in edges.get(current, ()) if callee in definitions and definitions[callee]["file"] == main_file)
        return reached

    reachable = _walk_from(graph)
    uncond_functions = _walk_from(unconditional_edges)

    def variable_result(declaration: Any) -> str:
        uses = sorted(variable_uses.get(declaration, []))
        if not uses:
            return "result-unread"
        return "overwritten-before-read" if uses[0][1] == "write" else "consumed"

    for call in calls:
        callee_definition = definitions.get(call["name"])
        state = report["symbols"][call["name"]]
        chain, index = call["chain"], len(call["chain"]) - 2
        result = "unknown"
        while index >= 0:
            parent = chain[index]
            kind = parent.get("kind")
            if kind in ("ImplicitCastExpr", "CStyleCastExpr") and parent.get("castKind") == "ToVoid":
                result = "result-discarded"
            elif kind in _TRANSPARENT or (kind == "UnaryOperator" and parent.get("opcode") == ","):
                index -= 1
                continue
            elif kind in _STATEMENT_PARENTS:
                result = "result-discarded"
            elif kind == "VarDecl":
                result = variable_result(parent.get("id"))
            elif kind == "BinaryOperator" and parent.get("opcode") == "=" and (parent.get("inner") or [{}])[0].get("id") == call["node"].get("id"):
                lhs = next((node for node, _, _ in _walk(parent["inner"][0]) if node.get("kind") == "DeclRefExpr"), {})
                result = variable_result((lhs.get("referencedDecl") or {}).get("id"))
            else:
                result = "consumed"
            break
        state["calls"].append({
            "line": call["line"], "function": call["function"], "reachable": call["function"] in reachable,
            "result": result, "returns_void": (call["node"].get("type") or {}).get("qualType") == "void",
            "conditional": call["conditional"],
            "unconditional": not call["conditional"] and call["function"] in uncond_functions,
            "definition_matched": bool(callee_definition)
            and _decl_chain_root(call["decl"]) == _decl_chain_root(callee_definition["id"]),
            "forwards_parameters": call["forwards_parameters"],
        })
    for symbol in symbols:
        state = report["symbols"][symbol]
        state["calls"].sort(key=lambda call: (call["line"] or 0, call["function"]))
        definition = definitions.get(symbol)
        if definition:
            state["library_definitions" if definition["file"] != main_file else "definitions"].append(
                {"file": definition["file"], "line": definition["line"]}
            )
        called_lines = {call["line"] for call in state["calls"]}
        state["disabled_sites"] = [{"line": site, "condition": conditions.get(site, [])} for site in state["text_sites"] if site not in called_lines]
    return report


def _usage_summary(state: Dict[str, Any]) -> str:
    """把一个符号的引用情况归纳成 usage 子命令的一行结论。"""
    results = {call["result"] for call in state["calls"]}
    if "consumed" in results:
        return "consumed"
    if "overwritten-before-read" in results:
        return "overwritten-before-read"
    if state["calls"]:
        return "result-discarded"
    return "included-only" if state["text_sites"] else "not-referenced"


# ---------------------------------------------------------------------------
# 计划校验
# ---------------------------------------------------------------------------

def forward_template(kind="jump"):
    atom = {"jump": "structure-tail-forward", "address": "structure-entry-address"}.get(kind)
    if not atom:
        raise PlanError(f"unknown ABI entry type {kind!r}")
    return ASSETS_DIR / "atoms/abi-patterns" / atom / "kernel.s.tmpl"


def _template_kinds(variants):
    return {spec.get("kind", "jump") for v in variants for spec in v.get("forwarders", [])}


def forward_templates(variants):
    templates = {k: forward_template(k).read_text(encoding="utf-8") for k in sorted(_template_kinds(variants))}
    # 只有旧式直接跳转时保持归档格式及摘要兼容。
    return templates["jump"] if set(templates) == {"jump"} else templates


def forward_template_sha256(template):
    if isinstance(template, dict):
        return digest_of(template)
    return hashlib.sha256(template.encode("utf-8")).hexdigest()


def _word_declarations(declarations, word):
    """独立机字实现与同宽转发均不可忽略影响调用和存活期的声明指令。"""
    for host in declarations:
        flags = host.get("file_directives")
        if not isinstance(flags, list) or not all(flag in word["allowed_directives"] for flag in flags):
            return False
    return True


def _integer_view(alias, signature, body_signature, skeleton, *, declarations=None):
    """只核对完整的整数视图。首次生成还要核对宿主指令，归档重放仅复核已登记的签名对。"""
    a, b = parse_go_signature(signature), parse_go_signature(body_signature)
    if not a or not b or a["name"] != alias or not skeleton:
        return False
    meta = json.loads(forward_template().with_name("meta.json").read_bytes())
    if "*uintptr" in a["params"]:
        import c2plan9

        word = meta["word64_view"]
        expected = word["signatures"].get(skeleton)
        if not expected or c2plan9.GO_SCALAR_TYPES["uintptr"][:2] != (8, 8):
            return False
        if declarations is not None and not _word_declarations(declarations, word):
            return False
        return (len(expected) == 2 and parse_go_signature(expected[0]) == dict(a, name="")
                and parse_go_signature(expected[1]) == dict(b, name=""))
    rule = meta["signed_integer_view"]
    if (not isinstance(rule, dict) or not isinstance(rule.get("skeletons"), list)
            or not isinstance(rule.get("widths"), list)
            or any(type(width) is not int or width not in (32, 64) for width in rule["widths"])):
        raise PlanError("invalid signed_integer_view in ABI0 tail template")
    if skeleton not in rule["skeletons"]:
        return False
    pairs = {frozenset((f"{prefix}int{w}", f"{prefix}uint{w}"))
             for w in rule["widths"] for prefix in ("", "*")}
    changed = False
    for group in ("params", "results"):
        if len(a[group]) != len(b[group]):
            return False
        for src, dst in zip(a[group], b[group]):
            if src != dst:
                if frozenset((src, dst)) not in pairs:
                    return False
                changed = True
    return changed


def forward_entries(variants, sources):
    """核对两侧的独立来源，生成物化、编译、登记和离线重建共用的转发关系。"""
    if not any("forwarders" in v for v in variants):
        return []
    import c2plan9

    try:
        names = [c2plan9.parse_variant_signature(v)["go_name"] for v in variants]
    except c2plan9.TranspileError as exc:
        raise PlanError(f"invalid forwarder signature: {exc}") from exc
    reserved = set(names)
    if not isinstance(sources, dict) or len(names) != len(reserved):
        raise PlanError("duplicate forward target")
    rows = []
    for body, variant in zip(names, variants):
        specs = variant.get("forwarders", [])
        if not isinstance(specs, list):
            raise PlanError("expected a list of forwarders")
        for spec in specs:
            alias = spec.get("go_name") if isinstance(spec, dict) else None
            if not isinstance(alias, str) or not alias.isascii() or not IDENTIFIER.fullmatch(alias) or alias in reserved:
                raise PlanError(f"invalid or duplicate forwarder {alias!r}")
            reserved.add(alias)
            for symbol, key in ((body, "target_source"), (alias, "source")):
                claim = sources.get(symbol) or []
                if (not isinstance(claim, list) or len(claim) != 1 or not isinstance(claim[0], dict)
                        or not spec.get(key) or claim[0].get("function_id") != spec[key]
                        or claim[0].get("symbol") != symbol):
                    raise PlanError(f"forwarder {alias}: unique entry_sources required for {symbol}")
            if spec["source"] == spec["target_source"]:
                raise PlanError(f"forwarder {alias} cannot target itself")
            kind = spec.get("kind", "jump")
            if kind == "address":
                key, signature = "address_of", f"func {alias}() uintptr"
            elif kind == "jump":
                key = "forward_to"
                signature = "func " + alias + variant["go_sig"][variant["go_sig"].index("("):].strip()
                if "go_sig" in spec:
                    direct = variant.get("direct_entry") or {}
                    signature = spec["go_sig"]
                    if (direct.get("go_name") != body or direct.get("kernel")
                            or not _integer_view(alias, signature, variant["go_sig"], direct.get("skeleton"))):
                        raise PlanError(f"invalid integer forwarder signature for {alias}")
            else:
                raise PlanError(f"unknown ABI entry type {kind!r}")
            rows.append({"go_name": alias, "go_sig": signature, key: body,
                         "source": spec["source"], "target_source": spec["target_source"]})
    return rows


def forward_snapshot(manifest, record):
    """核对每个跳转或取址入口，只归档重建必需的声明、关系和模板摘要。"""
    sources = record.get("entry_sources") or {}
    expected = forward_entries(manifest.get("variants") or [], sources)
    entries = record.get("entries") or []
    actual = [e for e in entries if "forward_to" in e or "address_of" in e]
    if any("forward_to" in e and "address_of" in e for e in actual):
        raise PlanError("conflicting ABI entry types")
    recorded = (record.get("inputs") or {}).get("forward_template_sha256")
    if not expected and not actual and not recorded and "forward_template" not in manifest:
        return None
    template = manifest.get("forward_template")
    kinds = _template_kinds(manifest.get("variants") or [])
    valid = (isinstance(template, str) and kinds == {"jump"} or
             isinstance(template, dict) and set(template) == kinds
             and all(isinstance(v, str) and v for v in template.values()))
    if (not valid or not template or forward_template_sha256(template) != recorded
            or len(actual) != len(expected) or not expected):
        raise PlanError("forwarder template or entry count differs from the generation record")
    by_name = {e["go_name"]: e for e in entries}
    import c2plan9
    bodies = [(c2plan9.parse_variant_signature(v)["go_name"], v["go_sig"].strip()) for v in manifest["variants"]]
    seen = [(e["go_name"], e.get("go_sig")) for e in entries if "forward_to" not in e and "address_of" not in e]
    if len(by_name) != len(entries) or seen != bodies:
        raise PlanError("duplicate symbol or changed target signature in forwarder generation record")
    used = set()
    for row in expected:
        name, body = row["go_name"], row.get("address_of") or row["forward_to"]
        if body not in by_name or any(by_name.get(name, {}).get(k) != v for k, v in row.items()):
            raise PlanError(f"forwarder {name} does not match the recorded target or source")
        used.update((name, body))
    return {"entries": [{k: v for k, v in e.items() if k in ("go_name", "go_sig", "forward_to", "address_of", "source", "target_source")}
                        for e in entries],
            "entry_sources": {name: sources[name] for name in sorted(used)},
            "inputs": {"forward_template_sha256": recorded}}


def _independent_entry(contracts, signature, target, declarations):
    """只有两份声明都登记在同一组、各自有实现时才可按源端声明另编译入口。"""
    def selected(sig):
        matches = [(name, item["independent_group"]) for name, item in contracts.items()
                   if item.get("independent_group")
                   and compare_go_signatures(sig, item["go_sig"])["verdict"] == "compatible"]
        return matches[0] if len(matches) == 1 else None

    src, dst = selected(signature), selected(target)
    if not src or not dst or src[0] == dst[0] or src[1] != dst[1]:
        return None
    meta = json.loads(forward_template().with_name("meta.json").read_bytes())
    if _word_declarations(declarations, meta["word64_view"]):
        return {"entry_point": src[0], "go_sig": signature}


def _proven_forward(functions, hosts, rows, fid, body, target, *, skeleton=None, contracts=None):
    """同型尾跳返回 True，整数视图带独立声明，跨类型组返回独立编译的入口。"""
    source, dest = functions.get(fid), functions.get(body)
    if not source or not dest or dest["name"] != target["symbol"] or len(source["blocks"]) != 1:
        return False
    instructions = source["blocks"][0]["instructions"]
    if len(instructions) != 1 or fid == body or not isinstance(target.get("go_sig"), str):
        return False
    ins = instructions[0]
    if (ins.get("callee") != body or not plan9_frame.forwards_call(source, ins)
            or Path(source["file"]).parent != Path(dest["file"]).parent
            or plan9_frame.external_jump_targets(dest)):
        return False
    if (hosts.get(fid) or {}).get("package") != (hosts.get(body) or {}).get("package"):
        return False
    dest_layout = _entry_layout(dest, hosts.get(body), rows.get(body), target, typed=bool(skeleton))
    if dest_layout is None:
        return False
    if _entry_layout(source, hosts.get(fid), rows.get(fid), target, typed=bool(skeleton)) == dest_layout:
        # 两个 Go 文件可为不同的包选同一别名，签名文本相同不保证具名类型同一。
        return plan9_frame.frame_imports(hosts[fid]) == plan9_frame.frame_imports(hosts[body])
    # 纯尾跳不会重新解释值。仅对已逐条证明的直调主体，按原声明另核对两端帧。
    actual = (hosts.get(fid) or {}).get("signature")
    if (not skeleton or not isinstance(actual, str) or not actual.startswith("func(")
            or any(set(f.get("text_flags") or ()) != {"NOSPLIT"} for f in (source, dest))):
        return False
    alias = source["name"]
    signature = f"func {alias}{actual[4:]}"
    layout = _entry_layout(source, hosts.get(fid), rows.get(fid), {"go_sig": signature}, typed=True)
    if layout is None:
        return False
    if any([slot[1:] for slot in src] != [slot[1:] for slot in dst] for src, dst in zip(layout, dest_layout)):
        return False
    declarations = (hosts[fid], hosts[body])
    if _integer_view(alias, signature, target["go_sig"], skeleton, declarations=declarations):
        return signature
    return _independent_entry(contracts or {}, signature, target["go_sig"], declarations) or False


def _proven_address(functions, hosts, rows, fid, body, target):
    """返回同批实现的 ABI0 地址。取址与跳转分开证明，取址入口须有独立的 uintptr 帧。"""
    source, dest = functions.get(fid), functions.get(body)
    if (not source or not dest or fid == body or dest["name"] != target["symbol"]
            or Path(source["file"]).parent != Path(dest["file"]).parent
            or not hosts.get(fid) or not hosts.get(body) or hosts[fid].get("package") != hosts[body].get("package")
            or len(source["blocks"]) != 1 or not source.get("complete_instruction_order")
            or plan9_frame.frame_bytes(source) != 0
            or not set(source.get("text_flags") or []) <= plan9_frame.LEAF_ALLOWED
            or plan9_frame.external_jump_targets(dest)):
        return False
    ins = source["blocks"][0]["instructions"]
    if (len(ins) != 3 or [i.get("operation") for i in ins] != ["address", "copy", "return"]
            or any(i["gaps"] for i in ins) or ins[-1]["operands"]):
        return False
    stores = rows[fid]["sinks"]["abi_returns"]
    origin = stores[0].get("symbol_address") if len(stores) == 1 else None
    if not origin or origin["offset"] != 0:
        return False
    symbol = origin["symbol"]
    if symbol.get("package") or symbol.get("abi", "") not in ("", "ABI0"):
        return False
    matches = [f["id"] for f in functions.values()
               if f["goarch"] == source["goarch"] and f["name"] == symbol["name"]
               and Path(f["file"]).parent == Path(source["file"]).parent and plan9_frame.matches_target(f, symbol)]
    signature = {"go_sig": f"func {source['name']}() uintptr"}
    return (matches == [body] and _entry_layout(dest, hosts[body], rows[body], target) is not None
            and _entry_layout(source, hosts[fid], rows[fid], signature) == [[], [("uintptr", 0, 8)]])


def _slot_layout(fn, frame, *, width=None):
    """保留参数与返回槽的顺序，核对 Go 布局、TEXT 参数区和可选的目标宽度。"""
    if not frame or not frame.get("complete"):
        return None
    end = max((s["offset"] + s["size"] for k in ("params", "results") for s in frame[k]), default=0)
    if (width is not None and end != width) or not plan9_frame.matches_arg_size(fn, end):
        return None
    return [[(s["type"], s["offset"], s["size"]) for s in frame[key]] for key in ("params", "results")]


def _entry_layout(fn, host, row, target, *, typed=False):
    """转发与单站点直调都要求当前图、摘要、唯一宿主、帧布局和目标签名一致。"""
    import c2plan9

    if not fn or not host or not row or not isinstance(target.get("go_sig"), str):
        return None
    try:
        view = target.get("word_view")
        if typed and "slice_result" in target:
            return None
        width = c2plan9.parse_go_signature(c2plan9.word_abi_signature(target["go_sig"], view),
                                           slice_result=target.get("slice_result"))["argsize"]
    except c2plan9.TranspileError:
        return None
    symbol = fn["symbol"]
    frame = plan9_regions.applicable_frame(fn, host.get("frame"))
    if view is not None and (typed or plan9_whole.word_view(frame) != view or view["package"] != host.get("package")):
        return None
    saved = row.get("go_host") or {}
    if (symbol.get("linkage") != "package" or symbol.get("static") or symbol.get("package")
            or symbol.get("offset") or fn.get("macro_incomplete") or fn.get("has_stack_metadata") is not False
            or fn.get("goarch") != "amd64" or host.get("role") != "declaration"
            or host.get("goarch") != "amd64" or host.get("assembly") != [fn["id"]]
            or not host.get("package")
            or row.get("file") != fn["file"] or row.get("symbol") != fn["name"]
            or any(saved.get(k) != host.get(k) for k in ("file", "name", "signature", "package", "file_directives"))
            or host.get("name") != fn["name"]
            or compare_go_signatures(host.get("signature"), target["go_sig"])["verdict"] != "compatible"):
        return None
    layout = _slot_layout(fn, frame, width=width)
    if layout is None:
        return None
    if typed:
        # 按 go/types 逐槽比较，复用签名解析器归一 byte/rune，排除包内同名类型遮蔽。
        params, results = (", ".join(slot[0] for slot in group) for group in layout)
        resolved = f"func({params})" + (f" ({results})" if results else "")
        if compare_go_signatures(resolved, target["go_sig"])["verdict"] != "compatible":
            return None
    return layout


def _direct_spec(entry, rows, selections, registry):
    """从本轮重算的唯一站点与受管实现补齐计划，仍按完整入口校验。"""
    if "slice_result" in (entry.get("target") or {}):
        raise PlanError("slice_result must come from a verified whole-kernel site")
    if "word_view" in (entry.get("target") or {}):
        raise PlanError("word_view must come from a verified whole-kernel site")
    if "direct_asset" not in entry:
        return entry
    asset, sources, target = entry.get("direct_asset"), entry.get("sources"), entry.get("target")
    if (set(entry) - {"direct_asset", "sources", "target", "forward_sources", "address_sources"}
            or not isinstance(target, dict) or set(target) not in ({"asm_file", "march"}, {"asm_file", "march", "tier"})
            or not all(isinstance(s, str) and s.strip() for s in target.values())
            or not isinstance(asset, str) or not asset or not isinstance(sources, list)
            or len(sources) != 1 or not isinstance(sources[0], str)):
        raise PlanError("direct_asset requires a single source ID, an asset ID and target.asm_file, target.march and optional kernel tier")
    fid = sources[0]
    row = rows.get(fid) or {}
    host = row.get("go_host") or {}
    name, signature = host.get("name"), host.get("signature")
    kind, site_id = selections.get((fid, asset), ("", None))
    sites = [s for s in _sites(row) if s.get("site_id") == site_id] if site_id else []
    if (len(sites) != 1 or not name or name != row.get("symbol") or not isinstance(signature, str)
            or not signature.startswith("func(") or row.get("variant_role") == "redundant-x86-tier"):
        raise PlanError(f"direct_asset {asset}: {fid} needs a unique current full-entry site and named Go declaration")
    site = sites[0]
    contract = registry.get("operators", {}).get(asset, {}).get("semantic_contract") or {}
    if "slice_result" in contract:
        if (contract["slice_result"] != "prefix-of-first" or kind != "kernel" or site.get("whole_shape") != asset
                or "word_view" in site or "address_sources" in entry or "forward_sources" in entry):
            raise PlanError("slice result requires a direct whole kernel without forwarding")
        target = {**target, "slice_result": contract["slice_result"]}
    if "word_view" in site:
        if kind != "kernel" or "address_sources" in entry or "forward_sources" in entry:
            raise PlanError("unsigned word views require a single direct kernel entry")
        target = {**target, "word_view": site["word_view"]}
    if kind == "kernel":
        _, tier = _kernel_source(registry, asset, target.get("tier"))
        c_func = tier.get("c_func")
        if not c_func:
            raise PlanError(f"direct_asset {asset}: expected a kernel tier with a declared C entry")
    else:
        if "tier" in target:
            raise PlanError(f"direct_asset {asset}: tier only applies to a whole kernel")
        c_func = "impl_" + name
    return {
        "sources": sources,
        **{key: entry[key] for key in ("address_sources", "forward_sources") if key in entry},
        "target": {**target, "symbol": name, "go_sig": f"func {name}{signature[4:]}"},
        "c_func": c_func,
        "regions": [{"id": "direct", "region": FUNCTION_REGION, "source": kind, "asset": asset,
                     "operation": site["operation"], "site_id": site_id, "evidence": site["evidence"]}],
    }


def _required_reviews(entries, registry):
    """资产标注了指令和帧无法说明的调用前提。整核与骨架共用同一判定，转发和取址也须独立说明。"""
    required = {}
    for entry in entries:
        for region in entry.get("regions") or ():
            if not isinstance(region, dict) or region.get("source") not in ("skeleton", "kernel"):
                continue
            table = registry["optimizations"]["skeletons" if region["source"] == "skeleton" else "kernels"]
            review = entry_review(table.get(str(region.get("asset")), {}))
            if not review:
                continue
            for key in ("sources", "forward_sources", "address_sources"):
                ids = entry.get(key, [])
                for fid in ids if isinstance(ids, list) else ():
                    if isinstance(fid, str):
                        required.setdefault(fid, {})[region["asset"]] = review
    return required


def _require_package_evidence(cpg, package):
    """活动诊断可能遮住整个入口或同名声明。只有可定位到包外的诊断才可排除。"""
    for field, sources in (("diagnostics", "source_sha256"), ("host_diagnostics", "go_source_sha256")):
        issues = cpg.get(field, [])
        if not isinstance(issues, list):
            raise PlanError(f"invalid {field} in CPG")
        if not issues:
            continue
        files = cpg.get(sources) or {}
        dirs = {item.get("directory") for item in cpg.get("go_host_packages") or []}
        for issue in issues:
            name = issue.get("file") if isinstance(issue, dict) else None
            if not isinstance(name, str) or not name or Path(name).is_absolute() or ".." in Path(name).parts:
                raise PlanError(f"unlocated active {field} in CPG")
            owner = None
            if field == "host_diagnostics" and name in dirs:
                owner = Path(name)
            elif name in files:
                owner = Path(name).parent
            if owner is None or owner == package:
                raise PlanError(f"incomplete source evidence for {package}: {field} at "
                                f"{name}:{issue.get('line', 0)} ({issue.get('kind', 'unknown')})")


class _Validator:
    """逐入口、逐区域核对计划，收集失败项与待补信息。"""

    def __init__(self, work_dir: Path, plan: Dict[str, Any], project_root: Optional[Path] = None):
        self.work_dir = work_dir
        self.plan = plan
        self.direct_kernels: Set[str] = set()
        self.kernel_sources: Dict[str, str] = {}
        self.amd64_inputs: Set[Path] = set()
        self.selections: Dict[Tuple[str, str], Tuple[str, str]] = {}
        self.digests: Dict[Path, str] = {}
        self.layout_inputs = {}
        # 人工签收记录取自状态文件，run() 启动时读入；只做部分核对的调用方在没有签收记录时按未签收处理。
        self.signoffs: Dict[str, Any] = {}
        self.project_root = project_root
        self.failures: List[Dict[str, Any]] = []
        self.pending: List[Dict[str, Any]] = []
        self.reports: List[Dict[str, Any]] = []
        # 转发入口别名到它需要标量验证的来源：随物化记录固定，不进批次清单。
        self.forward_channels: Dict[str, List[str]] = {}

    @classmethod
    def from_file(cls, work_dir, path, project_root):
        digests = {}
        validator = cls(work_dir, _read_json(path, digests), project_root)
        validator.digests = digests
        return validator

    def fail(self, entry: str, region: str, source: str, expected: str, actual: Any, evidence: Any = None) -> None:
        self.failures.append({
            "entry": entry, "region": region, "source": source, "expected": expected,
            "actual": actual, "evidence": evidence,
        })

    def defer(self, entry: str, region: str, item: str, expected: str, actual: Any) -> None:
        """记录只有拿到更多输入才能核实的项目；物化前必须全部解决。"""
        self.pending.append({"entry": entry, "region": region, "item": item, "expected": expected, "actual": actual})

    def check_reviews(self):
        """仅复核证据位置、版本及记录完整性。调用约束是否成立须由迁移方判断。"""
        required = _required_reviews(self.plan["entries"], self.registry)
        reviews = self.plan.get("entry_reviews", {})
        if not isinstance(reviews, dict) or reviews.keys() - required.keys():
            self.fail("-", "-", "entry_reviews", "reviews keyed by required source IDs", reviews)
            return
        for fid, conditions in required.items():
            item = reviews.get(fid)
            if item is None or self.project_root is None:
                self.defer(fid, "-", "entry_reviews", conditions, "need source evidence and --project-root")
                continue
            try:
                if (not isinstance(item, dict) or set(item) != {"file", "line", "sha256", "reason"}
                        or not isinstance(item["reason"], str) or not item["reason"].strip()
                        or type(item["line"]) is not int or item["line"] < 1):
                    raise ValueError("expected a file, line, sha256 and reason")
                root = self.project_root.resolve()
                rel = Path(item["file"])
                path = root / rel
                if (rel.is_absolute() or ".." in rel.parts or path.resolve() != path or not path.is_file()
                        or rel.suffix not in {".go", ".s"} or _sha256(path) != item["sha256"]):
                    raise ValueError("expected a current project source and its digest")
                self.digests[path] = item["sha256"]
                with path.open("rb") as src:
                    if not next((line.strip() for i, line in enumerate(src, 1) if i == item["line"]), None):
                        raise ValueError("review line is missing or empty")
            except (OSError, TypeError, ValueError, RuntimeError) as exc:
                self.fail(fid, "-", "entry_reviews", conditions, str(exc))

    def check_plan_shape(self) -> None:
        plan = self.plan
        if plan.get("schema_version") != SCHEMA_VERSION:
            raise PlanError(
                f"plan schema_version must be {SCHEMA_VERSION}; version 1 plans did not check write-point coverage, "
                "wrappers or evidence ownership, so they cannot be materialized. Rewrite the plan with the current rules"
            )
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
        queries = plan.get("query_sources", [])
        if not isinstance(queries, list) or any(not isinstance(q, str) or not q for q in queries):
            raise PlanError("query_sources must be a list of source function IDs")

    def _read_analysis(self):
        briefs_path = self.work_dir / self.plan["briefs"]
        cpg_path = self.work_dir / self.plan["cpg"]
        briefs = _read_json(briefs_path, self.digests)
        cpg = _read_json(cpg_path, self.digests)
        _require_package_evidence(cpg, Path(self.plan["package"]))
        source_rows, source_functions = briefs.get("briefs") or [], cpg.get("functions") or []
        rows = {row["function_id"]: row for row in source_rows}
        functions = {fn["id"]: fn for fn in source_functions}
        if len(source_rows) != len(rows) or len(source_functions) != len(functions):
            raise PlanError("duplicate source function IDs in briefs or CPG")
        inactive = {item.get("function_id") for item in briefs.get("inactive") or [] if item.get("build_active") is False}
        if inactive & rows.keys() or any(fn.get("build_active") and fid in inactive
                                        for fid, fn in functions.items()):
            raise PlanError("conflicting active and inactive sources in analysis")
        scope_mode = briefs.get("scope") or "all"
        if scope_mode not in plan9_frame.SCOPE_MODES:
            raise PlanError(f"unsupported analysis scope mode: {scope_mode!r}")
        skipped_rows = [row for row in source_rows if row.get("scope_status") in ("out-of-scope", "hw-probe")]
        if skipped_rows:
            hosts = cpg.get("go_hosts") or []
            host_by_fn = {fid: h for h in hosts for fid in h.get("assembly") or ()}
            active_ids = {
                fn["id"] for fn in source_functions
                if fn.get("goarch") == "amd64" and fn.get("build_active") is not False
            }
            uses = brief._index_host_uses(
                hosts, cpg.get("package_function_value_uses") or (), active_ids, details=False,
                cross_calls=cpg.get("cross_package_calls") or (),
                cross_dispatches=cpg.get("cross_package_dispatches") or (),
                cross_value_uses=cpg.get("cross_package_value_uses") or (),
            )
            fwd_hosts, fwd_uses, fwd_inits = brief._collect_forwarded_scope_context(
                cpg, source_functions, active_ids, host_by_fn, uses,
            )
            for row in skipped_rows:
                fid = row["function_id"]
                fn = functions.get(fid)
                if not fn or fn.get("build_active") is False:
                    raise PlanError(f"unconfirmed out-of-scope source: {fid}")
                h = host_by_fn.get(fid, {})
                inits, cands = fwd_inits.get(fid, ([], []))
                merged_uses = brief._merge_found_uses(uses.get(fid), fwd_uses.get(fid))
                cs = brief._call_status(
                    merged_uses,
                    [*(h.get("var_init_calls") or ()), *inits],
                    [*(h.get("init_call_candidates") or ()), *cands],
                )
                info = plan9_frame.classify_function_scope(
                    fn, h, cs, scope=scope_mode, forwarded_host=fwd_hosts.get(fid),
                )
                if info["admitted"] or info["status"] != row.get("scope_status"):
                    raise PlanError(f"unconfirmed out-of-scope source: {fid}")
        if any(row.get("variant_role") == "redundant-x86-tier" for row in source_rows):
            # 冗余判定会免除整个来源的实现，先按当前分组规则复核。
            grouped = [dict(row) for row in source_rows]
            annotate_variant_families(grouped)
            for row, actual in zip(source_rows, grouped):
                if row.get("variant_role") == "redundant-x86-tier" and actual["variant_role"] != row["variant_role"]:
                    raise PlanError(f"unconfirmed redundant source: {row['function_id']}")
        self.amd64_inputs = {Path(fn["file"]) for fn in functions.values()
                             if fn.get("file") and fn.get("goarch") == "amd64"}
        # 只有 DATA、空文件、条件展开后没有 TEXT 等输入不能由函数清单反推。
        represented = {fn.get("file") for fn in functions.values()}
        self.amd64_inputs.update(Path(name) for name in cpg.get("source_sha256") or () if name not in represented)
        registry_sha256 = registry_digest()
        if (briefs.get("schema_version") != 6 or briefs.get("assets_sha256") != registry_sha256
                or briefs.get("analysis_assets_sha256") != evidence.assets_digest()
                or briefs.get("engine_sha256") != evidence.engine_digest()):
            raise PlanError("unversioned or stale matching evidence; regenerate analysis and matching")
        if "analysis_index_sha256" in briefs:
            if self.digests[cpg_path] != briefs.get("cpg_sha256"):
                raise PlanError("migration briefs and CPG refer to different inputs")
            source_index = _read_json(cpg_path.parent / "index.json", self.digests)
            if (self.digests[cpg_path.parent / "index.json"] != briefs["analysis_index_sha256"]
                    or source_index["build_context"] != cpg["build_context"]):
                raise PlanError("matching evidence refers to a different analysis")
        self.registry = load_registry(ASSETS_DIR)
        # 带 C 入口契约的整核和原语、骨架一起复算。即便站点被删除，也不能沿用旧候选。
        self.direct_kernels = {key for key, meta in self.registry["optimizations"]["kernels"].items()
                               if any("c_func" in tier for tier in meta["tiers"].values())}
        for row in rows.values():
            row["candidates"] = [item for item in row["candidates"] if item["id"] not in self.direct_kernels]
            if _sites(row):
                verified = match_function(fn_info_from_brief_row(row), self.registry)
                if verified["migration_route"] == "c2plan9-skeleton":
                    for item in verified["candidates"]:
                        if item.get("entry_point") and item.get("entry_site_id"):
                            self.selections[row["function_id"], item["id"]] = ("skeleton", item["entry_site_id"])
                kernel = verified["matched_standard_kernel"]
                if kernel in self.direct_kernels and verified["migration_route"] == "standard-kernel":
                    spec = self.registry["operators"][kernel].get("applicability") or {}
                    # 局部模式可能只作佐证，整核操作仍须在全部事实中唯一定位。
                    sites = [s for s in _sites(row) if s["operation"] in spec.get("requires_operations", ())]
                    if len(sites) == 1 and sites[0].get("certainty") == "observed":
                        self.selections[row["function_id"], kernel] = ("kernel", sites[0]["site_id"])
                row["candidates"] = [item for item in row["candidates"] if item["kind"] not in ("primitive", "skeleton")]
                row["candidates"].extend(item for item in verified["candidates"]
                                         if item["kind"] in ("primitive", "skeleton") or item["id"] in self.direct_kernels)
        inputs = {
            "briefs_sha256": self.digests[briefs_path], "cpg_sha256": self.digests[cpg_path],
            "registry_sha256": registry_sha256,
        }
        return cpg, rows, functions, inactive, inputs

    def _rebuild_graph(self, cpg, rows):
        # 仅用摘要重算原语会漏掉被删掉的间接消费者。在放行前从原始指令图独立核对。
        from plan9_binding import binding_mismatches
        from plan9_api import graph_for_analysis
        # CPG 只属于本次校验。入口检查已读过原图，后续只需源文件清单和重建后的函数。
        current = graph_for_analysis(cpg, consume=True, syntax_nodes=False)
        hosts = {}
        for host in (current or {}).get("go_hosts", []):
            for fid in host.get("assembly", ()):
                hosts[fid] = host if fid not in hosts else None
        for fid, missing in binding_mismatches(current, rows, self.registry, hosts, self.kernel_sources):
            self.fail("-", "-", fid, "binding evidence consistent with the current CPG",
                      f"{missing}; regenerate briefs from the current extraction")
        return current, hosts

    def _check_ordinary(self, claimed, rows, functions):
        for fid in sorted(claimed):
            targets = plan9_frame.external_jump_targets(functions.get(fid, {}))
            recorded = ((rows.get(fid) or {}).get("fingerprints") or {}).get("external_jump_targets")
            if targets or recorded:
                self.fail("-", "-", fid, "review-control-flow: prove a direct transfer with forward_sources",
                          targets or recorded)
            if any(s.get("symbol_address") for s in ((rows.get(fid) or {}).get("sinks") or {}).get("abi_returns", [])):
                self.fail("-", "-", fid, "review-symbol-address: require address_sources and a verified target", "ordinary entry")

    def _check_output(self, asm_file):
        if Path(asm_file) in self.amd64_inputs:
            raise PlanError(f"ARM64 output would overwrite AMD64 input: {asm_file}")

    def _verify_inputs(self, cpg, *, scratch=None):
        from plan9_api import verify_asm_peers, verify_replay_sources

        if not verify_replay_sources(self.project_root, cpg):
            raise ValueError("source file set or source digest missing")
        package = Path(self.plan["package"])
        if not any(item.get("goarch") == "amd64" and item.get("sources")
                   and Path(item["directory"]) == package for item in cpg.get("go_host_packages") or ()):
            raise ValueError(f"missing AMD64 Go package file set for {package}")
        peers = verify_asm_peers(self.project_root, self.work_dir, cpg, {package}, scratch=scratch,
                                 build_go=confirmed_build_go(self.work_dir))
        if any({"word_view", "slice_result"}.intersection(e.get("target") or {}) for e in self.plan["entries"]):
            from plan9_api import recorded_digests

            for item in cpg["go_host_packages"]:
                if Path(item["directory"]) == package:
                    for relative, digest in recorded_digests(item).items():
                        path = self.project_root / relative
                        self.digests[path] = digest
                        self.layout_inputs["layout:" + relative] = {"path": str(path), "sha256": digest}

        return peers

    def run(self) -> Dict[str, Any]:
        self.check_plan_shape()
        self.signoffs = self._load_signoffs()
        cpg, rows, functions, inactive, inputs = self._read_analysis()
        original = self.plan
        entries = []
        for pos, spec in enumerate(original["entries"]):
            try:
                entry = _direct_spec(spec, rows, self.selections, self.registry)
            except PlanError as exc:
                self.fail(f"entries[{pos}]", "-", "direct_asset", str(exc), spec.get("direct_asset"))
                continue
            entries.append(entry)
        self.plan = {**original, "entries": entries}
        for entry in entries:
            self.check_entry(entry, rows, functions, inactive)

        current, hosts = self._rebuild_graph(cpg, rows)

        # 每个需要迁移的源函数都要有入口认领；被归为冗余 x86 档位的变体与未生效的汇编除外。
        claimed = {source for entry in self.plan["entries"] for source in entry.get("sources") or []}
        self.check_source_entries(current, rows, functions, claimed, cpg, hosts)
        self.check_reviews()
        queries = self.plan.get("query_sources", [])
        if queries:
            if len(queries) != len(set(queries)):
                self.fail("-", "-", "query_sources", "distinct source function IDs", queries)
            elif any(q in claimed or q not in rows or q in inactive for q in queries):
                self.fail("-", "-", "query_sources", "active, unclaimed source queries from the briefs", queries)
            elif self.project_root is None:
                self.defer("-", "-", "query_sources", "current source dispatch evidence", "missing --project-root")
            else:
                from plan9_api import verify_query_sources
                try:
                    verify_query_sources(self.project_root, self.work_dir, cpg, self.plan["package"],
                                         queries, self.plan["entries"], build_go=confirmed_build_go(self.work_dir))
                except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                    self.fail("-", "-", "query_sources", "verified source-only dispatch", str(error))
        for function_id, row in rows.items():
            if (row.get("variant_role") == "redundant-x86-tier"
                    or row.get("scope_status") in ("out-of-scope", "hw-probe")
                    or function_id in inactive):
                continue
            if function_id not in claimed and function_id not in queries:
                self.fail("-", "-", row["symbol"], "an entry claims the source symbol", "no entry lists it as a source")
        # 不让完整图、摘要或函数证据跨入编译阶段。只保留生成记录所需的来源。
        packages = {hosts[fid]["package"] for fid in claimed if (hosts.get(fid) or {}).get("package")}
        if len(packages) > 1:
            self.fail("-", "-", "package", "one Go package for the batch", sorted(packages))
        self.package_name = next(iter(packages), Path(self.plan["package"]).name)
        self.origins = {fid: {"file": row.get("file", ""), "symbol": row["symbol"].lstrip("·")}
                        for fid, row in rows.items() if fid in claimed}
        # 冗余档位随它的参考一起交付；计划单独认领的不算在内。
        self.merged = {owner: [{"function_id": row["function_id"], "file": row.get("file", ""), "symbol": row["symbol"].lstrip("·")}
                               for row in found if row["function_id"] not in claimed]
                       for owner, found in merged_variants(list(rows.values())).items()}
        for entry in entries:
            for field in ("word_view", "slice_result"):
                if field in (entry.get("target") or {}):
                    self.origins[entry["sources"][0]][field] = entry["target"][field]
        return {
            "schema_version": self.plan["schema_version"],
            "passed": not self.failures,
            "package": self.plan["package"],
            "plan_digest": digest_of({"plan": original, "inputs": inputs}),
            "inputs": inputs,
            "entries": self.reports,
            "failures": self.failures,
            "pending": self.pending,
        }

    def check_source_entries(self, current, rows, functions, claimed, cpg, hosts):
        """外跳没有本地写点。不能只靠写点覆盖就让空 C 函数认领这些来源。"""
        self._check_ordinary(claimed, rows, functions)
        transfers = any(key in e for e in self.plan["entries"] for key in ("forward_sources", "address_sources"))
        if not transfers and not self.kernel_sources and not any(r.get("entry_point") for rep in self.reports for r in rep["regions"]):
            return
        if len(self.plan["entries"]) != len(self.reports):
            return  # 入口形状错误已经报告，不能将后续证明错配给其他入口。
        requirement = ("address_sources" if any("address_sources" in e for e in self.plan["entries"]) else
                       "forward_sources" if transfers else "entry_contracts")
        if self.project_root is None:
            self.defer("-", "-", requirement, "current source evidence", "missing --project-root")
        else:
            try:
                self._verify_inputs(cpg)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.fail("-", "-", requirement, "verify current Go and assembly inputs", str(exc))
        fresh = {fn["id"]: fn for fn in (current or {}).get("functions", []) if fn.get("build_active")}
        names = {e["target"]["symbol"] for e in self.plan["entries"] if (e.get("target") or {}).get("symbol")}
        for entry, report in zip(self.plan["entries"], self.reports):
            target = entry["target"]
            name = target["symbol"]
            if any(r.get("entry_point") or r["asset"] in self.direct_kernels for r in report["regions"]):
                self.check_direct_entry(entry, report, fresh, hosts, rows)
            for key, prove, expected in (
                ("forward_sources", _proven_forward, "unique same-package zero-frame ABI0 jump to this body"),
                ("address_sources", _proven_address, "unique same-package ABI0 address of this body"),
            ):
                aliases = entry.get(key, [])
                if not isinstance(aliases, list) or not all(isinstance(fid, str) and fid for fid in aliases):
                    self.fail(name, "-", key, "a list of source function IDs", aliases)
                    continue
                for fid in aliases:
                    srcs = entry.get("sources") or []
                    body = srcs[0] if len(srcs) == 1 else None
                    alias = fresh.get(fid, {}).get("name", "")
                    options = {}
                    if key == "forward_sources" and len(report["regions"]) == 1:
                        region = report["regions"][0]
                        if region.get("entry_point"):
                            options["skeleton"] = region["asset"]
                            meta = self.registry["optimizations"]["skeletons"][region["asset"]]
                            options["contracts"] = meta.get("entry_contracts")
                    if (fid in claimed or fid not in rows or body not in rows or entry.get("wrapper")
                            or alias in names or not alias.isascii() or not IDENTIFIER.fullmatch(alias)
                            or not (proof := prove(fresh, hosts, rows, fid, body, target, **options))):
                        self.fail(name, "-", fid, f"{key}: {expected}", alias or "unresolved")
                        continue
                    claimed.add(fid)
                    names.add(alias)
                    spec = {"go_name": alias, "source": fid, "target_source": body}
                    if pending := self.channel_c_sources([fid], rows):
                        self.forward_channels[alias] = pending
                    if isinstance(proof, dict):
                        report.setdefault("independent", []).append({**spec, **proof})
                        continue
                    if key == "address_sources":
                        spec["kind"] = "address"
                    elif isinstance(proof, str):
                        spec["go_sig"] = proof
                    report.setdefault("forwarders", []).append(spec)

    def check_direct_entry(self, entry, report, functions, hosts, rows):
        """整核与直调骨架共同核对原始参数和全部指令。直调骨架须符合登记的控制流。"""
        sources = entry["sources"]
        fid = sources[0] if len(sources) == 1 else None
        fn = functions.get(fid) or {}
        blocks = fn.get("blocks") or []
        target = entry["target"]
        regions = entry["regions"]
        asset = regions[0].get("asset") if len(regions) == 1 else None
        kernel = asset in self.direct_kernels
        if kernel:
            tier_name = target.get("tier")
            _, tier = _kernel_source(self.registry, asset, tier_name) if isinstance(tier_name, (str, type(None))) else (None, {})
            march = target.get("march")
            if (not isinstance(march, str) or not march.strip() or not tier.get("c_func")
                    or tier["c_func"] != entry.get("c_func")):
                self.fail(target["symbol"], "-", "kernel", "the selected kernel tier, C entry and features", asset)
            elif missing := _missing_tier_features(tier, march):
                self.fail(target["symbol"], "-", "kernel", f"kernel tier {asset} requires {', '.join(sorted(missing))}", march)
        flow = self.registry["optimizations"]["skeletons"].get(asset, {}).get("entry_flow", "straight-line")
        shape = (plan9_frame.retry_path(fn) is not None if flow == "retry-on-failure"
                 else flow == "straight-line" and len(blocks) == 1)
        if (not fn or fn["name"] != target["symbol"] or not (kernel or shape) or len(regions) != 1
                or len(report["regions"]) != 1 or regions[0].get("region") != FUNCTION_REGION
                or not plan9_frame.plain_entry(fn, kernel=kernel) or entry.get("wrapper") or entry.get("defines") or "c_file" in entry
                or set(regions[0].get("evidence") or []) != _instruction_ids(fn)
                or _entry_layout(fn, hosts.get(fid), rows.get(fid), target, typed=not kernel) is None):
            self.fail(target["symbol"], "-", "entry_contracts", "one complete source block, proven retry loop or whole kernel with the original Go frame, no c_file, wrapper or macros", sources)

    def check_entry(self, entry: Dict[str, Any], rows: Dict[str, Dict[str, Any]], functions: Dict[str, Dict[str, Any]], inactive: Set[str]) -> None:
        target = entry.get("target") or {}
        name = str(target.get("symbol") or entry.get("c_func") or "<entry>")
        if not isinstance(entry.get("strict_fp", False), bool):
            self.fail(name, "-", "strict_fp", "boolean", entry["strict_fp"])
        if not IDENTIFIER.fullmatch(str(target.get("symbol") or "")):
            self.fail(name, "-", "target", "a valid Go symbol name", target.get("symbol"))
            return
        asm_file = str(target.get("asm_file") or "")
        package = self.plan["package"]
        self._check_output(asm_file)
        # 目标文件必须落在计划声明的包里，避免把入口写进别的包。
        if not asm_file or Path(asm_file).parent.as_posix() != package:
            self.fail(name, "-", "target", f"asm_file directly under {package}", asm_file)
        target_sig = str(target.get("go_sig") or "")
        self.check_named_signature(name, target)
        sources = [str(source) for source in entry.get("sources") or []]
        if not sources:
            self.fail(name, "-", "sources", "at least one source function", "none")
        wrapper = entry.get("wrapper") if isinstance(entry.get("wrapper"), dict) else {}
        declared = bool(wrapper.get("file") or wrapper.get("function"))
        needs_wrapper = False
        for source in sources:
            row = rows.get(source)
            if source in inactive:
                self.fail(name, "-", "sources", "a source active in this build", source)
                continue
            if row is None:
                self.fail(name, "-", "sources", "a function_id from the briefs", source)
                continue
            if Path(row.get("file") or "").parent.as_posix() != package:
                self.fail(name, "-", source, f"a source file under {package}", row.get("file"))
            # 入口直接替换源函数时签名必须一致；不一致时经由 Go 包装层适配。
            signature = compare_go_signatures((row.get("go_host") or {}).get("signature"), target_sig)
            if signature["verdict"] != "compatible":
                needs_wrapper = True
                if not declared:
                    self.fail(
                        name, "-", source, "target go_sig compatible with the source signature, or a declared wrapper",
                        signature["detail"], row["go_host"].get("signature"),
                    )
        wrapper_report: Dict[str, Any] = {"declared": declared, "verified": False}
        if declared:
            wrapper_report = self.check_wrapper(name, wrapper, target_sig, sources, rows)
        report = {"entry": name, "sources": sources, "wrapper": wrapper_report, "regions": [], "coverage": None}
        # 通道 C 的来源按当前事实复算并随报告固定：物化记录、登记与门禁据此判断入口是否需要标量验证记录。
        pending = self.channel_c_sources(sources, rows)
        if pending:
            report["channel_c_sources"] = pending
        scalar = self.check_scalar_oracle(name, entry, sources, rows, pending)
        if scalar:
            report["scalar_oracle"] = scalar
        self.reports.append(report)
        regions = entry.get("regions") or []
        if not regions:
            self.fail(name, "-", "regions", "at least one region bound to an implementation", "none")
            return
        self.check_regions(name, entry, regions, sources, rows, functions, report)

    def check_named_signature(self, name: str, target: Dict[str, Any]) -> None:
        """目标签名必须是 c2plan9 能解析的具名签名，函数名与入口符号一致。"""
        try:
            import c2plan9

            abi = c2plan9.word_abi_signature(str(target.get("go_sig") or ""), target.get("word_view"))
            parsed = c2plan9.parse_go_signature(abi, slice_result=target.get("slice_result"))
        except Exception as exc:  # c2plan9 用 TranspileError 报告不支持的签名
            self.fail(name, "-", "target", "a named Go signature that c2plan9 accepts", f"{type(exc).__name__}: {exc}")
            return
        if parsed["go_name"] != target.get("symbol"):
            self.fail(name, "-", "target", "a named Go signature whose name equals target.symbol", parsed["go_name"])

    def check_wrapper(self, name: str, wrapper: Dict[str, Any], target_sig: str, sources: List[str],
                      rows: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """核对包装层：当前构建下带标签的真实文件与函数、签名与来源一致、调用目标入口并完成参数转换。"""
        symbol = str(next((entry["target"]["symbol"] for entry in self.plan["entries"] if str((entry.get("target") or {}).get("symbol")) == name), ""))
        where = "wrapper"
        report: Dict[str, Any] = {"declared": True, "file": wrapper.get("file"), "function": wrapper.get("function"), "verified": False}
        if not (wrapper.get("file") and wrapper.get("function")):
            self.fail(name, where, "-", "wrapper file and function", wrapper)
            return report
        if self.project_root is None:
            self.defer(name, where, f"wrapper {wrapper['file']}:{wrapper['function']}", "verify the wrapper under the project root",
                       "validate was run without --project-root")
            return report
        path = self.project_root / str(wrapper["file"])
        if not path.is_file():
            self.fail(name, where, "-", "a wrapper file that exists under the project root", str(path))
            return report
        text = path.read_text(encoding="utf-8", errors="replace")
        builds = re.findall(r"^//go:build (.+)$", text, re.M)
        if builds and not re.search(r"(^|\s)arm64(\s|$)", builds[0]):
            self.fail(name, where, "-", "a wrapper file active under arm64", builds[0])
        if builds and not re.search(r"!noasmtest", builds[0]):
            self.fail(name, where, "-", "a wrapper file excluded from the noasmtest baseline build", builds[0])
        function = _go_function(text, str(wrapper["function"]))
        if function is None:
            self.fail(name, where, "-", "a wrapper function with a body", wrapper["function"])
            return report
        before = len(self.failures)
        target = parse_go_signature(target_sig) or {"params": []}
        counts = _argument_counts(function["body"], symbol)
        if not counts:
            self.fail(name, where, wrapper["function"], "call the target symbol from the wrapper", f"no call to {symbol}")
        elif any(count != len(target["params"]) for count in counts):
            self.fail(name, where, wrapper["function"], f"pass the parameters of the target ({len(target['params'])})", counts)
        for source in sources:
            verdict = compare_go_signatures(f"func({','.join(function['params'])})({','.join(function['results'])})",
                                            (rows.get(source) or {}).get("go_host", {}).get("signature"))
            if verdict["verdict"] != "compatible":
                self.fail(name, where, source, "a wrapper signature compatible with the source signature", verdict["detail"])
        report.update(verified=len(self.failures) == before, calls=symbol if counts else "", arguments=counts)
        return report

    def channel_c_sources(self, sources: List[str], rows: Dict[str, Dict[str, Any]]) -> List[str]:
        """没有可用 C 参考、须先还原并验证标量 C 的来源。

        通道按当前事实复算，不沿用摘要里存的结论；摘要与复算不一致时按通道 C 处理。整核直出与通过准入的
        Go 参考都不需要标量验证记录。
        """
        pending = []
        for source in sources:
            row = rows.get(source)
            if row is None:
                continue
            channel = row.get("channel")
            if channel != "A" and match_function(fn_info_from_brief_row(row), self.registry).get("channel") != "B":
                pending.append(source)
        return pending

    def check_scalar_oracle(
        self, name: str, entry: Dict[str, Any], sources: List[str], rows: Dict[str, Dict[str, Any]],
        pending: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """核对通道 C 入口声明的标量还原记录；记录可有可无，声明了就必须自洽且能举证。

        `scalar_verified` 须附通过对拍回执并覆盖这些来源；`signed-off` 须在状态文件里有人工签收，计划里不能自写签收。
        `pending` 与 `needs-human-signoff` 是如实声明的中间状态，计划照常物化，由发布门禁拦截。
        没有记录时返回 None：是否放行由 `state_manager.py entry` 与 `gate` 按物化记录里的 `channel_c_entries` 判断，
        这里不强制。`pending` 是调用方已算出的通道 C 来源，省略时在这里复算。
        """
        if pending is None:
            pending = self.channel_c_sources(sources, rows)
        record = entry.get("scalar_oracle")
        if not pending:
            if record is not None:
                self.fail(name, "-", "scalar_oracle", "no scalar oracle record on an entry with a direct kernel or a Go reference", record)
            return None
        if record is None:
            return None
        problem = oracle_record_shape(record)
        status = str(record.get("verification_status") or "") if isinstance(record, dict) else ""

        def recorded_file(key: str) -> Optional[Path]:
            """记录引用的文件须是工作目录内的现有文件；摘要记入本次校验，物化结束前不得改动。"""
            nonlocal problem
            path = Path(str(record.get(key) or ""))
            if not str(path) or path.is_absolute() or ".." in path.parts or not (self.work_dir / path).is_file():
                problem = f"{key} must be an existing file under the work dir: {path or '<empty>'}"
                return None
            self.digests[self.work_dir / path] = _sha256(self.work_dir / path)
            return self.work_dir / path

        if problem is None and record.get("scalar_oracle_src"):
            recorded_file("scalar_oracle_src")
        if problem is None and status == "verified":
            receipt = recorded_file("oracle_receipt") if record.get("oracle_receipt") else None
            if problem is None:
                problem = (oracle_receipt_problem(receipt, record, function_ids=pending) if receipt
                           else "verification_status verified needs oracle_receipt (the differential result)")
        if problem is None and status == "signed-off":
            problem = signoff_complete((self.signoffs or {}).get(f"{self.plan['package']}/{name}"))
        if problem:
            self.fail(name, "-", "scalar_oracle", "a self-consistent scalar.c record with its evidence", problem)
            return None
        summary = {key: record.get(key) for key in ("scalar_oracle_src", "oracle_mode", "verification_status", "scalar_verified",
                                                     "review_required", "oracle_receipt", "signoff")}
        summary["sources"] = pending
        return summary

    def _load_signoffs(self) -> Dict[str, Any]:
        """人工签收只由 `state_manager.py signoff` 写入状态文件；状态文件不存在或读不出时没有签收。"""
        from state_manager import load_state, state_path

        path = state_path(self.work_dir)
        if not path.is_file():
            return {}
        try:
            signoffs = load_state(self.work_dir).get("signoffs") or {}
        except (OSError, ValueError, KeyError, TypeError):
            return {}
        return signoffs if isinstance(signoffs, dict) else {}

    def check_regions(self, name: str, entry: Dict[str, Any], regions: List[Dict[str, Any]], sources: List[str],
                      rows: Dict[str, Dict[str, Any]], functions: Dict[str, Dict[str, Any]], report: Dict[str, Any]) -> None:
        kinds = [self.region_kind(region) for region in regions]
        report["coverage"] = self.coverage(name, sources, rows, functions, regions, kinds)
        if any(kind == "kernel" for kind in kinds) and (sum(kind == "kernel" for kind in kinds) != 1 or len(regions) != 1):
            # 整核替换与局部自写不能混在同一个入口：一个入口只允许一个整核。
            self.fail(name, "-", "regions", "every region bound to the same kernel, or none",
                      sorted({str(region.get("source")) for region in regions}))
            return
        if len(regions) != 1 and any(region.get("source") == ADOPTED and region.get("region") == FUNCTION_REGION for region in regions):
            self.fail(name, "-", "regions", f"an {ADOPTED} function region on its own, or {ADOPTED} loop regions with segment receipts", kinds)
            return
        for region, kind in zip(regions, kinds):
            self.check_region(name, entry, region, kind, sources, rows, functions, report, regions)
        self.check_site_owners(name, report)

    def check_site_owners(self, name: str, report: Dict[str, Any]) -> None:
        """一个来源的同一站点只能由一个库区域绑定，两个区域同时占用时不得计为两次复用。"""
        owners: Dict[Tuple[str, str], List[str]] = {}
        for verdict in report["regions"]:
            if verdict["kind"] in LIBRARY_SOURCES and verdict.get("site_id"):
                owners.setdefault((verdict["source"], verdict["site_id"]), []).append(str(verdict["region"]))
        for (source, site_id), regions in sorted(owners.items()):
            if len(regions) > 1:
                self.fail(name, ",".join(sorted(set(regions))), source, "each source site bound by one library region", site_id,
                          sorted(set(regions)))

    @staticmethod
    def region_kind(region: Dict[str, Any]) -> str:
        """区域类别：kernel（整函数）、slice、loop、function 或 body。"""
        region_id = str(region.get("region") or "")
        if region.get("source") == "kernel":
            return "kernel"
        if region_id.startswith("slice-"):
            return "slice"
        return region_id if region_id in (FUNCTION_REGION, BODY_REGION) else "loop"

    def region_blocks(self, row: Dict[str, Any], function: Optional[Dict[str, Any]], region_id: str, declared: List[str]) -> Set[str]:
        """区域覆盖的块：循环取全部块（含嵌套循环），function 取可达块，body 取未被声明循环覆盖的可达块。"""
        loops = {item["id"]: item for item in row["regions"]}
        if region_id in loops:
            return set(loops[region_id]["all_blocks"])
        reachable = set((function or {}).get("reachable_blocks") or [])
        if region_id == FUNCTION_REGION:
            return reachable
        if region_id == BODY_REGION:
            for loop_id in declared:
                if loop_id in loops:
                    reachable -= set(loops[loop_id]["all_blocks"])
        return reachable

    def coverage(self, name: str, sources: List[str], rows: Dict[str, Dict[str, Any]], functions: Dict[str, Dict[str, Any]],
                 regions: List[Dict[str, Any]], kinds: List[str]) -> Dict[str, Any]:
        """逐个来源核对：每个返回槽写入与状态写入恰好由一个区域负责。嵌套循环取最内层的声明区域。"""
        summary = {"write_points": 0, "covered": 0, "uncovered": [], "double_claimed": []}
        # 整核的 `function` 区域覆盖全部写点；切片不拥有写点，只说明一处计算的实现来源。
        declared = [str(region.get("region") or "") for region, kind in zip(regions, kinds) if kind != "slice"]
        for source in sources:
            row = rows.get(source)
            if row is None:
                continue
            function = functions.get(source)
            blocks = {region_id: self.region_blocks(row, function, region_id, declared) for region_id in set(declared)}
            loops = {item["id"] for item in row["regions"]}
            writes = [item["instruction"] for item in row["sinks"]["state_writes"]] + [item["instruction"] for item in row["sinks"]["abi_returns"]]
            for write in writes:
                block = write.split("/")[0]
                owners = sorted(region_id for region_id, owned in blocks.items() if block in owned)
                if len(owners) > 1:
                    innermost = min((region_id for region_id in owners if region_id in loops), key=lambda rid: len(blocks[rid]), default=None)
                    owners = [innermost] if innermost else owners
                summary["write_points"] += 1
                if not owners:
                    summary["uncovered"].append({"source": source, "instruction": write})
                elif len(owners) > 1:
                    summary["double_claimed"].append({"source": source, "instruction": write, "regions": owners})
                else:
                    summary["covered"] += 1
        if summary["uncovered"]:
            # 漏掉的写点全部列出：模型要据此补区域，不是只给一个数量。
            self.fail(name, "-", ",".join(sorted({item["source"] for item in summary["uncovered"]})),
                      "regions that cover every observable write point",
                      f"{len(summary['uncovered'])} write point(s) belong to no region", summary["uncovered"])
        if summary["double_claimed"]:
            self.fail(name, "-", "-", "each observable write point owned by exactly one region", summary["double_claimed"][:6])
        return summary

    def check_region(self, name: str, entry: Dict[str, Any], region: Dict[str, Any], kind: str, sources: List[str],
                     rows: Dict[str, Dict[str, Any]], functions: Dict[str, Dict[str, Any]], report: Dict[str, Any],
                     regions: List[Dict[str, Any]]) -> None:
        region_id = str(region.get("region") or "")
        source_kind = str(region.get("source") or "")
        label = region_id or "<region>"
        if source_kind not in SOURCES:
            self.fail(name, label, "source", f"one of {', '.join(SOURCES)}", source_kind)
            return
        applied = [str(item) for item in (region.get("functions") or sources)]
        if region.get("functions") is not None and (not applied or not set(applied) <= set(sources)):
            self.fail(name, label, "functions", "a non-empty subset of the entry sources", applied)
            return
        features = _march_features(str((entry.get("target") or {}).get("march") or ""))
        asset = str(region.get("asset") or "")
        operation = str(region.get("operation") or "")
        declared = [str(item.get("region") or "") for item in regions]
        checked, verdicts = 0, []
        for source in applied:
            row = rows.get(source)
            function = functions.get(source)
            if row is None:
                continue
            if kind == "kernel" and region_id != FUNCTION_REGION:
                self.fail(name, label, source, "the `function` region for a whole-kernel replacement", region_id)
            known = {item["id"] for item in row["regions"]} | {
                f"slice-{key}" for fact in _sites(row) for key in (fact["site_id"], fact["operation"])}
            if region_id not in known and region_id not in (FUNCTION_REGION, BODY_REGION):
                self.fail(name, label, source, "a region or slice id from the brief", region_id, sorted(known)[:12])
                continue
            evidence = [str(item) for item in (region.get("evidence") or [])]
            missing = [item for item in evidence if item not in _instruction_ids(function)]
            if not evidence:
                self.fail(name, label, source, "at least one evidence instruction", "none")
            elif missing:
                self.fail(name, label, source, "evidence instructions that exist in the function", missing)
            checked += 1
            verdict = {"region": region_id, "source": source, "kind": source_kind, "asset": asset, "applicability": "ok", "notes": []}
            if source_kind in LIBRARY_SOURCES:
                blocks = self.region_blocks(row, function, region_id, declared)
                self.check_library_binding(name, label, source, row, region, operation, evidence, features, verdict, blocks)
            elif source_kind == ADOPTED:
                self.check_adopted_kernel(name, label, source, entry, region)
            else:
                self.check_own_code(name, label, source, row, region, operation, verdict, function, declared, features)
            verdict["sources_checked"] = checked
            verdicts.append(verdict)
        report["regions"].extend(verdicts)

    def check_adopted_kernel(self, name: str, label: str, source: str, entry: Dict[str, Any], region: Dict[str, Any]) -> None:
        """对拍认定的内核：回执、C 源、资产与目标特性须仍是认定时的那一份。

        整函数区域的 C 源就是入口的 C；循环段区域的 C 源是一个头文件，入口是否调用它由 `materialize` 按语法树核对。
        """
        path = Path(str(region.get("receipt") or ""))
        if not path.name or path.is_absolute() or ".." in path.parts or not (self.work_dir / path).is_file():
            self.fail(name, label, source, "an adoption receipt under the work dir", region.get("receipt"))
            return
        receipt = _read_json(self.work_dir / path, self.digests)
        selected = receipt.get("selected") or {}
        whole = region.get("region") == FUNCTION_REGION
        c_file = self.work_dir / str((entry if whole else selected).get("c_file") or "")
        tier = ((self.registry["optimizations"]["kernels"].get(str(region.get("asset"))) or {}).get("tiers") or {}).get(region.get("tier"))
        expected = {
            "status": ("adopted", receipt.get("status")),
            "segment": (not whole, bool(receipt.get("segment"))),
            "package": (self.plan["package"], receipt.get("package")),
            "registry_sha256": (registry_digest(), receipt.get("registry_sha256")),
            "asset": (region.get("asset"), selected.get("asset")),
            "tier": (region.get("tier"), selected.get("tier")),
            **({"function_id": (source, receipt.get("function_id")),
                "c_file": (entry.get("c_file"), selected.get("c_file")),
                "c_func": (entry.get("c_func"), selected.get("c_func"))} if whole else {}),
            "c_sha256": (_sha256(c_file) if c_file.is_file() else None, selected.get("c_sha256")),
        }
        stale = sorted(key for key, (wanted, actual) in expected.items() if wanted is None or wanted != actual)
        if stale:
            self.fail(name, label, source, "the receipt of this C source, asset and function; rerun plan9_adopt.py", stale)
        elif tier is None or not tier_fits(tier, str(entry["target"].get("march") or "")):
            self.fail(name, label, source, "a registered kernel tier whose features the target march provides", region.get("tier"))
        elif receipt.get("requires") and not str(region.get("caller_evidence") or "").strip():
            buffers = "separate" if "disjoint" in receipt["requires"] else "identical or separate"
            self.fail(name, label, source, f"caller_evidence: where every caller passes {buffers} buffers (file:line)",
                      receipt["requires"])
        elif bool(tier.get("strict_fp")) != bool(entry.get("strict_fp")):
            self.fail(name, label, source, "the strict_fp setting of the adopted tier", entry.get("strict_fp"))

    def check_library_binding(
        self, name: str, label: str, source: str, row: Dict[str, Any], region: Dict[str, Any],
        operation: str, evidence: List[str], features: Set[str], verdict: Dict[str, Any], blocks: Set[str],
    ) -> None:
        asset = str(region.get("asset") or "")
        source_kind = region["source"]
        if not asset:
            self.fail(name, label, source, "an asset id", "none")
            return
        candidate = next((item for item in row["candidates"] if item["id"] == asset and item["kind"] == source_kind), None)
        direct = asset in self.direct_kernels
        if direct:
            self.kernel_sources[source] = asset
        if source_kind in ("primitive", "skeleton") or direct:
            site = self.check_site_evidence(name, label, source, row, region, evidence, verdict, blocks)
            if site is None:
                return
            if direct and (source_kind != "kernel" or self.selections.get((source, asset)) != ("kernel", site["site_id"])
                           or set(evidence) != set(site["evidence"])):
                self.fail(name, label, source, "the selected whole-kernel site and all its instructions", asset)
            if operation and site["operation"] != operation:
                self.fail(name, label, source, "the operation of the bound site", operation, site["operation"])
        if source_kind == "primitive":
            header, _, function = asset.partition(".")
            outcome = primitive_applicability(header, function, [site], self.registry)
            verdict["notes"] = outcome["conflicts"] + outcome["unchecked"]
            if outcome["applicability"] == "incompatible":
                self.fail(name, label, source, "a primitive compatible with the extracted operation", outcome["conflicts"], evidence[:4])
            elif outcome["applicability"] != "partial":
                self.fail(name, label, source, "operation evidence for the primitive", outcome["unchecked"], evidence[:4])
            _, entry, _, _ = _primitive(self.registry, asset)
            if (entry or {}).get("analysis_binding"):
                if binding_role(entry) == ADVISORY_INLINE:
                    self.check_advisory_site(name, label, source, row, candidate or {}, site, asset)
                elif site["site_id"] not in _bound_sites(candidate or {}):
                    self.fail(name, label, source, "a verified primitive binding at this site", site["site_id"], asset)
            self.check_bindings(name, label, source, region, verdict)
            self.check_primitive_isa(name, label, source, asset, features)
            return
        wanted = ("full",) if source_kind == "kernel" else ("partial", "full")
        if candidate is None:
            self.fail(name, label, source, f"a {source_kind} recalled for the function", asset)
            return
        if candidate["applicability"] not in wanted:
            self.fail(
                name, label, source, f"a {source_kind} whose applicability is {wanted}", candidate["applicability"],
                candidate.get("conflicts") or candidate.get("unchecked"),
            )
        if source_kind == "skeleton":
            # 骨架头文件里被 #if !defined 守卫的 ARM 特性必须由目标的 -march 提供。
            header = _skeleton_header(self.registry, asset)
            guarded = re.findall(r"!\s*defined\s*\(\s*__ARM_FEATURE_([A-Z0-9_]+)\s*\)", header.read_text(encoding="utf-8", errors="ignore")) if header else []
            lacking = sorted(_target_features(set(guarded)) - features)
            if lacking:
                self.fail(name, label, source, "march providing the skeleton header features", lacking, guarded)
            if candidate["applicability"] in wanted:
                self.check_skeleton_site(name, label, source, row, site, asset, verdict)

    def check_advisory_site(
        self, name: str, label: str, source: str, row: Dict[str, Any], candidate: Dict[str, Any], site: Dict[str, Any], asset: str,
    ) -> None:
        """显式选用的可选原语须命中当前资产复算出的提示站点，且不与同一来源的受管绑定重复占用操作。"""
        if site["site_id"] not in _advisory_sites(candidate):
            pending = sorted({item["reason"] for item in candidate.get("pending_bindings", []) if item["site_id"] == site["site_id"]})
            self.fail(name, label, source, "a site listed in this primitive's `advisory_sites`", site["site_id"],
                      {"asset": asset, "pending": pending})
            return
        selected = {oid for hint in candidate["advisory_sites"] if site["site_id"] in hint.get("site_ids", [hint["site_id"]])
                    for oid in hint["operations"]}
        for other in row["candidates"]:
            if other["id"] == asset:
                continue
            for binding in other.get("bindings", []):
                if selected & set(binding["operations"]):
                    self.fail(name, label, source, "operations of this site not already bound by a managed asset",
                              sorted(selected & set(binding["operations"])), other["id"])

    def check_site_evidence(self, name: str, label: str, source: str, row: Dict[str, Any], region: Dict[str, Any],
                            evidence: List[str], verdict: Dict[str, Any], blocks: Set[str]) -> Optional[Dict[str, Any]]:
        """库绑定的证据必须包含它所绑定站点的锚点，并落在该站点的依赖切片内。"""
        region_id = str(region.get("region") or "")
        if region_id.startswith("slice-"):
            site = _resolve_slice(row, region_id, region.get("site_id"))
            if site is None:
                count = len(_sites_of(row, region_id[len("slice-"):]))
                self.fail(name, label, source, "a site id of this source; set `site_id` when the operation has several sites",
                          f"{count} sites named {region_id[len('slice-'):]}")
                return
            allowed = {site["anchor"], *site["evidence"], *(site.get("slice") or {}).get("instructions", [])}
            if site["anchor"] not in set(evidence):
                self.fail(name, label, source, f"evidence that include the site anchor {site['anchor']}", sorted(evidence), site["evidence"][:6])
            elif not set(evidence) <= allowed:
                self.fail(name, label, source, f"evidence inside the {site['operation']} data-flow slice of {site['site_id']}",
                          sorted(set(evidence) - allowed), sorted(allowed)[:8])
            verdict["site_id"] = site["site_id"]
            return site
        # 循环或函数区域：站点取区域内锚定的同操作站点。
        sites = [fact for fact in _sites_of(row, str(region.get("operation") or ""))
                 if fact["anchor"].split("/")[0] in blocks and
                 (not region.get("site_id") or region["site_id"] == fact["site_id"])]
        if not sites:
            self.fail(name, label, source, "an operation site anchored inside the region", region.get("operation"))
            return
        anchors = {fact["anchor"] for fact in sites}
        selected = [fact for fact in sites if fact["anchor"] in evidence]
        if not selected:
            self.fail(name, label, source, "evidence that includes the anchor of a bound site", sorted(anchors)[:6], evidence)
            return
        if len(selected) != 1:
            self.fail(name, label, source, "one bound site, selected by site_id", [f["site_id"] for f in selected])
            return
        verdict["site_id"] = selected[0]["site_id"]
        return selected[0]

    def check_skeleton_site(self, name: str, label: str, source: str, row: Dict[str, Any], site: Dict[str, Any],
                            asset: str, verdict: Dict[str, Any]) -> None:
        """函数级 partial 之外，当前区域实际选中的站点也要满足骨架声明：单站点复算，判定与 match_function 同源。

        `requires_patterns` 与 `requires_any` 在函数级允许由任一站点证明；这里只把选中站点自己的
        事实交给同一判定，pattern_sites 与普通 operations 两条路径的站点都不借其他站点的资格。
        """
        outcome = skeleton_site_applicability(row, site, asset, self.registry)
        if outcome["applicability"] != "partial":
            self.fail(name, label, source, "the selected site itself satisfies the skeleton declaration",
                      {"site": site["site_id"], "applicability": outcome["applicability"]},
                      {"conflicts": outcome["conflicts"], "unchecked": outcome["unchecked"]})
        else:
            if outcome.get("entry_point"):
                verdict["entry_point"] = outcome["entry_point"]
            verdict["notes"].append(f"site {site['site_id']} satisfies the skeleton declaration on its own")

    def check_bindings(self, name: str, label: str, source: str, region: Dict[str, Any], verdict: Dict[str, Any]) -> None:
        """绑定只允许已声明的值：形参名来自原语签名，取值是标识符而不是 C 表达式；结果与消费者必须可解析。"""
        _, entry, _, _ = _primitive(self.registry, str(region.get("asset") or ""))
        parsed = _c_signature(entry.get("signature")) if entry else None
        bindings = region.get("bindings")
        if parsed is None or not isinstance(bindings, dict):
            self.fail(name, label, source, "a `bindings` object from primitive parameter names to declared values", bindings)
            return
        names = [param for _, param in parsed["params"]]
        if set(bindings) != set(names):
            self.fail(name, label, source, "bindings keyed by the parameter names of the primitive", {"expected": names, "actual": sorted(bindings)})
        for parameter, value in bindings.items():
            if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
                self.fail(name, label, source, "a declared identifier as the value of each binding", {parameter: value})
        for key in ("result", "consumer"):
            value = str(region.get(key) or "")
            if not IDENTIFIER.fullmatch(value):
                self.fail(name, label, source, f"`{key}` naming a declared identifier where the bound asset's result goes", value or "missing")
        verdict["bindings"] = bindings

    def check_primitive_isa(self, name: str, label: str, source: str, asset: str, features: Set[str]) -> None:
        """原语所在档位需要的 -march 关键字必须由入口的 march 提供。"""
        _, entry, _, _ = _primitive(self.registry, asset)
        tier = (entry or {}).get("tier")
        missing = TIER_FEATURES.get(tier, set()) - features
        if missing:
            self.fail(name, label, source, f"march providing the primitive tier feature {', '.join(sorted(missing))}", tier)

    def check_own_code(
        self, name: str, label: str, source: str, row: Dict[str, Any], region: Dict[str, Any], operation: str,
        verdict: Dict[str, Any], function: Optional[Dict[str, Any]], declared: List[str], features: Set[str],
    ) -> None:
        """项目参考或局部自写：读写范围、理由、独立检查与循环携带值必须列明，绕过已适用资产要有依据。"""
        kind = region["source"]
        for key in ("reason", "reads", "writes", "checks"):
            value = region.get(key)
            if not value or not isinstance(value, (list, str)):
                self.fail(name, label, source, f"`{key}` listed for {kind} code", value)
        loops = {item["id"]: item for item in row["regions"]}
        record = loops.get(str(region.get("region") or ""))
        if record:
            if record["loop_carried"] and not region.get("carried"):
                self.fail(name, label, source, "`carried` values kept across iterations", "missing", record["loop_carried"][:8])
            if record["state_writes"] and not region.get("writes"):
                self.fail(name, label, source, "`writes` covering the region's state writes", "missing", record["state_writes"])
        if record is None and label.startswith("slice-") and not region.get("writes"):
            facts = [fact for fact in _sites(row) if f"slice-{fact['site_id']}" == label]
            if any(fact.get("write_back") == "store" for fact in facts):
                self.fail(name, label, source, "`writes` covering the slice's store", "missing")
        self.check_overrides(name, label, source, row, region, function, declared, features, verdict)

    def _redundant_override(self, row: Dict[str, Any], asset: str) -> bool:
        """override 指向的是被召回的普通积木或可选原语：它本就不要求 override，写明放弃依据只是多余。"""
        if not asset.partition(".")[2]:
            return False
        _, entry, _, _ = _primitive(self.registry, asset)
        recalled = next((item for item in row["candidates"] if item["id"] == asset and item["kind"] == "primitive"), None)
        return recalled is not None and entry is not None and primitive_role(entry) != MANAGED_REGION

    def check_overrides(self, name: str, label: str, source: str, row: Dict[str, Any], region: Dict[str, Any],
                        function: Optional[Dict[str, Any]], declared: List[str], features: Set[str], verdict: Dict[str, Any]) -> None:
        """列出与本区域重叠、在目标 march 下局部适用的受管资产；每个要么已被本入口绑定，要么有写明依据与证据的 override。

        只有带分析契约的受管原语要求 override：可选内联的原语只提示站点，没有分析契约的普通积木由 C 源直接
        `#include` 调用，都不必为自写区域写绕过依据。
        """
        region_id = str(region.get("region") or "")
        blocks = self.region_blocks(row, function, region_id, declared)
        applicable_ids = set(managed_assets(self.registry, row, blocks, features))
        if not applicable_ids:
            return
        entry = next((item for item in self.plan["entries"] if str((item.get("target") or {}).get("symbol")) == name), {})
        bound = {str(item.get("asset")) for item in entry.get("regions") or [] if item.get("source") in LIBRARY_SOURCES}
        # 单个 `override` 与列表 `overrides` 都要核对，两种写法并存时不能只看其中一种。
        entries = [region["override"]] if region.get("override") is not None else []
        listed = region.get("overrides") or []
        entries += listed if isinstance(listed, list) else [listed]
        named = set()
        for item in entries:
            if not isinstance(item, dict):
                self.fail(name, label, source, "`override` with asset, basis and evidence", item)
                continue
            asset = str(item.get("asset") or "")
            named.add(asset)
            # 按旧规则给普通积木或可选原语写过的 override 是多余的，不是错的：计划仍然有效。
            if asset not in applicable_ids and not self._redundant_override(row, asset):
                self.fail(name, label, source, "`override` with asset naming an applicable asset of this region",
                          f"{asset} is not applicable to {region_id}", sorted(applicable_ids))
            cited = [str(value) for value in (item.get("evidence") or [])]
            if not (str(item.get("basis") or "").strip() and cited) or not set(cited) <= _instruction_ids(function):
                self.fail(name, label, source, "`override` with asset, basis and existing evidence instructions", item)
        for candidate in sorted(applicable_ids - named - bound):
            self.fail(name, label, source, "`override` with asset, basis and evidence when not binding an applicable asset", "missing", [candidate])
        verdict["overrides"] = sorted(named)


# ---------------------------------------------------------------------------
# 物化：生成受控的编译输入
# ---------------------------------------------------------------------------

def _region_id(region: Dict[str, Any]) -> str:
    return str(region.get("id") or region.get("region") or "")


def _resolve_include_dirs(plan: Dict[str, Any], work_dir: Path) -> List[Path]:
    """包含目录按任务根解析成绝对路径，只解析一次，供 AST 核对、编译与记录共用。"""
    return [Path(directory) if Path(directory).is_absolute() else (work_dir / directory).resolve() for directory in plan.get("include_dirs") or []]


def _inject_primitive_calls(text: str, entry: Dict[str, Any], registry: Dict[str, Any], problems: List[Dict[str, Any]]) -> Tuple[str, Set[str]]:
    """把适配 C 里的 `@kp-call <区域 ID>` 标记替换成按计划绑定生成的带类型的调用，返回用到的原语头名。"""
    name = str(entry["target"]["symbol"])
    regions = {region_key: region for region_key, region in ((region.get("id"), region) for region in entry.get("regions") or []) if region.get("source") == "primitive"}
    used: Set[str] = set()

    def statement(match: "re.Match[str]") -> str:
        key = match.group(2)
        region = regions.get(key)
        if region is None:
            problems.append({"entry": name, "region": key, "expected": "a marker naming a primitive region of this entry", "actual": f"@kp-call {key}"})
            return match.group(0)
        function, item, _, _ = _primitive(registry, str(region.get("asset") or ""))
        parsed = _c_signature(item.get("signature")) if item else None
        if parsed is None:
            problems.append({"entry": name, "region": key, "expected": "a C signature for the primitive", "actual": region.get("asset")})
            return match.group(0)
        bindings = region.get("bindings") or {}
        arguments = ", ".join(str(bindings.get(param, param)) for _, param in parsed["params"])
        used.add(key)
        if parsed["return"] == "void":
            return f"{match.group(1)}{function}({arguments});\n"
        return f"{match.group(1)}{parsed['return']} {region['result']} = {function}({arguments});\n"

    injected = MARKER.sub(statement, text)
    for key in sorted(set(regions) - used):
        function, _, _, _ = _primitive(registry, str(regions[key].get("asset") or ""))
        problems.append({"entry": name, "region": key, "expected": f"primitive {regions[key].get('asset')} with a controlled call: add `/* @kp-call {key} */` where it is called",
                         "actual": f"not called: no marker for region {key} and no call to {function}"})
    return injected, {str(regions[key].get("asset")).partition(".")[0] for key in used}


def _reference_problems(name: str, region: Dict[str, Any], asset: str, function: str, report: Dict[str, Any], kind: str) -> Tuple[List[Dict[str, Any]], str]:
    """根据 AST 引用情况判断一次资产绑定能否记为编译引用，返回 (问题, 状态)。"""
    state = report["symbols"][function]
    label = _region_id(region)
    problems: List[Dict[str, Any]] = []

    def fail(expected: str, actual: Any) -> None:
        problems.append({"entry": name, "region": label, "asset": asset, "expected": expected, "actual": actual})

    for line in state["macros"]:
        fail(f"no macro in the adapter that redefines {function}", f"macro redefines the asset at line {line}")
    for definition in state["definitions"]:
        fail(f"no local definition of {function}: the adapter must use the library implementation", definition)
    if not state["calls"]:
        if state["disabled_sites"]:
            sites = state["disabled_sites"]
            fail(f"a call to {function} enabled by the build macros",
                 f"call site(s) at line {[site['line'] for site in sites]} are under a preprocessor conditional {[site['condition'] for site in sites]}")
        else:
            fail(f"{kind} {asset} is called from the adapter", f"not called: no reachable call to {function}" + (f" ({report['diagnostics'][-200:]})" if report["diagnostics"] else ""))
    live = [call for call in state["calls"] if call["reachable"]]
    if state["calls"] and not live:
        fail(f"a call to {function} reachable from the entry function",
             "reachable from the entry: the call is only in a function the entry never calls")
    for call in live:
        # 没有返回值的函数经指针写出结果，调用本身就是使用。
        if call["result"] != "consumed" and not call["returns_void"]:
            fail(f"the result of {function} read before being overwritten or discarded",
                 f"{call['result']}: {_RESULT_LABEL.get(call['result'], call['result'])} (line {call['line']})")
    # 只有无条件证据（调用点与其到入口的整条路径都不在条件之下）才记编译引用；
    # 仅有条件路径时沿用待核处理，缺少后续独立证据不得算通过。
    status = "compiled_reference" if any(call["unconditional"] for call in live) else "pending_verification"
    return problems, status


def verify_layout_inputs(sources, declaration=None):
    """重新检查布局所在包的文件集合，只允许已核对过摘要的新增声明文件。"""
    paths = [Path(row["path"]) for k, row in sources.items() if k.startswith("layout:")]
    if not paths:
        return
    from plan9_api import verify_package_files

    directory = paths[0].parent
    files = {p.name: {} for p in paths}
    if declaration:
        path = Path(declaration["go_decl"])
        if (not path.is_file() or not declaration.get("go_decl_sha256")
                or _sha256(path) != declaration["go_decl_sha256"]):
            raise PlanError("generated Go declaration changed after generation")
        if path.resolve().parent == directory.resolve():
            files[path.name] = {}
    verify_package_files(directory, {"directory": ".", "sources": files})


def verify_direct_entries(manifest, record, *, locate=Path):
    """核对每个入口的来源和实际编译尝试。归档调用方用原始路径的归档位置解析清单与输入。"""
    import c2plan9

    try:
        c2plan9.slice_origins(manifest)
    except c2plan9.TranspileError as exc:
        raise PlanError(str(exc)) from exc
    entries = record.get("entries") or []
    compiles = record.get("compiles") or []
    tagged = any("go_name" in item for item in compiles)
    for variant in manifest.get("variants") or []:
        if "direct_entry" not in variant:
            continue
        spec = variant["direct_entry"]
        name = spec["go_name"]
        found = [e for e in entries if e.get("go_name") == name]
        origins = (record.get("entry_sources") or {}).get(name) or []
        if (len(found) != 1 or found[0].get("go_sig") != variant["go_sig"].strip()
                or found[0].get("c_func") != variant["c_func"] or found[0].get("march") != variant["march"]
                or found[0].get("slice_mode", "ptr-len") != variant.get("slice_mode", "ptr-len")
                or origins != [spec["origin"]] or spec["origin"].get("symbol") != name):
            raise PlanError(f"direct entry {name}: missing or inconsistent source or signature")
        entry = found[0]
        source = entry.get("c_source")
        batch = locate(record["inputs"]["batch_manifest"]["path"])
        path = locate(source) if source else None
        if (not path or not batch
                or path.resolve() != (batch.resolve().parent / variant["input"]).resolve()):
            raise PlanError(f"direct entry {name}: compiler input does not match manifest")
        if tagged:
            owned = [c for c in compiles if c.get("go_name") == name]
        else:
            # 旧记录只有源路径。同一源出现多个入口时不能确定归属，须重新生成。
            if sum(e.get("c_source") == source for e in entries) != 1:
                raise PlanError(f"direct entry {name}: ambiguous legacy compile records, regenerate the batch")
            owned = [c for c in compiles if c.get("c_source") == source]
        if not entry.get("opt_level") or not any(c.get("opt_level") == entry["opt_level"] for c in owned):
            raise PlanError(f"direct entry {name}: missing compiler invocation at selected optimization level")
        for item in owned:
            if item.get("c_source") != source or item.get("march") != variant["march"]:
                raise PlanError(f"direct entry {name}: inconsistent compiler input or architecture")
            c2plan9.verify_direct_inputs(spec, item.get("c_sha256"), item.get("dependencies") or [])


def _direct_adapter(header, function, variant, clang, include_dirs, *, contract=None):
    """从已选头的真实原型生成单条直调，入口仍须通过 Clang 调用关系核对。"""
    import c2plan9

    flags = _clang_flags(clang, variant["march"], include_dirs, c2plan9._variant_cflags([], variant))
    protos, _ = c2plan9._inspect_c_source(header, flags + ["-x", "c"], header.read_text(encoding="utf-8"))
    proto = protos.get(function)
    # 地址值必须有当前入口的完整类型契约，不能只因 C 返回值和目标签名同型就自动转发。
    if (not proto or not proto["is_static"] or not proto["is_inline"] or proto["return_raw"] not in _DIRECT_RESULTS
            or (proto["return_raw"] in ("void *", "uintptr_t") and compare_go_signatures(
                variant["go_sig"], (contract or {}).get("go_sig"))["verdict"] != "compatible")
            or compare_go_signatures(c2plan9.derive_go_signature(proto), variant["go_sig"])["verdict"] != "compatible"):
        raise PlanError(f"missing or incompatible direct entry in {header.name}: {function}")
    names = [f"arg{i}" for i in range(len(proto["params"]))]
    declarations = ", ".join(f"{raw} {arg}" for arg, (_, raw, _) in zip(names, proto["params"]))
    result = proto["return_raw"]
    prefix = "" if result == "void" else "return "
    return (f'#include "{header.name}"\n'
            f'{result} {variant["c_func"]}({declarations or "void"}) {{ {prefix}{function}({", ".join(names)}); }}\n')


def _materialize_entry(
    entry: Dict[str, Any], registry: Dict[str, Any], work_dir: Path, out_dir: Path, clang: str,
    checked_regions: List[Dict[str, Any]], include_dirs: List[Path],
) -> Dict[str, Any]:
    """把一个入口整理成批次变体：注入受控调用，按 Clang AST 核对绑定资产的实际引用，返回变体、区域记录或问题列表。"""
    target = entry["target"]
    name = target["symbol"]
    regions = entry.get("regions") or []
    problems: List[Dict[str, Any]] = []
    record: List[Dict[str, Any]] = []
    used: List[Dict[str, Any]] = []
    import c2plan9

    march = target["march"]
    if not isinstance(entry.get("c_func"), str) or not IDENTIFIER.fullmatch(entry["c_func"]):
        return {"problems": [{"entry": name, "expected": "a C function identifier", "actual": entry.get("c_func")}]}
    variant = {"c_func": entry["c_func"], "go_sig": target["go_sig"], "march": march, "defines": entry.get("defines") or {}}

    def use_strict_fp():
        # 浮点环境属于入口语义。AST、生成与仅凭归档的重建必须接收同一组选项。
        variant["cflags"] = ["-ffp-model=strict", "-ffp-contract=off"]

    if entry.get("strict_fp"):
        use_strict_fp()

    def apply_alignment(meta):
        size = loop_alignment(meta)
        if size is not None:
            flag = f"-falign-loops={size}"
            if c2plan9._clang_supports_cflag(clang, tuple(c2plan9.resolve_target_args(None)), flag):
                variant.setdefault("cflags", []).append(flag)

    def asset_path(region: Dict[str, Any]) -> Optional[Path]:
        kind, asset = region["source"], str(region.get("asset") or "")
        if kind == "skeleton":
            return _skeleton_header(registry, asset)
        if kind == "primitive":
            return _primitive(registry, asset)[3]
        if kind == "kernel":
            return _kernel_source(registry, asset, target.get("tier"))[0]
        if kind == ADOPTED:
            return _kernel_source(registry, asset, region["tier"])[0]
        return None

    def region_record(region: Dict[str, Any], status: str, **extra: Any) -> None:
        path = asset_path(region)
        record.append({
            "id": _region_id(region), "entry": name, "region": region.get("region"), "kind": region["source"], "asset_id": region.get("asset"),
            "site_id": region.get("site_id"), "consumer": region.get("consumer"), "status": status,
            "binding_digest": digest_of({"bindings": region.get("bindings"), "result": region.get("result"), "consumer": region.get("consumer"), "evidence": region.get("evidence")}),
            "definition_sha256": _sha256(path) if path and path.is_file() else None,
            **extra,
        })

    kernel_regions = [region for region in regions if region.get("source") == "kernel"]
    if kernel_regions:
        # 整核替换与局部自写不能混在同一个入口：一个入口只由一个 C 函数生成。
        if len(kernel_regions) != len(regions) or len({region["asset"] for region in kernel_regions}) != 1:
            problems.append({"entry": name, "expected": "every region bound to the same kernel, or none", "actual": sorted({str(region.get("source")) for region in regions})})
            return {"problems": problems}
        asset = kernel_regions[0]["asset"]
        source, tier = _kernel_source(registry, asset, target.get("tier"))
        if source is None:
            problems.append({"entry": name, "expected": "kernel tier source", "actual": asset})
            return {"problems": problems}
        if not re.search(rf"\b{re.escape(str(entry['c_func']))}\s*\(", source.read_text(encoding="utf-8", errors="replace")):
            problems.append({"entry": name, "expected": "c_func defined by the kernel source", "actual": entry["c_func"]})
            return {"problems": problems}
        lacking = sorted(_missing_tier_features(tier, march))
        if lacking:
            problems.append({"entry": name, "expected": "march providing the kernel tier features", "actual": lacking})
            return {"problems": problems}
        if not isinstance(tier.get("strict_fp", False), bool):
            return {"problems": [{"entry": name, "expected": "boolean strict_fp", "actual": tier["strict_fp"]}]}
        if "slice_result" in target and tier.get("slice_mode", "ptr-len") != "ptr-len":
            return {"problems": [{"entry": name, "expected": "slice result requires pointer and length"}]}
        if tier.get("strict_fp"):
            use_strict_fp()
        if "slice_mode" in tier:
            if tier["slice_mode"] not in tuple(C_SLICE_MODES):
                return {"problems": [{"entry": name, "expected": "valid slice_mode", "actual": tier["slice_mode"]}]}
            variant["slice_mode"] = tier["slice_mode"]
        apply_alignment(tier)
        headers = []
        if tier.get("c_func"):
            # 每个受管内核只接受自己档位的实现及登记的非系统头，归档和重建沿用相同证据。
            meta = registry["optimizations"]["kernels"][asset]
            headers = c2plan9.kernel_headers(registry["base_dir"], meta, tier)
            variant["direct_entry"] = {
                "kernel": asset, "go_name": name, "c_sha256": _sha256(source),
                "headers": {f.name: _sha256(f) for f in headers},
            }
        used.append({"entry": name, "asset": asset, "usage": "compiled-whole", "tier": tier["name"], "status": "compiled_reference"})
        region_record(kernel_regions[0], "compiled_reference", tier=tier["name"])
        # 档位的全部有效编译参数随变体传给编译器，标量档的禁向量化选项不能在这里丢失。
        return {
            "variant": {**variant, "input": source,
                        "tier": tier["name"], "requires": list(tier.get("requires") or []), "no_vectorize": bool(tier.get("no_vectorize", False))},
            "assets_used": used, "files": [source, *headers], "regions": record,
            "extra_includes": [path.parent for path in headers], "generated": None,
        }

    primitives = {str(region.get("asset")).partition(".")[2]: str(region.get("asset")) for region in regions if region.get("source") == "primitive"}
    skeletons: Dict[str, Path] = {}
    for region in regions:
        if region.get("source") == "skeleton":
            header = _skeleton_header(registry, str(region.get("asset") or ""))
            if header is None:
                problems.append({"entry": name, "region": region.get("region"), "expected": "skeleton header", "actual": region.get("asset")})
            else:
                skeletons[str(region.get("asset"))] = header
    site = checked_regions[0] if len(checked_regions) == 1 else {}
    function = site.get("entry_point")
    if function:
        meta = registry["optimizations"]["skeletons"][site["asset"]]
        apply_alignment(meta)
    generated = None
    direct_headers = []
    if "c_file" not in entry:
        header = skeletons.get(site.get("asset"))
        if not header or not function or len(regions) != 1:
            return {"problems": [{"entry": name, "expected": "a C source or a verified direct skeleton", "actual": None}]}
        try:
            contract = (meta.get("entry_contracts") or {}).get(function)
            text = _direct_adapter(header, function, variant, clang, include_dirs, contract=contract)
        except (OSError, PlanError, c2plan9.TranspileError) as exc:
            return {"problems": [{"entry": name, "expected": "a compatible static inline entry", "actual": str(exc)}]}
        # 与原语注入的输出分目录。同一符号不能覆盖另一条适配源码。
        c_file = generated = out_dir / "generated" / "direct" / f"{name}.c"
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_text(text, encoding="utf-8")
        direct_headers = [Path(registry["base_dir"]) / atom for atom in meta.get("uses_atoms", []) if atom.endswith(".h")]
        variant["direct_entry"] = {
            "go_name": name, "skeleton": site["asset"], "c_sha256": _sha256(c_file),
            "headers": {f.name: _sha256(f) for f in [header, *direct_headers]},
        }
    else:
        c_file = Path(entry["c_file"])
        c_file = c_file if c_file.is_absolute() else work_dir / c_file
        if not c_file.is_file():
            return {"problems": [{"entry": name, "expected": "an existing C source", "actual": str(c_file)}]}
        text = c_file.read_text(encoding="utf-8", errors="replace")
    source_path, headers = c_file, set()
    if primitives:
        stripped = strip_c_comments(text)
        for function, asset in sorted(primitives.items()):
            region_id = next((_region_id(region) for region in regions if region.get("asset") == asset), "")
            # v2 的原语调用只能来自受控注入：适配源里不得用宏改写、同名实现或手写调用。
            if re.search(rf"^\s*#\s*define\s+{re.escape(function)}\b", text, re.M):
                problems.append({"entry": name, "region": region_id, "asset": asset, "expected": f"no macro in the adapter that redefines the primitive {function}", "actual": "macro redefines the asset"})
            if re.search(rf"^[^\n;]*\b{re.escape(function)}\s*\([^;{{]*\)\s*\{{", stripped, re.M):
                problems.append({"entry": name, "region": region_id, "asset": asset, "expected": f"no local definition of {function}: the adapter must use the library primitive", "actual": "local definition shadows the library primitive"})
            if re.search(rf"(?<![\w.]){re.escape(function)}\s*\(", stripped):
                problems.append({"entry": name, "region": region_id, "asset": asset, "expected": f"controlled call markers instead of a hand-written call to {function}", "actual": "hand-written call bypasses controlled generation; use `/* @kp-call <region id> */`"})
        if problems:
            return {"problems": problems}
        injected, headers = _inject_primitive_calls(text, entry, registry, problems)
        if problems:
            return {"problems": problems}
        if injected != text:
            lines = injected.splitlines(keepends=True)
            lead = next((index for index, line in enumerate(lines) if line.strip() and not line.lstrip().startswith(("#", "/*", "*", "//"))), len(lines))
            last = max([index for index, line in enumerate(lines[:lead]) if line.lstrip().startswith("#include")] or [-1])
            lines[last + 1:last + 1] = [f'#include "{header}.h"\n' for header in sorted(headers)]
            generated = out_dir / "generated" / f"{c_file.stem}__{entry['c_func']}.c"
            generated.parent.mkdir(parents=True, exist_ok=True)
            generated.write_text("".join(lines), encoding="utf-8")
            source_path = generated
    entry_includes = [c_file.parent] + list(include_dirs) + [header.parent for header in skeletons.values() if header.parent not in include_dirs]
    adopted, segments = None, []
    for region in (item for item in regions if item.get("source") == ADOPTED):
        # 适配源内含内核原文，头文件目录沿用登记的档位；编译参数只在整函数由该内核实现时沿用。
        meta = registry["optimizations"]["kernels"][region["asset"]]
        tier = meta["tiers"][region["tier"]]
        folders = [Path(registry["base_dir"]) / meta["_dir"], *(header.parent for header in c2plan9.kernel_headers(registry["base_dir"], meta, tier))]
        entry_includes += [folder for folder in dict.fromkeys(folders) if folder not in entry_includes]
        if region.get("region") != FUNCTION_REGION:
            selected = _read_json(work_dir / region["receipt"], {})["selected"]
            segments.append((selected["c_func"], region, work_dir / selected["c_file"]))
            continue
        adopted = region
        apply_alignment(tier)
        variant.update(tier=adopted["tier"], no_vectorize=bool(tier.get("no_vectorize")))
        used.append({"entry": name, "asset": adopted["asset"], "usage": "adopted", "tier": adopted["tier"], "receipt": adopted["receipt"],
                     "status": "compiled_reference"})
        region_record(adopted, "compiled_reference", tier=adopted["tier"], receipt=adopted["receipt"])
    # 同一个入口可被其他骨架函数调用。公开资格由登记声明决定。
    registered = {}
    symbols = {*primitives, *(function for function, _, _ in segments)}
    for asset, header in skeletons.items():
        try:
            registered[asset] = skeleton_functions(header, registry["optimizations"]["skeletons"][asset])
        except (OSError, ValueError) as exc:
            return {"problems": [{"entry": name, "expected": "valid skeleton entry_points", "actual": str(exc)}]}
        symbols.update(registered[asset][0])
    report = asset_references(source_path, sorted(symbols), clang, march, entry_includes, c2plan9._variant_cflags([], variant), [entry["c_func"]])
    if report["diagnostics"]:
        problems.append({"entry": name, "expected": "an adapter that Clang can parse with the plan's include directories and defines",
                         "actual": report["diagnostics"][-400:]})
    for function, asset in sorted(primitives.items()):
        region = next(region for region in regions if region.get("asset") == asset)
        found, status = _reference_problems(name, region, asset, function, report, "primitive")
        problems.extend(found)
        if not found:
            used.append({"entry": name, "asset": asset, "usage": "consumed", "sites": len(report["symbols"][function]["calls"]), "status": status})
            region_record(region, status)
    for function, region, _ in segments:
        found, status = _reference_problems(name, region, region["asset"], function, report, "segment of")
        problems.extend(found)
        if not found:
            used.append({"entry": name, "asset": region["asset"], "usage": "adopted-segment", "tier": region["tier"], "receipt": region["receipt"],
                         "status": status})
            region_record(region, status, tier=region["tier"], receipt=region["receipt"])
    for asset, header in sorted(skeletons.items()):
        asset_regions = [region for region in regions if region.get("asset") == asset]
        header_paths = {str(header), os.path.realpath(str(header))}
        entry_names, roots = registered[asset]
        helpers = entry_names - roots
        helpers_called = sorted(function for function in helpers
                                if any(call["reachable"] for call in (report["symbols"].get(function) or {}).get("calls") or []))
        called, condition_only, rejected = [], False, []
        contracts = registry["optimizations"]["skeletons"][asset].get("entry_contracts")
        expected = [r.get("entry_point") for r in checked_regions if r.get("asset") == asset]
        for function in sorted(roots):
            state = report["symbols"].get(function) or {}
            live = [call for call in state.get("calls") or [] if call["reachable"]]
            if not live:
                continue
            # 可达之外还要核对调用目标就是登记头文件里的那份定义：适配 C 自己的同名实现、
            # 其他头文件里的同名实现与只有前置声明的头都不能计为骨架复用；存在定义时用
            # 声明 id 与 previousDecl 链核对调用目标，只有声明则保留下面的准确诊断。
            local = state.get("definitions") or []
            if local:
                rejected.append(f"{function}: the adapter defines its own {function} (line {local[0]['line']})")
                continue
            definitions = [item for item in state.get("library_definitions") or [] if item["file"] in header_paths]
            if not definitions:
                elsewhere = sorted({item["file"] for item in state.get("library_definitions") or []}) or ["no definition in this translation unit"]
                rejected.append(f"{function}: reachable calls resolve to {elsewhere}, not the registered header")
                continue
            if not all(call.get("definition_matched") for call in live):
                rejected.append(f"{function}: a reachable call does not resolve to the declaration chain of the definition at line {definitions[0]['line']}")
                continue
            if contracts and (expected != [function] or len(live) != 1 or live[0]["function"] != entry["c_func"]
                              or not live[0]["unconditional"] or not live[0]["forwards_parameters"]
                              or compare_go_signatures(target["go_sig"], contracts[function]["go_sig"])["verdict"] != "compatible"):
                rejected.append(f"{function}: expected one direct call to {expected} forwarding all original parameters and any result")
                continue
            called.append(function)
            if not any(call["unconditional"] for call in live):
                condition_only = True
        if not called:
            for region in asset_regions:
                problems.append({"entry": name, "region": _region_id(region), "expected": f"skeleton {asset} included and called from the entry",
                                 "actual": {"included": header.name in text, "called": called, "skeleton_entries": sorted(entry_names),
                                            "helpers": helpers_called, "rejected": rejected[:4]}})
            continue
        if rejected:
            for region in asset_regions:
                problems.append({"entry": name, "region": _region_id(region),
                                 "expected": f"every called skeleton function resolved to the definition in {header.name}",
                                 "actual": rejected[:4]})
            continue
        # 只有无条件证据记编译引用；只有条件路径沿用待核处理，后续没有独立证据不得算通过。
        status = "pending_verification" if condition_only else "compiled_reference"
        used.append({"entry": name, "asset": asset, "usage": "consumed", "functions": called[:6], "status": status})
        for region in asset_regions:
            region_record(region, status, functions=called[:6])
    if problems:
        return {"problems": problems}
    return {
        "variant": {**variant, "input": source_path},
        "assets_used": used, "files": [c_file] + ([generated] if generated and generated != c_file else []) + list(skeletons.values()) + direct_headers
                 + list(dict.fromkeys(header for _, _, header in segments)),
        "regions": record, "extra_includes": entry_includes if adopted or segments else entry_includes[:1] + [header.parent for header in skeletons.values()],
        "generated": generated,
    }


def _generation_entries(entries, reports):
    """复用已证明的站点，分别生成独立 ABI0 和对应 C 适配器。禁止改为跨类型尾跳。"""
    for entry, report in zip(entries, reports):
        yield entry, report
        for source in report.get("independent", ()):
            name = source["go_name"]
            target = {**entry["target"], "symbol": name, "go_sig": source["go_sig"]}
            spec = {"target": target, "sources": [source["source"]], "c_func": "impl_" + name,
                    "regions": entry["regions"]}
            site, = report["regions"]
            yield spec, {"regions": [{**site, "entry_point": source["entry_point"]}]}


def materialize(work_dir: Path, plan_path: Path, project_root: Path, clang: str) -> Dict[str, Any]:
    """校验计划后按输出文件生成批次清单；绑定资产未被实际消费或来源不一致时中止，不写出清单。"""
    validator = _Validator.from_file(work_dir, plan_path, project_root)
    result = validator.run()
    if not result["passed"]:
        return {"status": "rejected", "validation": result}
    if result["pending"]:
        return {"status": "rejected", "validation": result, "problems": [
            {"entry": item["entry"], "region": item["region"], "expected": "every pending item verified before materialize (run validate with --project-root)",
             "actual": item["actual"]} for item in result["pending"]
        ]}
    plan = validator.plan
    registry = validator.registry
    package = plan["package"]
    # 每个入口的来源按源文件、源符号与语义变体记录，登记时据此计算覆盖，不靠拆名字。
    entry_sources = {}
    # 通道 C 的来源清单随物化记录固定：登记与门禁据此要求标量验证记录，不听信登记时的自述。
    channel_c_entries: Dict[str, Dict[str, List[str]]] = {}
    # 各入口顺带替代的冗余 x86 档位，只用于登记覆盖，不进入来源证明。
    merged_sources: Dict[str, Dict[str, List[Dict[str, str]]]] = {}
    generation = list(_generation_entries(plan["entries"], result["entries"]))
    for entry, report in generation:
        target = entry["target"]
        group = entry_sources.setdefault(target["asm_file"], {})
        channels = channel_c_entries.setdefault(target["asm_file"], {})
        mapping = {target["symbol"]: (entry["sources"], report.get("channel_c_sources"))}
        mapping.update({f["go_name"]: ([f["source"]], validator.forward_channels.get(f["go_name"]))
                        for f in report.get("forwarders", [])})
        for symbol, (sources, pending) in mapping.items():
            group[symbol] = [
                {"function_id": source, **validator.origins[source],
                 "variant": str(target.get("variant") or "")} for source in sources
            ]
            if pending:
                channels[symbol] = list(pending)
            merged = [item for source in sources for item in validator.merged.get(source, [])]
            if merged:
                merged_sources.setdefault(target["asm_file"], {})[symbol] = merged
    out_dir = Path(plan.get("csrc_dir") or Path("build/csrc") / package)
    out_dir = out_dir if out_dir.is_absolute() else work_dir / out_dir
    problems: List[Dict[str, Any]] = []
    outputs: Dict[str, Dict[str, Any]] = {}
    include_dirs = _resolve_include_dirs(plan, work_dir)
    for entry, report in generation:
        outcome = _materialize_entry(entry, registry, work_dir, out_dir, clang, report["regions"], include_dirs)
        # 问题里同时给出 Go 入口符号与 C 入口函数，便于直接定位到适配 C。
        problems.extend(
            {"entry": entry["target"]["symbol"], "c_func": entry.get("c_func"), "region": "-", **problem}
            for problem in outcome.get("problems") or []
        )
        if "variant" not in outcome:
            continue
        group = outputs.setdefault(entry["target"]["asm_file"], {"variants": [], "assets_used": [], "files": [], "regions": [], "extra_includes": [], "generated": []})
        if report.get("scalar_oracle"):
            # 通道 C 入口的标量验证结论随物化记录固定下来，登记与门禁据此核对，不再听信登记时的自述。
            group.setdefault("scalar_oracles", {})[entry["target"]["symbol"]] = report["scalar_oracle"]
        if report.get("forwarders"):
            outcome["variant"]["forwarders"] = report["forwarders"]
            for kind in sorted(_template_kinds([outcome["variant"]])):
                outcome["files"].append(forward_template(kind))
        group["variants"].append(outcome["variant"])
        group["assets_used"].extend(outcome["assets_used"])
        group["regions"].extend(outcome.get("regions") or [])
        group["files"].extend(path for path in outcome["files"] if path not in group["files"])
        group["extra_includes"].extend(path for path in outcome.get("extra_includes") or [] if path not in group["extra_includes"])
        if outcome.get("generated"):
            group["generated"].append(outcome["generated"])
    if not problems:
        changed = [str(path) for path, digest in validator.digests.items() if not path.is_file() or _sha256(path) != digest]
        if registry_digest() != result["inputs"]["registry_sha256"]:
            changed.append("registry")
        if changed:
            problems.append({"entry": "-", "region": "-", "expected": "unchanged plan, briefs, CPG and registry",
                             "actual": changed})
    if problems:
        return {"status": "rejected", "validation": result, "problems": problems}
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "_", Path(package).name or "root")
    manifests = []
    for asm_file, group in sorted(outputs.items()):
        # 有序包含目录只解析一次：AST 核对、编译与记录共用同一组。
        directories = group["extra_includes"] + list(include_dirs)
        manifest_path = out_dir / f"{slug}__{Path(asm_file).stem}_batch.json"
        manifest = {
            "schema_version": 2, "output_s": os.path.relpath(project_root / asm_file, out_dir),
            "package": validator.package_name, "build_tags": plan.get("build_tags") or "arm64 && !noasmtest",
            "include_dirs": [os.path.relpath(directory, out_dir) for directory in directories],
            "plan_digest": result["plan_digest"], "briefs_digest": result["inputs"]["briefs_sha256"],
            "registry_digest": result["inputs"]["registry_sha256"],
            "variants": [{**item, "input": os.path.relpath(item["input"], out_dir)} for item in group["variants"]],
        }
        kernel_origins = {}
        for variant in manifest["variants"]:
            if "direct_entry" in variant:
                spec = variant["direct_entry"]
                spec["origin"], = entry_sources[asm_file][spec["go_name"]]
                if spec.get("kernel"):
                    key = (spec["kernel"], variant["tier"], variant["march"], tuple(variant.get("cflags", ())))
                    # 仅独立验证的不同原始符号可共用同一实现，仍须各自生成 ABI0 入口。
                    previous = kernel_origins.setdefault(key, spec["go_name"])
                    if previous != spec["go_name"]:
                        variant["allow_duplicate"] = True
        aliases = forward_entries(manifest["variants"], entry_sources[asm_file])
        if aliases:
            manifest["forward_template"] = forward_templates(manifest["variants"])
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifests.append({
            "asm_file": asm_file, "manifest": str(manifest_path), "manifest_sha256": _sha256(manifest_path),
            "entries": [item["go_sig"] for item in group["variants"] + aliases], "assets_used": group["assets_used"],
            "regions": group["regions"], "generated": [str(path) for path in group["generated"]],
            "entry_sources": entry_sources.get(str(asm_file), {}),
            **({"merged_sources": merged_sources[asm_file]} if asm_file in merged_sources else {}),
            "scalar_oracles": group.get("scalar_oracles") or {},
            "channel_c_entries": channel_c_entries.get(asm_file, {}),
            "compile_options": {
                "include_dirs": [str(path) for path in directories],
                "defines": [item.get("defines") or {} for item in group["variants"]],
                "cflags": [item.get("cflags", []) for item in group["variants"]],
                "march": sorted({item["march"] for item in group["variants"]}),
                "no_vectorize": [bool(item.get("no_vectorize")) for item in group["variants"]],
                "slice_mode": [item.get("slice_mode", "ptr-len") for item in group["variants"]],
            },
        })
    record = {
        "schema_version": SCHEMA_VERSION, "plan_digest": result["plan_digest"], "outputs": manifests,
        "files": [{"path": str(path), "sha256": _sha256(path)} for group in outputs.values() for path in group["files"]],
        # 计划的输入：摘要与 CPG 的路径和摘要，编译前据此确认它们没有变化。
        "sources": {
            **{label: {"path": str((work_dir / plan[label]).resolve()), "sha256": result["inputs"][f"{label}_sha256"]}
               for label in ("briefs", "cpg")},
            **validator.layout_inputs,
        },
        "inputs": result["inputs"],
    }
    (out_dir / "materialize.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "materialized", "validation": result, "outputs": manifests}


def _suggest_transfers(proposals, rows, fresh, hosts, unique, reasons, registry):
    """只查已确定的被调者或返回地址。实际形态、ABI 和帧仍由计划校验器的证明函数核实。"""
    by_name = {entry["target"]["symbol"]: fid for fid, (_, entry) in proposals.items()}
    for fid in rows:
        if fid not in unique or fid in proposals:
            continue
        fn = fresh[fid]
        blocks = fn.get("blocks") or []
        if len(blocks) != 1 or not blocks[0].get("instructions"):
            continue
        stores = (rows[fid].get("sinks") or {}).get("abi_returns", [])
        address = stores[0].get("symbol_address") if len(stores) == 1 else None
        body = (by_name.get(address["symbol"]["name"]) if address else
                blocks[0]["instructions"][0].get("callee"))
        if body not in proposals:
            continue
        short, entry = proposals[body]
        target = entry["target"]
        if "slice_result" in target or "word_view" in target:
            reasons[fid] = "direct ABI requires a single source without forwarding"
            continue
        if address:
            key = "address_sources"
            proof = _proven_address(fresh, hosts, rows, fid, body, target)
        else:
            key = "forward_sources"
            region = entry["regions"][0]
            skeleton = region["asset"] if region["source"] == "skeleton" else None
            meta = registry["optimizations"]["skeletons"].get(skeleton, {})
            proof = _proven_forward(fresh, hosts, rows, fid, body, target, skeleton=skeleton,
                                    contracts=meta.get("entry_contracts"))
        if proof:
            short.setdefault(key, []).append(fid)
            reasons.pop(fid)
        else:
            reasons[fid] = f"unproven {key}"


def _suggest_query_sources(project_root, work_dir, cpg, package, fresh, current, proposals, reasons, names, scratch):
    """仅移出已复算且受控计算均被认领的私有查询，整组证据不全时保留原缺口。"""
    if not proposals or not reasons:
        return []
    from plan9_api import feature_query_evidence
    from plan9_api import VerificationError, verify_query_sources

    entries = [entry for _, entry in proposals.values()]
    claimed = {source for spec, _ in proposals.values()
               for key in ("sources", "forward_sources", "address_sources")
               for source in (spec.get(key) or [])}
    symbols = {entry["target"]["symbol"] for entry in entries}
    declarations, implementations = {}, {}
    for host in current.get("go_hosts") or []:
        if host.get("receiver") or host.get("goarch") != "amd64":
            continue
        index = declarations if host.get("role") == "declaration" else implementations
        index.setdefault(host["name"], []).append(host)
    candidates = []
    for fid in sorted(reasons):
        fn = fresh.get(fid)
        name = fn.get("name") if fn else None
        if (not name or fn.get("goarch") != "amd64" or Path(fn["file"]).parent != Path(package)
                or fid in claimed or name in symbols or names[name] != 1 or implementations.get(name)):
            continue
        decls = declarations.get(name) or []
        if len(decls) != 1 or decls[0].get("assembly") != [fid]:
            continue
        if feature_query_evidence(fn, decls[0].get("frame"))[1]:
            continue
        candidates.append(fid)
    if not candidates:
        return []
    try:
        verify_query_sources(project_root, work_dir, cpg, package, candidates, entries, scratch=scratch,
                             build_go=confirmed_build_go(work_dir))
    except VerificationError:
        return []
    for fid in candidates:
        reasons.pop(fid)
    return candidates


def _signature_relation(left, right):
    verdict = compare_go_signatures(left.get("signature"), right.get("signature"))["verdict"]
    return {"compatible": "same", "incompatible": "different"}.get(verdict, "unknown")


def _text_pairs(directory, fresh, hosts):
    """比较同包生效的唯一同名 TEXT。签名与 ABI0 槽位均不能证明计算等价。"""
    by_name = {}
    for fn in fresh.values():
        arch, symbol, name = fn["goarch"], fn["symbol"], fn["name"]
        if (arch not in ("amd64", "arm64") or Path(fn["file"]).parent != directory
                or symbol.get("linkage") != "package" or symbol.get("pseudo") != "SB"
                or symbol.get("static") or symbol.get("package") or symbol.get("offset")
                or not name or symbol.get("name") != name):
            continue
        by_name.setdefault(name, {}).setdefault(arch, []).append(fn)

    pairs = []
    for name, group in sorted(by_name.items()):
        if any(len(group.get(arch, ())) != 1 for arch in ("amd64", "arm64")):
            continue
        fns = (group["amd64"][0], group["arm64"][0])
        left, right = (hosts.get(fn["id"]) or {} for fn in fns)
        if left.get("package") and right.get("package") and left["package"] != right["package"]:
            continue
        pair = {"name": name, "amd64": fns[0]["id"], "arm64": fns[1]["id"],
                "signature": "unknown", "layout": "unknown"}
        pairs.append(pair)
        if any(fn.get("macro_incomplete") or not h.get("package") or h.get("receiver")
               or h.get("role") != "declaration" or h.get("name") != name
               or h.get("goarch") != fn["goarch"] or h.get("assembly") != [fn["id"]]
               or Path(h["file"]).parent != directory for fn, h in zip(fns, (left, right))):
            continue
        pair["signature"] = _signature_relation(left, right)
        a, b = (_slot_layout(fn, plan9_regions.applicable_frame(fn, h.get("frame")))
                for fn, h in zip(fns, (left, right)))
        if a is not None and b is not None:
            pair["layout"] = "same" if a == b else "different"
    return pairs


def _target_review(cpg, package, proposals, fresh, hosts, arm64_peers, project, asm_file):
    """列出放回原包前需核对的同名定义，不把名字相同当作 ABI 或实现等价。"""
    from plan9_api import build_context

    # 转发也会生成独立入口。处置为源端查询的函数不在这里认领。
    sources = {fresh[fid]["name"]: fid for spec, _ in proposals.values()
               for key in ("sources", "forward_sources", "address_sources") for fid in spec.get(key, ())}
    directory = Path(package)
    peers = set(arm64_peers)
    peers.update(fn["file"] for fn in fresh.values()
                 if fn["goarch"] == "arm64" and Path(fn["file"]).parent == directory)
    existing = [str(p) for p in (Path(asm_file), Path(asm_file).with_suffix(".go")) if (project / p).exists()]
    report = {"baseline_tag": build_context(cpg)["baseline_tag"], "asm_files": sorted(peers),
              "uninspected_asm_files": sorted(arm64_peers), "text_pairs": _text_pairs(directory, fresh, hosts),
              "existing_outputs": existing}
    matches = [item for item in cpg.get("go_host_packages", ())
               if item["goarch"] == "arm64" and Path(item["directory"]) == directory]
    if len(matches) != 1 or "target_definitions" not in matches[0]:
        return {**report, "status": "unavailable"}
    by_name = {name: [] for name in sorted(sources)}
    files = {}
    for row in matches[0]["target_definitions"]:
        path = Path(row["file"])
        if (path.parent != directory or path.name not in matches[0]["sources"]
                or row["kind"] not in ("body", "declaration", "other")
                or type(row["main"]) is not bool or type(row["baseline"]) not in (bool, type(None))
                or type(row["line"]) is not int or row["line"] < 1):
            raise PlanError("invalid ARM64 package definition in CPG")
        name = row["name"]
        if name not in by_name:
            continue
        if row["kind"] != "other":
            fid = sources[name]
            host = hosts.get(fid) or {}
            relation = "unknown"
            if host.get("role") == "declaration" and host.get("assembly") == [fid] and not host.get("receiver"):
                relation = _signature_relation(host, row)
            row = {**row, "source_signature": relation}
            count = matches[0]["sources"][path.name].get("declarations")
            group = files.setdefault(row["file"], {"names": set(), "other_declarations": count})
            group["names"].add(name)
            remaining = group["other_declarations"]
            if remaining is not None:
                if type(remaining) is not int or remaining <= 0:
                    raise PlanError("invalid ARM64 declaration count in CPG")
                group["other_declarations"] -= 1
        by_name[name].append(row)
    for group in files.values():
        group["names"] = sorted(group["names"])
    entries = {}
    for name, rows in by_name.items():
        main = [row["kind"] for row in rows if row["main"]]
        baseline = [row["kind"] for row in rows if row["baseline"]]
        issues = []
        if main:
            issues.append("existing-declaration" if main == ["declaration"] else "name-conflict")
        if not report["baseline_tag"] or any(row["baseline"] is None for row in rows):
            issues.append("baseline-unknown")
        elif baseline != ["body"]:
            issues.append("check-baseline" if baseline else "no-go-baseline")
        entries[name] = {"definitions": rows, "review": issues}
    return {**report, "status": "review", "symbols": entries, "go_files": files}


def suggest(work_dir, project_root, analysis_dir, package, asm_file, march):
    """候选仅供编制计划。用同一份证据复算全包一次，不能据此直接生成或跳过校验。"""
    from collections import Counter
    from tempfile import TemporaryDirectory

    package_dir = Path(package)
    if (not package or package_dir.is_absolute() or ".." in package_dir.parts
            or package_dir.as_posix() != package or Path(asm_file).parent != package_dir
            or Path(asm_file).suffix != ".s" or not march.strip()):
        raise PlanError("expected a relative package, a .s file directly inside it and a non-empty march")
    analysis = (work_dir / analysis_dir).resolve()
    plan = {"schema_version": SCHEMA_VERSION, "package": package, "entries": []}
    relative = analysis.relative_to(work_dir)
    if relative.parts[:1] == ("analysis",):
        target = work_dir / "matching" / relative.relative_to("analysis") / "migration-briefs.json"
    else:
        target = analysis / "briefs.json"
    plan["briefs"] = target.relative_to(work_dir).as_posix()
    plan["cpg"] = (relative / "cpg.json").as_posix()
    check = _Validator(work_dir, plan, project_root)
    cpg, rows, functions, inactive, inputs = check._read_analysis()
    check._check_output(asm_file)
    # 保持提取顺序，减少同一输入从手写短计划转到建议时的符号重排。
    wanted = [fid for fid, row in rows.items()
              if row.get("variant_role") != "redundant-x86-tier"
              and row.get("scope_status") not in ("out-of-scope", "hw-probe")
              and fid not in inactive]
    if not any(Path(rows[fid]["file"]).parent == package_dir for fid in wanted):
        raise PlanError("no active sources requiring migration for this package")
    names = Counter(fn["name"] for fn in functions.values() if fn.get("build_active")
                    and fn["goarch"] == "amd64" and Path(fn["file"]).parent == package_dir)
    choices = {}
    for fid, asset in check.selections:
        choices.setdefault(fid, []).append(asset)
    unique, reasons, trials = set(), {}, {}
    for fid in wanted:
        fn = functions[fid]
        if Path(fn["file"]).parent != package_dir:
            reasons[fid] = "outside selected package"
            continue
        name = fn["name"]
        if names[name] != 1 or not name.isascii() or not IDENTIFIER.fullmatch(name):
            reasons[fid] = "ambiguous or unsupported symbol"
            continue
        unique.add(fid)
        assets = choices.get(fid, [])
        if len(assets) != 1:
            reasons[fid] = "no proven direct asset" if not assets else "multiple direct assets"
            continue
        spec = {"sources": [fid], "direct_asset": assets[0], "target": {"asm_file": asm_file, "march": march}}
        try:
            entry = _direct_spec(spec, rows, check.selections, check.registry)
        except PlanError as exc:
            reasons[fid] = str(exc)
            continue
        # 每个提议独立收集失败项，不能因为其他入口可用而忽略该入口的错误。
        trial = _Validator(work_dir, {**plan, "entries": [entry]}, project_root)
        trial.amd64_inputs = check.amd64_inputs
        trial.registry, trial.direct_kernels, trial.selections = check.registry, check.direct_kernels, check.selections
        trial.check_entry(entry, rows, functions, inactive)
        trial._check_ordinary([fid], rows, functions)
        check.kernel_sources.update(trial.kernel_sources)
        trials[fid] = spec, entry, trial

    current, hosts = check._rebuild_graph(cpg, rows)
    if not current or check.failures:
        raise PlanError(f"regenerate analysis from the current extraction: {check.failures[:1]}")
    # 图外汇编与查询分派复核可能触发构建标签检查。辅助程序只写入本次临时目录。
    with TemporaryDirectory() as scratch:
        peers = check._verify_inputs(cpg, scratch=Path(scratch))
        fresh = {fn["id"]: fn for fn in current["functions"] if fn.get("build_active")}
        if {fid for fid, fn in fresh.items() if fn["goarch"] == "amd64"} != set(rows):
            raise PlanError("inconsistent active AMD64 functions in briefs and CPG")
        proposals = {}
        for fid, (spec, entry, trial) in trials.items():
            if not trial.failures and not trial.pending:
                trial.check_direct_entry(entry, trial.reports[0], fresh, hosts, rows)
            if trial.failures or trial.pending:
                reasons[fid] = (trial.failures or trial.pending)[0]["expected"]
            else:
                proposals[fid] = spec, entry
        _suggest_transfers(proposals, rows, fresh, hosts, unique, reasons, check.registry)
        query_sources = _suggest_query_sources(project_root, work_dir, cpg, package, fresh, current,
                                               proposals, reasons, names, Path(scratch))
    reviews = _required_reviews(({**entry, **spec} for spec, entry in proposals.values()), check.registry)
    unresolved = []
    for fid, reason in sorted(reasons.items()):
        row = {"source": fid, "reason": reason}
        jump = plan9_frame.go_jump_target(fresh.get(fid), hosts.get(fid))
        if jump:
            row["go_jump_target"] = jump
        unresolved.append(row)
    out_of_scope_sources = [
        {"source": fid, "scope_status": rows[fid].get("scope_status"), "reason": rows[fid].get("scope_reason", "")}
        for fid in rows
        if rows[fid].get("scope_status") in ("out-of-scope", "hw-probe")
        and Path(rows[fid].get("file", "")).parent == package_dir
    ]
    return {**plan, "status": "partial" if reasons else "suggested", "inputs": inputs,
            "target_review": _target_review(cpg, package, proposals, fresh, hosts, peers, project_root, asm_file),
            **({"required_reviews": reviews} if reviews else {}),
            **({"query_sources": query_sources} if query_sources else {}),
            **({"out_of_scope_sources": out_of_scope_sources} if out_of_scope_sources else {}),
            "entries": [spec for spec, _ in proposals.values()],
            "unresolved": unresolved}


def validate(work_dir: Path, plan_path: Path, project_root: Optional[Path] = None) -> Dict[str, Any]:
    """校验一份计划，返回包含逐区域结论、覆盖明细、失败项与待补信息的结果。"""
    return _Validator.from_file(work_dir, plan_path, project_root).run()


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_sug = sub.add_parser("suggest", help="Suggest direct entries for review without writing a plan")
    p_sug.add_argument("--work-dir", required=True, type=Path)
    p_sug.add_argument("--project-root", required=True, type=Path)
    p_sug.add_argument("--analysis-dir", required=True, type=Path, help="Source analysis/<tag> with matching/<tag>/migration-briefs.json")
    p_sug.add_argument("--package", required=True, help="Project-relative package directory")
    p_sug.add_argument("--asm-file", required=True, help="Project-relative target .s file in this package")
    p_sug.add_argument("--march", required=True, help="Target ISA for the proposed entries")
    p_val = sub.add_parser("validate", help="Validate a plan against briefs, CPG evidence and asset contracts")
    p_val.add_argument("--work-dir", required=True, type=Path)
    p_val.add_argument("--plan", required=True, type=Path)
    p_val.add_argument("--project-root", type=Path, help="Project copy used to verify Go wrapper layers; omit to report them as pending")
    p_mat = sub.add_parser("materialize", help="Generate the c2plan9 batch manifest from a validated plan")
    p_mat.add_argument("--work-dir", required=True, type=Path)
    p_mat.add_argument("--plan", required=True, type=Path)
    p_mat.add_argument("--project-root", required=True, type=Path)
    p_mat.add_argument("--clang", default="clang")
    p_mat.add_argument("--go", default="", help="Project Go executable; accepted for command compatibility")
    p_use = sub.add_parser("usage", help="List how symbols are defined and called in one C file (diagnostic)")
    p_use.add_argument("--c-file", required=True, type=Path)
    p_use.add_argument("--symbol", action="append", required=True)
    p_use.add_argument("--march", default="armv8-a+crc+simd")
    p_use.add_argument("-I", "--include-dir", action="append", default=[])
    p_use.add_argument("-D", "--define", action="append", default=[])
    p_use.add_argument("--entry", action="append", default=[], help="C entry function; calls unreachable from it are reported")
    p_use.add_argument("--clang", default="clang")
    args = parser.parse_args()
    # 相对路径的计划与 C 源都按任务目录解析，与 Skill 约定的 `$WORK_DIR` 相对写法一致。
    if getattr(args, "plan", None) is not None and not args.plan.is_absolute():
        args.plan = args.work_dir.resolve() / args.plan
    try:
        if args.cmd == "suggest":
            try:
                result = suggest(args.work_dir.resolve(), args.project_root.resolve(), args.analysis_dir,
                                 args.package, args.asm_file, args.march)
            except (TypeError, IndexError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
                raise PlanError(f"cannot verify analysis: {exc}") from exc
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "validate":
            result = validate(args.work_dir.resolve(), args.plan, args.project_root.resolve() if args.project_root else None)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["passed"] else 1
        if args.cmd == "materialize":
            result = materialize(args.work_dir.resolve(), args.plan, args.project_root.resolve(), args.clang)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "materialized" else 1
        report = asset_references(args.c_file, args.symbol, args.clang, args.march, [Path(item) for item in args.include_dir], args.define, args.entry)
        for state in report["symbols"].values():
            state["usage"] = _usage_summary(state)
            state["sites"] = len(state["calls"])
            state["notes"] = [report["diagnostics"]] * bool(report["diagnostics"])
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except (PlanError, OSError, ValueError, KeyError) as exc:
        sys.stderr.write(f"plan9_plan: ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(_main())
