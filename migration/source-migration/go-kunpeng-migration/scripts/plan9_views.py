#!/usr/bin/env python3
"""把源端入口的参数接到库内核的参数上：展开两边签名，按视图资产求出全部可行绑定，并生成适配 C。

视图规则在 `assets/plan9-arm64/adapters/signature-views.json`。这里只解释规则，不认识具体函数或项目；
能接上不代表语义相同，是否采用由 `plan9_adopt.py` 的对拍决定。
"""

from __future__ import annotations

import heapq
import itertools
import json
from pathlib import Path
import sys
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from script_common import C_SLICE_MODES, GO_SCALAR_TYPES, ensure_plan9_analyzer  # noqa: E402

ensure_plan9_analyzer()

from asset_registry import as_function, default_assets_dir  # noqa: E402
from plan9_api import parse_go_signature  # noqa: E402

VIEWS_FILE = "adapters/signature-views.json"
VIEW_GROUPS = ("pointer_views", "count_views", "scalar_views", "result_views")
POINTER_MATCHES = ("same-class-and-width", "integer-bytes")
# 内核原型里按 64 位计数传递的 Go 类型。
COUNT_WORDS = ("int", "uint", "uintptr")
COUNT_SOURCES = ("bound-parameter-length", "integer-parameter", "every-length", "minimum-of-lengths")
# Go 数值类型在 C 适配函数里的写法。
C_TYPES = {
    "bool": "_Bool", "byte": "uint8_t", "rune": "int32_t", "int": "int64_t", "uint": "uint64_t", "uintptr": "uint64_t",
    "float32": "float", "float64": "double",
    **{f"{sign}int{bits}": f"{sign}int{bits}_t" for sign in ("", "u") for bits in (8, 16, 32, 64)},
}


class Unsupported(ValueError):
    """签名里有视图规则不处理的形状。"""


def load_views(base: Optional[Path] = None) -> Dict[str, Any]:
    """读取视图资产并核对规则字段。"""
    path = Path(base or default_assets_dir()) / VIEWS_FILE
    views = json.loads(path.read_text(encoding="utf-8"))
    problems = view_problems(views)
    if problems:
        raise ValueError(f"{VIEWS_FILE}: " + "; ".join(problems))
    return views


def view_problems(views: Any) -> List[str]:
    """列出视图资产的格式问题；规则名须唯一，匹配方式与来源须是已实现的取值。"""
    if not isinstance(views, dict) or views.get("schema_version") != 1:
        return ["schema_version must be 1"]
    problems, seen = [], set()
    for group in VIEW_GROUPS:
        rules = views.get(group)
        if not isinstance(rules, list) or not rules:
            problems.append(f"{group} must be a non-empty list")
            continue
        for rule in rules:
            name = rule.get("id") if isinstance(rule, dict) else None
            if not name or name in seen:
                problems.append(f"{group}: missing or duplicate rule id {name!r}")
                continue
            seen.add(name)
            field, allowed = ("source", COUNT_SOURCES) if group == "count_views" else ("match", POINTER_MATCHES)
            if rule.get(field) not in allowed or type(rule.get("cost")) is not int:
                problems.append(f"{group}.{name}: {field} must be one of {', '.join(allowed)} with an integer cost")
    limits = views.get("limits") or {}
    if any(type(limits.get(key)) is not int or limits[key] < 1 for key in ("bindings_per_kernel", "count_choices", "constant_choices")):
        problems.append("limits must hold positive integers")
    if any(type(views.get(key)) is not int for key in ("reorder_cost", "constant_cost", "shared_pointer_cost")):
        problems.append("reorder_cost, constant_cost and shared_pointer_cost must be integers")
    return problems


def numeric(name: str, aliases: Optional[Dict[str, str]] = None) -> Optional[Tuple[str, int]]:
    """数值类型归一为（类别，位宽）；具名类型先换成底层类型。不是数值类型时返回 None。"""
    base = (aliases or {}).get(name, name)
    spec = GO_SCALAR_TYPES.get(base)
    if spec is None:
        return None
    return "bool" if base == "bool" else "float" if spec[2] == "fpr" else "int", spec[0] * 8


def _parameter(name: str, text: str, aliases: Dict[str, str]) -> Dict[str, Any]:
    kind, element, count = "scalar", text, None
    if text == "string":
        kind, element = "string", "byte"
    elif text.startswith("[]"):
        kind, element = "slice", text[2:]
    elif text.startswith("*"):
        kind, element = "pointer", text[1:]
        if element.startswith("[") and "]" in element:
            size, _, element = element[1:].partition("]")
            if not size.isdigit():
                raise Unsupported(f"array length of {text}")
            count = int(size)
    shape = numeric(element, aliases)
    if shape is None:
        raise Unsupported(f"{name} {text}")
    return {"name": name, "type": text, "kind": kind, "element": aliases.get(element, element), "class": shape[0], "bits": shape[1],
            "array": count}


def shape_of(signature: str, aliases: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """把 Go 签名展开成参数与结果的数值形状；含结构体、接口、复数等形状时抛出 `Unsupported`。"""
    parsed = parse_go_signature(as_function(signature), with_names=True)
    if not parsed:
        raise Unsupported(f"signature {signature!r}")
    aliases = aliases or {}
    params = [_parameter(name or f"arg{index}", text, aliases)
              for index, (name, text) in enumerate(zip(parsed["names"]["params"], parsed["params"]))]
    results = []
    for text in parsed["results"]:
        shape = numeric(text, aliases)
        if shape is None:
            raise Unsupported(f"result {text}")
        results.append({"type": aliases.get(text, text), "class": shape[0], "bits": shape[1]})
    if len(results) > 1:
        raise Unsupported("more than one result")
    return {"signature": as_function(signature), "params": params, "results": results}


def constant_values(rule: Dict[str, Any]) -> List[int]:
    """内核常数参数的待试取值：`values` 逐个列出，`range` 是含两端的整数区间。"""
    if set(rule) == {"values"} and rule["values"] and all(type(value) is int for value in rule["values"]):
        return list(rule["values"])
    bounds = rule.get("range") if set(rule) == {"range"} else None
    if isinstance(bounds, list) and len(bounds) == 2 and all(type(value) is int for value in bounds) and bounds[0] <= bounds[1]:
        return list(range(bounds[0], bounds[1] + 1))
    raise ValueError("a constant needs either a non-empty integer list `values` or an inclusive `range` [low, high]")


def constant_problems(meta: Dict[str, Any], views: Dict[str, Any]) -> List[str]:
    """核对内核声明的常数参数：须是签名里的标量，取值放得进类型，组合数不超过上限。"""
    try:
        scalars = {param["name"]: param for param in shape_of(meta["go_sig"])["params"] if param["kind"] == "scalar"}
    except Unsupported as exc:
        return [f"constants need a numeric signature: {exc}"]
    problems, total = [], 1
    for name, rule in meta["constants"].items():
        param = scalars.get(name)
        if param is None:
            problems.append(f"constant {name!r} is not a scalar parameter of go_sig")
            continue
        try:
            values = constant_values(rule)
        except (ValueError, TypeError, AttributeError) as exc:
            problems.append(f"constant {name!r}: {exc}")
            continue
        total *= len(values)
        if param["class"] != "float" and any(not -(1 << param["bits"] - 1) <= value < 1 << param["bits"] for value in values):
            problems.append(f"constant {name!r} does not fit {param['bits']} bits")
    if total > views["limits"]["constant_choices"]:
        problems.append(f"{total} constant combinations exceed the limit of {views['limits']['constant_choices']}")
    return problems


def _constant_text(slot: Dict[str, Any], value: int) -> str:
    ctype = C_TYPES[slot["type"]]
    return f"({ctype}){value}" if slot["class"] == "float" else f"({ctype})0x{value & (1 << slot['bits']) - 1:x}ULL"


def _slots(shape: Dict[str, Any], slice_mode: str, count_types: Sequence[str]) -> List[Dict[str, Any]]:
    """按 C 参数次序列出内核槽位：指针、计数（注明所属切片）或标量。"""
    slots = []
    for index, param in enumerate(shape["params"]):
        item = {"param": index, "class": param["class"], "bits": param["bits"], "type": param["element"]}
        if param["kind"] == "scalar":
            tried = (shape.get("constants") or {}).get(param["name"])
            counted = tried is None and param["type"] in count_types
            slots.append({**item, "kind": "count" if counted else "scalar", "owner": None, "name": param["name"], "constant": tried})
            continue
        layout = C_SLICE_MODES[slice_mode] if param["kind"] == "slice" else C_SLICE_MODES[
            "ptr-len" if param["kind"] == "string" else "ptr-only"]
        for _, part, _ in layout:
            slots.append({**item, "kind": "pointer" if part == "ptr" else "count", "owner": None if part == "ptr" else index})
    return slots


def _length(shape: Dict[str, Any], index: int) -> Optional[str]:
    param = shape["params"][index]
    if param["kind"] in ("slice", "string"):
        return f"a{index}_len"
    return str(param["array"]) if param["array"] is not None else None


def _pointer_choices(entry: Dict[str, Any], slot: Dict[str, Any], views: Dict[str, Any]) -> List[Dict[str, Any]]:
    choices = []
    for index, param in enumerate(entry["params"]):
        if param["kind"] == "scalar":
            continue
        for rule in views["pointer_views"]:
            same = (param["class"], param["bits"]) == (slot["class"], slot["bits"])
            wider = param["class"] == slot["class"] == "int" and slot["bits"] == 8 and param["bits"] > 8
            if same if rule["match"] == "same-class-and-width" else wider:
                scale = param["bits"] // 8 if rule["scale"] == "entry-element-bytes" else 1
                choices.append({"param": index, "text": f"(void *)a{index}", "scale": scale, "rule": rule["id"], "cost": rule["cost"],
                                "pointer": True})
    return choices


def _scaled(text: str, scale: int) -> str:
    return text if scale == 1 else f"({text} * {scale})"


def _count_choices(entry: Dict[str, Any], slot: Dict[str, Any], bound: Dict[int, Dict[str, Any]], views: Dict[str, Any],
                   ) -> List[Dict[str, Any]]:
    """计数槽位的全部来源。长度按所绑定指针的字节视图放大，同一表达式只留代价最低的一条。"""
    lengths = [(index, text) for index in range(len(entry["params"])) if (text := _length(entry, index)) is not None]
    scale = max([choice["scale"] for choice in bound.values()] or [1])
    owner = bound.get(slot["owner"]) if slot["owner"] is not None else None
    choices: Dict[str, Dict[str, Any]] = {}

    def offer(text: str, rule: Dict[str, Any], uses: Tuple[int, ...] = ()) -> None:
        if text not in choices or choices[text]["cost"] > rule["cost"]:
            choices[text] = {"text": text, "rule": rule["id"], "cost": rule["cost"], "uses": uses}

    for rule in views["count_views"]:
        if rule.get("free_slots_only") and slot["owner"] is not None:
            continue
        if rule["source"] == "bound-parameter-length":
            text = _length(entry, owner["param"]) if owner else None
            if text is not None:
                offer(_scaled(text, owner["scale"]), rule)
        elif rule["source"] == "integer-parameter":
            for index, param in enumerate(entry["params"]):
                if param["kind"] == "scalar" and param["type"] in rule["go_types"]:
                    offer(_scaled(f"(int64_t)a{index}", scale), rule, (index,))
        elif rule["source"] == "every-length":
            for _, text in lengths:
                offer(_scaled(text, scale), rule)
        elif len(lengths) > 1:
            shortest = lengths[0][1]
            for _, text in lengths[1:]:
                shortest = f"({shortest} < {text} ? {shortest} : {text})"
            offer(_scaled(shortest, scale), rule)
    return sorted(choices.values(), key=lambda item: item["cost"])


def _assignments(options: Sequence[List[Dict[str, Any]]], shared_cost: int, shares: int,
                 used: FrozenSet[int] = frozenset()) -> Iterator[List[Dict[str, Any]]]:
    """逐个槽位选来源。入口参数只用一次，指针在 `shares` 次以内可供两个内核指针共用，对应原地运算。"""
    if not options:
        yield []
        return
    for choice in options[0]:
        index = choice["param"]
        if index not in used:
            rest, left = used if index is None else used | {index}, shares
        elif shares and choice.get("pointer"):
            choice, rest, left = {**choice, "rule": "shared-pointer", "cost": choice["cost"] + shared_cost}, used, shares - 1
        else:
            continue
        for tail in _assignments(options[1:], shared_cost, left, rest):
            yield [choice, *tail]


def _inversions(order: Sequence[int]) -> int:
    return sum(1 for left, right in itertools.combinations(order, 2) if left > right)


def _with_constants(binding: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """把一组接法按常数取值展开；没有常数参数时原样返回。"""
    open_slots = [(position, slot) for position, slot in enumerate(binding.pop("slots")) if slot]
    for values in itertools.product(*(slot["constant"] for _, slot in open_slots)):
        arguments = list(binding["arguments"])
        for (position, slot), value in zip(open_slots, values):
            arguments[position] = _constant_text(slot, value)
        yield {**binding, "arguments": arguments, "constants": {slot["name"]: value for (_, slot), value in zip(open_slots, values)}}


def bindings(entry: Dict[str, Any], kernel: Dict[str, Any], views: Dict[str, Any], slice_mode: str = "ptr-len") -> List[Dict[str, Any]]:
    """求内核参数的全部可行来源，按代价从低到高返回。

    入口的每个指针和标量都必须用到，长度可以不用；同类参数允许换序，保持原次序的代价低。结果须同类别同位宽。
    """
    if [(item["class"], item["bits"]) for item in entry["results"]] != [(item["class"], item["bits"]) for item in kernel["results"]]:
        return []
    slots = _slots(kernel, slice_mode, views["count_types"])
    fixed = [slot for slot in slots if slot["kind"] != "count"]
    options = []
    for slot in fixed:
        if slot["kind"] == "pointer":
            options.append(_pointer_choices(entry, slot, views))
        else:
            options.append([
                {"param": index, "text": f"a{index}", "scale": 1, "rule": rule["id"], "cost": rule["cost"]}
                for rule in views["scalar_views"] for index, param in enumerate(entry["params"])
                if param["kind"] == "scalar" and (param["class"], param["bits"]) == (slot["class"], slot["bits"])
            ] + ([{"param": None, "text": slot["name"], "rule": "kernel-constant", "cost": views["constant_cost"]}] if slot["constant"] else []))
    if not all(options):
        return []
    found: List[Tuple[int, int, Dict[str, Any]]] = []
    serial = itertools.count()
    required = {index for index, param in enumerate(entry["params"])}
    for chosen in _assignments(options, views["shared_pointer_cost"], int(kernel.get("shares", 1))):
        used = {choice["param"] for choice in chosen}
        missing = required - used
        if any(entry["params"][index]["kind"] != "scalar" for index in missing):
            continue
        bound = {slot["param"]: choice for slot, choice in zip(fixed, chosen) if slot["kind"] == "pointer"}
        base = sum(choice["cost"] for choice in chosen)
        base += views["reorder_cost"] * _inversions([choice["param"] for choice in chosen if choice["param"] is not None])
        count_slots = [slot for slot in slots if slot["kind"] == "count"]
        counts = [_count_choices(entry, slot, bound, views) for slot in count_slots]
        if not all(counts):
            continue
        # 各切片自带的长度槽位用同一种来源：要么都取自身长度，要么都取最短长度，混用没有意义。
        uniform = (item for item in itertools.product(*counts)
                   if len({choice["rule"] for slot, choice in zip(count_slots, item) if slot["owner"] is not None}) <= 1)
        for combination in itertools.islice(uniform, views["limits"]["count_choices"]):
            if missing - {index for item in combination for index in item["uses"]}:
                continue
            pool, tally = iter(chosen), iter(combination)
            picked = [next(tally) if slot["kind"] == "count" else next(pool) for slot in slots]
            found.append((base + sum(item["cost"] for item in combination), next(serial), {
                "slots": [slot if slot["kind"] == "scalar" and item["param"] is None else None for slot, item in zip(slots, picked)],
                "arguments": [item["text"] for item in picked], "views": sorted({item["rule"] for item in picked}),
                "parameters": [None if slot["kind"] == "count" else item["param"] for slot, item in zip(slots, picked)],
            }))
    kept, seen = [], set()
    for cost, _, binding in heapq.nsmallest(views["limits"]["bindings_per_kernel"] * 2, found):
        key = tuple(binding["arguments"])
        if key not in seen:
            seen.add(key)
            kept.append({**binding, "cost": cost})
    return [expanded for binding in kept[: views["limits"]["bindings_per_kernel"]] for expanded in _with_constants(binding)]


# ---------------------------------------------------------------- 适配 C

def entry_parameters(entry: Dict[str, Any]) -> List[Tuple[str, str]]:
    """入口在 C 侧的参数表（类型，名字），与 c2plan9 的 `ptr-len` 展开一致。"""
    listed = []
    for index, param in enumerate(entry["params"]):
        ctype = C_TYPES[param["element"]]
        if param["kind"] == "scalar":
            listed.append((ctype, f"a{index}"))
            continue
        listed.append((f"{ctype} *", f"a{index}"))
        if param["kind"] in ("slice", "string"):
            listed.append(("int64_t", f"a{index}_len"))
    return listed


def result_type(entry: Dict[str, Any]) -> str:
    return C_TYPES[entry["results"][0]["type"]] if entry["results"] else "void"


def adapter_function(entry: Dict[str, Any], name: str, kernel_symbol: str, arguments: Sequence[str]) -> str:
    """按入口签名写一个适配函数，函数体只转调内核。"""
    listed = ", ".join(f"{ctype}{'' if ctype.endswith('*') else ' '}{label}" for ctype, label in entry_parameters(entry)) or "void"
    call = f"{kernel_symbol}({', '.join(arguments)})"
    return f"{result_type(entry)} {name}({listed})\n{{\n    {'return ' if entry['results'] else ''}{call};\n}}\n"


def kernel_prototype(kernel: Dict[str, Any], symbol: str, slice_mode: str = "ptr-len") -> str:
    """按内核的 Go 签名写出 C 原型，供适配函数链接已编译好的内核。"""
    kinds = {"pointer": lambda slot: "void *", "count": lambda slot: "int64_t", "scalar": lambda slot: C_TYPES[slot["type"]]}
    listed = ", ".join(kinds[slot["kind"]](slot) for slot in _slots(kernel, slice_mode, COUNT_WORDS))
    return f"extern {result_type(kernel)} {symbol}({listed or 'void'});\n"


def adapter_source(kernel_text: str, origin: str, functions: Sequence[str]) -> str:
    """自包含的适配源：内核源码原文强制内联，后接适配函数。"""
    return (
        f"/* Generated by plan9_adopt.py from {origin}; do not edit. */\n#include <stdint.h>\n"
        "#pragma clang attribute push(__attribute__((always_inline)), apply_to = function)\n"
        f"{kernel_text.rstrip()}\n#pragma clang attribute pop\n\n" + "\n".join(functions)
    )
