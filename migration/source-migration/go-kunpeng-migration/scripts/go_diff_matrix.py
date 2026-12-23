#!/usr/bin/env python3
"""按函数签名与静态证据生成确定性的差分矩阵：边界长度、非对齐切片偏移、重叠视图与极值输入。

读取入口的 Go 签名、`function.json["optimization"]`（别名风险与调用方保证的 Go 守卫）和上下文包的
`oracle_consistency`，按一致性分级选定比对方式（逐位、ULP 容差或往返不变量）。矩阵交给 `go_oracle.py verify`
生成差分驱动。守卫只识别常见形状，识别不了的照原样列出，由人判断。

用法：
  python3 -B go_diff_matrix.py --signature "func F(dst, src []byte) int" \\
      [--function-json analysis/<tag>/.../function.json] [--context build/csrc/<包>/<入口>.context.json] \\
      [--vector-bytes 32] [--max-length 4096] [--out <矩阵.json>]

退出码：0 成功，1 输入错误或签名含无法生成的参数。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import ensure_plan9_analyzer, numeric_layout  # noqa: E402

ensure_plan9_analyzer()

from asset_registry import GRADES, as_function, static_grade  # noqa: E402
from go_verify_gate import GUARD_DEFAULT_LENGTHS  # noqa: E402
from plan9_api import parse_go_signature  # noqa: E402

MATRIX_SCHEMA = 1
# 边界长度沿用保护页测试的同一张表：0 与向量宽度、缓存行和页大小的前后各一格。
BULK_LENGTH = 1000
MISALIGNED_LENGTHS = (1, 3, 17, 33, 65, 129, 257, 4096)
# 元素偏移折算成字节余数后同时避开 16 与 64 的对齐。
MISALIGNED_OFFSETS = (1, 3, 7, 15, 17)
OVERLAP_LENGTHS = (1, 3, 17, 33, 65, 129, 257, 4096)
OVERLAP_KINDS = ("forward", "backward", "same")
EXTREME_LENGTH = 64
SEEDS = {"length": 1, "misaligned": 2, "overlap": 3, "extreme": 4, "planted": 5, "uneven": 6, "boundary": 7, "text": 8, "seeded": 9}
# 相关输入：切片取同一背景值，只在一个位置放标记值，元素同类型的标量取标记值。随机独立的输入几乎不会命中查找
# 目标，也不会出现相等前缀，分不出查找、比较和匹配长度这类计算的对错。
PLANTED_LENGTHS = (1, 2, 7, 8, 15, 16, 17, 31, 32, 33, 64, 100, 257)
# 放在 0、首尾、中间、16 元素边界两侧，以及恰好在末尾之后（查越界读取）；-1 表示取值集合很小的随机内容。
PLANTED_LOW_ENTROPY = -1
UNEVEN_LENGTHS = (0, 1, 7, 16, 33, 100)
UNEVEN_EXTRA = 5
BOUNDARY_LENGTHS = (1, 8, 33)
BOUNDARY_VARIANTS = 5
# 文本用例的字母表是资产数据；长度覆盖短输入、跨一个与跨多个向量。
VOCABULARIES = Path(__file__).resolve().parents[1] / "assets" / "plan9-arm64" / "tests" / "byte-vocabularies.json"
TEXT_LENGTHS = (5, 33, 100)
# 只带定长数组指针的入口没有长度可变，改用多组随机内容；标量取 0 到该上界。
SEEDED_VARIANTS = 24
SEEDED_SCALAR_LIMIT = 1000
DEFAULT_ULP_TOLERANCE = 8
COMPARISONS = GRADES
INTEGER_TYPES = ("int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16", "uint32", "uint64", "uintptr")
FLOAT_TYPES = ("float32", "float64")
VALUE_TYPES = INTEGER_TYPES + FLOAT_TYPES + ("bool",)
TYPE_BYTES = {
    "int": 8, "int8": 1, "int16": 2, "int32": 4, "int64": 8, "uint": 8, "uint8": 1, "uint16": 2, "uint32": 4,
    "uint64": 8, "uintptr": 8, "float32": 4, "float64": 8, "bool": 1,
}
# 极值集合与差分驱动模板里的 Go 表保持同一顺序；这里只用来判断极值用例是否落在守卫范围内。
INT_EXTREMES = (0, 1, -1, 2**63 - 1, -(2**63), 0x5555555555555555 - 2**64, 0xAAAAAAAAAAAAAAAA - 2**64,
                -(2**63), 2**63 - 1, 0x0101010101010101, 0xFF00FF00FF00FF00 - 2**64)
FLOAT_EXTREMES = (0.0, -0.0, 1.0, -1.0, float("inf"), float("-inf"), float("nan"), 1.7976931348623157e308,
                  -1.7976931348623157e308, 5e-324, -5e-324, 0.5, 1.5, 255.5, 65535.5, 1e10)
_KINDS = ("length", "misaligned", "overlap", "extreme", "planted", "uneven", "boundary", "text", "seeded")
_IDENTIFIER = r"[A-Za-z_]\w*"
_NUMBER = r"\d+"
_GUARD_FORMS = (
    ("length_min", re.compile(rf"^len\(({_IDENTIFIER})\)\s*>=\s*({_NUMBER})$")),
    ("length_min_exclusive", re.compile(rf"^len\(({_IDENTIFIER})\)\s*>\s*({_NUMBER})$")),
    ("equal_lengths", re.compile(rf"^len\(({_IDENTIFIER})\)\s*==\s*len\(({_IDENTIFIER})\)$")),
    ("count_bounded", re.compile(rf"^({_IDENTIFIER})\s*<=\s*(?:len|cap)\(({_IDENTIFIER})\)$")),
    ("count_bounded", re.compile(rf"^(?:len|cap)\(({_IDENTIFIER})\)\s*>=\s*({_IDENTIFIER})$")),
)


def describe(signature: str, aliases: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """解析 Go 签名并给每个参数、结果定型；无法生成的槽位列在 `unsupported`。

    方法签名改写成以接收者为首参数的函数。切片、字符串、数值指针、数值标量与定长数值数组可以生成；
    含指针的结构体、接口、映射、通道、函数与非数值元素不生成。`aliases` 给出具名类型展平后的布局，Go 侧仍用原类型名。
    元素本身是数组或纯数值结构体时，`lanes` 是每个元素含多少个基本数值，`elem` 是基本数值类型。
    """
    aliases = aliases or {}
    parsed = parse_go_signature(as_function(signature), with_names=True)
    if not parsed:
        raise ValueError(f"not a single Go signature: {signature!r}")
    params, unsupported = [], []
    for index, (kind, name) in enumerate(zip(parsed["params"], parsed["names"]["params"])):
        slot: Dict[str, Any] = {"index": index, "name": name or f"p{index}", "type": kind}
        base, variadic, kind = None, False, aliases.get(kind, kind)
        if kind.startswith("[]"):
            slot["kind"], base = "slice", kind[2:]
        elif kind.startswith("..."):
            slot["kind"], base, variadic = "slice", kind[3:], True
        elif kind.startswith("["):
            slot["kind"], (base, slot["array"]) = "scalar", numeric_layout(kind, aliases) or (kind, 0)
        elif kind.startswith("*"):
            slot["kind"], base = "ptr", kind[1:]
        elif kind == "string":
            slot["kind"] = "string"
        elif aliases.get(kind, kind) in VALUE_TYPES:
            slot["kind"] = "scalar"
        else:
            unsupported.append(f"parameter {index + 1} ({slot['name']} {kind})")
            params.append(slot)
            continue
        slot["variadic"] = variadic
        if base and slot["kind"] in ("slice", "ptr"):
            # 指向普通数值数组的指针由反射直接填写，其余聚合类型按基本数值造缓冲区。
            plain = slot["kind"] == "ptr" and re.fullmatch(r"\[\d+\]\w+", aliases.get(base, base)) and base.startswith("[")
            base, count = numeric_layout(base, aliases) or (base, None)
            if count is not None:
                slot["array" if plain else "lanes"] = count
        if base:
            slot["elem"] = base
        if base and base not in VALUE_TYPES:
            unsupported.append(f"parameter {index + 1} ({slot['name']} {kind})")
        params.append(slot)
    results = []
    for index, kind in enumerate(parsed["results"]):
        base = re.sub(r"^(?:\[\]|\*)?", "", kind)
        base = aliases.get(base, base)
        if not (kind == "string" or aliases.get(kind, kind) in VALUE_TYPES or (kind.startswith(("[]", "*")) and base in VALUE_TYPES)):
            unsupported.append(f"result {index + 1} ({kind})")
        results.append({"index": index, "type": kind, "elem": base or None})
    return {"entry": parsed["name"], "params": params, "results": results, "unsupported": unsupported}


def _guards(optimization: Optional[Dict[str, Any]], names: List[str], stated: Sequence[Sequence[str]] = ()) -> Dict[str, Any]:
    """识别调用方保证的守卫：切片最小长度、等长与计数上界；其余原样列出。

    `stated` 是命令行给出的（守卫，依据）；写法不认识时报错，不能悄悄不生效。
    """
    guaranteed = [*(((optimization or {}).get("go_preconditions") or {}).get("guaranteed") or []), *(guard for guard, _ in stated)]
    parsed, unparsed = [], []
    for text in guaranteed:
        for term in str(text).split("&&"):
            term = term.strip()
            if not term:
                continue
            for kind, pattern in _GUARD_FORMS:
                match = pattern.match(term)
                if not match:
                    continue
                first, second = match.group(1), match.group(2)
                if kind != "length_min" and kind != "length_min_exclusive" and second not in names:
                    break
                if first not in names:
                    break
                record = {"guard": term, "kind": kind, "param": first}
                if kind in ("length_min", "length_min_exclusive"):
                    record["min"] = int(second) + (1 if kind == "length_min_exclusive" else 0)
                elif kind == "count_bounded":
                    record["bound_by"] = second
                parsed.append(record)
                break
            else:
                unparsed.append(term)
    ignored = [guard for guard, _ in stated if guard.strip() not in {record["guard"] for record in parsed}]
    if any(not evidence.strip() for _, evidence in stated):
        raise ValueError("every stated guard needs the place that proves it (file:line)")
    if ignored:
        raise ValueError(f"unknown guard {ignored[0]!r}: use `n <= len(p)` or `len(p) >= 16` with parameter names of the signature")
    floors = [record["min"] for record in parsed if record["kind"] in ("length_min", "length_min_exclusive")]
    return {
        "parsed": parsed,
        "unparsed": unparsed,
        "complete": bool(((optimization or {}).get("go_preconditions") or {}).get("complete")),
        "length_floor": max(floors) if floors else 0,
    }


def _alias_pairs(description: Dict[str, Any], optimization: Optional[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str]:
    """别名对：写入参数与可能与之重叠的另一个切片参数，元素类型须相同。"""
    by_name = {slot["name"]: slot for slot in description["params"]}
    slices = [slot for slot in description["params"] if slot["kind"] == "slice"]
    pairs, source = [], "alias_risks"
    for risk in (optimization or {}).get("alias_risks") or []:
        written = by_name.get(risk.get("written_param"))
        for other in risk.get("other_params") or []:
            partner = by_name.get(other)
            if (written and partner and written["kind"] == partner["kind"] == "slice"
                    and (written["elem"], written.get("lanes")) == (partner["elem"], partner.get("lanes"))):
                pairs.append({"written": written["index"], "other": partner["index"]})
    if not pairs and len(slices) > 1:
        for other in slices[1:]:
            if (other["elem"], other.get("lanes")) == (slices[0]["elem"], slices[0].get("lanes")):
                pairs.append({"written": slices[0]["index"], "other": other["index"]})
        if pairs:
            source = "first-slice heuristic (no alias_risks recorded)"
    unique: List[Dict[str, Any]] = []
    for pair in pairs:
        if pair not in unique:
            unique.append(pair)
    for pair in unique:
        pair["written_param"] = description["params"][pair["written"]]["name"]
        pair["other_param"] = description["params"][pair["other"]]["name"]
    return unique, source


def comparison_for(signature: str, consistency: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """比对方式取自一致性分级；没有可用的分级时沿用静态分级（签名含浮点用 ULP 容差，其余逐位）。"""
    grade = (consistency or {}).get("grade")
    if grade in COMPARISONS:
        return grade, "oracle_consistency grade"
    comparison, _ = static_grade(as_function(signature))
    return comparison, "static grade without an admitted reference"


def _extreme_in_contract(slot: Dict[str, Any], rotation: int, length: int, guards: List[Dict[str, Any]]) -> bool:
    """标量极值须满足识别出的计数上界守卫，否则该用例记为契约之外。"""
    value = None
    for record in guards:
        if record["kind"] != "count_bounded" or record["param"] != slot["name"]:
            continue
        if value is None:
            if slot["type"] in FLOAT_TYPES:
                value = FLOAT_EXTREMES[rotation % len(FLOAT_EXTREMES)]
            else:
                value = INT_EXTREMES[rotation % len(INT_EXTREMES)]
                if slot["type"] in INTEGER_TYPES[:5]:
                    value = (value + 2**63) % 2**64 - 2**63
        try:
            if not value <= length:
                return False
        except TypeError:
            return False
    return True


def _case(kind: str, length: int, *, residue: int = 0, overlap: str = "none", pair: int = 0, shift: int = 0,
          extreme: int = -1, in_contract: bool = True, plant: int = PLANTED_LOW_ENTROPY, variant: int = 0,
          uneven: int = -1) -> Dict[str, Any]:
    label = {
        "length": f"length-{length:04d}",
        "misaligned": f"misaligned-{length:04d}-r{residue:02d}",
        "overlap": f"overlap-{overlap}-" + (f"pair{pair}-" if pair else "") + f"s{shift}-{length:04d}",
        "extreme": f"extreme-{extreme:02d}",
        "planted": f"planted-{length:04d}-" + (f"p{plant:04d}" if plant >= 0 else f"mixed{variant}"),
        "uneven": f"uneven-{length:04d}-s{uneven}",
        "boundary": f"boundary-{length:04d}-{variant}",
        "text": f"text-{length:04d}-{variant}",
        "seeded": f"seeded-{variant:02d}",
    }[kind]
    return {
        "name": label, "kind": kind, "length": length, "residue": residue, "overlap": overlap, "pair": pair,
        "shift": shift, "seed": SEEDS[kind] + (variant << 8), "extreme": extreme, "in_contract": in_contract,
        "plant": plant, "variant": variant, "uneven": uneven,
    }


def load_vocabularies(path: Path = VOCABULARIES) -> List[Dict[str, str]]:
    """读取文本用例的字母表；首字符须是单字节，用来补齐末尾。"""
    listed = json.loads(path.read_text(encoding="utf-8"))["vocabularies"]
    for item in listed:
        if not item.get("id") or len(item.get("alphabet") or "") < 2 or len(item["alphabet"][0].encode()) != 1:
            raise ValueError(f"{path.name}: every vocabulary needs an id and an alphabet that starts with a single-byte character: {item}")
    return listed


def _planted_cases(max_length: int, vector: int, floor: int) -> List[Dict[str, Any]]:
    """相关输入用例：标记位置覆盖首尾、中间、向量边界两侧与末尾之后，背景值和标记值随序号轮换。"""
    cases: List[Dict[str, Any]] = []
    for length in PLANTED_LENGTHS:
        if length > max_length:
            continue
        spots = {0, length // 2, length - 1, length, 15, 16} | ({vector - 1, vector} if vector > 1 else set())
        for plant in sorted(spot for spot in spots if spot <= length):
            cases.append(_case("planted", length, plant=plant, variant=len(cases), in_contract=length >= floor))
        for variant in range(2):
            cases.append(_case("planted", length, variant=variant, in_contract=length >= floor))
    return cases


def build_matrix(
    signature: str, optimization: Optional[Dict[str, Any]] = None, consistency: Optional[Dict[str, Any]] = None, *,
    max_length: int = 4096, vector_bytes: Optional[int] = None, selection: bool = False, seed: int = 0,
    no_partial_overlap: str = "", no_overlap: str = "", guaranteed: Sequence[Sequence[str]] = (),
    aliases: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """生成差分矩阵。长度指每个切片参数的元素数，所有切片取同一长度。

    七类用例：`length`（对齐、按边界长度递增，含一个不代表边界的 `bulk` 长度）、`misaligned`（起始地址余数
    同时避开 16 与 64 字节对齐）、`overlap`（写入参数与另一个切片前向、后向或同址重叠）、`extreme`（极值集合
    逐位旋转）、`planted`（元素取同一背景值、只在一个位置放标记值，同类型标量取标记值）、`text`（字节
    切片取自字母表，校验与分类函数靠随机字节测不出差别）、`seeded`（入口只有定长数组时的多组随机内容）。`selection` 供挑选内核时使用，
    另加各切片长度不等的 `uneven`（区分按哪个长度循环）和取元素类型最小、最大值的 `boundary`（记为契约之外，
    只提示与参考在溢出处的差别）。`seed` 整体更换随机输入，
    挑选与正式差分用不同的值。`aliases` 给出具名类型展平后的布局。`no_partial_overlap`
    写明调用方从不传入部分重叠切片的依据，给出后前向与后向重叠记为契约之外；`no_overlap` 写明
    调用方总是传入互不重叠切片的依据，给出后同址用例也记为契约之外。`guaranteed` 是静态分析
    没有识别出的调用方守卫及其依据。低于调用方保证的最小长度、或违反计数上界的用例记为契约之外，只统计不判失败。
    """
    if max_length < 0:
        raise ValueError("--max-length must be non-negative")
    description = describe(signature, aliases)
    if description["unsupported"]:
        raise ValueError(
            "the signature has slots the matrix cannot generate: " + "; ".join(description["unsupported"])
            + "; pass --context or --numeric-type '<type>=[N]<element>' for named layouts, or write a dedicated driver with go_verify_gate.py render-diff"
        )
    names = [slot["name"] for slot in description["params"]]
    guards = _guards(optimization, names, guaranteed)
    pairs, pair_source = _alias_pairs(description, optimization)
    comparison, basis = comparison_for(signature, consistency)
    slices = [slot for slot in description["params"] if slot["kind"] in ("slice", "string")]
    first = slices[0] if slices else None
    elem_bytes = TYPE_BYTES.get((first or {}).get("elem") or "uint8", 1)
    widths = [int(hint.get("vector_width") or 0) for hint in (optimization or {}).get("unroll_hints") or []]
    if vector_bytes is None and widths:
        vector_bytes = max(widths) // 8
    vector = max(1, int(vector_bytes) // elem_bytes) if vector_bytes else 0
    floor = guards["length_floor"]
    lengths = sorted({length for length in GUARD_DEFAULT_LENGTHS if length <= max_length} | {BULK_LENGTH}
                     | ({max(floor - 1, 0), floor, floor + 1} if floor else set())
                     | ({vector - 1, vector, vector + 1, 2 * vector - 1, 2 * vector + 1} if vector > 1 else set()))
    lengths = [length for length in lengths if length <= max_length]
    cases: List[Dict[str, Any]] = []
    # 没有切片或字符串参数时长度与对齐都无从谈起，只保留极值用例。
    for length in lengths if slices else ():
        cases.append(_case("length", length, in_contract=length >= floor))
    for length in MISALIGNED_LENGTHS if slices else ():
        if length > max_length:
            continue
        for offset in MISALIGNED_OFFSETS:
            residue = (offset * elem_bytes) % 64
            if any(item["kind"] == "misaligned" and item["length"] == length and item["residue"] == residue for item in cases):
                continue
            cases.append(_case("misaligned", length, residue=residue, in_contract=length >= floor))
    shifts = sorted({1, vector} - {0}) if vector > 1 else [1]
    for index, pair in enumerate(pairs):
        for overlap in OVERLAP_KINDS:
            for shift in (shifts if overlap != "same" else [0]):
                for length in OVERLAP_LENGTHS:
                    if length > max_length:
                        continue
                    cases.append(_case("overlap", length, overlap=overlap, pair=index, shift=shift,
                                       in_contract=length >= floor and not (no_overlap or no_partial_overlap and overlap != "same")))
    count_guards = [record for record in guards["parsed"] if record["kind"] == "count_bounded"]
    values = [slot for slot in description["params"] if slot["type"] in VALUE_TYPES or slot.get("elem") in VALUE_TYPES]
    float_slots = [slot for slot in values if slot["type"] in FLOAT_TYPES or slot.get("elem") in FLOAT_TYPES]
    int_slots = [slot for slot in values if slot not in float_slots]
    rotations = max([len(FLOAT_EXTREMES) if float_slots else 0, len(INT_EXTREMES) if int_slots else 0, 1])
    for rotation in range(rotations):
        bounded = all(_extreme_in_contract(slot, rotation, EXTREME_LENGTH, count_guards)
                      for slot in description["params"] if slot["kind"] == "scalar")
        cases.append(_case("extreme", min(EXTREME_LENGTH, max_length) if slices else 0, extreme=rotation,
                           in_contract=bounded))
    if slices:
        cases.extend(_planted_cases(max_length, vector, floor))
    vocabularies = load_vocabularies() if any(slot["kind"] == "string" or slot["elem"] in ("uint8", "byte") for slot in slices) else []
    cases.extend(_case("text", length, variant=index, in_contract=length >= floor)
                 for index in range(len(vocabularies)) for length in TEXT_LENGTHS if length <= max_length)
    if not slices and any(slot["kind"] == "ptr" and (slot.get("array") or slot.get("lanes")) for slot in description["params"]):
        cases.extend(_case("seeded", min(SEEDED_SCALAR_LIMIT, max_length), variant=variant) for variant in range(SEEDED_VARIANTS))
    if selection and len(slices) > 1:
        cases.extend(_case("uneven", length, uneven=slot["index"], shift=UNEVEN_EXTRA)
                     for length in UNEVEN_LENGTHS for slot in slices)
    if selection:
        cases.extend(_case("boundary", length, variant=variant, in_contract=False)
                     for length in (BOUNDARY_LENGTHS if slices else (0,)) for variant in range(BOUNDARY_VARIANTS))
    for item in cases:
        item["seed"] += seed << 16
    in_contract = [item for item in cases if item["in_contract"]]
    return {
        "schema_version": MATRIX_SCHEMA,
        "signature": as_function(signature),
        "entry": description["entry"],
        "params": description["params"],
        "results": description["results"],
        "comparison": comparison,
        "comparison_basis": basis,
        "ulp_tolerance": DEFAULT_ULP_TOLERANCE if comparison == "float-ulp" else 0,
        "consistency": {key: (consistency or {}).get(key) for key in ("kind", "admission", "grade", "basis")} if consistency else None,
        "element_bytes": {slot["name"]: TYPE_BYTES.get(slot.get("elem") or "uint8", 1) for slot in slices},
        "vector_bytes": vector_bytes or 0,
        "alias_pairs": pairs,
        "alias_pairs_source": pair_source,
        "alias_contract": {"rule": "disjoint" if no_overlap else "exact-or-disjoint", "evidence": no_overlap or no_partial_overlap}
                          if no_overlap or no_partial_overlap else None,
        "stated_guards": [{"guard": guard, "evidence": evidence} for guard, evidence in guaranteed],
        "vocabularies": [item["alphabet"] for item in vocabularies],
        "guards": guards,
        "max_length": max_length,
        "lengths": lengths,
        "cases": cases,
        "counts": {
            "total": len(cases), "in_contract": len(in_contract),
            **{kind: sum(1 for item in cases if item["kind"] == kind) for kind in _KINDS},
        },
    }


def numeric_types(items: Optional[List[str]]) -> Dict[str, str]:
    """解析命令行给出的具名类型布局，写法是 `<类型名>=<底层类型>`，聚合类型写成 `<类型名>=[<个数>]<底层类型>`。"""
    found = {}
    for item in items or []:
        name, _, basic = item.partition("=")
        if not name or numeric_layout(basic) is None:
            raise ValueError(f"--numeric-type must be <type name>=<basic Go type or [N]type>: {item!r}")
        found[name] = basic
    return found


def load_evidence(function_json: Optional[Path] = None, context: Optional[Path] = None) -> Dict[str, Any]:
    """读取 `function.json` 的 `optimization` 与上下文包的 `oracle_consistency`、签名和函数 ID；两者都可缺省。"""
    evidence: Dict[str, Any] = {"optimization": None, "consistency": None, "signature": None, "function_id": None,
                                "numeric_types": {}}
    if function_json:
        evidence["optimization"] = json.loads(Path(function_json).read_text(encoding="utf-8")).get("optimization")
    if context:
        document = json.loads(Path(context).read_text(encoding="utf-8"))
        evidence["consistency"] = document.get("oracle_consistency")
        evidence["optimization"] = evidence["optimization"] or document.get("optimization")
        evidence["signature"] = (document.get("abi0") or {}).get("signature")
        evidence["numeric_types"] = (document.get("abi0") or {}).get("numeric_types") or {}
        evidence["function_id"] = (document.get("entry") or {}).get("function_id")
    return evidence


def main() -> int:
    """命令行入口：解析参数，生成并输出差分矩阵 JSON。"""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--signature", help="Go signature of the entry; a method signature takes its receiver first")
    parser.add_argument("--function-json", type=Path, help="analysis/<tag>/.../function.json (reads optimization)")
    parser.add_argument("--context", type=Path, help="channel B context package (reads oracle_consistency)")
    parser.add_argument("--vector-bytes", type=int, help="source vector width in bytes (default: unroll_hints)")
    parser.add_argument("--max-length", type=int, default=4096, help="drop longer cases (default: 4096)")
    parser.add_argument("--out", type=Path, help="write the matrix here instead of stdout")
    args = parser.parse_args()
    try:
        evidence = load_evidence(args.function_json, args.context)
        matrix = build_matrix(args.signature or evidence["signature"] or "", evidence["optimization"], evidence["consistency"],
                              max_length=args.max_length, vector_bytes=args.vector_bytes,
                              aliases=evidence["numeric_types"])
        text = json.dumps(matrix, ensure_ascii=False, indent=2)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
            print(json.dumps({"status": "ok", "out": str(args.out), "comparison": matrix["comparison"],
                              "counts": matrix["counts"], "alias_pairs": len(matrix["alias_pairs"]),
                              "unparsed_guards": matrix["guards"]["unparsed"]}, ensure_ascii=False))
        else:
            print(text)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
