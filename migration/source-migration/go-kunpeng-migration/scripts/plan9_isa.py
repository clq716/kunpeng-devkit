"""读取 amd64 架构与指令表。按操作码和已分类的操作数一次查表，不解析汇编文本。"""

from itertools import product
import json
from pathlib import Path
from typing import NamedTuple


_ROOT = Path(__file__).resolve().parents[1] / "assets" / "plan9-analysis"
_ROLES = {"read", "write", "read-write", "address", "target", "prefetch"}


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"重复的 ISA 字段 {name}")
        result[name] = value
    return result


def _read(kind):
    path = _ROOT / kind / "amd64.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        if data["schema_version"] != 1 or data["architecture"] != "amd64":
            raise ValueError("不支持的版本或架构")
        return data
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError(f"无法加载 ISA 资产 {path}: {exc}") from exc


_ARCH = _read("architecture")
FLAGS = tuple(_ARCH["flags"])
_GPRS = _ARCH["register_aliases"]
_ALIASES = _unique((name, unit) for unit, names in _GPRS.items() for name in [unit, *names])
_VECTORS = {
    f"{prefix}{n}": prefix
    for prefix in _ARCH["vector_widths"]
    for n in range(_ARCH["vector_count"])
}
_ALIASES.update({name: _ARCH["vector_unit"] + name[1:] for name in _VECTORS})
_CONDITIONS = _unique(
    (code, tuple(row["reads"])) for row in _ARCH["conditions"] for code in row["codes"]
)
_GROUPS = {
    "flags": FLAGS,
    "low-vectors": tuple(_ARCH["vector_unit"] + str(n) for n in range(_ARCH["legacy_vector_count"])),
}


def unit(name):
    """按架构表把子寄存器、不同宽度的向量寄存器映射为同一数据流单元。"""
    return _ALIASES.get(name, name)


GPRS = frozenset(_GPRS)
VECTOR_UNITS = frozenset(unit(name) for name in _VECTORS)


class Rule(NamedTuple):
    operation: str
    roles: tuple
    width_bits: int
    write_width_bits: int
    extension: str
    reads: tuple
    writes: tuple
    undefined: tuple
    count_register: str
    imm8_min: int
    requires_encoding: bool


def _expand(names):
    for name in names:
        if name in _GROUPS:
            yield from _GROUPS[name]
        elif name in FLAGS or name in _GPRS:
            yield name
        else:
            raise ValueError(f"未知的隐式寄存器或标志 {name}")


def _compile(data):
    """展开固定宽度、条件码和形态。重叠形态直接报错，不依赖 JSON 排列顺序。"""
    rules, operations = {}, {}
    classes = data["operand_classes"]
    valid_kinds = {"memory", "immediate", "symbol", "gpr", *_ARCH["vector_widths"]}
    if any(not group or set(group) - valid_kinds for group in classes.values()):
        raise ValueError("操作数类别包含空集或未知类型")
    for family in data["families"]:
        form = data["forms"][family["form"]]
        roles = tuple(form["roles"])
        if set(roles) - _ROLES or any(len(row) != len(roles) for row in form["shapes"]):
            raise ValueError(f"操作数与角色不匹配 {family['form']}")
        if "imm8_min" in form and (
            form["imm8_min"] not in (0, -128) or any(not row or row[0] != "imm" for row in form["shapes"])
        ):
            raise ValueError(f"非法字节立即数形态 {family['form']}")
        reads = tuple(_expand(family.get("reads", ())))
        writes = tuple(_expand(family.get("writes", ())))
        writes_data = bool({"write", "read-write"}.intersection(roles) or GPRS.intersection(writes))
        undefined = tuple(family.get("undefined", ()))
        if set(undefined) - set(writes).intersection(FLAGS):
            raise ValueError(f"未定义标志必须包含在写入标志中 {family['operations']}")
        conditions = _CONDITIONS if family.get("conditional") else {"": ()}
        sizes = family.get("sizes", [""])
        for (stem, operation), size, (code, flags) in product(
            family["operations"].items(), sizes, conditions.items()
        ):
            op = stem + size + code
            if operations.setdefault(op, operation) != operation:
                raise ValueError(f"指令操作冲突 {op}")
            for row in form["shapes"]:
                for shape in product(*(classes[kind] for kind in row)):
                    width = _ARCH["widths"][size] if size else family.get("width_bits", 0)
                    if family.get("vector_width"):
                        widths = {_ARCH["vector_widths"][k] for k in shape if k in _ARCH["vector_widths"]}
                        if len(widths) != 1:
                            continue
                        width = widths.pop()
                    out = family.get("write_width_bits", width) if writes_data else 0
                    extension = family.get("extension", "")
                    if extension and (extension not in {"sign", "zero"} or not 0 < width < out):
                        raise ValueError(f"非法扩展宽度或类型 {op}")
                    if (op, shape) in rules:
                        raise ValueError(f"重复的操作数形态 {op} {shape}")
                    rules[op, shape] = Rule(
                        operation, roles, width, out, extension, reads + flags, writes, undefined,
                        form.get("count_register"), form.get("imm8_min"), form.get("requires_encoding", False),
                    )
    return rules, operations


_TABLE = _read("instructions")
try:
    _RULES, _OPERATIONS = _compile(_TABLE)
except (ValueError, TypeError, KeyError) as exc:
    raise ValueError(f"无效的 ISA 指令表 {_ROOT / 'instructions' / 'amd64.json'}: {exc}") from exc
OPERATIONS = frozenset(_OPERATIONS.values())
ZEROING = frozenset(_TABLE["zeroing"])


def operation_of(op):
    """仅供缺少 operation 的旧图获取操作类别。新图必须由 lookup 校验操作数形态。"""
    return _OPERATIONS.get(op, "opaque")


def _operand_class(arg):
    kind = arg.get("kind")
    if kind == "memory" and arg.get("index") in _VECTORS:
        return None  # 向量变址交由 gather/scatter 通道模型解析
    if kind != "register":
        return kind if kind in {"memory", "immediate", "symbol"} else None
    name = arg.get("register")
    if name in _VECTORS and arg.get("register_class") in (None, "vector"):
        return _VECTORS[name]
    if unit(name) in _GPRS and arg.get("register_class") in (None, "general-purpose", "sub-register"):
        return "gpr"


def _shift_effect(rule, operand):
    """只有移位计数确定为非零时，才能去掉旧标志依赖。变量和有效零计数保留表中保守结果。"""
    if operand["kind"] == "register":
        return rule if operand["register"] in {rule.count_register, "CL"} else None
    value = operand.get("value")
    if type(value) is not int:
        return rule
    bits = rule.width_bits
    count = value & (63 if bits == 64 else 31)
    rotate = rule.operation in {"rol", "ror"}
    if not count or rotate and count % bits == 0:
        return rule
    undefined = [] if rotate else ["AF"]
    if count != 1:
        undefined.append("OF")
    if count >= bits and rule.operation in {"shr", "shl"}:
        undefined.append("CF")
    return rule._replace(reads=(), undefined=tuple(undefined))


def lookup(op, operands, encoding_evidence=False):
    """只接受已登记的形态和编码条件，未建模的指令由调用方记录缺口。"""
    rule = _RULES.get((op, tuple(map(_operand_class, operands))))
    if not rule or rule.requires_encoding and not encoding_evidence:
        return None
    if rule.imm8_min is not None:
        immediate = operands[0].get("value")
        if type(immediate) is not int or not rule.imm8_min <= immediate <= 255:
            return None
    if rule.count_register:
        return _shift_effect(rule, operands[0])
    return rule
