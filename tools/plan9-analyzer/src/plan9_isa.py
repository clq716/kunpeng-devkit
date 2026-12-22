"""读取 amd64 架构与指令表。按操作码和已分类的操作数一次查表，不解析汇编文本。"""

from itertools import product
import json
import math
import re
from pathlib import Path
import struct
from typing import NamedTuple


import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyzer_common import ANALYSIS_ASSETS_DIR, ensure_import_paths, go_register_aliases

ensure_import_paths()
_ROOT = ANALYSIS_ASSETS_DIR
_ROLES = {"read", "write", "read-write", "address", "target", "prefetch", "ignore"}
# 只声明读写结构和编码约束、不声明计算公式的指令族。命中后保留公式缺口，不生成通道或常量。
FORMULA_UNKNOWN = "formula-unknown"
_FORMULA_ATTRIBUTES = {"lane_bits", "vector_width", "vector_result", "predicate", "count_register",
                       "extension", "conditional"}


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
_BARE_TAIL = frozenset(_ARCH["bare_tail_immediate"])
COMPARE_PREDICATES = ("equal", "signed-greater")
FLAGS = tuple(_ARCH["flags"])
RETURN_BYTES = _ARCH["widths"]["Q"] // 8
ABI0_ZERO_SIZE_EXEMPT_FLAG = _ARCH["abi0_zero_size_exempt_flag"]
if not isinstance(ABI0_ZERO_SIZE_EXEMPT_FLAG, str) or not ABI0_ZERO_SIZE_EXEMPT_FLAG.isupper():
    raise ValueError("invalid abi0_zero_size_exempt_flag")
STACK_ALIGNMENT = _ARCH.get("stack_alignment_bytes")
if type(STACK_ALIGNMENT) is not int or STACK_ALIGNMENT != RETURN_BYTES:
    raise ValueError("AMD64 Go stack_alignment_bytes must equal the machine word size")


IMPLICIT_CALL_PSEUDOS = frozenset(_ARCH["implicit_call_pseudos"])
_GPRS = _ARCH["register_aliases"]
_ALIASES = _unique((name, unit) for unit, names in _GPRS.items() for name in [unit, *names])
GO_REGISTER_ALIASES = go_register_aliases(_ARCH)
_ALIASES.update(GO_REGISTER_ALIASES)
_VECTORS = {
    f"{prefix}{n}": prefix
    for prefix in _ARCH["vector_widths"]
    for n in range(_ARCH["vector_count"])
}
_ALIASES.update({name: _ARCH["vector_unit"] + name[1:] for name in _VECTORS})


def _mask_units(spec):
    """K 寄存器均可保存数据，零号编码在写掩码位置表示不使用掩码。"""
    if (not isinstance(spec, dict) or spec.keys() != {"data_only", "writemasks"}
            or spec["data_only"] != "K0" or not isinstance(spec["writemasks"], list)
            or len(spec["writemasks"]) != 7
            or any(not isinstance(reg, str) or not re.fullmatch(r"K[1-7]", reg) for reg in spec["writemasks"])
            or len(set(spec["writemasks"])) != 7):
        raise ValueError("非法 AMD64 掩码寄存器")
    writable = frozenset(spec["writemasks"])
    return writable | {spec["data_only"]}, writable


MASK_UNITS, WRITEMASK_UNITS = _mask_units(_ARCH.get("mask_registers"))


def _condition(row):
    """校验条件式和指令实际读取的有序标志。文本不执行，受限语法可由 condition_holds 判值。"""
    text = row.get("predicate")
    atom = r"[A-Z]{2}(?:==|!=)(?:[01]|[A-Z]{2})"
    if not isinstance(text, str) or not re.fullmatch(rf"{atom}(?:[&|]{atom})?", text):
        raise ValueError(f"无效条件式 {text!r}")
    flags = re.findall(r"[A-Z]{2}", text)
    if flags != row.get("reads") or not set(flags) <= set(FLAGS) or len(set(flags)) != len(flags):
        raise ValueError(f"条件式与标志读取不一致 {text}")
    return text, tuple(flags)


CONDITIONS = _unique((code, _condition(row)) for row in _ARCH["conditions"] for code in row["codes"])
_X87 = tuple(_ARCH["x87_stack"])
if _X87 != tuple(f"F{i}" for i in range(8)):
    raise ValueError("invalid AMD64 x87 stack order")
# 入栈会改变 TOP 和逻辑槽位的对应关系。整体保留控制、状态、标记和异常环境。
X87_STATE = (*_X87, "X87ENV")
_GROUPS = {
    "flags": FLAGS,
    "x87-state": X87_STATE,
    "low-vectors": tuple(_ARCH["vector_unit"] + str(n) for n in range(_ARCH["legacy_vector_count"])),
}


def condition_holds(code, values):
    """只对标志齐全且值为 0 或 1 的已校验条件式判值，否则返回未知。"""
    text, flags = CONDITIONS.get(code, (None, ()))
    if not text or any(f not in values for f in flags) or any(v not in (0, 1) for v in values.values()):
        return None

    def holds(atom):
        left, op, right = re.split(r"(==|!=)", atom)
        rhs = int(right) if right in ("0", "1") else values[right]
        return values[left] == rhs if op == "==" else values[left] != rhs

    if "&" in text:
        return all(map(holds, text.split("&")))
    return any(map(holds, text.split("|")))


def unit(name):
    """按架构表把子寄存器、不同宽度的向量寄存器映射为同一数据流单元。"""
    return _ALIASES.get(name, name)


GPRS = frozenset(_GPRS)
FRAME_POINTER = _ARCH.get("frame_pointer_register")
if FRAME_POINTER != "BP" or FRAME_POINTER not in GPRS:
    raise ValueError("invalid AMD64 frame_pointer_register")
VECTOR_UNITS = frozenset(unit(name) for name in _VECTORS)
_LOW_VECTOR_UNITS = frozenset(_GROUPS["low-vectors"])


def preserves_vector_low(op):
    """CPG 和值层共用资产给出的隐式读写组。低段值未知不改变清零范围。"""
    return (op.get("operation", op.get("kind")) == "zero-upper" and not op.get("operands")
            and (not op.get("gaps") or op["gaps"] == ["depends-on-unknown-value"])
            and _LOW_VECTOR_UNITS == set(op["reads"]) == set(op["writes"]))


def _entry_text_flags(spec):
    """核对单函数入口允许与必需的 Plan 9 TEXT 标志。"""
    fields = {"required_text_flags", "optional_text_flags"}
    if not isinstance(spec, dict) or set(spec) != fields or any(
            not isinstance(row, list) or not all(type(x) is str and x for x in row)
            or len(row) != len(set(row)) for row in spec.values()):
        raise ValueError("非法入口 TEXT 标志资产")
    required = frozenset(spec["required_text_flags"])
    optional = frozenset(spec["optional_text_flags"])
    if not required or required & optional:
        raise ValueError("非法入口 TEXT 标志组合")
    return required, required | optional


LEAF_REQUIRED, LEAF_ALLOWED = _entry_text_flags(_ARCH.get("entry_text_flags"))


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
    imm_min: int
    imm_max: int
    first_register: str
    lane_bits: int
    predicate: str
    encoding: str
    stack_delta: int
    legacy_vectors: bool
    constant_symbol: str = ""
    family_index: int = -1
    memory_bit_index: bool = False
    encoded_imm32: bool = False
    explicit_byte_rex: bool = False


def _expand(names):
    for name in names:
        if name in _GROUPS:
            yield from _GROUPS[name]
        elif name in FLAGS or name in _GPRS or name in {"MXCSR", "DF"}:
            yield name
        else:
            raise ValueError(f"未知的隐式寄存器或标志 {name}")


def _check_lane_attributes(attributes, rules):
    """静态通道属性只接受声明过的字段和字面量，不能覆盖计算出的操作与角色。"""
    if not isinstance(attributes, dict):
        raise ValueError("非法通道属性表")
    sizes = {}
    for rule in rules.values():
        if rule.lane_bits:
            sizes[rule.operation] = min(sizes.get(rule.operation, len(rule.roles)), len(rule.roles))
    for op, attrs in attributes.items():
        if op not in sizes or not isinstance(attrs, dict):
            raise ValueError(f"未知通道操作 {op}")
        if "same_as" in attrs:
            ref = attrs["same_as"]
            if (len(attrs) != 1 or not isinstance(ref, str) or sizes.get(ref) != sizes[op]
                    or not isinstance(attributes.get(ref), dict) or "same_as" in attributes[ref]):
                raise ValueError(f"非法通道属性引用 {op}")
            continue
        for key, value in attrs.items():
            if key in {"index_top_bit_zeroes", "source_signed", "result_signed", "invert_input", "signed",
                       "fused", "negate_product"}:
                valid = type(value) is bool
            elif key in {"group_bits", "source_stride", "multiplicand_bits", "addend_bits", "source_lane_bits"}:
                valid = type(value) is int and 0 < value <= 512
            elif key == "product_shift":
                valid = type(value) is int and 0 <= value < 128
            elif key == "saturation":
                valid = value in ("unsigned", "signed")
            elif key == "overflow":
                valid = value == "wrap"
            elif key == "rounding":
                valid = value in ("mxcsr", "toward-zero", "up")
            elif key == "exceptions":
                valid = value == "mxcsr"
            elif key == "lane_cycle":
                cycle_op = op == "float-addsub" or op.startswith(("float-fmaddsub-", "float-fmsubadd-"))
                valid = (cycle_op and isinstance(value, list) and len(value) == 2
                         and all(isinstance(name, str) and name in sizes for name in value)
                         and set(value) == {"float-add", "float-sub"})
            elif key in {"source_order", "table_operands"}:
                valid = (isinstance(value, list) and bool(value) and
                         all(type(i) is int and 0 <= i < sizes[op] for i in value) and len(value) == len(set(value)))
            else:
                valid = (key in {"data_operand", "index_operand", "mask_operand", "set_operand", "clear_operand",
                                 "matrix_operand", "accumulator_operand", "low_operand", "high_operand",
                                 "signed_operand", "unsigned_operand", "upper_operand"}
                         and type(value) is int and 0 <= value < sizes[op])
            if not valid:
                raise ValueError(f"非法通道属性 {op}.{key}")


def _compile(data):
    """展开固定宽度、条件码和形态。重叠形态直接报错，不依赖 JSON 排列顺序。"""
    rules, operations, overloads = {}, {}, set()
    classes = data["operand_classes"]
    valid_kinds = {"memory", "immediate", "address-immediate", "float", "symbol",
                   "gpr", "gpr-alias", "x87", "x87-top", "K", *_ARCH["vector_widths"]}
    if any(not group or set(group) - valid_kinds for group in classes.values()):
        raise ValueError("操作数类别包含空集或未知类型")
    for family_index, family in enumerate(data["families"]):
        form = data["forms"][family["form"]]
        roles = tuple(form["roles"])
        if set(roles) - _ROLES or any(len(row) != len(roles) for row in form["shapes"]):
            raise ValueError(f"操作数与角色不匹配 {family['form']}")
        sized = form.get("sized_registers", False)
        if type(sized) is not bool or sized and not family.get("sizes"):
            raise ValueError(f"非法定宽寄存器形态 {family['form']}")
        explicit_rex = form.get("explicit_byte_rex", False)
        if type(explicit_rex) is not bool or explicit_rex and (
                not sized or roles != ("read", "read-write") or form["shapes"] != [["reg-mem", "native-reg"]]):
            raise ValueError(f"非法 explicit_byte_rex 形态 {family['form']}")
        imm32 = form.get("imm32_when_64")
        if "imm32_when_64" in form and (
            imm32 not in ("all", "memory") or form.keys() & {"full_immediate", "imm8_min", "memory_bit_index"}
            or not any("immediate" in classes[k] for row in form["shapes"] for k in row)
        ):
            raise ValueError(f"非法 64 位立即数形态 {family['form']}")
        narrow_imm32 = form.get("imm32_below_64", False)
        if type(narrow_imm32) is not bool or narrow_imm32 and (
                not imm32 or not {"B", "W", "L"}.intersection(family.get("sizes", ()))
                or "count_register" in form):
            raise ValueError(f"非法窄立即数形态 {family['form']}")
        memory_bit_index = form.get("memory_bit_index", False)
        if type(memory_bit_index) is not bool or memory_bit_index and (
            form["shapes"] != [["imm", "mem"]] or roles not in (("read", "read"), ("read", "read-write"))
            or any(key in form for key in ("imm8_min", "imm8_max", "full_immediate"))
        ):
            raise ValueError(f"非法内存位索引形态 {family['form']}")
        if "imm8_min" in form and (
            form["imm8_min"] not in (0, -128) or any(
                row.count("imm") != 1 or "imm" not in (row[0], row[-1]) for row in form["shapes"]
            )
        ):
            raise ValueError(f"非法字节立即数形态 {family['form']}")
        if "imm8_max" in form and ("imm8_min" not in form or not 0 <= form["imm8_max"] <= 255):
            raise ValueError(f"非法立即数上限 {family['form']}")
        if "first_register" in form and form["first_register"] not in _VECTORS:
            raise ValueError(f"非法固定寄存器 {family['form']}")
        if family.get("predicate") not in (None, *COMPARE_PREDICATES):
            raise ValueError(f"非法比较谓词 {family['operations']}")
        legacy = form.get("legacy_vectors", family.get("legacy_vectors", False))
        if type(legacy) is not bool or ("legacy_vectors" in form and "legacy_vectors" in family):
            raise ValueError(f"非法寄存器范围 {family['operations']}")
        if FORMULA_UNKNOWN in family["operations"].values() and (
                set(family["operations"].values()) != {FORMULA_UNKNOWN}
                or _FORMULA_ATTRIBUTES.intersection(family.keys() | form.keys())):
            raise ValueError(f"仅知结构的形态不得混用操作或声明公式属性 {family['operations']}")
        reads = tuple(_expand(family.get("reads", ())))
        writes = tuple(_expand(family.get("writes", ())))
        if "counter_condition" in family or family["form"] == "branch" and "CX" in reads:
            condition = family.get("counter_condition")
            flags = CONDITIONS[condition][1] if isinstance(condition, str) and condition in CONDITIONS else ()
            if (set(family["operations"].values()) != {"branch"} or family["form"] != "branch"
                    or type(family.get("width_bits")) is not int or family["width_bits"] not in (16, 32, 64)
                    or reads != ("CX", *flags) or writes not in ((), ("CX",))
                    or "counter_condition" in family and (flags != ("ZF",) or not writes)):
                raise ValueError(f"非法计数分支 {family['operations']}")
        writes_data = bool({"write", "read-write"}.intersection(roles) or set(writes).difference(FLAGS))
        undefined = tuple(family.get("undefined", ()))
        if set(undefined) - set(writes).intersection(FLAGS):
            raise ValueError(f"未定义标志必须包含在写入标志中 {family['operations']}")
        conditions = CONDITIONS if family.get("conditional") else {"": ("", ())}
        sizes = family.get("sizes", [""])
        for (stem, operation), size, (code, (_, flags)) in product(
            family["operations"].items(), sizes, conditions.items()
        ):
            op = stem + size + code
            # 同名双移位需要看第三个操作数。旧图的纯助记符查询保持二元语义。
            if form.get("overload"):
                overloads.add(op)
            elif operations.setdefault(op, operation) != operation:
                raise ValueError(f"指令操作冲突 {op}")
            for row in form["shapes"]:
                for shape in product(*(classes[kind] for kind in row)):
                    width = _ARCH["widths"][size] if size else family.get("width_bits", 0)
                    # 移位首操作数由计数寄存器约束单独核验，其余字节别名只用于字节宽度。
                    if (sized and width > _ARCH["widths"]["B"]
                            and "gpr-alias" in shape[1 if form.get("count_register") else 0:]):
                        continue
                    if family.get("vector_width"):
                        widths = {_ARCH["vector_widths"][k] for k in shape if k in _ARCH["vector_widths"]}
                        if len(widths) != 1:
                            continue
                        width = widths.pop()
                    out = family.get("write_width_bits", width) if writes_data else 0
                    if family.get("vector_result"):
                        out = _ARCH["vector_widths"][shape[-1]]
                    delta = family.get("stack_delta", 0)
                    if family["form"] == "x87-load" or ("x87-top" in shape and "ignore" not in roles):
                        if (shape != ("memory", "x87-top") or roles != ("read", "write")
                                or operation != FORMULA_UNKNOWN or width not in (32, 64) or out != 80
                                or reads != X87_STATE or writes != reads):
                            raise ValueError(f"非法 x87 入栈形态 {op}")
                    hint = operation == "branch" and roles == ("ignore", "target") and shape == ("immediate", "symbol")
                    if "ignore" in roles and not hint and (
                            op not in ("NOP", "NOPW", "NOPL") or operation != "nop"
                            or roles != ("ignore",) or reads or writes):
                        raise ValueError(f"非法忽略操作数形态 {op}")
                    if "stack_delta" in family or operation in ("push", "pop"):
                        shapes = (("gpr",), ("immediate",), ("memory",)) if operation == "push" else (("gpr",),)
                        if operation in ("push", "pop"):
                            invalid = (shape not in shapes or reads != ("SP",) or writes != ("SP",)
                                       or width != 64 or out != width or type(delta) is not int
                                       or delta != (-8 if operation == "push" else 8)
                                       or roles != (("read",) if delta < 0 else ("write",)))
                        else:
                            # 无显式操作数的压栈或出栈只改写 SP 和标志，栈变化与 PUSHQ、POPQ 相同。
                            invalid = not (operation == FORMULA_UNKNOWN and not shape and form["shapes"] == [[]]
                                           and "SP" in writes and not set(writes) - {"SP", *FLAGS}
                                           and "SP" in reads and not set(reads) - {"SP", *FLAGS} and width == 64
                                           and type(delta) is int and delta in (-8, 8))
                        if invalid:
                            raise ValueError(f"非法栈操作形态 {op}")
                    lane = family.get("lane_bits", 0)
                    # 比较和符号掩码每个输入元素只写一位，K 目的的其余位清零。
                    mask_output = shape[-1:] == ("K",)
                    lane_width = width if mask_output or operation == "extract-mask" else out
                    if lane and (lane not in (8, 16, 32, 64, 128) or lane_width < lane or lane_width % lane):
                        raise ValueError(f"非法通道宽度 {op}")
                    if "K" in shape:
                        if (not mask_output or not lane
                                or operation not in ("packed-float-compare", "packed-compare",
                                                     "mask-test-nonzero", "mask-test-zero")
                                or shape.count("K") != 1 or roles[-1] != "write"):
                            raise ValueError(f"非法掩码目的 {op}")
                        out = width // lane
                    if "float" in shape and (shape != ("float", "X") or width not in (32, 64)
                                             or lane != width or roles[0] != "read"):
                        raise ValueError(f"非法浮点立即数形态 {op}")
                    extension = family.get("extension", "")
                    if extension and (extension not in {"sign", "zero"} or not 0 < width < out):
                        raise ValueError(f"非法扩展宽度或类型 {op}")
                    if (op, shape) in rules:
                        raise ValueError(f"重复的操作数形态 {op} {shape}")
                    minimum, maximum = form.get("imm8_min"), form.get("imm8_max", 255)
                    if memory_bit_index:
                        if width not in (16, 32, 64):
                            raise ValueError(f"非法内存位索引宽度 {op}")
                        minimum, maximum = 0, width - 1
                    if form.get("full_immediate") and shape[0] == "immediate":
                        minimum, maximum = -(1 << (width - 1)), (1 << width) - 1
                    encoded = "immediate" in shape and (
                        width == 64 and (imm32 == "all" or imm32 == "memory" and "memory" in shape)
                        or width in (8, 16, 32) and narrow_imm32)
                    if encoded and (shape.count("immediate") != 1 or roles[shape.index("immediate")] != "read"
                                   or set(shape) - {"gpr", "gpr-alias", "immediate", "memory"}):
                        raise ValueError(f"非法 imm32 操作数 {op} {shape}")
                    rules[op, shape] = Rule(
                        operation, roles, width, out, extension, reads + flags, writes, undefined,
                        form.get("count_register"), minimum, maximum,
                        form.get("first_register"), lane, family.get("predicate"),
                        "evex" if operation == "dot-product" else "", delta, legacy, family_index=family_index,
                        memory_bit_index=memory_bit_index, encoded_imm32=encoded,
                        explicit_byte_rex=explicit_rex and width == 8 and out == 32 and shape[0] == "gpr",
                    )
    if overloads - operations.keys():
        raise ValueError(f"缺少同名基础指令 {sorted(overloads - operations.keys())}")
    _check_lane_attributes(data.get("lane_attributes"), rules)
    return rules, operations


def _vector_lane_aliases(aliases, layouts, operations):
    """动态布局与实际通道操作的异名关系，不参与双输入形态准入。"""
    required = {family for family, _ in layouts.values()} & {"aligned-move", "broadcast-group"}
    binary = _ARCH["vector_operations"]
    if (not isinstance(aliases, dict) or aliases.keys() != required or aliases.keys() & binary.keys()
            or any(not isinstance(op, str) or op not in operations or op in binary for op in aliases.values())):
        raise ValueError("非法动态向量通道操作映射")
    return aliases


def _vector_layouts(layouts, forms, existing):
    """动态布局使用有限形态和精确助记符，位宽按操作数角色计算。"""
    valid = set(_ARCH["vector_operations"]) | {
        "move", "aligned-move", "zero-extend", "truncate", "expand", "compress", "extract", "broadcast-group",
        "gather", "masked-load", "scatter", "low-move", "permute"}
    result = {}
    sizes = set(_ARCH["widths"].values())
    if not isinstance(layouts, dict) or layouts.keys() - valid:
        raise ValueError("未知动态向量操作")
    for kind, codes in layouts.items():
        if not isinstance(codes, dict) or not codes:
            raise ValueError("向量操作必须提供指令名和通道宽度")
        for name, bits in codes.items():
            if not name.startswith("V") or name in existing or name in result:
                raise ValueError(f"重复或非法的向量形态 {name}")
            if kind in {"gather", "scatter"}:
                if (bits not in ([32, 32], [32, 64], [64, 64]) or not all(type(v) is int for v in bits)):
                    raise ValueError(f"非法向量索引与数据位宽 {name}")
                bits = tuple(bits)
            elif kind == "masked-load":
                if type(bits) is not int or bits not in (32, 64):
                    raise ValueError(f"非法掩码加载通道宽度 {name}")
            elif kind in {"low-move", "permute"}:
                if type(bits) is not int or bits != 64:
                    raise ValueError(f"非法向量传送或重排位宽 {name}")
            elif kind in {"zero-extend", "truncate", "broadcast-group"}:
                if (not isinstance(bits, list) or len(bits) != 2 or not all(type(v) is int for v in bits)
                        or bits[1] not in sizes or bits[0] == bits[1]
                        or (bits[0] < bits[1]) != (kind == "zero-extend")
                        or bits[0] not in ({128, 256} if kind == "broadcast-group" else sizes)):
                    raise ValueError(f"非法向量变宽 {name}")
                bits = tuple(bits)
            elif type(bits) is not int or bits not in ({128, 256} if kind == "extract" else sizes):
                raise ValueError(f"非法向量通道宽度 {name}")
            result[name] = kind, bits
    if not isinstance(forms, dict) or set(forms) != {"vex_only", "shared_counts", "variable_counts", "group_bytes"}:
        raise ValueError("非法向量形态表")
    for group, names in forms.items():
        if (not isinstance(names, list) or len(names) != len(set(names)) or set(names) - result.keys()
                or group != "vex_only" and any(result[n][0] not in ("shift-left", "shift-right") for n in names)):
            raise ValueError(f"非法向量形态引用 {group}")
    if layouts.get("masked-load", {}).keys() - set(forms["vex_only"]):
        raise ValueError("掩码加载必须限定为 VEX 形式")
    shifts = forms["variable_counts"] + forms["shared_counts"] + forms["group_bytes"]
    if len(set(shifts)) != len(shifts):
        raise ValueError("向量移位形态冲突")
    return result


def _repeat(spec, existing):
    """只接受计数、方向、读源和写目的固定的字符串传送。"""
    if (not isinstance(spec, dict)
            or set(spec) != {"prefix", "count", "destination", "direction", "copy", "fill", "scan", "single_step_modes"}
            or spec["direction"] != "DF" or not isinstance(spec["prefix"], str) or not spec["prefix"]
            or spec["prefix"] in existing):
        raise ValueError("非法重复前缀")
    single = spec["single_step_modes"]
    if (not isinstance(single, list) or not single or len(set(single)) != len(single)
            or not all(isinstance(mode, str) and mode in ("copy", "fill", "scan") for mode in single)):
        raise ValueError("非法单步字符串模式声明")
    table = {}
    for mode in ("copy", "fill", "scan"):
        group = spec[mode]
        if not isinstance(group, dict) or set(group) != {"source", "widths"} or not isinstance(group["widths"], dict):
            raise ValueError("非法重复传送形态")
        registers = {group["source"], spec["count"], spec["destination"]}
        if len(registers) != 3 or not registers <= GPRS:
            raise ValueError("非法字符串隐式寄存器")
        for name, width in group["widths"].items():
            if (not name or name == spec["prefix"] or name in table or name in existing
                    or type(width) is not int or width not in (8, 16, 32, 64)):
                raise ValueError("重复或非法字符串指令形态")
            table[name] = (mode, width, group["source"])
    return table


def _mask_unpack(spec, existing):
    """校验掩码解包表。键为 KUNPCK*，值为 `[输入半宽, 输出位宽]`。"""
    if not isinstance(spec, dict) or not spec:
        raise ValueError("缺少掩码解包表")
    table = {}
    for name, widths in spec.items():
        if (not isinstance(name, str) or not name.startswith("KUNPCK") or not re.fullmatch(r"[A-Z0-9]+", name)
                or name in existing or not isinstance(widths, list) or len(widths) != 2
                or any(type(w) is not int for w in widths) or widths[0] not in (8, 16, 32)
                or widths[1] != widths[0] * 2):
            raise ValueError(f"非法掩码解包指令 {name}")
        table[name] = tuple(widths)
    return table


def _system_registers(entries, *, disallowed):
    """校验架构声明的控/调/表系统寄存器集合，避免与通用或段寄存器混淆。"""
    if (not isinstance(entries, list) or not entries or len(set(entries)) != len(entries)
            or any(not isinstance(r, str) or not re.fullmatch(r"[A-Z][A-Z0-9]*", r) for r in entries)):
        raise ValueError("非法系统寄存器表")
    regs = frozenset(entries)
    if regs & disallowed:
        raise ValueError("系统寄存器不得与通用或段寄存器重叠")
    return regs


def _system_primitives(spec, existing):
    """校验特权/系统原语分类表：未建模系统指令不得重复普通 ISA，修饰组必须已声明。"""
    keys = {"opcodes", "flags_stack", "bare_barrier_wrappers", "nonstandard_tls_opcodes"}
    if not isinstance(spec, dict) or set(spec) != keys:
        raise ValueError("非法系统原语表")
    parsed = {}
    for key in keys:
        items = spec[key]
        if (not isinstance(items, list) or not items or len(set(items)) != len(items)
                or any(not isinstance(op, str) or not re.fullmatch(r"[A-Z][A-Z0-9]*", op) for op in items)):
            raise ValueError(f"非法系统原语分组 {key}")
        group = frozenset(items)
        if key == "opcodes":
            if group & existing:
                raise ValueError(f"系统原语指令与已有指令冲突: {sorted(group & existing)}")
        elif group - existing:
            raise ValueError(f"系统原语引用了未声明指令 {key}: {sorted(group - existing)}")
        parsed[key] = group
    return parsed


def _wide_products(layouts, rules):
    """按低半、高半顺序声明两处目的。隐式乘数复用指令族的唯一读取寄存器。"""
    if not isinstance(layouts, dict):
        raise ValueError("缺少宽乘法结果布局")
    result = {}
    for rule in rules.values():
        kind = rule.operation
        if kind not in layouts:
            continue
        pair = layouts[kind]
        if (not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1]
                or len(rule.reads) != 1 or rule.reads[0] not in GPRS
                or rule.width_bits not in (32, 64) or rule.write_width_bits != rule.width_bits):
            raise ValueError(f"非法宽乘法布局 {kind}")
        implicit = set(rule.writes) - set(FLAGS)
        if implicit:
            valid = rule.roles == ("read",) and all(isinstance(r, str) and r in GPRS for r in pair) and set(pair) == implicit
        else:
            valid = (rule.roles == ("read", "write", "write")
                     and all(type(pos) is int for pos in pair) and set(pair) == {1, 2})
        layout = (rule.reads[0], *pair)
        if not valid or result.setdefault(kind, layout) != layout:
            raise ValueError(f"宽乘法目的与角色不符 {kind}")
    if result.keys() != layouts.keys():
        raise ValueError("宽乘法布局引用了未知操作")
    return result


def _traps(spec, rules):
    """除法正常路径有确定的读写集合，但两种算术异常都必须保留。"""
    if (not isinstance(spec, dict) or set(spec) != {"div", "idiv"}
            or any(reasons != ["divide-by-zero", "quotient-overflow"] for reasons in spec.values())):
        raise ValueError("非法整数除法异常表")
    for (op, shape), rule in rules.items():
        if rule.operation not in spec:
            continue
        # 字节除法的商和余数分别写入 AL、AH，合计覆盖 AX 的低 16 位。
        bits = rule.width_bits
        pair = ("AX",) if bits == 8 else ("AX", "DX")
        if (op[:-1] != rule.operation.upper() or _ARCH["widths"].get(op[-1]) != bits
                or rule.write_width_bits != max(16, bits)
                or rule.roles != ("read",) or rule.reads != pair or rule.writes != pair + FLAGS
                or set(rule.undefined) != set(FLAGS)
                or shape not in (("gpr",), ("memory",)) and not (bits == 8 and shape == ("gpr-alias",))):
            raise ValueError(f"非法整数除法形态 {op}")
    if spec.keys() - {rule.operation for rule in rules.values()}:
        raise ValueError("异常表引用了未知操作")
    return spec


def _memory_ordering(spec, rules):
    """指令执行前后的可见性约束。null 表示仅凭访存顺序不能描述全部效果。"""
    if not isinstance(spec, dict) or set(spec) != {"load-fence", "store-fence", "memory-fence"}:
        raise ValueError("访存屏障声明不完整")
    for name, accesses in spec.items():
        forms = [(shape, rule) for (_, shape), rule in rules.items() if rule.operation == name]
        if (not forms or any(shape or rule.roles or rule.reads or rule.writes or rule.width_bits
                             or rule.write_width_bits or rule.stack_delta for shape, rule in forms)
                or accesses is not None and accesses not in (["store"], ["load", "store"])):
            raise ValueError(f"非法访存屏障声明 {name}")
    return {name: tuple(items or ()) for name, items in spec.items()}


def _terminal_traps(spec, rules):
    """无操作数的终结陷阱按操作码声明异常原因。与条件除法异常互斥，不进入正常读写集合。"""
    if not isinstance(spec, dict) or not spec:
        raise ValueError("非法终结陷阱表")
    for op, reasons in spec.items():
        if (not isinstance(op, str) or not re.fullmatch(r"[A-Z][A-Z0-9]*", op)
                or any(name == op for name, _ in rules) or op in _BARE_TAIL
                or not isinstance(reasons, list) or not reasons
                or any(not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", reason)
                       for reason in reasons)
                or len(set(reasons)) != len(reasons)):
            raise ValueError(f"非法终结陷阱声明 {op}")
    return {op: tuple(reasons) for op, reasons in spec.items()}


def _ordered_string_indices(entries, rules):
    """只登记正极性等序比较。控制位互斥，字节、字、符号和选择方向由资产给出。"""
    modes = {}
    if not isinstance(entries, dict) or not entries:
        raise ValueError("缺少有序字符串索引规则")
    for opcode, spec in entries.items():
        if (not isinstance(spec, dict) or set(spec) != {"equal_ordered", "word", "signed", "last"}
                or any(type(x) is not int or not 0 < x < 128 for x in spec.values())):
            raise ValueError(f"非法有序比较控制字段 {opcode}")
        base = spec["equal_ordered"]
        bits = [spec[key] for key in ("word", "signed", "last")]
        if len(set(bits)) != 3 or any(x & (x - 1) or x & base for x in bits):
            raise ValueError(f"有序比较控制位重叠 {opcode}")
        for src in ("memory", "X"):
            rule = rules.get((opcode, ("immediate", src, "X")))
            if (not rule or rule.operation != FORMULA_UNKNOWN or not rule.legacy_vectors
                    or rule.roles != ("read", "read", "read") or rule.reads != ("AX", "DX")
                    or rule.writes != ("CX", *FLAGS) or rule.undefined or rule.width_bits != 128
                    or rule.write_width_bits != 32 or (rule.imm_min, rule.imm_max) != (0, 255)):
                raise ValueError(f"有序比较与指令读写不一致 {opcode}")
        modes[opcode] = {}
        for word, signed, last in product((0, 1), repeat=3):
            control = base | word * bits[0] | signed * bits[1] | last * bits[2]
            width = 16 if word else 8
            modes[opcode][control] = dict(element_bits=width, count=128 // width, signed=bool(signed),
                                          select="last" if last else "first")
    return modes


def _cpu_queries(names, rules, *, counter=False):
    """只归类无显式操作数的查询，沿用已有的寄存器约束和公式诊断。"""
    requires_input = not counter
    label = "计数器读取" if counter else "CPU 查询"
    if not isinstance(names, list) or not names:
        raise ValueError(f"{label}类别表缺失")
    queries = {}
    for name in names:
        if not isinstance(name, str) or name in queries:
            raise ValueError(f"无效或重复的{label}指令 {name}")
        rule = rules.get((name, ()))
        if (not rule or rule.width_bits != 32 or rule.write_width_bits != 32
                or not rule.writes or bool(rule.reads) != requires_input
                or any(shape for op, shape in rules if op == name)):
            raise ValueError(f"{label}必须只有一种匹配的隐式 32 位寄存器形态 {name}")
        queries[name] = {"reads": rule.reads, "writes": rule.writes}
    return queries


def _counter_outputs(layout, queries):
    """每个来源按从低到高的 32 位分片登记，指令必须完整写出所取的来源。"""
    if not isinstance(layout, dict) or not layout:
        raise ValueError("缺少计数器输出布局")
    fields = {}
    for source, registers in layout.items():
        if (not isinstance(source, str) or not source.isidentifier()
                or not isinstance(registers, list) or len(registers) not in (1, 2)):
            raise ValueError("无效的计数器输出布局")
        for i, reg in enumerate(registers):
            if not isinstance(reg, str) or reg not in GPRS or reg in fields:
                raise ValueError(f"无效或重复的计数器寄存器 {reg}")
            fields[reg] = {"source": source, "register": reg, "lsb": 32 * i, "width": 32}
    if fields.keys() != {reg for q in queries.values() for reg in q["writes"]}:
        raise ValueError("计数器布局与隐式输出不一致")
    outputs = {}
    for opcode, query in queries.items():
        regs = query["writes"]
        if any(not set(layout[fields[r]["source"]]) <= set(regs) for r in regs):
            raise ValueError(f"计数器来源不完整 {opcode}")
        outputs[opcode] = [fields[r] for r in regs]
    return outputs


def _feature_fields(entries, queries, rules):
    """按常量选择值索引可单独查询的特性位，不改变指令的通用输入与输出。"""
    if not isinstance(entries, list) or not entries:
        raise ValueError("缺少 CPU 特性位表")
    fields = {}
    for item in entries:
        if not isinstance(item, dict) or set(item) != {"op", "selector", "value", "unused_inputs", "bits"}:
            raise ValueError("无效的 CPU 特性位字段")
        op, selector, value = item["op"], item["selector"], item["value"]
        unused, bits = item["unused_inputs"], item["bits"]
        query = queries.get(op) if isinstance(op, str) else None
        if (not query or rules[op, ()].operation == FORMULA_UNKNOWN
                or type(value) is not int or not 0 <= value < 2**32
                or selector not in query["reads"] or not isinstance(unused, list)
                or unused != [r for r in query["reads"] if r != selector]
                or not isinstance(bits, dict) or not bits):
            raise ValueError(f"无效的 CPU 特性位输入 {op}")
        key = op, selector, value
        if key in fields:
            raise ValueError(f"重复的 CPU 特性位选择值 {key}")
        found = fields[key] = {}
        for reg, names in bits.items():
            if reg not in query["writes"] or not isinstance(names, dict) or not names:
                raise ValueError(f"无效的 CPU 特性位输出 {reg}")
            for index, name in names.items():
                if (not isinstance(index, str) or not re.fullmatch(r"[0-9]|[12][0-9]|3[01]", index)
                        or not isinstance(name, str) or not name.strip() or name in found.values()):
                    raise ValueError(f"无效的 CPU 特性位 {reg}[{index}]")
                found[reg, int(index)] = name
    return fields


def _read_guards(fields, contracts):
    """读取前提与普通布尔特性查询分开索引。每个前提必须有唯一的位来源。"""
    guards = {}
    features = {key: bits.copy() for key, bits in fields.items()}
    for opcode, contract in contracts.items():
        matches = [(key, site) for key, bits in fields.items()
                   for site, name in bits.items() if name == contract["requires"]]
        if len(matches) != 1:
            raise ValueError(f"处理器读取前提缺失或不唯一 {opcode}")
        key, site = matches[0]
        features[key].pop(site, None)
        guards[opcode] = (*key, *site)
    return features, guards


def raw_address_bytes(form):
    """模式固定字节之外的最长寻址尾部。可选 SIB 与 disp8 各占一字节。"""
    if form.startswith("xmm-load") or form == "gpr-rex-load" or form in VEX_NO_INDEX_SIB:
        return 2
    return int(form in {"vex-packed", "vex-load", "vex-low-memory", "vex-low-rm", "vex-insert-qword",
                        "vex-vector-load", "vex-vector-store", "vex-update-memory", "vex-aligned-load"})


def _raw_specs(entries):
    for op, item in entries.items():
        variants = item if isinstance(item, list) else [item]
        if not variants or not all(isinstance(spec, dict) for spec in variants):
            raise ValueError(f"缺少原始指令编码 {op}")
        for spec in variants:
            form = spec.get("form")
            if isinstance(form, str) and form in RAW_FORMS:
                _, mask, prefix, _, opcodes = RAW_FORMS[form]
                if opcodes:
                    if set(spec) != {"form"} or op not in opcodes:
                        raise ValueError(f"指令与固定编码不匹配 {op} {form}")
                    pattern = (prefix + bytes([opcodes[op]])).ljust(len(mask), b"\0")
                    spec = dict(spec, pattern=pattern.hex(" "))
            yield op, spec


# 掩码只由解码器的物理位域决定，禁止指令声明自由放开操作码或寻址位。-1 走动态向量布局。
_RAW_LAYOUTS = {
    ("padding",): (0, "ff"),
    ("implicit",): (0, "ff ff ff"),
    ("prefetch-disp32",): (1, "ff ff f8 00 00 00 00"),
    ("xmm",): (2, "ff ff ff ff c0"),
    ("xmm-imm8",): (2, "ff ff ff f8 00"),
    ("xmm-imm8-3a",): (3, "ff ff ff ff c0 00"),
    ("gpr-f3-reg",): (2, "ff ff ff c0"),
    ("gpr-f3-reg-w",): (2, "ff fa ff ff c0"),
    ("gpr-sib-word-load",): (2, "f8 ff ff c7 00 00"),
    ("gpr-sib-word-store",): (2, "ff f8 ff c7 00 00"),
    ("gpr-rex-load",): (2, "fa ff 80"),
    ("gpr-copy-reg",): (2, "ff c0"),
    ("gpr-copy-reg-w", "gpr-extend-reg-w"): (2, "fa ff c0"),
    ("double-shift-reg",): (3, "ff ff c0 00"),
    ("double-shift-reg-w",): (3, "fa ff ff c0 00"),
    ("gpr-imm32-multiply-reg",): (3, "ff c0 00 00 00 00"),
    ("vex-load",): (2, "ff 1f ff ff 00"),
    ("vex-vector-load", "vex-vector-store"): (2, "ff 5f ff ff 00"),
    ("vex-update-memory",): (3, "ff 5f 87 ff 00"),
    ("vex-nds", "vex-binary", "vex-byte-shuffle",): (3, "ff 1f 83 ff c0"),
    ("vex-insert-qword",): (4, "ff 1f 87 ff 00 00"),
    ("vex-aligned-load",): (-1, "ff 5f fb ff 00"),
    ("vex-packed",): (-1, "ff 1f 83 ff 00"),
    ("vex-shift",): (-1, "ff 9f 83 ff f8 00"),
    ("vex-select",): (4, "ff 1f 83 ff c0 00"),
    ("vex-select-y",): (4, "ff 1f 87 ff c0 00"),
    ("vex-shuffle",): (3, "ff 1f fb ff c0 00"),
    ("vex-low-gpr",): (-1, "ff 5f ff ff c0"),
    ("vex-low-memory", "vex-low-rm",): (-1, "ff 1f ff ff 00"),
    ("vex-permute-qword",): (-1, "ff 1f ff ff c0 00"),
}


def _raw_forms(entries):
    """按解码方式核对操作数、规范化前缀和可用操作。加载时检查所有声明。"""
    layouts = {name: spec for names, spec in _RAW_LAYOUTS.items() for name in names}
    if not isinstance(entries, dict) or entries.keys() != layouts.keys():
        raise ValueError("原始指令形态与解码器不匹配")
    result = {}
    fixed = {rule.operation for rule in _RULES.values()}
    dynamic = {layout[0] for layout in VECTOR_LAYOUTS.values()}
    for name, row in entries.items():
        arity, mask = layouts[name]
        if (not isinstance(row, dict) or "shape" not in row or set(row) - {"shape", "prefix", "operations", "opcodes", "sib"}
                or not isinstance(row.get("prefix", ""), str)
                or name.startswith("vex-") != ("prefix" in row)):
            raise ValueError(f"非法原始指令形态 {name}")
        shape, ops = row["shape"], row.get("operations", [])
        if ((arity == -1 and shape is not None) or arity >= 0 and (
                not isinstance(shape, list) or len(shape) != arity or not all(isinstance(s, str) for s in shape))
                or not isinstance(ops, list) or not ops
                or not all(isinstance(op, str) and op in (fixed if arity >= 0 else dynamic) for op in ops)
                or len(set(ops)) != len(ops)):
            raise ValueError(f"无效原始指令操作数或操作 {name}")
        prefix = bytes.fromhex(row.get("prefix", ""))
        bits = bytes.fromhex(mask)
        if name.startswith("vex-") and (len(prefix) != 3 or prefix[0] != 0xc4
                                       or prefix[1] & 31 not in (1, 2, 3)
                                       or any(v & ~m for v, m in zip(prefix, bits))):
            raise ValueError(f"非法 VEX 前缀 {name}")
        opcodes = row.get("opcodes", {})
        dynamic_load = name == "vex-aligned-load"
        if "opcodes" in row and (
                not prefix or not isinstance(opcodes, dict) or not opcodes or len(bits) != 5
                or any(op not in (VECTOR_LAYOUTS if dynamic_load else _OPERATIONS)
                       or type(n) is not int or not 0 <= n <= 255
                       for op, n in opcodes.items())):
            raise ValueError(f"非法 VEX 操作码表 {name}")
        # 反码 X 必须固定为 1，否则无变址字段会扩展成 R12 变址。
        memory = dynamic_load or "memory" in (shape or ())
        if "sib" in row and (row["sib"] != "no-index" or not opcodes or not memory
                             or not prefix[1] & bits[1] & 0x40):
            raise ValueError(f"非法 VEX 无变址 SIB 声明 {name}")
        result[name] = (None if shape is None else tuple(shape), bits, prefix, tuple(ops), opcodes)
    return result


def _xmm_widths(rule):
    """传统 XMM 的标量舍入仅改低通道，其他已登记编码整写 XMM。"""
    if not rule.legacy_vectors:
        return False
    if rule.operation == "float-round":
        return (rule.width_bits == rule.write_width_bits == rule.lane_bits and rule.lane_bits in (32, 64)
                and rule.roles == ("read", "read", "read-write") and (rule.imm_min, rule.imm_max) == (0, 15))
    return rule.write_width_bits == 128 and rule.width_bits in (64, 128)


def _raw_encodings(entries, rules):
    """模式的可变位必须为零，指令不得借同形编码引用其他操作。"""
    if not isinstance(entries, dict) or not entries:
        raise ValueError("缺少原始指令编码表")
    compiled = {}

    def add(op, form, pattern, mask):
        if (op, form) in compiled:
            raise ValueError(f"重复原始指令形态 {op} {form}")
        for (other, _), (old, bits) in compiled.items():
            if not any((p ^ q) & m & n for p, q, m, n in zip(pattern, old, mask, bits)):
                raise ValueError(f"原始指令编码重叠 {op} {other}")
        compiled[op, form] = pattern, mask

    for op, spec in _raw_specs(entries):
        if (set(spec) - {"memory_source", "rex"} != {"form", "pattern"}
                or not isinstance(spec["form"], str) or spec["form"] not in RAW_FORMS
                or not isinstance(spec["pattern"], str)):
            raise ValueError(f"无效原始指令编码 {op}")
        form = spec["form"]
        shape, mask, prefix, operations, opcodes = RAW_FORMS[form]
        pattern = bytes.fromhex(spec["pattern"])
        if form == "xmm":
            # 强制前缀 + 0F 或 0F 38 指令表 + 操作码 + 寄存器 ModR/M。
            if (pattern[:1] not in (b"\x66", b"\xf2", b"\xf3") or pattern[1:2] != b"\x0f"
                    or len(pattern) < 3 or pattern[2] == 0x3A):
                raise ValueError(f"不支持的 XMM 编码 {op}")
            if pattern[2] != 0x38:
                mask = mask[1:]
        if form == "xmm-imm8-3a" and pattern[:3] != b"\x66\x0f\x3a":
            # 仅接受已声明的 66 前缀 XMM 寄存器形态。
            raise ValueError(f"非法 0F 3A 立即数编码 {op}")
        if len(pattern) != len(mask) or any(p & ~m for p, m in zip(pattern, mask)):
            raise ValueError(f"原始指令编码长度或可变位不匹配 {op}")
        if prefix and pattern[:3] != prefix:
            raise ValueError(f"VEX 前缀与形态不匹配 {op}")
        if shape is None:
            family, bits = VECTOR_LAYOUTS.get(op, (None, None))
            if form == "vex-shift":
                valid = (family == {0xd0: "shift-right", 0xf0: "shift-left"}.get(pattern[4])
                         and bits in (32, 64) and op in VECTOR_FORMS["shared_counts"])
            elif form == "vex-packed":
                valid = family in _ARCH["vector_operations"] and not family.startswith("shift-")
            elif form == "vex-aligned-load":
                # L 位选择 X/Y，vvvv 保留，方向位不得切换为存储。
                valid = (family == "aligned-move" and bits == 8 and op in opcodes
                         and prefix[1:] == b"\x41\x79" and not pattern[3] & 0x10)
            elif form == "vex-permute-qword":
                valid = family == "permute" and bits == 64 and pattern[4] == 0xc0
            else:
                valid = form in {"vex-low-memory", "vex-low-gpr", "vex-low-rm"} and family == "low-move" and bits == 64
            if not valid or family not in operations or set(spec) != {"form", "pattern"}:
                raise ValueError(f"VEX 动态布局与编码不匹配 {op}")
            add(op, form, pattern, mask)
            continue
        rule = rules.get((op, shape))
        if (not rule or rule.operation not in operations
                or form.startswith("xmm") and not _xmm_widths(rule)
                or form == "vex-nds" and not rule.encoding
                or form == "implicit" and rule.operation != FORMULA_UNKNOWN
                or form == "padding" and (rule.operation != "nop" or pattern != b"\x90")):
            raise ValueError(f"编码与操作数形态不匹配 {op}")
        if form == "prefetch-disp32":
            # 0F 双字节指令表。ModR/M 的 reg 是扩展操作码，只放开基址与四个位移字节。
            if (pattern[0] != 0x0F or pattern[1] in (0x38, 0x3A) or pattern[2] >> 6 != 2
                    or rule.operation != "prefetch" or rule.roles != ("prefetch",)
                    or rule.reads or rule.writes or rule.width_bits or rule.write_width_bits):
                raise ValueError(f"预取编码与地址形态不匹配 {op}")
        elif form in ("vex-vector-load", "vex-vector-store"):
            # 仅限 256 位无掩码传送。反码 vvvv 必须全 1，方向位与内存角色一致。
            store = form == "vex-vector-store"
            if (not opcodes or pattern[2] != 0x7c or pattern[3] & 1 != store
                    or shape != (("Y", "memory") if store else ("memory", "Y"))
                    or rule.roles != ("read", "write") or rule.width_bits != 256 or rule.write_width_bits != 256):
                raise ValueError(f"不支持的 VEX 向量访存编码 {op}")
        elif form == "vex-update-memory":
            if (not opcodes or shape != ("memory", "Y", "Y") or rule.roles != ("read", "read", "read-write")
                    or rule.width_bits != 256 or rule.write_width_bits != 256 or rule.lane_bits != 32
                    or pattern[2] != 5):
                raise ValueError(f"不支持的 VEX 向量累积编码 {op}")
        elif form == "vex-load":
            # 仅放宽目的 YMM 与基址的扩展位。SIB、RIP 相对和 disp32 都不在本形态能力内。
            if (rule.roles != ("read", "write") or rule.width_bits != 128
                    or rule.write_width_bits != 256 or not rule.legacy_vectors):
                raise ValueError(f"不支持的 VEX 内存加载编码 {op}")
        elif form == "vex-insert-qword":
            if (rule.lane_bits != 64 or rule.width_bits != 64
                    or rule.write_width_bits != 128):
                raise ValueError(f"VEX 插入形态不匹配 {op}")
        elif form == "vex-binary":
            if (rule.lane_bits != 64
                    or rule.write_width_bits != 128 or rule.width_bits != 128 or pattern[4] != 0xc0):
                raise ValueError(f"VEX 双源形态不匹配 {op}")
        elif form in {"vex-byte-shuffle", "vex-select", "vex-select-y", "vex-shuffle"}:
            if pattern[4] != 0xc0:
                raise ValueError(f"VEX 重排形态不匹配 {op}")
        elif form.startswith("gpr-f3-reg") and (
                pattern[:-2] != (b"\xf3\x48\x0f" if form.endswith("-w") else b"\xf3\x0f")
                or pattern[-2] in (0x38, 0x3A) or shape != ("gpr", "gpr")
                or rule.roles != ("read", "write") or rule.write_width_bits != rule.width_bits
                or rule.width_bits != (64 if form.endswith("-w") else 32)):
            raise ValueError(f"非法 F3 通用寄存器编码 {op}")
        elif form.startswith("double-shift") and (
                pattern[:-3] != (b"\x48\x0f" if form.endswith("-w") else b"\x0f")
                or rule.count_register != "CX" or rule.roles != ("read", "read", "read-write")
                or rule.write_width_bits != rule.width_bits
                or rule.width_bits != (64 if form.endswith("-w") else 32)):
            raise ValueError(f"非法双移位编码 {op}")
        elif form in ("gpr-sib-word-load", "gpr-sib-word-store"):
            # mod=01 且 r/m=100，必须有 SIB 与有符号 disp8，载入零扩展，写入取低 16 位。
            store = form.endswith("-store")
            if (pattern[:4] != (b"\x66\x40\x89\x44" if store else b"\x48\x0f\xb7\x44")
                    or shape != (("gpr", "memory") if store else ("memory", "gpr"))
                    or rule.roles != ("read", "write") or rule.width_bits != 16
                    or rule.write_width_bits != (16 if store else 64)
                    or rule.extension != ("" if store else "zero")):
                raise ValueError(f"不支持的变址字传送编码 {op}")
        elif form == "gpr-rex-load":
            # 固定 REX.W=1、X=0 和 mod 的高位。仅无变址 SIB 形态允许 mod=01。
            if (pattern != b"\x48\x8b\x00" or shape != ("memory", "gpr")
                    or rule.roles != ("read", "write") or rule.width_bits != 64
                    or rule.write_width_bits != 64):
                raise ValueError(f"不支持的通用寄存器内存载入编码 {op}")
        elif form in ("gpr-copy-reg", "gpr-copy-reg-w", "gpr-extend-reg-w"):
            # 89 把 reg 写入 r/m，REX.W + 63 反向读取 32 位源并符号扩展到 64 位。
            wide = form.endswith("-w")
            extend = form == "gpr-extend-reg-w"
            if (pattern != (b"\x48" if wide else b"") + (b"\x63\xc0" if extend else b"\x89\xc0")
                    or shape != ("gpr", "gpr") or rule.roles != ("read", "write")
                    or rule.width_bits != (64 if wide and not extend else 32)
                    or rule.write_width_bits != (64 if wide else 32)
                    or rule.extension != ("sign" if extend else "") or rule.reads or rule.writes):
                raise ValueError(f"非法通用寄存器传送编码 {op}")
        elif form == "gpr-imm32-multiply-reg":
            # 三操作数整数乘法。目的在 ModR/M reg 字段，源在 rm 字段，立即数恒为低四字节。
            if (pattern[:1] != b"\x69" or shape != ("immediate", "gpr", "gpr")
                    or rule.roles != ("read", "read", "write") or rule.count_register
                    or rule.extension or rule.lane_bits or rule.stack_delta
                    or rule.write_width_bits != rule.width_bits or rule.width_bits != 32):
                raise ValueError(f"非法乘法立即数编码 {op}")
        elif shape and pattern[-2 if form.startswith(("xmm-imm8", "double-shift")) else -1] >> 6 != 3:
            raise ValueError(f"编码与寄存器形态不匹配 {op}")
        add(op, form, pattern, mask)
        if "rex" in spec:
            if (form not in ("xmm", "xmm-imm8-3a", "double-shift-reg", "gpr-f3-reg",
                            "gpr-copy-reg", "gpr-imm32-multiply-reg")
                    or spec["rex"] != "RB"):
                raise ValueError(f"不支持的寄存器扩展 {op}")
            # 强制前缀后只放开 REX.R 和 REX.B。W、X 及 ModR/M 的寄存器模式保持固定。
            if form in ("double-shift-reg", "gpr-copy-reg", "gpr-imm32-multiply-reg"):
                # 没有传统前缀时，REX 直接位于操作码之前。
                add(op, form + "-rex", b"\x40" + pattern, b"\xfa" + mask)
            else:
                add(op, form + "-rex", pattern[:1] + b"\x40" + pattern[1:], mask[:1] + b"\xfa" + mask[1:])
        if "memory_source" in spec:
            sources = spec["memory_source"]
            if form == "gpr-rex-load" and sources == ["sib-no-index-disp8"]:
                continue
            memory = rules.get((op, ("memory", "X")))
            if (form != "xmm" or not memory or memory.width_bits != rule.width_bits
                    or memory.write_width_bits != 128 or memory.roles != ("read", "write")
                    or memory.operation != rule.operation
                    or sources not in (["base-index-disp8"], ["base-index-disp8", "sp-disp8"])
                    or "sp-disp8" in sources and memory.width_bits != 64):
                raise ValueError(f"不支持的内存源编码 {op}")
            # mod=00/01。ModR/M 后是否跟 SIB 和有符号字节由地址形式决定。
            add(op, "xmm-load", pattern[:-1] + b"\x00", mask[:-1] + b"\x80")
            if "rex" in spec:
                add(op, "xmm-load-rex", pattern[:1] + b"\x40" + pattern[1:-1] + b"\x00",
                    mask[:1] + b"\xf8" + mask[1:-1] + b"\x80")
    return compiled


_TABLE = _read("instructions")
try:
    _RULES, _OPERATIONS = _compile(_TABLE)
    _LANE_ATTRIBUTES = {
        name: _TABLE["lane_attributes"][attrs.get("same_as", name)]
        for name, attrs in _TABLE["lane_attributes"].items()
    }
    COUNT_BRANCHES = {
        op: (rule, _TABLE["families"][rule.family_index].get("counter_condition"))
        for (op, _), rule in _RULES.items() if rule.operation == "branch" and "CX" in rule.reads
    }
    VECTOR_FORMS = _TABLE["vector_forms"]
    VECTOR_LAYOUTS = _vector_layouts(_TABLE["vector_layouts"], VECTOR_FORMS, _OPERATIONS)
    THREAD_LOCAL_LOAD = _ARCH["thread_local_load"]
    if (not isinstance(THREAD_LOCAL_LOAD, dict)
            or set(THREAD_LOCAL_LOAD) != {"goos", "opcode", "register", "scale"}
            or THREAD_LOCAL_LOAD["goos"] != "linux" or THREAD_LOCAL_LOAD["register"] != "TLS"
            or type(THREAD_LOCAL_LOAD["scale"]) is not int or THREAD_LOCAL_LOAD["scale"] != 1
            or _OPERATIONS.get(THREAD_LOCAL_LOAD["opcode"]) != "copy"
            or any(not (rule := _RULES.get((THREAD_LOCAL_LOAD["opcode"], (src, "gpr"))))
                   or rule.roles != ("read", "write") or rule.width_bits != 64 or rule.write_width_bits != 64
                   for src in ("memory", "gpr"))):
        raise ValueError("Invalid thread_local_load")
    RAW_FORMS = _raw_forms(_TABLE["raw_forms"])
    VEX_NO_INDEX_SIB = frozenset(form for form, row in _TABLE["raw_forms"].items() if "sib" in row)
    RAW_ENCODINGS = _raw_encodings(_TABLE["raw_encodings"], _RULES)
    RAW_PADDING = frozenset(op for op, form in RAW_ENCODINGS if form == "padding")
    RAW_OPS = frozenset(op for op, form in RAW_ENCODINGS)
    SIB_SCALES = tuple(_ARCH["sib_scales"])
    if len(SIB_SCALES) != 4 or any(type(n) is not int or n != 1 << i for i, n in enumerate(SIB_SCALES)):
        raise ValueError("SIB 比例必须按两位编码的顺序排列")
    segments = _ARCH["segment_registers"]
    if (not isinstance(segments, dict) or segments.keys() != {"flat", "runtime"}
            or any(not isinstance(segments[group], list) or len(segments[group]) != size
                   for group, size in (("flat", 4), ("runtime", 2)))):
        raise ValueError("非法 AMD64 段寄存器分组")
    FLAT_SEGMENTS = frozenset(segments["flat"])
    SEGMENT_REGISTERS = FLAT_SEGMENTS.union(segments["runtime"])
    if len(SEGMENT_REGISTERS) != 6 or any(
            not isinstance(r, str) or len(r) != 2 or not r.endswith("S")
            or not r.isascii() or not r.isalpha() or not r.isupper() for r in SEGMENT_REGISTERS):
        raise ValueError("非法 AMD64 段寄存器表")
    MODRM_REGISTERS = tuple(_ARCH["modrm_registers"])
    if len(MODRM_REGISTERS) != 16 or set(MODRM_REGISTERS) != GPRS:
        raise ValueError("ModR/M 寄存器映射必须覆盖全部通用寄存器且不得重复")
    HIGH_BYTES = frozenset(_ARCH["legacy_high_bytes"])
    if (tuple(unit(x) for x in _ARCH["legacy_high_bytes"]) != MODRM_REGISTERS[:4]
            or any(not x.endswith("H") for x in HIGH_BYTES)):
        raise ValueError("高字节别名必须按编码顺序对应前四个通用寄存器")
    BYTE_ALIASES = HIGH_BYTES.union(_ARCH["go_low_bytes"])
    if (tuple(unit(x) for x in _ARCH["go_low_bytes"]) != tuple(reg for reg in MODRM_REGISTERS if reg != "SP")
            or BYTE_ALIASES & GPRS or HIGH_BYTES.intersection(_ARCH["go_low_bytes"])):
        raise ValueError("低字节别名必须按编码顺序对应有独立字节名的通用寄存器")
    RAW_STACK_LOADS = frozenset(op for op, spec in _raw_specs(_TABLE["raw_encodings"])
                                if {"sp-disp8", "sib-no-index-disp8"}.intersection(spec.get("memory_source", ())))
    MAX_RAW_BYTES = max(len(pattern) + raw_address_bytes(form)
                        for (_, form), (pattern, _) in RAW_ENCODINGS.items())
    WIDE_PRODUCTS = _wide_products(_TABLE["wide_products"], _RULES)
    MEMORY_ORDERING = _memory_ordering(_TABLE["memory_ordering"], _RULES)
    TRAPS = _traps(_TABLE["traps"], _RULES)
    TERMINAL_TRAPS = _terminal_traps(_TABLE["terminal_traps"], _RULES)
    ORDERED_STRING_INDICES = _ordered_string_indices(_TABLE["ordered_string_indices"], _RULES)
    CPU_QUERIES = _cpu_queries(_TABLE["cpu_queries"], _RULES)
    CPU_REGISTER_READS = _TABLE["cpu_register_reads"]
    if not isinstance(CPU_REGISTER_READS, dict) or not CPU_REGISTER_READS:
        raise ValueError("缺少处理器寄存器读取规则")
    for opcode, contract in CPU_REGISTER_READS.items():
        if (opcode not in CPU_QUERIES or _RULES[opcode, ()].operation != FORMULA_UNKNOWN
                or len(CPU_QUERIES[opcode]["reads"]) != 1 or len(CPU_QUERIES[opcode]["writes"]) != 2
                or not isinstance(contract, dict) or set(contract) != {"value", "source", "requires"}
                or type(contract["value"]) is not int or contract["value"] != 0
                or any(not isinstance(contract[k], str) or not contract[k].isidentifier()
                       for k in ("source", "requires"))):
            raise ValueError(f"无效的处理器寄存器读取规则 {opcode}")
    COUNTER_OUTPUTS = _counter_outputs(
        _TABLE["counter_outputs"], _cpu_queries(_TABLE["counter_reads"], _RULES, counter=True))
    COUNTER_READS = frozenset(COUNTER_OUTPUTS)
    CPU_FEATURE_FIELDS, CPU_READ_GUARDS = _read_guards(
        _feature_fields(_TABLE["cpu_feature_fields"], CPU_QUERIES, _RULES), CPU_REGISTER_READS)
    REPEAT = _TABLE["repeat"]
    REPEATED = _repeat(REPEAT, _OPERATIONS)
    SINGLE_STEP_STRING_MODES = frozenset(REPEAT["single_step_modes"])
    MASK_UNPACK = _mask_unpack(_TABLE["mask_unpack"], _OPERATIONS)
    SYSTEM_REGISTERS = _system_registers(_ARCH["system_registers"], disallowed=GPRS | SEGMENT_REGISTERS)
    _SYSTEM_PRIMITIVES = _system_primitives(_TABLE["system_primitives"], set(_OPERATIONS))
    SYSTEM_PRIMITIVE_OPS = _SYSTEM_PRIMITIVES["opcodes"]
    SYSTEM_FLAGS_STACK_OPS = _SYSTEM_PRIMITIVES["flags_stack"]
    SYSTEM_BARE_BARRIERS = _SYSTEM_PRIMITIVES["bare_barrier_wrappers"]
    SYSTEM_NONSTANDARD_TLS_OPS = _SYSTEM_PRIMITIVES["nonstandard_tls_opcodes"]
except (ValueError, TypeError, KeyError) as exc:
    raise ValueError(f"无效的 ISA 指令表 {_ROOT / 'instructions' / 'amd64.json'}: {exc}") from exc
OPERATIONS = frozenset(rule.operation for rule in _RULES.values()) | {
    "ordered-string-index", "terminal-trap", "cpu-register-read", "counter-read", "tls-setup", "tls-load",
    "repeat-prefix", "repeat-copy", "repeat-fill", "repeat-scan", "mask-unpack",
    "expand", "compress", "truncate", "extract", "masked-load"} | {
    f"string-{mode}" for mode in SINGLE_STEP_STRING_MODES}
VEX_REGISTERS = frozenset(k for k in _VECTORS if _VECTORS[k] in {"X", "Y"} and int(k[1:]) < _ARCH["legacy_vector_count"])
_MXCSR_OPERATIONS = frozenset(_TABLE["mxcsr_operations"])
ZERO_FLAG_FROM_RESULT = frozenset(_TABLE["zero_flag_from_result"])
if not ZERO_FLAG_FROM_RESULT or ZERO_FLAG_FROM_RESULT - OPERATIONS:
    raise ValueError("零标志约束引用了未知操作")
RESULT_REQUIRES_NONZERO = frozenset(_TABLE["result_requires_nonzero"])
if not RESULT_REQUIRES_NONZERO or RESULT_REQUIRES_NONZERO - OPERATIONS:
    raise ValueError("非零输入约束引用了未声明的操作")
if _MXCSR_OPERATIONS - OPERATIONS:
    raise ValueError("MXCSR 操作表引用了未声明的操作")
VECTOR_OPERATIONS = _ARCH["vector_operations"]
VECTOR_LANE_ALIASES = _vector_lane_aliases(_ARCH.get("vector_lane_aliases"), VECTOR_LAYOUTS, OPERATIONS)
if not set(VECTOR_OPERATIONS.values()) <= OPERATIONS:
    raise ValueError("向量操作映射引用了未声明的操作")
VECTOR_WIDTHS = {name: _ARCH["vector_widths"][kind] for name, kind in _VECTORS.items()}
VECTOR_SEGMENTS = tuple(sorted(set(VECTOR_WIDTHS.values())))
ZEROING = frozenset(_TABLE["zeroing"])
REGISTER_WRITEMASKS = frozenset(_TABLE["register_writemasks"])
if REGISTER_WRITEMASKS - _OPERATIONS.keys():
    raise ValueError("掩码形态引用了未声明的指令")


def instruction_shapes():
    """枚举固定操作数形态。终结陷阱的零操作数仅说明语法，必须另外核对控制流。"""
    for (opcode, shape), rule in _RULES.items():
        family = _TABLE["families"][rule.family_index]
        yield opcode, shape, rule, family["form"], tuple(family.get("sizes", ())), bool(family.get("conditional"))

    # 固定形态清单供资产图和测试清点共用，不把需要终结边的操作放进无条件 lookup。
    trap = Rule(operation="terminal-trap", roles=(), width_bits=0, write_width_bits=0, extension="",
                reads=(), writes=(), undefined=(), count_register="", imm_min=None, imm_max=None,
                first_register="", lane_bits=0, predicate="", encoding="", stack_delta=0, legacy_vectors=False)
    for opcode in sorted(TERMINAL_TRAPS):
        yield opcode, (), trap, trap.operation, (), False


def operation_of(op):
    """仅供缺少 operation 的旧图获取操作类别。新图必须由 lookup 校验操作数形态。"""
    return _OPERATIONS.get(op, "opaque")


def track_mxcsr(instructions):
    """在建图前关联可达浮点运算的控制模式读取和累积异常状态写入。"""
    for ins in instructions:
        if ins.get("operation") in _MXCSR_OPERATIONS:
            for field in ("reads", "writes"):
                if "MXCSR" not in ins[field]:
                    ins[field] = sorted([*ins[field], "MXCSR"])


def mask(arg, *, writemask=False):
    """K0 可作为普通寄存器或比较目的，不能作为写掩码。"""
    name = arg.get("register")
    return (arg.get("kind") == "register" and arg.get("register_class") == "mask"
            and name in (WRITEMASK_UNITS if writemask else MASK_UNITS))


def signed_imm32(value):
    """Go amd64 接受 int32 和 uint32 写法，越界常量不能靠截断恢复。"""
    if type(value) is int and -(1 << 31) <= value < 1 << 32:
        return value if value < 1 << 31 else value - (1 << 32)


def integer_immediate(arg, instruction=None):
    """地址立即数的 value 可能只记录位移，不能当作数值参与常量传播。"""
    value = arg.get("value")
    # 允许裸控制字的向量比较可同时带等值 offset。带基址、符号的操作数不适用。
    if (arg.get("kind") == "immediate" and type(value) is int
            and arg.keys() <= {"kind", "raw", "value", "offset"} and arg.get("offset", value) == value
            and not _has_index_suffix(arg)):
        if instruction:
            op = instruction.get("op") or instruction.get("opcode")
            rule = _RULES.get((op, tuple(map(_operand_class, instruction["operands"]))))
            if rule and rule.encoded_imm32:
                return _encoded_imm32(arg, value, rule.width_bits)
        return value


def _literal_agrees(literal, value, *, sdk_int64):
    """Go SDK 以 int64 保存整数，高半区字面量仅接受等位的负值。"""
    return (literal is None or literal == value
            or sdk_int64 and type(value) is int and -(1 << 63) <= value < 0 and literal == value + (1 << 64))


def _encoded_imm32(arg, value, width):
    """对照 CPG 中的原始字面量和 Go SDK 按 int64 解析的数值。"""
    raw = arg.get("raw", "$")
    if not isinstance(raw, str) or not raw.lstrip().startswith("$"):
        return None
    literal = literal_immediate(raw, grouped=True)
    if not _literal_agrees(literal, value, sdk_int64=True):
        return None
    encoded = signed_imm32(value)
    # 窄操作只取实际编码位。原始字面量和 SDK 的 int64 值留给重放。
    if encoded is None or width == 64:
        return encoded
    return encoded % (1 << width)


def literal_immediate(text, *, grouped=False):
    """解析单个 Go 整数字面量。仅显式要求时允许分组，不求值表达式。"""
    if not isinstance(text, str) or not text.lstrip().startswith("$"):
        return
    raw = text.lstrip()[1:].strip()
    if grouped and "(" in raw:
        # 一个整数前仅允许左括号和至多一个正负号，整数后只能闭合这些括号。
        match = re.fullmatch(r"([(\s+-]*)([0-9]\w*)([)\s]*)", raw)
        if not match:
            return
        prefix, number, suffix = match.groups()
        if prefix.count("(") != suffix.count(")") or prefix.count("+") + prefix.count("-") > 1:
            return
        raw = ("-" if "-" in prefix else "") + number
    negative = raw.startswith("-")
    if raw.startswith(("-", "+")):
        raw = raw[1:].lstrip()
    if not raw or not raw.isascii() or not raw[0].isdigit():
        return
    # Go 保留 012 和 0_12 两种旧式八进制写法。显式 0x、0o、0b 可交给 int。
    octal = len(raw) > 1 and raw[0] == "0" and (raw[1].isdigit() or raw[1] == "_")
    try:
        value = int(raw, 8 if octal else 0)
    except ValueError:
        return
    return -value if negative else value


def zeroes_register(opcode, operands):
    """自异或或自减只写结果，原寄存器内容不参与计算。"""
    return (opcode in ZEROING and len(operands) == 2 and operands[0].get("kind") == "register"
            and bool(operands[0].get("register")) and operands[0]["register"] == operands[1].get("register"))


def zeroes_vector(operation, operands, lane):
    """只证明异或写入的通道为零。保留源读取和通道布局，掩码合并不适用。"""
    if (operation not in ("xor", "packed-xor") or not lane or lane.get("mask")
            or len(lane["inputs"]) != 2):
        return False
    left, right = (operands[i].get("register") for i in lane["inputs"])
    return bool(left) and left == right


def address_scale(value):
    """SIB 比例不能用布尔值或浮点值替代。"""
    return type(value) is int and value in SIB_SCALES


def _has_index_suffix(arg):
    """检查末尾的寄存器变址组，位移常量中的乘法不代表变址。"""
    raw = arg.get("raw")
    if not isinstance(raw, str) or "*" not in raw:
        return False
    _, group, last = raw.rpartition("(")
    register, times, _ = last.partition("*")
    return bool(group and times and register.strip().isidentifier())


def _scalar_index(arg):
    index, scale = arg.get("index", ""), arg.get("scale")
    if index == "":
        # 两种空字段写法均不得丢弃原文中的索引读取。
        empty = ("scale" not in arg if "index" not in arg else type(scale) is int and scale == 0)
        return empty and not _has_index_suffix(arg)
    if (not isinstance(index, str) or index not in GPRS or index == "SP" or not address_scale(scale)
            or (arg.get("symbol") or {}).get("pseudo") == "SB"):
        return False
    # SDK 展开宏后以空格连接 token，字节解码器使用紧凑写法。无需重新解析位移。
    if "raw" not in arg:
        return True
    raw = arg["raw"]
    if not isinstance(raw, str):
        return False
    if raw.endswith((f"({index}*{scale})", f"( {index} * {scale} )")):
        return True
    return any(reg == index and raw.endswith((f"({name}*{scale})", f"( {name} * {scale} )"))
               for name, reg in GO_REGISTER_ALIASES.items())


_SEGMENT_GROUP = re.compile(r"\(\s*(?:" + "|".join(sorted(SEGMENT_REGISTERS)) + r")\s*[*)]")


def data_index(arg):
    """只有普通变址才可作表下标。运行时段基址加 GPR 仅表示地址相加。"""
    index = arg.get("index")
    if index and index not in SEGMENT_REGISTERS and arg.get("base") not in SEGMENT_REGISTERS:
        return index
    return None


def effective_address(arg, *, lea=False):
    """在原始操作数之外表达线性地址。段前缀不参与 LEA，汇编写法中的比例不产生乘法。"""
    index = arg.get("index")
    if index in SEGMENT_REGISTERS:
        address = {k: v for k, v in arg.items() if k not in ("index", "scale")}
        if not lea and index not in FLAT_SEGMENTS:
            # 复用 base + index 的加法语义。实际机器码没有用段寄存器进行 SIB 寻址。
            if base := address.get("base"):
                address.update(index=base, scale=1)
            address["base"] = index
        return address
    if arg.get("base") in (SEGMENT_REGISTERS if lea else FLAT_SEGMENTS):
        return {k: v for k, v in arg.items() if k != "base"}
    return arg


def valid_displacement(arg):
    """核对提取器已归一的位移。旧图可能只在符号中保留偏移。"""
    symbol = arg.get("symbol") or {}
    offset = arg.get("offset", symbol.get("offset", 0))
    if type(offset) is not int or not -(1 << 31) <= offset < (1 << 31):
        return False
    return "offset" not in symbol or type(symbol["offset"]) is int and symbol["offset"] == offset


def ordinary_memory(arg):
    """普通向量和标量访存共用地址检查。TLS 变址仍由成对的加载规则处理。"""
    symbol = arg.get("symbol")
    if (symbol and symbol.get("name") in GO_REGISTER_ALIASES and symbol.get("linkage") != "package"
            and not symbol.get("package")):
        return False
    # 具名 FP、SP、SB 由 symbol 保存。段寄存器和 TLS 单独作基址时不能再附加变址。
    base = arg.get("base", "")
    if arg.get("kind") != "memory" or not isinstance(base, str) or not valid_displacement(arg):
        return False
    if base in SEGMENT_REGISTERS or (isinstance(arg.get("index"), str) and arg["index"] in SEGMENT_REGISTERS):
        return simple_load_address(arg, segment=True)
    # 旧图若遗漏段字段，不可把原文中的段静默降为普通基址。
    raw = arg.get("raw")
    if isinstance(raw, str) and _SEGMENT_GROUP.search(raw):
        return False
    if base and base not in GPRS and base not in GO_REGISTER_ALIASES:
        if base != THREAD_LOCAL_LOAD["register"] or arg.get("index"):
            return False
    return _scalar_index(arg) or arg.get("index") == THREAD_LOCAL_LOAD["register"]


def _operand_class(arg):
    kind = arg.get("kind")
    if "float" in arg:
        return "float" if kind == "immediate" and arg.keys() <= {"kind", "raw", "float"} else None
    if kind == "immediate" and (arg.get("base") or arg.get("index") or arg.get("symbol") or arg.get("scale")):
        if (arg.get("shift") or arg.get("literal") or arg.get("base") and arg["base"] not in GPRS
                or not _scalar_index(arg) or not valid_displacement(arg)):
            return None
        return "address-immediate"
    if kind == "immediate" and _has_index_suffix(arg):
        return None
    if kind == "register" and arg.get("shift"):
        return None  # 旧图中可能有尚未拆分的双寄存器，不能按单寄存器匹配。
    if kind == "memory":
        return kind if ordinary_memory(arg) else None
    if kind != "register":
        return kind if kind in {"immediate", "symbol"} else None
    name = arg.get("register")
    cls = arg.get("register_class")
    if name in GPRS:
        return "gpr" if cls in (None, "general-purpose") else None
    if name in BYTE_ALIASES:
        return "gpr-alias" if cls in (None, "general-purpose", "sub-register") else None
    if name in _VECTORS and cls in (None, "vector"):
        return _VECTORS[name]
    if mask(arg):
        return "K"
    if cls == "float" and name in _X87:
        return "x87-top" if name == _X87[0] else "x87"


def _shift_effect(rule, operand):
    """只有移位计数确定为非零时，才能去掉旧标志依赖。变量和有效零计数保留表中保守结果。"""
    variable = operand["kind"] == "register"
    if variable and operand["register"] not in {rule.count_register, "CL"}:
        return None
    value = integer_immediate(operand)
    if not variable and rule.operation in ("shld", "shrd") and (value is None or not -128 <= value <= 127):
        return None
    bits = rule.width_bits
    count = None if value is None else value & (63 if bits == 64 else 31)
    rotate = rule.operation in {"rol", "ror"}
    if count == 0:
        return rule
    undefined = [] if rotate else ["AF"]
    if count != 1:
        undefined.append("OF")
    if (bits < 32 if count is None else count >= bits) and rule.operation in {"shr", "shl"}:
        undefined.append("CF")
    # 计数可为零时保留旧标志依赖。只要存在未定义结果的计数，便不得发布确定的标志值。
    return rule._replace(reads=rule.reads if count is None else (), undefined=tuple(undefined))


def _float_rule(rule, text):
    """Go x86 progedit 先取 float64，再按精度选常量池。仅正零传送改写成 XORPS。"""
    if (not isinstance(text, str) or not text.isascii() or text != text.strip()
            or not any(c in text for c in ".eE")):
        return None
    try:
        value = float(text)
        if not math.isfinite(value):
            return None
        if rule.operation == "low-move" and struct.pack(">d", value) == bytes(8):
            return rule
        bits = struct.pack(">f" if rule.width_bits == 32 else ">d", value)
    except (ValueError, OverflowError):
        return None
    return rule._replace(constant_symbol=f"$f{rule.width_bits}.{bits.hex()}")


def scalar_operand(arg):
    """核对标量寻址和字节别名。允许的操作数种类及寄存器位宽由形态表限定。"""
    if arg.get("shift"):
        return False
    base, index, symbol = arg.get("base"), arg.get("index"), arg.get("symbol")
    if arg["kind"] == "register":
        name = arg["register"]
        return not (base or index or symbol) and (name in GPRS or name in BYTE_ALIASES)
    if base and base not in GPRS or not _scalar_index(arg) or not valid_displacement(arg):
        return False
    if symbol:
        return not base and bool(symbol.get("name")) and (
            symbol.get("pseudo") in ("SP", "FP") or symbol.get("pseudo") == "SB" and not index)
    return True


def simple_load_address(arg, *, sb=False, sp=False, segment=False):
    """核对十进制位移和非变址地址的完整原文。段前缀仅在显式请求时准入。"""
    offset = arg.get("offset", 0)
    if not valid_displacement(arg):
        return False
    suffix = []
    if "symbol" in arg:
        if segment or arg.keys() - {"kind", "raw", "offset", "symbol"}:
            return False
        sym = arg["symbol"]
        name = sym.get("name") if isinstance(sym, dict) else None
        base = "SB" if sb else "SP" if sp else "FP"
        if (not isinstance(name, str) or not name.isidentifier() or sym.get("pseudo") != base
                or type(sym.get("offset", 0)) is not int or sym.get("offset", 0) != offset):
            return False
        if sb:
            linkage, package = sym.get("linkage"), sym.get("package", "")
            if (sym.keys() - {"name", "pseudo", "offset", "linkage", "package", "static"}
                    or linkage not in ("bare", "package") or type(sym.get("static", False)) is not bool
                    or "·" in name or not isinstance(package, str)
                    or package and (not package.isidentifier() or "·" in package or linkage != "package")):
                return False
            if linkage == "package":
                name = package + "·" + name
        elif sym.keys() - {"name", "pseudo", "offset"}:
            return False
        prefix = [name] + (["<", ">"] if sym.get("static") else [])
        prefix += ["-" if offset < 0 else "+", str(abs(offset))]
    else:
        base = arg.get("base")
        if segment and "index" in arg:
            if (arg.keys() - {"kind", "raw", "offset", "base", "index", "scale"}
                    or not isinstance(arg["index"], str) or arg["index"] not in SEGMENT_REGISTERS
                    or "base" in arg and base not in GPRS
                    or "scale" in arg and not address_scale(arg["scale"])):
                return False
            # SDK 省略值为零的 scale。完整原文须区分省略比例与非法 *0。
            suffix = ["(", arg["index"]]
            if "scale" in arg:
                suffix += ["*", str(arg["scale"])]
            suffix.append(")")
        elif arg.keys() - {"kind", "raw", "offset", "base"} or base not in (SEGMENT_REGISTERS if segment else GPRS):
            return False
        prefix = ["-", str(-offset)] if offset < 0 else [str(offset)]
    forms = [prefix]
    if not offset:
        forms.append(prefix[:-2] if "symbol" in arg else [])
    if base:
        bases = [base]
        if segment:
            bases.extend(name for name, reg in GO_REGISTER_ALIASES.items() if reg == base)
        forms = [head + ["(", name, ")"] for head in forms for name in bases]
    return any(arg.get("raw") in ("".join(parts), " ".join(parts))
               for parts in (head + suffix for head in forms))


def low_vectors(operands):
    return all(arg.get("register") not in _VECTORS or unit(arg["register"]) in _GROUPS["low-vectors"]
               for arg in operands)


def _legacy_byte_encoding(rule, operands):
    """高字节不能配 REX。字节数据只允许前四个单元，地址与较宽的目的允许前八个。"""
    if rule.width_bits != 8 or rule.extension and rule.write_width_bits == 64:
        return False
    for arg, role in zip(operands, rule.roles):
        reg = arg.get("register")
        if reg:
            wide = role in ("write", "read-write") and rule.write_width_bits > 8
            if unit(reg) not in MODRM_REGISTERS[:8 if wide else 4]:
                return False
        if any(arg.get(k) and arg[k] not in MODRM_REGISTERS[:8] for k in ("base", "index")):
            return False
    return True


def lookup(op, operands, encoding_evidence=None):
    """只接受已登记的形态和编码条件，未建模的指令由调用方记录缺口。"""
    shape = tuple(map(_operand_class, operands))
    rule = _RULES.get((op, shape))
    if not rule:
        return None
    # 这种读改写形态不为裸低字节添加 REX。此时编码 4..7 实际读取高字节。
    if (rule.explicit_byte_rex and operands[0]["register"] in MODRM_REGISTERS[4:8]
            and operands[1]["register"] in MODRM_REGISTERS[:8]):
        return None
    if ("gpr-alias" in shape and any(a.get("register") in HIGH_BYTES for a in operands)
            and not _legacy_byte_encoding(rule, operands)):
        return None
    if rule.writes == X87_STATE and (
            operands[1].get("raw") != _X87[0] or not simple_load_address(operands[0])):
        return None
    if rule.encoded_imm32:
        arg = next(arg for arg in operands if arg["kind"] == "immediate")
        value = integer_immediate(arg)
        if value is None or _encoded_imm32(arg, value, rule.width_bits) is None:
            return None
    # 旧图可能将绝对地址记成无 $ 的立即数。NOP 忽略地址，仍由下方的范围和格式校验约束。
    if (operands and operands[-1].get("kind") == "immediate" and op not in _BARE_TAIL
            and rule.operation != "nop"):
        raw = operands[-1].get("raw")
        if raw and (not isinstance(raw, str) or not raw.lstrip().startswith("$")):
            return None
    # 解码证据和仅知读写的指令都依赖原始操作数，不能根据有冲突的字段缩小未知影响范围。
    if op in RAW_OPS or rule.operation == FORMULA_UNKNOWN:
        for arg in operands:
            if arg["kind"] == "register":
                raw = arg.get("raw", arg["register"])
                if (arg.keys() - {"kind", "register", "register_class", "raw"}
                        or raw != arg["register"] and (encoding_evidence is not None
                            or not isinstance(raw, str) or GO_REGISTER_ALIASES.get(raw) != arg["register"])):
                    return None
            elif arg["kind"] == "immediate":
                raw = arg.get("raw")
                if rule.operation == FORMULA_UNKNOWN and (not isinstance(raw, str) or not raw.lstrip().startswith("$")):
                    return None
                literal = literal_immediate(raw, grouped=rule.operation == FORMULA_UNKNOWN)
                # 直接助记符的复制源可保留 SDK 的 int64 表示，编码证据与控制立即数仍需逐值相等。
                data = (encoding_evidence is None and rule.operation == "copy"
                        and not rule.count_register and rule.imm_min is None)
                if not _literal_agrees(literal, integer_immediate(arg), sdk_int64=data):
                    return None
            elif arg["kind"] == "memory" and rule.operation == FORMULA_UNKNOWN and not scalar_operand(arg):
                return None
    if encoding_evidence is not None:
        from plan9_vnni import decode_raw

        # 原始指令必须重解后与类型化操作数逐项一致。legacy SSE 保留高位，不能标成 VEX。
        decoded = decode_raw(encoding_evidence)
        if not decoded or decoded["op"] != op or len(decoded["operands"]) != len(operands):
            return None
        for actual, expected in zip(operands, decoded["operands"]):
            if actual["kind"] != expected["kind"]:
                return None
            if expected["kind"] == "immediate":
                if integer_immediate(actual) != expected["value"]:
                    return None
            elif expected["kind"] == "memory":
                if (type(actual.get("offset", 0)) is not int or type(actual.get("scale", 1)) is not int
                        or actual != expected):
                    return None
            elif actual["register"] != expected["register"]:
                return None
        if rule.encoding:
            rule = rule._replace(encoding="vex")
    if operands and (rule.operation in TRAPS or rule.stack_delta or rule.operation == "nop"):
        arg = operands[0]
        if rule.stack_delta and arg.get("register") == "SP":
            return None
        if arg["kind"] == "immediate" and not arg.get("symbol"):
            # SDK 也将裸整数标为 immediate。Go 按绝对地址处理，NOP 不访问它，PUSHQ 则不可按常量压栈。
            value = integer_immediate(arg)
            raw = arg.get("raw", "$")
            limit = 1 << (32 if rule.operation == "push" else 31)
            if (value is None or not -(1 << 31) <= value < limit or not isinstance(raw, str)
                    or not raw.strip() or raw.lstrip().startswith("$") != (rule.operation == "push")):
                return None
        elif rule.operation == "nop" and arg["kind"] == "register":
            if any(arg.get(k) for k in ("base", "index", "shift", "symbol")):
                return None
        elif not scalar_operand(arg):
            return None
    if (rule.operation == "extract-lane" and not op.startswith("V")
            and unit(operands[1]["register"]) not in _GROUPS["low-vectors"]):
        return None
    if rule.legacy_vectors and not low_vectors(operands):
        return None
    if rule.first_register and operands[0].get("register") != rule.first_register:
        return None
    if rule.imm_min is not None:
        immediate = integer_immediate(operands[0] if operands[0]["kind"] == "immediate" else operands[-1])
        if type(immediate) is not int or not rule.imm_min <= immediate <= rule.imm_max:
            return None
        # Go 仅在低编号 X/Y 的 VEX 形态允许用负数书写 imm8，EVEX 不接受。
        if immediate < 0 and rule.lane_bits and (rule.write_width_bits > 256 or not low_vectors(operands)):
            return None
        if rule.memory_bit_index:
            # 仅支持当前位置的立即数位索引。寄存器索引可能跨字访问，不能沿用固定地址。
            raw = operands[0].get("raw", "")
            if not isinstance(raw, str) or not raw.lstrip().startswith("$") or not scalar_operand(operands[1]):
                return None
            literal = literal_immediate(raw)
            if literal is not None and literal != immediate:
                return None
    if rule.operation == "adjust-stack":
        value = integer_immediate(operands[0])
        raw = operands[0].get("raw", "")
        # Go amd64 将 ADJSP 降级为 NOP（$0）或带立即数的 SUBQ/ADDQ SP（[-2^31+1, 2^31-1]）。
        if (value is None or not -(1 << 31) < value < (1 << 31)
                or not isinstance(raw, str) or not raw.lstrip().startswith("$")):
            return None
        literal = literal_immediate(raw)
        if literal is not None and literal != value:
            return None
        if len(operands) == 2:
            dst = operands[1]
            if (dst.get("register") != "SP" or dst.get("raw") != "SP"
                    or dst.keys() - {"kind", "register", "register_class", "raw"}):
                return None
        if value == 0:
            return rule._replace(operation="nop", roles=("ignore",) * len(operands),
                                 width_bits=0, write_width_bits=0, reads=(), writes=(), undefined=())
    if rule.count_register:
        return _shift_effect(rule, operands[0])
    if operands and "float" in operands[0]:
        return _float_rule(rule, operands[0]["float"])
    return rule


def lanes(rule, operands):
    """固定形态通道说明。索引使用 Go 操作数顺序，破坏式 SSE 目的寄存器也是输入。"""
    bits = rule.lane_bits
    if not bits:
        return None
    count = rule.write_width_bits // bits
    operation = rule.operation
    inputs = [i for i, (role, arg) in enumerate(zip(rule.roles, operands))
              if role in ("read", "read-write") and arg["kind"] != "immediate"]
    output = rule.roles.index("read-write") if "read-write" in rule.roles else len(operands) - 1
    detail = dict(operation=operation, lane_bits=bits, lanes=count, inputs=inputs, output=output)
    if rule.encoding:
        detail.update(encoding=rule.encoding, zero_upper=True)
    for key, value in _LANE_ATTRIBUTES.get(operation, {}).items():
        detail[key] = list(value) if isinstance(value, list) else value
    if rule.roles[output] == "read-write":
        detail["reads_old_destination"] = True
    for i, arg in enumerate(operands):
        if arg["kind"] == "memory":
            detail.update(memory_operand=i, access_bits=rule.width_bits)
    if operands[0]["kind"] == "immediate" and "float" in operands[0]:
        inputs.insert(0, 0)
        if rule.constant_symbol:
            detail.update(constant_symbol=rule.constant_symbol, access_bits=bits)
        else:
            detail["zero_xmm"] = True
    elif operands[0]["kind"] == "immediate":
        detail["immediate"] = operands[0]["value"] & 255 if rule.imm_min == -128 else operands[0]["value"]
    elif operands[-1]["kind"] == "immediate":
        detail["immediate"] = operands[-1]["value"]
    if operation == "low-move":
        detail["lanes"] = 1
        if operands[output]["kind"] == "register":
            detail.update(xmm_upper="preserve" if rule.roles[output] == "read-write" else "zero",
                          above_xmm="preserve" if rule.legacy_vectors else "zero")
    elif operation == "scalar-convert-s32-f64":
        # 有符号 32 位整数可精确表示为 double，XMM 高 64 位取自第二个源。
        detail.update(lanes=1, xmm_upper="copy", above_xmm="zero")
    elif rule.width_bits == bits and detail.get("source_order") and detail.get("rounding") == "mxcsr":
        # 标量运算只计算低通道。非破坏式指令从第一计算源复制 XMM 的其余位。
        detail.update(lanes=1, xmm_upper="preserve", above_xmm="preserve" if rule.legacy_vectors else "zero")
        if rule.roles[output] == "write":
            detail.update(xmm_upper="copy", upper_operand=detail["source_order"][0])
    elif operation in ("unpack-low", "unpack-high"):
        per_group = 128 // bits
        start = per_group // 2 if operation == "unpack-high" else 0
        detail.update(group_bits=128, lane_map=[
            [1 - i % 2, i // per_group * per_group + start + (i % per_group) // 2] for i in range(count)
        ])
    elif operation == "insert":
        selected = detail["immediate"] & (count - 1)
        detail["lane_map"] = [[1, 0] if i == selected else [2, i] for i in range(count)]
    elif operation == "insert-group":
        span = rule.width_bits // bits
        start = (detail["immediate"] & (count // span - 1)) * span
        detail["lane_map"] = [[1, i - start] if start <= i < start + span else [2, i] for i in range(count)]
    elif operation == "extract-lane":
        detail.update(lanes=1, lane_map=[[1, detail["immediate"] & (128 // bits - 1)]])
    elif operation in ("duplicate-odd", "duplicate-even"):
        odd = int(operation == "duplicate-odd")
        detail["lane_map"] = [[0, (i & ~1) + odd] for i in range(count)]
    elif operation in ("broadcast", "duplicate-low"):
        detail["lane_map"] = [[0, 0] for _ in range(count)]
    elif operation == "permute-128":
        # 每个半块的选择码从低到高。位 3 置零，位 2 忽略，位 1 按计算源序选向量。
        control = detail["immediate"]
        detail["lane_map"] = []
        for i in range(count):
            code = control >> (4 * i)
            src = inputs[0] if code & 2 else inputs[1]
            detail["lane_map"].append(None if code & 8 else [src, code & 1])
    elif operation in ("shuffle-pair", "permute"):
        # 双源指令低半组取旧目的（AVX 为第二个输入），单源重排始终取同一输入。
        # 每个 128 位组独立选道。单精度复用 imm8，双精度依次消耗两位。
        group = 128 // bits
        control = detail["immediate"]
        mapping = []
        for i in range(count):
            pos = i % group
            source = inputs[1] if len(inputs) == 2 and pos < group // 2 else inputs[0]
            selected = (control >> (2 * pos)) & 3 if bits == 32 else (control >> i) & 1
            mapping.append([source, i - pos + selected])
        detail.update(group_bits=128, lane_map=mapping)
    elif operation in ("shuffle-low-words", "shuffle-high-words") or (operation == "shuffle" and bits in (32, 64)):
        # 每组 4 个元素由相同的 imm8 控制。字重排在每个 128 位块中只变换指定的一半。
        high = operation == "shuffle-high-words"
        detail.update(group_bits=max(128, bits * 4), lane_map=[
            [1, i if bits == 16 and bool(i & 4) != high else
             i // 4 * 4 + ((detail["immediate"] >> (2 * (i % 4))) & 3)] for i in range(count)
        ])
    elif operation in ("packed-float-compare", "packed-compare", "extract-mask",
                       "mask-test-nonzero", "mask-test-zero"):
        if operation == "packed-float-compare":
            detail.update(predicate=detail["immediate"], source_order=inputs[::-1])
        elif operation == "packed-compare":
            if rule.predicate:
                detail["predicate"] = rule.predicate
        elif operation == "extract-mask":
            detail["select_bit"] = bits - 1
        if operation == "extract-mask" or mask(operands[output]):
            detail.update(lane_bits=1, lanes=rule.width_bits // bits, source_lane_bits=bits, zero_upper=True)
    elif operation in ("packed-float-round", "float-round"):
        if operation == "float-round":
            detail.update(xmm_upper="preserve", above_xmm="preserve")
        control = detail["immediate"]
        detail["rounding"] = "mxcsr" if control & 4 else ("nearest-even", "down", "up", "toward-zero")[control & 3]
        detail["suppress_precision_exception"] = bool(control & 8)
    elif operation == "blend":
        detail["lane_map"] = [[1 if detail["immediate"] & (1 << i) else 2, i] for i in range(count)]
    elif operation == "blend-variable":
        detail["select_bit"] = bits - 1
    elif operation in ("pack-unsigned-saturate", "pack-signed-saturate"):
        detail["source_lane_bits"] = bits * 2
    elif operation in ("permute-dwords", "permute-bytes"):
        detail["index_mask"] = count - 1
    elif operation == "permute-two-index":
        detail.update(index_operand=output, table_select_mask=count, index_mask=count - 1)
    elif operation == "align-elements":
        offset = detail["immediate"] & (count - 1)
        detail["lane_map"] = [[1 + i // count, i % count] for i in range(offset, offset + count)]
    elif operation == "packed-funnel-right":
        detail["shift"] = detail["immediate"] & (bits - 1)
    elif operation == "packed-mul-udq" and rule.width_bits == 64:
        detail.update(broadcast_operand=0, broadcast_bits=64)
    elif operation in ("zero-extend", "sign-extend", "convert-s32-f64", "convert-f32-f64",
                       "packed-madd-s16", "packed-madd-u8-s8-saturate"):
        detail["source_lane_bits"] = bits // 2
    elif rule.predicate:
        detail["predicate"] = rule.predicate
    return detail


def packed_compare(kind, width, operands, gaps, lane):
    """核对 lane_effect 是显式声明、未掩码且全宽的 packed-compare，返回通道宽度和谓词。

    只使用 lane_effect 的 operation、predicate、inputs、output、lanes、lane_bits，
    与指令自身的操作、宽度、缺口和操作数位置互证；谓词仅接受 ISA 约束集内的字符串。
    证据缺失或相互矛盾时返回 None，不从助记符推断，也不猜测语义。
    """
    if (kind != "packed-compare" or gaps is None or gaps or not isinstance(lane, dict)
            or not isinstance(operands, (list, tuple)) or len(operands) not in (2, 3)
            or lane.get("operation") != kind or lane.get("predicate") not in COMPARE_PREDICATES
            or lane.get("inputs") != [0, 1] or lane.get("output") != len(operands) - 1
            or lane.get("group_bits") or lane.get("mask")
            or type(lane.get("lanes")) is not int or type(lane.get("lane_bits")) is not int
            or lane["lanes"] <= 0 or lane["lane_bits"] <= 0
            or lane["lanes"] * lane["lane_bits"] != width):
        return None
    return lane["lane_bits"], lane["predicate"]
