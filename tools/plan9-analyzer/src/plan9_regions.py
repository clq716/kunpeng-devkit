"""汇编函数的值流切片、操作事实与区域划分。

在代码属性图的到达定义边上做前向、反向追踪，把"哪个值流向哪个写入点"整理成脚本可以核对的事实。
每条事实描述一处计算站点（位置哈希、校验累加、首次差异、查表拼位、相等比较、累加归约、字节查找、
按索引取表），带独立的站点 ID，同一函数里的同类操作不合并属性。
区域描述循环的边界、出口条件和可观察结果（ABI 返回槽写入与业务状态写入分开标注），
出口分析给出每个正常出口是否写全了结果槽。
追踪遇到未建模指令即停止并记为缺口，不做语义猜测。
"""

import json
from collections import defaultdict, deque
from pathlib import Path

from plan9_frame import (
    direct_predecessors, eligible_frame, frame_bytes, matches_arg_size,
    plain_entry, resolved_exit, retry_path, stack_change, stack_depth_in_range, unknown_clobber, unknown_memory,
)
from plan9_provenance import uses_high_byte
from plan9_vnni import encoding_context, verified_instruction
from plan9_whole import load_profiles, whole_facts
from plan9_gc_safety import offset as address_offset, simple_address
from plan9_isa import CONDITIONS, FLAGS, FRAME_POINTER, GPRS, IMPLICIT_CALL_PSEUDOS, OPERATIONS, RETURN_BYTES, STACK_ALIGNMENT, VECTOR_UNITS, VECTOR_WIDTHS, zeroes_register, condition_holds, data_index, effective_address, integer_immediate, literal_immediate, lookup, operation_of, packed_compare, simple_load_address, unit


def _load_rules(path):
    """读取区域识别规则。缺失或格式异常时保留文件路径，拒绝用默认值继续分析。"""
    try:
        rules = json.loads(path.read_text(encoding="utf-8"))
        if rules["schema_version"] != 1:
            raise ValueError("unsupported schema_version")
        for key in ("evidence_sites", "hash_multiplier_min", "hash_index_hops", "address_hops", "comparison_hops", "result_search_depth"):
            value = rules["limits"][key]
            if type(value) is not int or value <= 0:
                raise ValueError(f"limits.{key} must be a positive integer")
        for key in ("bit_scan", "position_update", "pointer_update", "left_shift", "right_shift",
                    "variable_shift", "pack_combine", "decision"):
            group = rules["operations"][key]
            if not isinstance(group, list) or not group or set(group) - OPERATIONS - {"ktest", "kortest"}:
                raise ValueError(f"invalid operations.{key}")
        for key in ("combine", "hash_index_ops", "byte_search_edges", "ascending_index_guards", "countdown_index_guards"):
            if not isinstance(rules[key], dict) or not rules[key]:
                raise ValueError(f"invalid {key}")
        if (set(rules["hash_index_ops"]) - OPERATIONS or set(rules["combine"]) - OPERATIONS
                or set(rules["hash_index_ops"].values()) - {"copy", "shift", "mask"}
                or set(rules["byte_search_edges"].values()) - {"taken", "fallthrough"}
                or any(operation_of(branch) != "branch" or edge not in ("taken", "fallthrough")
                       for branch, edge in rules["countdown_index_guards"].items())):
            raise ValueError("invalid operation or branch mapping")
        for branch, guard in rules["ascending_index_guards"].items():
            if (operation_of(branch) != "branch" or not isinstance(guard, list) or len(guard) != 2
                    or guard[0] not in ("taken", "fallthrough") or type(guard[1]) is not int or guard[1] not in (0, 1)):
                raise ValueError(f"invalid ascending index guard {branch}")
        moves = rules["frame_copy_moves"]
        if (not isinstance(moves, list) or not moves or len(moves) != len(set(moves))
                or any(operation_of(op) != "copy" for op in moves)):
            raise ValueError("invalid frame_copy_moves")
        if not isinstance(rules["scalar_types"], list):
            raise ValueError("invalid scalar_types")
        return rules
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid region recognition rules {path}: {exc}") from exc


import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyzer_common import ANALYSIS_ASSETS_DIR, ensure_import_paths

ensure_import_paths()
_RECOGNITION = ANALYSIS_ASSETS_DIR / "recognition"
_RULES = _load_rules(_RECOGNITION / "regions.json")
_WHOLE = load_profiles(_RECOGNITION, _RULES.get("whole_profiles"))
_LIMITS = _RULES["limits"]
_OPS = _RULES["operations"]
MAX_SITES = _LIMITS["evidence_sites"]
SIZE_BITS = {"B": 8, "W": 16, "L": 32, "D": 32, "Q": 64}


class FunctionFlow:
    """单个汇编函数的指令索引与值流查询，在 ValueFlow 之上提供程序顺序与寄存器分类。"""

    def __init__(self, function, flow):
        self.function = function
        self.flow = flow
        self.arch = function["goarch"]
        self.blocks = {block["id"]: block for block in function["blocks"]}
        # 图里明确写了可达块时以它为准，空列表就是没有可达块；只有旧图缺这个字段才按全部块处理。
        self.reachable = set(function["reachable_blocks"]) if "reachable_blocks" in function else set(self.blocks)
        # 构建条件下不生效的汇编（被构建标签排除）保留在图里供核对，但不参与任何分析。
        self.build_active = function.get("build_active", True)
        self._successor_edges = None
        self.code = {}
        self.order = []
        self.block_of = {}
        if self.build_active:
            for name in sorted(self.blocks, key=lambda block: int(block[1:])):
                if name not in self.reachable:
                    continue
                for ins in self.blocks[name]["instructions"]:
                    self.code[ins["id"]] = ins
                    self.order.append(ins["id"])
                    self.block_of[ins["id"]] = name
        self.position = {ident: index for index, ident in enumerate(self.order)}

    def unit(self, name):
        """把操作数里的寄存器名归并到值流使用的逻辑单元（如 Y4 与 X4 同为 Z4）。"""
        if self.arch == "amd64":
            return unit(name)
        return "Z" + name[1:] if name and name[0] in "VF" and name[1:].isdigit() else name

    def is_register(self, name):
        """判断值名是否为数据或向量寄存器，不含标志位与栈指针。"""
        if self.arch == "amd64":
            return name in VECTOR_UNITS or name in GPRS and name != "SP"
        return bool(name and name[0] in "RVFZ" and name[1:].isdigit())

    def short(self, ident):
        """把完整指令 ID 缩写成 `块/序号`，供摘要引用。"""
        parts = ident.rsplit("/", 2)
        return parts[-2] + "/" + parts[-1]

    def long(self, short_id):
        """把 `块/序号` 还原为完整指令 ID。"""
        return f"{self.function['id']}/{short_id}"

    def defs(self, use, value):
        """返回到达某处使用的全部定义指令 ID，函数入口带入的值不计。"""
        entry = self.function["id"]
        return sorted((d for d in self.flow.defs(use, value) if d != entry and d in self.code), key=self.position.get)

    def uses(self, definition, value):
        return sorted((u for u in self.flow.uses(definition, value) if u in self.code), key=self.position.get)

    def single_register_write(self, ident):
        """指令恰好写一个寄存器且无缺口时返回该寄存器，否则返回 None。"""
        ins = self.code[ident]
        written = [name for name in ins["writes"] if self.is_register(name)]
        return written[0] if len(written) == 1 and not ins["gaps"] else None

    def successors(self, block):
        """返回基本块的后继 `(目标块, 边类型)`；跳出函数的目标为空串。

        后继按边表原序分桶缓存，重复边与空目标逐条保留。
        """
        index = self._successor_edges
        if index is None:
            index = defaultdict(list)
            for edge in self.function.get("edges") or []:
                index[edge["from"]].append((edge.get("to") or "", edge["kind"]))
            self._successor_edges = index
        return list(index.get(block, ()))

    def block_number(self, block):
        return int(block[1:]) if block else -1


def _same_value(flow, ident):
    """判断指令是否只是寄存器值的再加工：只写一个寄存器且不读写数据内存。

    经过访存后写入寄存器的是另一个值（读入的数据），不属于原值的传播路径。
    """
    return flow.single_register_write(ident) and not any(
        access["access"] != "prefetch" for access in flow.code[ident]["memory"]
    )


def forward(flow, start, register, max_hops):
    """从一处定义出发，沿只加工同一寄存器值的指令向前传播，产出 `(使用指令, 寄存器, 路径)`。"""
    queue = deque([(start, register, [start])])
    seen = set()
    while queue:
        definition, value, path = queue.popleft()
        for use in flow.uses(definition, value):
            key = use, value
            if key in seen or use == definition:
                continue
            seen.add(key)
            yield use, value, path
            if _same_value(flow, use) and len(path) < max_hops:
                queue.append((use, flow.single_register_write(use), path + [use]))


def _operation(ins):
    """旧图缺少规范操作名，按同一份指令表解析。"""
    return ins.get("operation") or (ins.get("lane_effect") or {}).get("operation") or operation_of(ins["op"])


def _reads_destination(ins):
    """区分读目标数据与读同名寻址寄存器。旧图按指令表补全，未知形态停止追踪。"""
    roles = ins.get("roles")
    if roles is None:
        rule = lookup(ins["op"], ins["operands"])
        roles = rule.roles if rule else ()
    return bool(roles) and roles[-1] == "read-write"


def backward(flow, start, register, max_hops):
    """从一处使用出发，沿"只写一个寄存器"的指令反向追溯定义，产出 `(定义指令, 寄存器, 路径)`。

    读入内存数据的指令产生的是新值，不沿它的地址寄存器继续追；指针自更新（如 `ADDQ 长度, 指针`）
    只沿被更新的那个寄存器追，加数是指针长度或整数偏移，不是地址来源。LEA 是地址计算，各寄存器都追。
    """
    queue = deque([(start, register, [start])])
    seen = set()
    while queue:
        use, value, path = queue.popleft()
        for definition in flow.defs(use, value):
            key = definition, value
            if key in seen or definition == use:
                continue
            seen.add(key)
            yield definition, value, path
            ins = flow.code[definition]
            if flow.single_register_write(definition) != value or len(path) >= max_hops:
                continue
            loads = any(access["access"] == "read" for access in ins["memory"])
            if loads and not _reads_destination(ins):
                continue
            sources = [value] if loads else [source for source in ins["reads"] if flow.is_register(source) and source != "SP"]
            for source in sources:
                queue.append((definition, source, path + [definition]))


def _immediate(ins, index):
    """返回操作数里的立即数，并按目标运算宽度还原成有符号值。"""
    operand = ins["operands"][index] if len(ins["operands"]) > index else {}
    value = integer_immediate(operand, ins)
    if value is None:
        return None
    width = ins.get("width_bits") or SIZE_BITS.get(ins["op"][-1], 64)
    return _signed_value(value, width)


def _signed_value(value, width):
    limit = 1 << (width - 1)
    return value - (1 << width) if limit <= value < (1 << width) else value


def _zeroing(ins):
    """全宽自异或、自减或装入 0。写 8 或 16 位不能清掉原寄存器高位。"""
    operands = ins["operands"]
    if ins["gaps"] or len(operands) != 2 or ins["width_bits"] not in (32, 64):
        return False
    if "constant_result" in ins:
        return ins["constant_result"] == 0
    return zeroes_register(ins["op"], operands) or (_operation(ins) == "copy" and _immediate(ins, 0) == 0)


def _hash_immediate(ins):
    """与 IR 的 constant 保持同一表示。64 位计算只接受可符号扩展的 imm32。"""
    value = integer_immediate(ins["operands"][0], ins)
    if value is None:
        return None
    limit = 1 << (32 if ins["width_bits"] == 32 else 31)
    return value if -(1 << 31) <= value < limit else None


def _loaded_multiplier(ins, width):
    """寄存器常量取实际装载位型。拒绝部分写、截断和不能证明的定义。"""
    if (not ins or ins["gaps"] or _operation(ins) != "copy" or ins.get("extension")
            or ins["operands"][0]["kind"] != "immediate"):
        return None
    bits = ins["width_bits"]
    if bits not in (32, 64) or ins.get("write_width_bits", bits) != bits:
        return None
    value = _immediate(ins, 0)
    if value is None or not -(1 << (bits - 1)) <= value < (1 << (bits - 1)):
        return None
    value %= 1 << bits
    return value if value < 1 << width else None


def _hash_multiplier(flow, ins):
    """保留乘数原值用于站点校验，按有符号绝对值排除乘 1、乘 -1 等小常数。"""
    width = ins["width_bits"]
    # 立即数形态的乘数固定为首项。双寄存器形态的旧目的也可能是常量。
    operands = ins["operands"]
    if operands[0]["kind"] == "immediate":
        operands = operands[:1]
    for arg in operands:
        if arg["kind"] == "register":
            constants = {_loaded_multiplier(flow.code.get(d), width)
                         for d in flow.flow.defs(ins["id"], arg["register"])}
            value = constants.pop() if len(constants) == 1 else None
        elif arg["kind"] == "immediate":
            value = _hash_immediate(ins)
        else:
            continue
        if value is not None and value % 2:
            signed = value - (1 << width) if value >= 1 << (width - 1) else value
            if abs(signed) >= _LIMITS["hash_multiplier_min"]:
                return value
    return None


def _hash_sites(flow):
    """找出哈希计算点：累加器清零后的 CRC32，或乘以大奇数常量的 IMUL。"""
    sites = []
    for ident in flow.order:
        ins = flow.code[ident]
        operands = ins["operands"]
        if ins["gaps"]:
            continue
        if _operation(ins) == "crc32c":
            if len(operands) != 2 or operands[1].get("kind") != "register":
                continue
            # 累加器清零起始的 CRC 是纯哈希；从参数或上一次 CRC 带入的累加器可能是校验和。
            accumulator = operands[1]["register"]
            zero = [d for d in flow.defs(ident, accumulator) if _zeroing(flow.code[d])]
            init = "carried"
            if zero:
                init = "zero" if len(zero) == len(flow.flow.defs(ident, accumulator)) else "mixed"
            sites.append({"kind": "crc32c", "instruction": ident, "zero": zero[0] if init == "zero" else None,
                          "out": accumulator, "key_bits": ins["width_bits"], "init": init})
        elif (_operation(ins) == "mul" and ins["width_bits"] in (32, 64)
              and len(operands) in (2, 3) and operands[-1].get("kind") == "register"):
            constant = _hash_multiplier(flow, ins)
            if constant is not None:
                sites.append({"kind": "multiply", "instruction": ident, "zero": None, "out": operands[-1]["register"],
                              "key_bits": ins["width_bits"], "constant": constant, "init": "unknown"})
    return sites


def _address_key(flow, ident, address, traced=None):
    """保留寻址表达式与到达定义。沿已知哈希链查到的寄存器由该链标识，其他寄存器仍需核对定义。"""
    base, index = flow.unit(address.get("base")), flow.unit(address.get("index"))
    symbol = address.get("symbol") or {}
    return (base, index, address.get("scale") or 1, address.get("offset", symbol.get("offset", 0)),
            symbol.get("name"), symbol.get("pseudo"),
            flow.flow.defs(ident, base) if base != traced else None,
            flow.flow.defs(ident, index) if index != traced else None)


def _table_accesses(flow, site):
    """按实际用于变址的运算链与地址分组。另一路未用于查表的掩码不算证据。"""
    groups = defaultdict(list)
    pending = deque([(site["instruction"], site["out"], ())])
    while pending:
        definition, value, path = pending.popleft()
        for use in flow.uses(definition, value):
            ins = flow.code[use]
            if ins["gaps"] or use in path or use == site["instruction"]:
                continue
            for access in ins["memory"]:
                address = access["address"]
                if access["access"] == "prefetch" or not data_index(address):
                    continue
                key = _address_key(flow, use, address, traced=value)
                if value in key[:2]:
                    groups[path, key, access["width_bits"]].append((use, access))
            if len(path) + 1 >= _LIMITS["hash_index_hops"] or ins["memory"]:
                continue
            transform = _RULES["hash_index_ops"].get(_operation(ins))
            out = flow.single_register_write(use)
            if not transform or not out or ins["width_bits"] not in (32, 64):
                continue
            if transform != "copy" and (_immediate(ins, 0) is None or value != out):
                continue
            if transform == "mask" and _hash_immediate(ins) is None:
                continue
            pending.append((use, out, path + (use,)))
    return groups


def _position_hash_fact(flow, site, path, accesses):
    """相同寻址表达式在同一基本块内按实际指令顺序比较。跨块读写先后关系未知。"""
    ordered = sorted(accesses, key=lambda item: flow.position[item[0]])
    reads = [ident for ident, access in ordered if "read" in access["access"]]
    writes = [ident for ident, access in ordered if "write" in access["access"]]
    # 回边可能送入下一轮的读写对，另一路只写。仅汇总实际成对的块，逐块列出各自的次序。
    by_block = defaultdict(list)
    for ident, access in ordered:
        by_block[flow.block_of[ident]].append(access["access"])
    paired = {
        block: "read" if "read" in kinds[0] else "write"
        for block, kinds in by_block.items()
        if any("read" in kind for kind in kinds) and any("write" in kind for kind in kinds)
    }
    if reads and writes:
        orders = set(paired.values())
        first = orders.pop() if len(orders) == 1 else "unknown"
    else:
        first = "read" if reads else "write"
    ops = [(step, _RULES["hash_index_ops"][_operation(flow.code[step])]) for step in path]
    evidence = [site["zero"], site["instruction"], *path, *reads[:1], *writes[:1]]
    address = ordered[0][1]["address"]
    return {
        "operation": "hash-table-index",
        "anchor": site["instruction"],
        "hash": site["kind"],
        **({"multiplier": site["constant"]} if site["kind"] == "multiply" else {}),
        "key_bits": site["key_bits"],
        "accumulator_init": site["init"],
        "table_elem_bits": [ordered[0][1]["width_bits"]],
        "table_base": [address["base"]] if address.get("base") else [],
        "reads": len(reads),
        "writes": len(writes),
        "first_access": first,
        "overall_first_access": "unknown" if reads and writes and len(by_block) > 1 else first,
        "paired_blocks": paired,
        "masks": [_hash_immediate(flow.code[step]) for step, kind in ops if kind == "mask"],
        "shifts": [_immediate(flow.code[step], 0) for step, kind in ops if kind == "shift"],
        "index_steps": [{"instruction": flow.short(step), "kind": kind} for step, kind in ops],
        "accesses": [{"instruction": flow.short(ident), "access": access["access"],
                      "address": access["address"]} for ident, access in ordered],
        "evidence": [flow.short(ident) for ident in dict.fromkeys(evidence) if ident][:MAX_SITES],
    }


def _frame_slot(frame, group, address):
    """按偏移判断某次 FP 相对访存落在哪个参数或返回值槽位。只看宿主给出的偏移，不看汇编里的名字。"""
    symbol = address.get("symbol") or {}
    if not frame or symbol.get("pseudo") != "FP" or not simple_address(address):
        return None
    offset = address_offset(address)
    for slot in frame.get(group) or []:
        if slot["offset"] <= offset < slot["offset"] + slot["size"]:
            return slot
    return None


def _fixed_fp_access(frame, ins, access):
    """只用完整声明和直接定宽访存核对 FP 边界，取址与掩码访存不参与。"""
    address = access["address"]
    bits = access["width_bits"]
    return ((address.get("symbol") or {}).get("pseudo") == "FP"
            and frame and frame.get("complete") is True
            and simple_address(address) and not address.get("base")
            and access["access"] in ("read", "write", "read-write") and _operation(ins) != "address"
            and not access.keys() & {"mask", "lanes", "count_register"} and bits > 0 and bits % 8 == 0)


def _slot_bounds(slot, fp_offset, width_bits):
    """计算 FP 偏移处 width_bits 访存在槽内的 (起始字节, 槽内字节数, 越界字节数)。"""
    start = fp_offset - slot["offset"]
    width = width_bits // 8
    return start, max(0, min(width, slot["size"] - start)), max(0, start + width - slot["size"])


def _resolved_result_slot(flow, frame, ident, address):
    """识别直接或经无索引 GPR 地址链（如 LEAQ ret+off(FP), reg）到达的结果槽。

    多路径合流时仅当全部可达定义收敛到完全相同的 (槽位, FP 偏移) 才返回；
    越界、带动态变址、部分写或混入非返回槽时一律返回 None。
    """
    slot = _frame_slot(frame, "results", address)
    if slot is not None:
        return slot, address_offset(address)
    if (flow.arch != "amd64" or not frame or not frame.get("complete", True)
            or not simple_address(address) or address.get("symbol") or address.get("index")):
        return None
    base = address.get("base")
    if base not in GPRS or base == "SP":
        return None
    results = frame.get("results") or []
    if not results:
        return None
    limit = _LIMITS["address_hops"]
    entry = flow.function["id"]
    # 双分支可共享地址前缀。只有当前路径上的重复节点是回边；已核实的节点
    # 可以复用，但两条路径沿该寄存器累计的位移必须相同。
    work = [((ident, base), address.get("offset", 0), False)]
    active, checked = set(), {}
    origins = set()
    slots_by_name = {}
    while work:
        key, rel, leaving = work.pop()
        if leaving:
            active.remove(key)
            checked[key] = rel
            continue
        if key in checked:
            if checked[key] != rel:
                return None
            continue
        if key in active or len(active) + len(checked) >= limit:
            return None
        active.add(key)
        work.append((key, rel, True))
        site, reg = key
        defs = flow.flow.defs(site, reg)
        if not defs or len(defs) > limit:
            return None
        for defn in defs:
            if defn == entry or defn not in flow.code:
                return None
            ins = flow.code[defn]
            if (ins["gaps"] or ins.get("write_width_bits") != 64
                    or not ins["operands"] or reg not in ins["writes"]):
                return None
            op, src = _operation(ins), ins["operands"][0]
            if op == "address" and simple_address(src, allow_immediate=True):
                sym = src.get("symbol") or {}
                if sym.get("pseudo") == "FP" and not src.get("base"):
                    fp_off = address_offset(src) + rel
                    matched = next(
                        (item for item in results if item["offset"] <= fp_off < item["offset"] + item["size"]),
                        None,
                    )
                    if matched is None:
                        return None
                    origins.add((matched["name"], fp_off))
                    slots_by_name[matched["name"]] = matched
                elif not sym and src.get("base") in GPRS and src.get("base") != "SP":
                    work.append(((defn, src["base"]), rel + src.get("offset", 0), False))
                else:
                    return None
            elif (op == "copy" and ins["width_bits"] == 64 and src.get("kind") == "register"
                  and src.get("register") in GPRS and src["register"] != "SP" and not _reads_destination(ins)):
                work.append(((defn, src["register"]), rel, False))
            elif op in ("add", "sub") and src.get("kind") == "immediate" and _reads_destination(ins):
                delta = _immediate(ins, 0)
                if delta is None:
                    return None
                work.append(((defn, reg), rel + (delta if op == "add" else -delta), False))
            else:
                return None
    if len(origins) != 1:
        return None
    name, fp_off = next(iter(origins))
    return slots_by_name[name], fp_off


_MASK64 = (1 << 64) - 1


def _proven_nonzero_known_bits(block_ops, op_idx, op):
    """在单块前向轨迹上追踪每路通用寄存器的确定 0/1 位，核验 BSF/BSR 输入是否必含置位比特。"""
    args = op.get("operands") or ()
    src = args[0] if args else {}
    if src.get("kind") != "register" or uses_high_byte(op):
        return False
    src_reg = unit(src.get("register"))
    src_width = op.get("width")
    if src_reg not in GPRS or src_width not in (16, 32, 64):
        return False
    known = {reg: (0, 0) for reg in GPRS}
    for item in block_ops[:op_idx]:
        if item.get("gaps") or item.get("traps") or item["kind"] == "call" or unknown_memory(item) or unknown_clobber(item):
            if unknown_memory(item) or unknown_clobber(item) or item["kind"] == "call":
                known = {reg: (0, 0) for reg in GPRS}
            else:
                for reg in item.get("writes") or ():
                    if reg in known:
                        known[reg] = (0, 0)
            continue
        written_gprs = [reg for reg in item.get("writes") or () if reg in GPRS]
        if not written_gprs:
            continue
        w = item.get("write_width") or 0
        if len(written_gprs) != 1 or uses_high_byte(item) or w not in (8, 16, 32, 64):
            for reg in written_gprs:
                known[reg] = (0, 0)
            continue
        dst = written_gprs[0]
        oo, oz = known[dst]
        m = (1 << w) - 1
        kind = item["kind"]
        operands = item.get("operands") or ()

        def _update(new_o, new_z):
            if w >= 32:
                return new_o & m, (new_z & m) | (_MASK64 ^ m)
            return (oo & ~m) | (new_o & m), (oz & ~m) | (new_z & m)

        if type(item.get("constant_result")) is int:
            c = item["constant_result"] & m
            known[dst] = _update(c, ~c)
        elif kind == "extract-mask":
            lanes = (item.get("lane_effect") or {}).get("lanes")
            if w in (32, 64) and type(lanes) is int and 1 <= lanes <= 64:
                known[dst] = (0, _MASK64 & ~((1 << lanes) - 1))
            else:
                known[dst] = (0, 0)
        elif kind == "copy" and len(operands) == 2:
            arg0 = operands[0]
            if arg0.get("kind") == "immediate" and type(item.get("constant")) is int:
                c = item["constant"] & m
                known[dst] = _update(c, ~c)
            elif arg0.get("kind") == "register" and arg0.get("register"):
                sreg = unit(arg0["register"])
                if sreg in known and (item.get("width") == w or (item.get("extension") == "zero" and item.get("width") in (8, 16, 32))):
                    so, sz = known[sreg]
                    if item.get("extension") == "zero":
                        sm = (1 << item["width"]) - 1
                        lo_o, lo_z = so & sm, (sz & sm) | (_MASK64 ^ sm)
                        known[dst] = (lo_o, lo_z) if w >= 32 else ((oo & ~m) | lo_o, (oz & ~m) | (lo_z & m))
                    else:
                        known[dst] = _update(so, sz)
                else:
                    known[dst] = (0, 0)
            else:
                known[dst] = (0, 0)
        elif kind == "bts" and w in (16, 32, 64) and len(operands) == 2 and operands[0].get("kind") == "immediate":
            bit = item.get("constant")
            if type(bit) is int and 0 <= bit < w:
                mask = 1 << bit
                known[dst] = _update(oo | mask, oz & ~mask)
            else:
                known[dst] = (0, 0)
        elif kind == "or" and len(operands) == 2:
            arg0 = operands[0]
            if arg0.get("kind") == "immediate" and type(item.get("constant")) is int:
                c = item["constant"] & m
                known[dst] = _update(oo | c, oz & ~c)
            elif arg0.get("kind") == "register" and item.get("width") == w and unit(arg0.get("register")) in known:
                so, sz = known[unit(arg0["register"])]
                known[dst] = _update(oo | so, oz & sz)
            else:
                known[dst] = (0, 0)
        elif kind == "and" and len(operands) == 2 and operands[0].get("kind") == "immediate" and type(item.get("constant")) is int:
            c = item["constant"] & m
            known[dst] = _update(oo & c, oz | ~c)
        elif kind == "not" and len(operands) == 1:
            known[dst] = _update(oz, oo)
        elif kind in ("shl", "shr") and w in (32, 64) and len(operands) == 2 and operands[0].get("kind") == "immediate":
            s = item.get("constant")
            if type(s) is int and 0 <= s < w:
                if kind == "shl":
                    known[dst] = _update((oo & m) << s, ((oz & m) << s) | ((1 << s) - 1))
                else:
                    known[dst] = _update((oo & m) >> s, ((oz & m) >> s) | (m ^ (m >> s) if s else 0))
            else:
                known[dst] = (0, 0)
        else:
            known[dst] = (0, 0)
    return bool(known[src_reg][0] & ((1 << src_width) - 1))


def _proven_cmoveq_overwrite(block_ops, op_idx, zf_val, dest_reg, dest_val):
    """核验同块内 BSF/BSR 后是否紧随在 ZF==1 时整写覆盖目的寄存器的 CMOV* 条件传送。"""
    for item in block_ops[op_idx + 1:]:
        if item.get("gaps") or item.get("traps") or item["kind"] == "call":
            return False
        opcode = item.get("opcode", "")
        operands = item.get("operands") or ()
        if (item["kind"] == "select" and opcode.startswith("CMOV") and len(opcode) > 5
                and opcode[4] in ("L", "Q") and item.get("write_width", 0) >= 32
                and len(operands) == 2 and operands[1].get("kind") == "register"
                and unit(operands[1].get("register")) == dest_reg and not uses_high_byte(item)
                and not item.get("undefined_flag_inputs")):
            code = opcode[5:]
            _, flags = CONDITIONS.get(code, (None, ()))
            src0 = operands[0]
            src_reads_dest = (
                (src0.get("kind") == "register" and (
                    unit(src0.get("register")) == dest_reg
                    or dest_val in item["reads"].get(unit(src0.get("register")), ())
                ))
                or (src0.get("kind") == "memory" and any(
                    dest_val in item["reads"].get(unit(src0.get(k)), ()) for k in ("base", "index") if src0.get(k)
                ))
            )
            if (flags == ("ZF",) and condition_holds(code, {"ZF": 1}) is True
                    and condition_holds(code, {"ZF": 0}) is False
                    and item["reads"].get("ZF") == [zf_val] and not src_reads_dest):
                return True
        if ("ZF" in item["writes"] or dest_reg in item["writes"]
                or any(dest_val in vals for vals in item["reads"].values())):
            return False
    return False


def proven_nonzero_source(fn, ops, op):
    """核验 BSF/BSR 输入非零，或目的寄存器在 ZF==1 时不可观察/被同块无条件覆盖。"""
    if (op.get("gaps") or op.get("kind") not in ("bsf", "bsr")
            or op.get("width") not in (16, 32, 64) or not op.get("operands")
            or fn.get("possible_interior_entry")):
        return False
    blocks = defaultdict(list)
    for item in ops:
        blocks[item["block"]].append(item)
    outgoing = defaultdict(list)
    for edge in fn.get("edges") or ():
        src = edge["from"]
        if src in blocks:
            if edge.get("unresolved_reason") or edge["kind"] == "unresolved":
                return False
            outgoing[src].append(edge)
    block = op["block"]
    block_ops = blocks[block]
    op_idx = next((i for i, item in enumerate(block_ops) if item["id"] == op["id"]), -1)
    if op_idx < 0:
        return False
    if _proven_nonzero_known_bits(block_ops, op_idx, op):
        return True

    # 后置保护：ZF 未改写且紧跟仅读本指令 ZF 的分支或 CMOV 覆盖，目的值在 ZF==1 时不可见。
    zf_val = op["writes"].get("ZF")
    dest_regs = [name for name in op["writes"] if name not in FLAGS and name != "SP"]
    if not zf_val or len(dest_regs) != 1 or dest_regs[0] not in GPRS or len(op["operands"]) < 2:
        return False
    dest_reg = dest_regs[0]
    dest_val = op["writes"][dest_reg]
    if any(dest_val in vals for item in block_ops[:op_idx] for vals in item["reads"].values()):
        return False
    if _proven_cmoveq_overwrite(block_ops, op_idx, zf_val, dest_reg, dest_val):
        return True
    if len(block_ops) < op_idx + 2:
        return False
    branch = block_ops[-1]
    for item in block_ops[op_idx + 1:-1]:
        if (item.get("gaps") or item.get("traps") or item["kind"] == "call"
                or "ZF" in item["writes"] or dest_reg in item["writes"]
                or any(dest_val in vals for vals in item["reads"].values())):
            return False
    if branch["kind"] != "branch" or branch.get("gaps") or branch.get("undefined_flag_inputs"):
        return False
    code = branch["opcode"][1:]
    _, flags = CONDITIONS.get(code, (None, ()))
    if flags != ("ZF",) or branch["reads"].get("ZF") != [zf_val]:
        return False
    hold_zero = condition_holds(code, {"ZF": 1})
    hold_nonzero = condition_holds(code, {"ZF": 0})
    if hold_zero is None or hold_nonzero is None or hold_zero == hold_nonzero:
        return False
    edges = outgoing[block]
    taken = [e.get("to") for e in edges if e["kind"] == "taken"]
    fall = [e.get("to") for e in edges if e["kind"] == "fallthrough"]
    if len(edges) != 2 or len(taken) != 1 or len(fall) != 1:
        return False
    zero_target = taken[0] if hold_zero else fall[0]
    nonzero_target = fall[0] if hold_zero else taken[0]
    if zero_target not in blocks or nonzero_target not in blocks or zero_target == nonzero_target:
        return False

    pending, visited = [zero_target], {zero_target}
    while pending:
        cur = pending.pop()
        killed = False
        for item in blocks[cur]:
            # 回边可能把旧值折叠为合流值。重入扫描块时按寄存器核对，直至覆盖或再次扫描。
            if cur == block:
                if dest_reg in item["reads"]:
                    return False
                if item["id"] == op["id"]:
                    killed = True
                    break
            if (item.get("gaps") or item.get("traps") or item["kind"] == "call"
                    or any(dest_val in vals for vals in item["reads"].values())):
                return False
            if dest_reg in item["writes"]:
                # x86-64 32/64 位通用寄存器写覆盖全部 64 位；8/16 位写保留高位，不视为杀死旧值。
                if item.get("write_width", 0) >= 32:
                    killed = True
                    break
        if killed:
            continue
        for edge in outgoing[cur]:
            if edge["kind"] == "return":
                continue
            nxt = edge.get("to")
            if not nxt or nxt not in blocks:
                return False
            if nxt not in visited:
                visited.add(nxt)
                pending.append(nxt)
    return True


def _result_stores(flow, frame):
    """列出写 ABI 结果槽的指令：`(指令, 槽位名, 槽位, 写入位宽)`。栈帧未知时返回空表。"""
    if not frame or not frame.get("complete", True):
        return []
    stores = []
    for ident in flow.order:
        for access in flow.code[ident]["memory"]:
            slot = _frame_slot(frame, "results", access["address"])
            if slot and "write" in access["access"]:
                stores.append((ident, slot["name"], slot, access["width_bits"]))
    return stores


def _seed_convention(flow, site):
    """校验和更新在入口处对种子做了什么：取反、原样带入，或无法判定。"""
    kinds = set()
    for definition in flow.defs(site["instruction"], site["out"]):
        ins = flow.code[definition]
        if _operation(ins) == "crc32c":
            continue  # 上一次迭代带进来的中间值
        if _operation(ins) == "not" or _zeroing(ins):
            kinds.add("inverted")
        elif (_operation(ins) == "copy" and ins["memory"]) or _immediate(ins, 0) is not None:
            kinds.add("raw")
        else:
            kinds.add("unknown")
    return kinds.pop() if len(kinds) == 1 else ("unknown" if not kinds else "mixed")


def _reaches_site(flow, store, site):
    """结果槽存储读取的值是否由该 CRC 站点直接给出，或经一次按位取反后给出：返回 `(是否, 是否取反)`。"""
    inverted = False
    for register in flow.code[store]["reads"]:
        if not flow.is_register(register):
            continue
        for definition in flow.defs(store, register):
            if definition == site["instruction"]:
                return True, False
            if _operation(flow.code[definition]) == "not" and site["instruction"] in flow.defs(definition, register):
                inverted = True
    return inverted, inverted


def _checksum_fact(flow, site, frame):
    """校验累加事实：种子与结果两端的取反约定，以及累加值是否写回结果槽。"""
    stores = _result_stores(flow, frame)
    reached = [_reaches_site(flow, store, site) for store, _, _, _ in stores]
    finals = {("inverted" if inverted else "raw") for hit, inverted in reached if hit}
    return {
        "operation": "crc32c-update",
        "anchor": site["instruction"],
        "hash": "crc32c",
        "bytes_per_step": [site["key_bits"] // 8],
        "seed": _seed_convention(flow, site),
        "final": finals.pop() if len(finals) == 1 else ("unknown" if not finals else "mixed"),
        "returned": any(hit for hit, _ in reached),
        "evidence": [flow.short(ident) for ident in dict.fromkeys(
            [site["instruction"]] + [store for (store, _, _, _), (hit, _) in zip(stores, reached) if hit]
        )][:MAX_SITES],
    }


def _hash_facts(flow, frame=None):
    """产出位置哈希事实（哈希结果被当作表索引消费）与校验累加事实（CRC 结果被带入并返回）。"""
    facts = []
    for site in _hash_sites(flow):
        groups = _table_accesses(flow, site)
        if groups:
            facts.extend(_position_hash_fact(flow, site, path, accesses)
                         for (path, _, _), accesses in groups.items())
        elif site["kind"] == "crc32c" and site["init"] == "carried":
            # 累加器从参数或上一次 CRC 带入且不作表索引：校验和累加。
            facts.append(_checksum_fact(flow, site, frame))
    return facts


def _two_streams(flow, ident):
    """判断比较或异或指令的两个来源是否取自两条不同的数据流（基址或变址不同）。

    从栈帧参数槽直接读入的操作数是标量参数（如查找目标），不算数据流。
    """
    streams = set()
    for operand in flow.code[ident]["operands"]:
        if operand.get("kind") == "memory":
            address = effective_address(operand) if flow.arch == "amd64" else operand
            streams.add((flow.unit(address.get("base")), flow.unit(address.get("index"))))
        elif operand.get("kind") == "register":
            # 操作数可能通过搬移或移位来自更早的装载。
            for definition, _, _ in backward(flow, ident, flow.unit(operand["register"]), _LIMITS["comparison_hops"]):
                for access in flow.code[definition]["memory"]:
                    address = access["address"]
                    if access["access"] == "read" and (address.get("symbol") or {}).get("pseudo") != "FP":
                        streams.add((address.get("base"), address.get("index")))
    return len(streams) >= 2


def _stream_loads(flow, ident):
    """按比较回溯深度查找寄存器的内存读取证据。"""
    loads = []
    for operand in flow.code[ident]["operands"]:
        if operand.get("kind") == "register":
            loads += [definition for definition, _, _ in backward(flow, ident, flow.unit(operand["register"]), _LIMITS["comparison_hops"])
                      if any(access["access"] == "read" for access in flow.code[definition]["memory"])]
    return loads


def _equal_lane_width(ins):
    """packed-compare 还包括有序比较，只有显式声明相等谓词的未掩码全宽比较才是相等证据。"""
    evidence = packed_compare(ins.get("operation"), ins.get("width_bits"), ins.get("operands"),
                              ins.get("gaps"), ins.get("lane_effect"))
    return evidence[0] if evidence and evidence[1] == "equal" else None


def _compares_to_zero(flow, ident):
    """比较的一方在全部路径上是足宽的零向量时，位扫描定位的是分类命中。"""
    ins = flow.code[ident]
    for index in (ins.get("lane_effect") or {}).get("inputs", ()):
        register = ins["operands"][index].get("register")
        if not register:
            continue
        # 不能过滤入口值，也不能把写 X 的结果当作整个 Y 的值。
        definitions = flow.flow.defs(ident, flow.unit(register))
        if definitions and all(
            d in flow.code and not flow.code[d]["gaps"] and flow.code[d].get("constant_result") == 0
            and flow.code[d].get("write_width_bits", 0) >= ins["width_bits"] for d in definitions
        ):
            return True
    return False


def _equality_source(flow, ident, register):
    """反向查找位扫描源寄存器的相等判断来源：向量相等比较，或两条数据流的异或。"""
    for definition, _, path in backward(flow, ident, register, 5):
        ins = flow.code[definition]
        if bits := _equal_lane_width(ins):
            if _compares_to_zero(flow, definition):
                return None
            return {"kind": "vector", "bits": bits, "instruction": definition, "path": path}
        # 与立即数异或是掩码取反，不是两条数据流的比较；只有两个操作数都是寄存器或内存的异或才算。
        if (
            _operation(ins) == "xor" and len(ins["operands"]) == 2
            and all(operand.get("kind") in ("register", "memory") for operand in ins["operands"])
            and _two_streams(flow, definition)
        ):
            return {"kind": "xor", "bits": ins["width_bits"], "instruction": definition, "path": path}
    return None


def _scan_resolution(flow, ident, out, equality):
    """首次差异位置以什么为单位计数。

    向量相等比较每个 lane 一位，位置就是 lane 下标；按字异或后位扫描得到的是位下标，
    若随后右移 3 位换成字节下标，位置以字节计，否则保持操作数宽度。
    """
    if equality["kind"] != "xor" or not out:
        return equality["bits"]
    for use, value, _ in forward(flow, ident, out, 2):
        consumer = flow.code[use]
        if value == out and _operation(consumer) in ("shr", "sar") and _immediate(consumer, 0) == 3:
            return 8
    return equality["bits"]


def _first_difference_facts(flow):
    """产出首次差异事实：相等比较结果经位扫描得到首个不同位置，并累加到长度。"""
    facts = []
    for ident in flow.order:
        ins = flow.code[ident]
        if _operation(ins) not in _OPS["bit_scan"] or len(ins["operands"]) != 2:
            continue
        source = ins["operands"][0].get("register") or ins["operands"][1].get("register")
        if not source:
            continue
        equality = _equality_source(flow, ident, source)
        if not equality:
            continue
        out = flow.single_register_write(ident)
        accumulate, result_use = [], "other"
        for use, _, _ in forward(flow, ident, out, 3) if out else ():
            consumer = flow.code[use]
            if _operation(consumer) in _OPS["position_update"] and len(consumer["operands"]) == 2:
                accumulate.append(use)
                result_use = "accumulate"
                break
        evidence = equality["path"] + [equality["instruction"], ident] + accumulate[:1]
        facts.append({
            "operation": "first-difference",
            "anchor": ident,
            "element_bits": _scan_resolution(flow, ident, out, equality),
            "scan_bits": ins["width_bits"],
            "compare": equality["kind"],
            "result_use": result_use,
            "bound": "unknown",
            "evidence": [flow.short(item) for item in dict.fromkeys(evidence)],
        })
    return facts


def _compare_equal_facts(flow):
    """产出相等比较事实：向量相等比较，或标量比较的两个操作数来自两条不同的数据流。"""
    facts = []
    for ident in flow.order:
        ins = flow.code[ident]
        if bits := _equal_lane_width(ins):
            if _compares_to_zero(flow, ident):
                continue
            kind = "vector"
        elif (
            # TEST 的按位与为零不等于两操作数相等。保留其指令事实，不能认领双流比较。
            _operation(ins) == "compare" and len(ins["operands"]) == 2
            and all(operand.get("kind") in ("register", "memory") for operand in ins["operands"])
        ):
            # 与立即数比较（如掩码对全 1）不是两条数据流的比较。
            kind, bits = "scalar", ins["width_bits"]
        else:
            continue
        if not _two_streams(flow, ident):
            continue
        facts.append({
            "operation": "compare-equal", "anchor": ident, "compare": kind, "element_bits": bits,
            "evidence": [flow.short(item) for item in dict.fromkeys(_stream_loads(flow, ident) + [ident])][:MAX_SITES],
        })
    return facts


def _combine(ins):
    """返回"寄存器与自身做运算"的合并方式（add、sub、xor、or、and、mul）与位宽；不是这类运算返回 None。"""
    op = _operation(ins)
    combine = _RULES["combine"].get(op)
    if not combine:
        return None, None
    if ins.get("lane_effect"):
        return combine, ins["lane_effect"]["lane_bits"]
    if op.startswith("packed-"):
        return combine, SIZE_BITS.get(ins["op"][-1])
    return combine, ins["width_bits"]


def _fold_paths(flow, loop):
    """将唯一分支拆成初始化、入口条件、每轮必经体与退出路径。未覆盖的块或其他出口使证明失效。"""
    edges = defaultdict(list)
    for edge in flow.function["edges"]:
        if edge["from"] in flow.reachable:
            if edge.get("unresolved_reason"):
                return
            edges[edge["from"]].append((edge["kind"], edge.get("to")))
    header = loop["header"]
    test = flow.blocks[header]["instructions"]
    if len(test) != 2 or len(edges[header]) != 2:
        return
    compare, branch = test
    guard = _RULES["ascending_index_guards"].get(branch["op"])
    if (not guard or _operation(compare) != "compare" or compare["width_bits"] != 64
            or _operation(branch) != "branch" or set(dict(edges[header])) != {"taken", "fallthrough"}):
        return
    seen = {header}

    def straight(start, stop):
        steps = []
        while start != stop:
            if start in seen or start not in flow.reachable or len(edges[start]) != 1:
                return
            seen.add(start)
            instructions = flow.blocks[start]["instructions"]
            transfer, start = edges[start][0]
            if transfer == "jump" and _operation(instructions[-1]) == "jump":
                instructions = instructions[:-1]
            elif transfer == "return" and _operation(instructions[-1]) == "return":
                return steps + instructions[:-1] if stop is None and not start else None
            elif transfer != "next":
                return
            steps.extend(instructions)
        return steps if stop is not None else None

    targets = dict(edges[header])
    body = straight(targets.pop(guard[0]), header)
    if not body or seen != set(loop["blocks"]):
        return
    init = straight(flow.function["entry"], header)
    finish = straight(next(iter(targets.values())), None)
    if init and finish and seen == flow.reachable:
        return init, compare, guard[1], body, finish


def _slice_fold(flow, frame, loop, fact):
    """证明从零开始的整数折叠，按元素宽度依次读完一个切片，原样返回累加器。"""
    if (not frame or not frame.get("complete") or len(frame.get("params", ())) != 1
            or len(frame.get("results", ())) != 1 or any(i["gaps"] for i in flow.code.values())):
        return {}
    paths = _fold_paths(flow, loop)
    if not paths:
        return {}
    init, compare, position, body, finish = paths
    source, result = frame["params"][0], frame["results"][0]
    bits, acc = fact["element_bits"], fact["register"]
    if bits != result["size"] * 8 or len(finish) != 1 or any("SP" in i["writes"] for i in (*init, *body)):
        return {}
    store = finish[0]
    addr = store["operands"][-1] if store["operands"] else {}
    if (_operation(store) != "copy" or store["width_bits"] != bits or store.get("extension")
            or store["operands"][0].get("register") != acc or not simple_address(addr) or addr.get("base")
            or _frame_slot(frame, "results", addr) != result or address_offset(addr) != result["offset"]):
        return {}
    slots = {}
    for ins in init:
        reg = flow.single_register_write(ins["id"])
        if not reg or reg in slots:
            return {}
        if _zeroing(ins):
            slots[reg] = "zero"
        elif (_operation(ins) == "copy" and ins["width_bits"] == 64 and not ins.get("extension")
              and _frame_slot(frame, "params", ins["operands"][0]) == source):
            slots[reg] = _param_kind(source, ins["operands"][0])
            if slots[reg] not in {"slice-data", "length"}:
                return {}
        else:
            return {}
    index = compare["operands"][position].get("register")
    limit = compare["operands"][1 - position].get("register")
    if (slots.get(index) != "zero" or slots.get(acc) != "zero" or acc == index
            or slots.get(limit) != "length"):
        return {}

    fold = flow.code[fact["anchor"]]
    if (_operation(fold) != fact["combine"] or fold["width_bits"] != bits
            or fold.get("roles") != ["read", "read-write"] or len(body) not in (2, 3)):
        return {}
    load = body[0]
    address = load["operands"][0] if load["operands"] else {}
    if (address.get("kind") != "memory" or address.get("symbol") or address.get("shift") or address_offset(address)
            or slots.get(address.get("base")) != "slice-data" or address.get("index") != index
            or set(slots) != {address["base"], index, limit, acc}
            or address.get("scale", 0) * 8 != bits or load["width_bits"] != bits):
        return {}
    if load is not fold:
        temp = flow.single_register_write(load["id"])
        if (_operation(load) != "copy" or load.get("extension") or not temp or temp in slots
                or fold["operands"][0].get("register") != temp):
            return {}
    steps = [ins for ins in body if ins is not load and ins is not fold]
    if len(steps) != 1 or fold not in body:
        return {}
    step = steps[0]
    if step["width_bits"] != 64 or flow.single_register_write(step["id"]) != index or not (
            _operation(step) == "inc" or _operation(step) == "add" and _immediate(step, 0) == 1):
        return {}
    return {"iteration_domain": "entire-slice", "initial_value": 0, "result_flow": "direct",
            "fold_evidence": [flow.short(ident) for ident in flow.order]}


def _accumulate_facts(flow, frame, loops):
    """产出循环携带的累加事实：寄存器与自身做加减、异或或按位运算，并记录它是否流到 ABI 结果槽。"""
    facts = []
    stores = [store for store, _, _, _ in _result_stores(flow, frame)]
    for loop in loops:
        for ident in loop["instructions"]:
            if ident not in flow.position:
                continue
            ins = flow.code[ident]
            out = flow.single_register_write(ident)
            combine, bits = _combine(ins)
            # 累加的判据：读到的寄存器可能来自本指令上一轮的写入（沿回边到达）。
            # 每轮重新初始化的掩码、递增递减的下标计数器都不满足。
            if not combine or len(ins["operands"]) != 2 or out not in ins["reads"] or ident not in flow.defs(ident, out):
                continue
            returned = any(use in stores for use, _, _ in forward(flow, ident, out, 6))
            facts.append({
                "operation": "accumulate", "anchor": ident, "combine": combine, "element_bits": bits,
                "register": out, "returned": returned,
                "evidence": [flow.short(item) for item in dict.fromkeys([ident] + [store for store in stores if returned])][:4],
            })
    returned = [fact for fact in facts if fact["returned"]]
    if len(loops) == 1 and len(returned) == 1:
        returned[0].update(_slice_fold(flow, frame, loops[0], returned[0]))
    return facts


def _shift_count_is_register(ins):
    operands = ins["operands"]
    return bool(operands) and operands[0].get("kind") == "register"


def register_of(operand):
    """返回操作数的寄存器名，非寄存器操作数返回 None。"""
    return operand.get("register") if operand.get("kind") == "register" else None


def _is_shift_data(ins, register):
    """判断寄存器是否为可变左移的数据操作数。

    Go 汇编里移位位数在前：两操作数形式的数据是目标寄存器，三操作数形式的数据是中间操作数。
    """
    operands = ins["operands"]
    return len(operands) in (2, 3) and register == unit(register_of(operands[1]))


def _code_pack_facts(flow):
    """产出查表拼位事实：按索引取表项，右移拆出码长，数据左移后按位累加并写回。

    位序与入口残余位无法从指令确定，记为未知，交由计划补证。
    """
    facts = []
    for ident in _indexed_loads(flow):
        ins = flow.code[ident]
        value = _loaded_register(flow, ident)
        if not value:
            continue
        reached = {}
        for use, carried, path in forward(flow, ident, value, 8):
            if use not in reached or len(path) < len(reached[use][0]):
                reached[use] = (path, carried)
        shifts = [
            use for use, (_, carried) in reached.items()
            if _operation(flow.code[use]) in _OPS["left_shift"]
            and _shift_count_is_register(flow.code[use]) and _is_shift_data(flow.code[use], carried)
        ]
        extracts = [use for use in reached if _operation(flow.code[use]) in _OPS["right_shift"]
                    and _immediate(flow.code[use], 0) is not None and not flow.code[use]["op"].endswith("DQ")]
        if not shifts or not extracts:
            continue
        evidence, stored = [ident], None
        for shift in shifts[:2]:
            evidence.append(shift)
            out = flow.single_register_write(shift)
            for use, _, _ in forward(flow, shift, out, 3) if out else ():
                consumer = flow.code[use]
                if _operation(consumer) in _OPS["pack_combine"] and len(consumer["operands"]) >= 2:
                    evidence.append(use)
                    accumulator = flow.single_register_write(use)
                    for target, _, _ in forward(flow, use, accumulator, 6) if accumulator else ():
                        if any("write" in access["access"] for access in flow.code[target]["memory"]):
                            stored = target
                            evidence.append(target)
                            break
                    break
        widths = sorted({
            access["width_bits"] for access in ins["memory"]
            if access["access"] == "read" and access["address"].get("index")
        })
        facts.append({
            "operation": "table-code-encode",
            "anchor": ident,
            "table_elem_bits": widths or [ins.get("width_bits")],
            "length_shifts": sorted({
                _immediate(flow.code[item], 0) for item in extracts if _immediate(flow.code[item], 0) is not None
            }),
            "write_back": "store" if stored else "not-found",
            "bit_order": "unknown",
            "residual_bits": "unknown",
            "evidence": [flow.short(item) for item in dict.fromkeys(evidence)][:MAX_SITES],
        })
    return facts


def _param_kind(slot, address):
    """按 Go 类型与槽内偏移区分参数的种类：指针、切片 data、切片长度、容量或普通整数。"""
    kind = str(slot.get("type") or "")
    offset = address_offset(address) - slot["offset"]
    if not simple_address(address) or address.get("base"):
        return "unknown"
    if kind.startswith("*") or kind == "unsafe.Pointer":
        return "pointer" if offset == 0 and slot["size"] == 8 else "unknown"
    if kind.startswith("[]") and slot["size"] == 24:
        return {0: "slice-data", 8: "length", 16: "capacity"}.get(offset, "slice-header")
    return "integer"


_POINTER_KINDS = {"pointer", "slice-data"}


def _byte_transfer_facts(flow, frame):
    """单块内逐字节追踪从参数读取到写回的映射。只有读完再写且完整使用所有定义才形成站点。"""
    fn = flow.function
    if (len(flow.blocks) != 1 or not flow.order or not frame or not frame.get("complete")
            or frame.get("results") or len(frame.get("params", [])) != 2
            or not plain_entry(fn) or frame_bytes(fn) != 0
            or not matches_arg_size(fn, frame_extent(frame))):
        return []
    tail = flow.code[flow.order[-1]]
    if (_operation(tail) != "return" or tail.get("operands") or tail.get("gaps")
            or flow.successors(fn["entry"]) != [("", "return")]):
        return []
    pointers, words, output = {}, {}, {}
    consumed, inputs = set(), set()
    source = target = None
    for ident in flow.order[:-1]:
        op = flow.code[ident]
        kind, width = _operation(op), op.get("width_bits")
        if (op.get("gaps") or kind not in ("copy", "bswap") or width not in (32, 64)
                or op.get("write_width_bits") != width or "SP" in op["writes"]):
            return []
        size = width // 8
        accesses = op["memory"]
        if kind == "bswap":
            reg = flow.single_register_write(ident)
            defs = flow.defs(ident, reg) if reg in GPRS else []
            if accesses or len(defs) != 1 or len(words.get(defs[0], ())) != size:
                return []
            words[ident] = words[defs[0]][::-1]
            consumed.add(defs[0])
            continue
        if len(accesses) != 1 or len(op["operands"]) != 2 or accesses[0].get("width_bits") != width:
            return []
        access = accesses[0]
        addr = access["address"]
        offset = address_offset(addr)
        if not simple_address(addr) or offset < 0:
            return []
        read = access["access"] == "read"
        reg = flow.single_register_write(ident) if read else op["operands"][0].get("register")
        if reg not in GPRS or reg == "SP" or access.get("operand") != (0 if read else 1):
            return []
        slot = _frame_slot(frame, "params", addr)
        if slot:
            if not read or output or width != 64 or _param_kind(slot, addr) not in _POINTER_KINDS:
                return []
            pointers[ident] = offset
            continue
        if addr.get("symbol") or addr.get("base") not in GPRS:
            return []
        bases = flow.defs(ident, addr["base"])
        if len(bases) != 1 or bases[0] not in pointers:
            return []
        consumed.add(bases[0])
        slot = pointers[bases[0]]
        span = range(offset, offset + size)
        if read:
            if output or (source is not None and slot != source) or inputs.intersection(span):
                return []
            source = slot
            words[ident] = tuple(span)
            inputs.update(span)
        elif access["access"] == "write":
            defs = flow.defs(ident, reg)
            if (len(defs) != 1 or len(words.get(defs[0], ())) != size or output.keys() & set(span)
                    or (target is not None and target != slot)):
                return []
            target = slot
            consumed.add(defs[0])
            output.update(zip(span, words[defs[0]]))
        else:
            return []
    count = len(output)
    if (not count or source == target or consumed != pointers.keys() | words.keys()
            or inputs != set(range(count)) or inputs != output.keys() or inputs != set(output.values())):
        return []
    step = output[1] - output[0]
    if any(x != output[0] + i * step for i, x in output.items()):
        return []
    return [{"operation": "contiguous-byte-transfer", "anchor": flow.order[0], "certainty": "observed",
             "source_fp": source, "destination_fp": target, "byte_count": count, "byte_step": step,
             "reads_before_writes": True, "evidence": [flow.short(ident) for ident in flow.order]}]


def _pair_registers(ins):
    return tuple(a.get("register") for a in ins["operands"])


def _zero_test(ins, taken_if_zero):
    """只接受 ZF 本身能决定的分支，极性由 ISA 资产给出。"""
    code = ins["op"][1:]
    return (_operation(ins) == "branch" and ins["reads"] == ["ZF"]
            and condition_holds(code, {"ZF": 1}) is taken_if_zero
            and condition_holds(code, {"ZF": 0}) is (not taken_if_zero))


def _permutation_mask(setup, reserved):
    """按小端顺序收集 64 位常量，按提取器给出的 lane_map 拼接两个低半部。"""
    words, vectors = {}, {}
    for ins in setup:
        if len(ins["operands"]) != 2 or ins["memory"]:
            return {}
        src, dst = _pair_registers(ins)
        if ins["op"] == "MOVQ":
            value = integer_immediate(ins["operands"][0])
            if value is not None and dst in GPRS and dst not in reserved:
                words[dst] = (value & ((1 << 64) - 1)).to_bytes(8, "little")
            elif src in words and VECTOR_WIDTHS.get(dst) == 128:
                vectors[dst] = words[src]
            else:
                return {}
        elif _operation(ins) == "unpack-low" and ins["width_bits"] == 128:
            lanes = ins.get("lane_effect") or {}
            if (lanes.get("lane_bits") != 64 or lanes.get("output") != 1
                    or src not in vectors or dst not in vectors
                    or lanes.get("lane_map") != [[1, 0], [0, 0]]):
                return {}
            vectors[dst] = vectors[dst][:8] + vectors[src][:8]
        else:
            return {}
    return vectors


def _block_permutation(body, setup, base, end, stride):
    """跟踪单次迭代的每个字节。只接受先读后写、读写集相等且各自按偏移递增的置换。"""
    reserved = {base, end, "SP"}
    masks = _permutation_mask(setup, reserved)
    if setup and not masks:
        return None
    values, written, loaded = {}, {}, []
    width = None
    for ins in body:
        if len(ins["operands"]) != 2:
            return None
        src, dst = _pair_registers(ins)
        if _operation(ins) == "byte-shuffle":
            lanes = ins.get("lane_effect") or {}
            mask = masks.get(src, ())
            if (ins["memory"] or ins["width_bits"] != 128 or len(mask) != 16
                    or len(values.get(dst, ())) != 16 or any(index & 128 for index in mask)
                    or not lanes.get("index_top_bit_zeroes") or lanes.get("group_bits") != 128
                    or lanes.get("data_operand") != 1 or lanes.get("index_operand") != 0
                    or lanes.get("output") != 1 or unit(src) == unit(dst)):
                return None
            values[dst] = [values[dst][index & 15] for index in mask]
            continue
        # 对齐读取可在错位地址上异常，不能用无对齐限制的实现替换。
        if len(ins["memory"]) != 1 or ins["op"] not in ("MOVB", "MOVOU"):
            return None
        access = ins["memory"][0]
        addr = access["address"]
        offset = address_offset(addr)
        size = ins["width_bits"] // 8
        read = access["access"] == "read"
        reg = dst if read else src
        if size == 1:
            if uses_high_byte(ins):
                return None
            reg = unit(reg)
        if (not simple_address(addr) or addr.get("symbol") or addr.get("base") != base
                or offset < 0 or offset + size > stride or width not in (None, size)
                or size not in (1, 16) or access.get("width_bits") != size * 8 or access.get("operand") != (0 if read else 1)
                or (size == 1 and (reg not in GPRS or reg in reserved))
                or (size == 16 and (VECTOR_WIDTHS.get(reg) != 128 or len(masks.get(reg, ())) == 16))):
            return None
        width = size
        span = range(offset, offset + size)
        if read and not written:
            values[reg] = list(span)
            loaded.extend(span)
        elif not read and access["access"] == "write" and reg in values and not written.keys() & set(span):
            written.update(zip(span, values[reg]))
        else:
            return None
    if (not loaded or loaded != sorted(set(loaded)) or loaded != list(written)
            or loaded != sorted(written.values())):
        return None
    return width, ",".join(str(written.get(i, "-")) for i in range(stride))


def _permutation_facts(flow, frame):
    """证明完整的长度守卫、单切片递增循环与共享返回。置换目标、写集与步长要求由资产声明。"""
    fn = flow.function
    blocks = fn["blocks"]
    if (len(blocks) != 5 or len(flow.reachable) != 5 or not frame or not frame.get("complete")
            or frame.get("results") or len(frame.get("params", [])) != 1
            or not plain_entry(fn) or frame_bytes(fn) != 0
            or not matches_arg_size(fn, 24) or any(flow.code[i]["gaps"] for i in flow.order)):
        return []
    first, init, head, cycle, done = (b["id"] for b in blocks)
    edges = fn.get("edges", ())
    if (first != fn["entry"] or len(edges) != 7 or any(e.get("unresolved_reason") for e in edges)
            or {(e["from"], e["kind"], e.get("to", "")) for e in edges} != {
                (first, "taken", done), (first, "fallthrough", init), (init, "next", head),
                (head, "taken", done), (head, "fallthrough", cycle), (cycle, "jump", head), (done, "return", "")}):
        return []
    guard, setup, test, body, exit_code = (b["instructions"] for b in blocks)
    if (len(guard) != 5 or not setup or len(test) != 2 or len(body) < 4 or len(exit_code) != 1
            or _operation(exit_code[0]) != "return" or exit_code[0]["operands"]
            or _operation(body[-1]) != "jump" or not _zero_test(guard[-1], False) or not _zero_test(test[-1], True)):
        return []
    pointer, length, copy, mask, _ = guard
    for ins, field in ((pointer, "slice-data"), (length, "length")):
        if ins["op"] != "MOVQ" or len(ins["memory"]) != 1 or ins["memory"][0]["access"] != "read":
            return []
        addr = ins["memory"][0]["address"]
        slot = _frame_slot(frame, "params", addr)
        if not slot or _param_kind(slot, addr) != field:
            return []
    base, end, tmp = (flow.single_register_write(i["id"]) for i in (pointer, length, copy))
    add, advance = setup[-1], body[-2]
    if (len({base, end, tmp}) != 3 or not {base, end, tmp} <= GPRS - {"SP"}
            or copy["op"] != "MOVQ" or _pair_registers(copy) != (end, tmp)
            or mask["op"] != "ANDQ" or _pair_registers(mask) != (None, tmp)
            or add["op"] != "ADDQ" or _pair_registers(add) != (base, end)
            or test[0]["op"] != "CMPQ" or _pair_registers(test[0]) not in ((base, end), (end, base))
            or advance["op"] != "ADDQ" or _pair_registers(advance) != (None, base)):
        return []
    stride = integer_immediate(advance["operands"][0])
    if (not stride or not 0 < stride <= 64 or stride & (stride - 1)
            or integer_immediate(mask["operands"][0]) != stride - 1):
        return []
    mapping = _block_permutation(body[:-2], setup[:-1], base, end, stride)
    if not mapping:
        return []
    width, permutation = mapping
    return [{"operation": "in-place-byte-permutation", "anchor": body[0]["id"], "certainty": "observed",
             "slice_fp": slot["offset"], "block_bytes": stride, "access_bytes": width, "byte_map": permutation,
             "invalid_length": "no-access", "reads_before_writes": True,
             "evidence": [flow.short(i) for i in flow.order]}]


def _array_xor_step(body, addresses):
    """每次只在同一偏移读各向量一次，输出归约值后再推进。寄存器改名与异或次序不影响结果。"""
    vectors, loaded = {}, set()
    for ins in body[:-1]:
        src, dst = _pair_registers(ins)
        if ins["op"] == "PXOR" and _operation(ins) == "packed-xor":
            if ins["memory"] or src not in vectors or dst not in vectors or vectors[src] & vectors[dst]:
                return None
            vectors[dst] |= vectors.pop(src)
            continue
        if (ins["op"] != "MOVOU" or VECTOR_WIDTHS.get(dst) != 128 or dst in vectors
                or len(ins["memory"]) != 1 or ins["memory"][0]["access"] != "read"):
            return None
        base = _array_base(ins)
        if base not in addresses or base in loaded:
            return None
        loaded.add(base)
        vectors[dst] = {base}
    store = body[-1]
    output = _array_base(store)
    if (len(vectors) != 1 or store["op"] != "MOVOU" or output not in addresses
            or store["memory"][0]["access"] != "write" or vectors.get(_pair_registers(store)[0]) != loaded
            or loaded | {output} != set(addresses)):
        return None
    return output, loaded


def _array_base(ins):
    if len(ins["memory"]) != 1:
        return None
    access = ins["memory"][0]
    address = access["address"]
    if (access.get("width_bits") != 128 or not simple_address(address)
            or address.get("symbol") or address_offset(address) != 0):
        return None
    return address.get("base")


def _array_xor_facts(flow, frame):
    """核对定长同类型数组的归约、循环步长和终点。对象类型、元素数量与读写组合由资产选择。"""
    params = (frame or {}).get("params") or []
    argc = len(params)
    fn, blocks = flow.function, flow.function["blocks"]
    if (argc < 3 or not params[0].get("array") or not frame.get("complete") or frame.get("results")
            or len(blocks) != 3 or len(flow.reachable) != 3 or not plain_entry(fn)
            or frame_bytes(fn) != 0 or not matches_arg_size(fn, argc * 8) or any(flow.code[i]["gaps"] for i in flow.order)):
        return []
    shape = params[0]["array"]
    if not isinstance(shape, dict):
        return []
    name, elem, count, size = (shape.get(k) for k in ("name", "element", "length", "bytes"))
    if (not isinstance(name, str) or not name or elem not in ("uint8", "uint16", "uint32", "uint64")
            or type(count) is not int or count <= 0 or type(size) is not int or size != count * (int(elem[4:]) // 8)
            or any(p.get("array") != shape or p["type"] != params[0]["type"] or p["size"] != 8
                   or p["offset"] != 8 * i for i, p in enumerate(params))):
        return []
    if retry_path(fn) != tuple(b["id"] for b in blocks):
        return []
    setup, body, exit_code = (b["instructions"] for b in blocks)
    if (len(setup) != argc + 1 or len(body) < argc + 4 or len(exit_code) != 1 or exit_code[0]["op"] != "RET"
            or exit_code[0]["operands"] or body[-1]["op"] != "JA"
            or any(len(ins["operands"]) != 2 for ins in setup + body[:-1])):
        return []
    # 逐槽确认直接读取和唯一寄存器。FP 偏移决定地址，不能按汇编形参名猜测。
    addresses = {}
    for ins in setup[:-1]:
        reg = flow.single_register_write(ins["id"])
        if (ins["op"] != "MOVQ" or reg not in GPRS - {"SP"} or reg in addresses
                or len(ins["memory"]) != 1 or ins["memory"][0]["access"] != "read"):
            return []
        address = ins["memory"][0]["address"]
        slot = _frame_slot(frame, "params", address)
        if not slot or slot["offset"] != address_offset(address) or slot["offset"] in addresses.values():
            return []
        addresses[reg] = slot["offset"]
    init, sub = setup[-1], body[-2]
    counter = flow.single_register_write(init["id"])
    limit, step = (integer_immediate(ins["operands"][0]) for ins in (init, sub))
    if (init["op"] != "MOVQ" or sub["op"] != "SUBQ" or counter not in GPRS - {"SP"} or counter in addresses
            or _pair_registers(sub) != (None, counter) or not limit or not step or not 0 < step <= limit <= (1 << 63) - 1
            or step > 0x7fffffff or limit % step or limit // step * 16 != size):
        return []
    advances = body[-argc-2:-2]
    if (any(ins["op"] != "ADDQ" or integer_immediate(ins["operands"][0]) != 16 for ins in advances)
            or {_pair_registers(ins)[1] for ins in advances} != set(addresses)):
        return []
    result = _array_xor_step(body[:-argc-2], addresses)
    if not result:
        return []
    output, loaded = result
    return [{"operation": "fixed-array-xor", "certainty": "observed", "anchor": body[0]["id"],
             "array_name": name, "array_type": f"[{count}]{elem}", "array_bytes": size, "array_params": argc,
             "access_bytes": 16, "output_fp": addresses[output], "accumulate": output in loaded,
             "all_inputs_once": True, "order": "ascending-load-group-then-store",
             "evidence": [flow.short(i) for i in flow.order]}]


def _frame_transfer(flow, read, write, size):
    """核对经同一寄存器完成的两次整宽搬移，槽位关系由调用方核对。"""
    for ins in (read, write):
        if (ins.get("gaps") or ins["op"] not in _RULES["frame_copy_moves"]
                or ins.get("width_bits") != size * 8 or ins.get("write_width_bits") != size * 8
                or len(ins["operands"]) != 2 or len(ins["memory"]) != 1):
            return False
    _, temp = read["operands"]
    value, _ = write["operands"]
    reg = flow.single_register_write(read["id"])
    return (reg in GPRS and temp.get("register") == value.get("register") == reg
            and flow.defs(write["id"], reg) == [read["id"]]
            and read["memory"][0]["access"] == "read" and write["memory"][0]["access"] == "write")


def _global_symbol(symbol):
    return symbol.get("pseudo") == "SB" and bool(symbol.get("name"))


def store_params(store):
    """返回写入或读取目标归属的全部已证指针参数名；封闭纯多指针合流取 `through_params`。"""
    if store.get("through_param") is not None:
        return [store["through_param"]]
    origin = store.get("origin") or {}
    if origin.get("kind") == "multi-param" and store.get("through_params"):
        return list(store["through_params"])
    return []


def has_write_origin(store):
    """区分参数、封闭多指针参数及具名全局写入。"""
    origin = store.get("origin") or {}
    return bool(store_params(store)) or (
        origin.get("kind") == "global" and _global_symbol(origin.get("symbol") or {})
        and origin.get("indirect") is False and origin.get("ambiguous") is False
    )


def _stable_value_fields(flow, frame):
    """按值字段说明入口内容。参数区被改写、地址外传或未知内存操作时不再据此推断来源。"""
    if not frame or not frame.get("value_pointers"):
        return frame
    names = [slot["name"] for slot in frame["params"]]
    if len(names) != len(set(names)):
        return dict(frame, value_pointers=[])
    for ins in flow.code.values():
        # 裸 SP 可直接覆盖 FP 参数，取地址后还可能经别名写入。
        if "SP" in ins["reads"] or "SP" in ins["writes"]:
            return dict(frame, value_pointers=[])
        for arg in ins["operands"]:
            if (arg.get("symbol", {}).get("pseudo") == "FP"
                    and (arg["kind"] != "memory" or _operation(ins) == "address" or not simple_address(arg))):
                return dict(frame, value_pointers=[])
        if unknown_memory(ins):
            return dict(frame, value_pointers=[])
        for access in ins["memory"]:
            arg = access["address"]
            if "write" in access["access"] and arg.get("symbol", {}).get("pseudo") == "FP":
                if not _frame_slot(frame, "results", arg):
                    return dict(frame, value_pointers=[])
    return frame


def _integer_source(flow, frame, site, arg, bits, field_base):
    """寄存器间接读只追数据来源，区分切片元素值与寻址用的切片指针。"""
    slot = _frame_slot(frame, "params", arg)
    if slot:
        return (address_offset(arg) in frame.get("integer_words", ())
                or _param_kind(slot, arg) in ("length", "capacity"))
    if arg.get("symbol") or arg.get("shift") or not arg.get("base"):
        return False
    # 普通基址的窄整数索引不构成第二个完整指针。新增字段归因仍须整字类型证明。
    if not field_base and 0 < bits < 8 * RETURN_BYTES:
        return True
    if (bits != 8 * RETURN_BYTES or arg.get("offset", 0) % RETURN_BYTES
            or arg.get("index") and arg.get("scale") != RETURN_BYTES):
        return False
    definitions = flow.flow.defs(site, arg["base"])
    if len(definitions) != 1:
        return False
    load = flow.code.get(next(iter(definitions)))
    if (not load or load["gaps"] or _operation(load) != "copy" or load.get("width_bits") != bits
            or load.get("write_width_bits") != bits):
        return False
    src = load["operands"][0]
    origin = _frame_slot(frame, "params", src)
    return (origin and _param_kind(origin, src) == "slice-data"
            and origin["offset"] in frame.get("integer_slices", ()))


def _pointer_offset(flow, frame, site, register, *, field_base):
    """排除第二个指针，包括经通用或向量寄存器复制、计算后的指针。"""
    pending, seen = [(site, flow.unit(register))], set()
    while pending:
        use, reg = pending.pop()
        definitions = flow.flow.defs(use, reg)
        if not definitions or len(seen) >= _LIMITS["address_hops"]:
            return True
        for definition in definitions:
            if definition in seen:
                continue
            seen.add(definition)
            ins = flow.code.get(definition)
            if not ins or ins["gaps"]:
                return True
            if "SP" in ins["reads"]:
                return True
            inputs = {name for name in ins["reads"] if flow.is_register(name)}
            for access in ins["memory"]:
                arg = access["address"]
                if not _integer_source(flow, frame, definition, arg, access["width_bits"], field_base):
                    return True
                inputs.difference_update((arg.get("base"), arg.get("index")))
                if _reads_destination(ins):
                    inputs.add(reg)
            pending.extend((definition, name) for name in inputs)
    return False


def _slot_origin(frame, slot, ins, source, indirect):
    """仅凭完整布局和单次整字读取识别按值字段。不同字段的来源在合流时不可合并。"""
    kind = _param_kind(slot, source)
    if (frame and frame.get("complete") and frame.get("value_pointers") and kind == "integer"
            and _operation(ins) == "copy" and not ins.get("gaps")
            and ins.get("width_bits") == ins.get("write_width_bits") == 64
            and source.get("symbol", {}).get("pseudo") == "FP"):
        offset = address_offset(source)
        matches = [p for p in frame["value_pointers"] if p.get("fp_offset") == offset]
        if len(matches) == 1:
            pointer = matches[0]
            if (pointer.get("param") == slot["name"] and pointer.get("param_fp_offset") == slot["offset"]
                    and pointer.get("field") and 0 <= offset - slot["offset"] <= slot["size"] - 8):
                return f"{slot['name']}.{pointer['field']}", "pointer", indirect
    return slot["name"], kind, indirect


def _address_origin(flow, ident, address, frame, reloads=None):
    """按操作数角色追踪基址。合流时区分另一条路径上的标量与同一路径上的加数。"""
    symbol = address.get("symbol") or {}
    if simple_address(address) and not address.get("base") and _global_symbol(symbol):
        return _global_origin(symbol, address_offset(address))
    origins, offsets, seen = set(), set(), set()
    pending = deque([(ident, flow.unit(address.get("base")), 0, False)])
    unresolved = field_base = False
    index = address.get("index")
    lane = flow.code[ident].get("lane_effect") or {}
    # VSIB 的有符号 32 位通道是位移，不是另一个 64 位指针。仍保留变址及范围证据。
    displacement = index in VECTOR_WIDTHS and lane.get("signed_index") and lane.get("index_bits") == 32
    indices, addends = ([] if displacement else [(ident, index)]), []
    while pending:
        use, value, hops, indirect = pending.popleft()
        definitions = flow.flow.defs(use, value)
        if not definitions or hops > _LIMITS["address_hops"]:
            unresolved = True
            continue
        for definition in sorted(definitions):
            key = definition, value, indirect
            if key in seen:
                continue
            seen.add(key)
            if definition not in flow.code:
                unresolved = True
                continue
            ins = flow.code[definition]
            op = _operation(ins)
            if op == "string-copy" and value in ("SI", "DI") and value in ins["writes"] and not ins["gaps"]:
                pending.append((definition, value, hops + 1, indirect))
                continue
            if flow.single_register_write(definition) != value:
                unresolved = True
                continue
            source = ins["operands"][0]
            if flow.arch == "amd64" and source.get("kind") == "memory":
                source = effective_address(source, lea=op == "address")
            slot = _frame_slot(frame, "params", source)
            if op == "address" and ins.get("write_width_bits", SIZE_BITS.get(ins["op"][-1])) == 64:
                if not indirect and len(definitions) == 1 and _global_symbol(source.get("symbol") or {}):
                    if origin := _global_alias(flow, ident, address):
                        return origin
                if source.get("base"):
                    indices.append((definition, source.get("index")))
                pending.append((definition, source.get("base") or source.get("index"), hops + 1, indirect))
            elif op in ("copy", "select") and ins.get("width_bits") == 64:
                # MOVQ 24(AX), AX 仅用旧 AX 寻址，CMOV 还可能保留原目标值。
                if _reads_destination(ins):
                    pending.append((definition, value, hops + 1, indirect))
                if slot:
                    origin = _slot_origin(frame, slot, ins, source, indirect)
                    field_base |= origin[0] != slot["name"]
                    origins.add(origin)
                elif not hops and reloads and definition in reloads and simple_load_address(address):
                    pending.append((*reloads[definition], hops + 1, indirect))
                elif source.get("kind") == "register":
                    pending.append((definition, flow.unit(source["register"]), hops + 1, indirect))
                elif source.get("kind") == "memory" and source.get("base"):
                    indices.append((definition, source.get("index")))
                    pending.append((definition, flow.unit(source["base"]), hops + 1, True))
                else:
                    unresolved = True
            elif op in _OPS["pointer_update"] and ins.get("width_bits") == 64 and _reads_destination(ins):
                pending.append((definition, value, hops + 1, indirect))
                if slot:
                    if _param_kind(slot, source) in _POINTER_KINDS:
                        unresolved = True
                    else:
                        offsets.add(slot["name"])
                    if frame.get("value_pointers"):
                        addends.append((definition, source))
                elif source.get("kind") == "memory":
                    addends.append((definition, source))
                elif op in ("add", "sub"):
                    indices.append((definition, source.get("register")))
            else:
                unresolved = True

    pointers = sorted({name for name, kind, _ in origins if kind in _POINTER_KINDS})
    candidates = pointers or sorted({name for name, _, _ in origins})
    offsets.update(name for name, kind, _ in origins if kind not in _POINTER_KINDS)
    if pointers and frame and frame.get("value_pointers"):
        unresolved |= any(not _integer_source(flow, frame, site, arg, 64, field_base) for site, arg in addends)
        unresolved |= any(_pointer_offset(flow, frame, site, reg, field_base=field_base)
                          for site, reg in indices if reg)
    all_pointers = bool(origins) and all(kind in _POINTER_KINDS for _, kind, _ in origins)
    indirect = any(via for _, _, via in origins)
    if not unresolved and all_pointers and len(pointers) >= 2:
        return None, {
            "kind": "multi-param", "candidates": pointers, "offsets": sorted(offsets),
            "indirect": indirect, "ambiguous": True,
        }
    ambiguous = len(origins) > 1 or bool(origins and unresolved)
    kind = next(iter(origins))[1] if origins and not ambiguous else "unknown"
    return (pointers[0] if pointers and not ambiguous else None), {
        "kind": kind, "candidates": candidates, "offsets": sorted(offsets),
        "indirect": indirect, "ambiguous": ambiguous,
    }


def _flag_definition(flow, branch):
    """找出条件分支直接依赖的比较指令（同块内最近的标志位定义）。"""
    candidates = [
        definition
        for flag in flow.code[branch]["reads"]
        for definition in flow.defs(branch, flag)
        if flow.block_of.get(definition) == flow.block_of[branch]
    ]
    return max(candidates, key=flow.position.get) if candidates else None


def _scalar_param(flow, compare, register, frame):
    """仅沿唯一的寄存器搬移链查找比较参数，避免在合流点任选一个目标。"""
    for _ in range(_LIMITS["comparison_hops"]):
        definitions = flow.flow.defs(compare, register)
        if len(definitions) != 1:
            break
        compare = next(iter(definitions))
        loaded = flow.code.get(compare)
        if not loaded or loaded["gaps"] or _operation(loaded) != "copy":
            break
        source = loaded["operands"][0]
        slot = _frame_slot(frame, "params", source)
        if slot and slot.get("type") in _RULES["scalar_types"]:
            return slot["name"]
        if source.get("kind") != "register":
            break
        register = flow.unit(source["register"])
    return None


def _scan_direction(flow, loop, index):
    """只接受指针连续增减一个字节的更新。变步长和无法确认的更新保留未知。"""
    deltas = set()
    for ident in loop["instructions"]:
        ins = flow.code.get(ident)
        if not ins or index not in ins["writes"]:
            continue
        op = _operation(ins)
        if op in ("inc", "dec"):
            delta = 1 if op == "inc" else -1
        elif op in ("add", "sub") and (count := _immediate(ins, 0)) is not None:
            delta = count if op == "add" else -count
        elif op == "address":
            arg = ins["operands"][0]
            if arg.get("base") != index or arg.get("index"):
                return "unknown"
            delta = arg.get("offset", 0)
        else:
            return "unknown"
        deltas.add(delta)
    return "forward" if deltas == {1} else "backward" if deltas == {-1} else "unknown"


def _first_result_store(flow, block, frame, depth=0):
    """从某块出发沿控制流找第一条写结果槽的指令，返回 `(指令, 槽位名)`。"""
    if depth > _LIMITS["result_search_depth"] or block not in flow.blocks or block not in flow.reachable:
        return None
    for ins in flow.blocks[block]["instructions"]:
        for access in ins.get("memory") or []:
            slot = _frame_slot(frame, "results", access["address"])
            if slot and "write" in access["access"]:
                return ins["id"], slot["name"]
    for target, _ in flow.successors(block):
        if target:
            found = _first_result_store(flow, target, frame, depth + 1)
            if found:
                return found
    return None


def _constant_source(flow, store):
    """只在每条到达路径都确定了存储所读的全部位时，给出结果槽写入常量。"""
    ins = flow.code[store]
    width = ins.get("width_bits")
    if (ins.get("gaps") or _operation(ins) != "copy" or ins.get("extension")
            or width not in (8, 16, 32, 64) or uses_high_byte(ins)):
        return None
    src = ins["operands"][0]
    if src["kind"] == "immediate":
        return _immediate(ins, 0)
    reg = flow.unit(src.get("register"))
    if reg not in GPRS or not flow.is_register(reg):
        return None
    values = set()
    # 保留入口定义。任一前驱没有覆盖寄存器时，不可仅用其余分支证明常量。
    for definition in flow.flow.defs(store, reg):
        source = flow.code.get(definition)
        if (not source or flow.single_register_write(definition) != reg or _operation(source) != "copy"
                or source.get("extension") or uses_high_byte(source)):
            return None
        bits = source.get("width_bits")
        if (bits not in (8, 16, 32, 64) or source.get("write_width_bits") != bits
                or bits < 32 and bits < width or (value := _immediate(source, 0)) is None):
            return None
        # 32 位通用寄存器写入清零高段，8/16 位写入保留旧高段。
        values.add(_signed_value(value % (1 << min(bits, width)), width))
    return values.pop() if len(values) == 1 else None


def _loop_exit_stores(flow, loop, frame):
    """循环退到区外后写结果槽的位置：`(出发块, 边类型, 存储指令, 常量值)`，用于核对未命中时返回什么。"""
    body = set(loop["blocks"])
    found = []
    for block in sorted(body):
        for target, kind in flow.successors(block):
            if target and target not in body:
                store = _first_result_store(flow, target, frame)
                if store:
                    found.append({"from": block, "kind": kind, "store": store[0], "constant": _constant_source(flow, store[0])})
    return found


def _search_facts(flow, frame, loops):
    """产出字节查找事实：循环内把带变址读入的数据与标量参数比较并据此分支，按循环内不同目标参数的个数区分单、多目标。

    同时核对：数据流来自哪个输入切片、命中分支是否退出循环、返回的是不是扫描位置、未命中返回什么值。
    """
    if not loops:
        return []
    # 同一块属于多个循环时只保留最短者，等长沿用输入顺序。
    owners = {}
    for loop in loops:
        body = set(loop["blocks"])
        for block in body:
            if block not in owners or len(loop["blocks"]) < len(owners[block][0]["blocks"]):
                owners[block] = loop, body
    by_loop = defaultdict(list)
    result_store_ids = None
    for ident in flow.order:
        ins = flow.code[ident]
        if ins.get("flow") not in ("taken", "fallthrough"):
            continue
        owner = owners.get(flow.block_of[ident])
        if owner is None:
            continue
        loop, body = owner
        compare = _flag_definition(flow, ident)
        if compare is None:
            continue
        source = flow.code[compare]
        if _operation(source) != "compare" or source.get("width_bits") != 8 or ins["op"] not in _RULES["byte_search_edges"]:
            continue
        stream = [operand for operand in source["operands"] if operand.get("kind") == "memory" and data_index(operand)]
        needles = [operand for operand in source["operands"] if operand.get("kind") == "register"]
        if not stream or not needles:
            continue
        names = sorted({name for operand in needles if (name := _scalar_param(flow, compare, operand["register"], frame))})
        if not names:
            continue
        index = flow.unit(stream[0].get("index"))
        match_edge = _RULES["byte_search_edges"][ins["op"]]
        target = next((to for to, kind in flow.successors(flow.block_of[ident]) if kind == match_edge), "")
        hit = "unknown" if not target else "exit-loop" if target not in body else "stay-in-loop"
        returned, selection = "none", "first" if hit == "exit-loop" else "unknown"
        if hit == "exit-loop":
            returned = "other"
            store = _first_result_store(flow, target, frame)
            if store and any(
                flow.is_register(register) and (
                    register == index or any(value == index for _, value, _ in backward(flow, store[0], register, _LIMITS["comparison_hops"]))
                )
                for register in flow.code[store[0]]["reads"]
            ):
                returned, selection = "index", "first"
        elif hit == "stay-in-loop":
            # 命中后不退出循环：若命中路径把当前位置存进另一个寄存器并最终返回，就是"最后一次命中"。
            # 结果槽存储集合在首次进入该路径时算一次，不随候选指令重复全函数扫描。
            if result_store_ids is None:
                result_store_ids = {store for store, _, _, _ in _result_stores(flow, frame)}
            for candidate in flow.blocks[target]["instructions"] if target in flow.blocks else []:
                saved = flow.single_register_write(candidate["id"]) if candidate["id"] in flow.position else None
                if saved and _operation(candidate) == "copy" and index in candidate["reads"] and any(
                    use in result_store_ids for use, _, _ in forward(flow, candidate["id"], saved, 6)
                ):
                    selection = "last"
        base, origin = _address_origin(flow, compare, stream[0], frame)
        by_loop[loop["id"]].append({
            "compare": compare, "branch": ident, "names": names, "index": index, "match_edge": match_edge,
            "hit": hit, "selection": selection, "returned": returned,
            "stream": base if origin["kind"] == "slice-data" else None,
            "address": _address_key(flow, compare, stream[0]),
        })
    facts = []
    for loop in loops:
        records = by_loop.get(loop["id"])
        if not records:
            continue
        first = records[0]
        # 双目标查找要求比较同一位置。寄存器同名但在两次比较间已更新时，地址也不相同。
        if len(records) > 1 and (not first["stream"] or first["address"][2:4] != (1, 0) or any(
            item["address"] != first["address"] or item["stream"] != first["stream"] for item in records[1:]
        )):
            continue
        # 未命中返回值取自除各命中边以外的循环出口；各出口常量不一致或不是常量时记为未知。
        hits = {(flow.block_of[r["branch"]], r["match_edge"]) for r in records}
        others = [e for e in _loop_exit_stores(flow, loop, frame) if (e["from"], e["kind"]) not in hits]
        miss_values = {exit_["constant"] for exit_ in others}
        count = len({name for record in records for name in record["names"]})
        facts.append({
            "operation": "find-byte" if count == 1 else "find-any-two" if count == 2 else "find-any",
            "anchor": first["compare"],
            "targets": [count],
            "scan": [_scan_direction(flow, loop, first["index"])],
            "target_params": sorted({name for record in records for name in record["names"]}),
            "stream": first["stream"],
            "hit": first["hit"] if all(record["hit"] == first["hit"] for record in records) else "mixed",
            "selection": first["selection"] if all(record["selection"] == first["selection"] for record in records) else "mixed",
            "returned": first["returned"] if all(record["returned"] == first["returned"] for record in records) else "mixed",
            "miss_return": miss_values.pop() if len(miss_values) == 1 else None,
            "miss_exits": len(others),
            "element_bits": 8,
            "region": loop["id"].rsplit("/", 1)[-1],
            "evidence": [flow.short(item) for record in records for item in (record["compare"], record["branch"])][:MAX_SITES],
        })
    return facts


def _indexed_loads(flow):
    """识别普通变址读取和逐通道变址 gather。连续掩码加载可能不读任何通道，不能视作一次取表。"""
    for ident in flow.order:
        ins = flow.code[ident]
        if _operation(ins) == "gather" or any(
            access["access"] == "read" and "mask" not in access and data_index(access["address"])
            for access in ins["memory"]
        ):
            yield ident


def _loaded_register(flow, ident):
    """返回按变址取表后存放表项的寄存器；gather 的表项写在最后一个操作数。"""
    ins = flow.code[ident]
    return flow.unit(ins["operands"][-1].get("register")) if _operation(ins) == "gather" else flow.single_register_write(ident)


def _indexed_by_bits(flow, ident):
    """解码取表的下标须来自寄存器控制的移位，固定字段提取与常量移位不计。"""
    address = next((access["address"] for access in flow.code[ident]["memory"] if access["address"].get("index")), None)
    index = flow.unit((address or {}).get("index"))
    return bool(index) and any(
        _variable_shift(flow.code[definition]) for definition, _, _ in backward(flow, ident, index, 5)
    )


def _variable_shift(ins):
    """判断指令是否为移位位数取自寄存器的移位。"""
    return bool(
        _operation(ins) in _OPS["variable_shift"] and ins["operands"] and ins["operands"][0].get("kind") == "register"
    )


def _driving_branch(flow, ident, value):
    """返回由该寄存器的值经比较或测试直接决定的同块条件分支指令 ID，没有则返回 None。"""
    for use, _, _ in forward(flow, ident, value, 4):
        if _operation(flow.code[use]) not in _OPS["decision"]:
            continue
        block = flow.block_of[use]
        branch = next(
            (
                other["id"] for other in flow.blocks[block]["instructions"]
                if flow.position.get(other["id"], -1) > flow.position[use]
                and flow.code.get(other["id"], {}).get("flow") in ("taken", "fallthrough")
            ),
            None,
        )
        if branch:
            return branch
    return None


def _lookup_facts(flow):
    """按索引取表的每一处产出一条事实；表项直接决定分支且下标取自位域的，另产出表项分派事实。"""
    facts = []
    for ident in _indexed_loads(flow):
        ins = flow.code[ident]
        widths = sorted({
            access["width_bits"] for access in ins["memory"]
            if access["access"] == "read" and (access["address"].get("index") or _operation(ins) == "gather")
        })
        value = _loaded_register(flow, ident)
        branch = _driving_branch(flow, ident, value) if value else None
        evidence = [ident] + ([branch] if branch else [])
        facts.append({
            "operation": "indexed-lookup", "anchor": ident, "table_elem_bits": widths,
            "index": next((access["address"].get("index") for access in ins["memory"] if access["address"].get("index")), None),
            "base": sorted({access["address"].get("base") for access in ins["memory"] if access["address"].get("base")}),
            "dispatch": branch is not None,
            "evidence": [flow.short(item) for item in evidence],
        })
        if branch and _indexed_by_bits(flow, ident):
            facts.append({
                "operation": "table-entry-dispatch", "anchor": ident, "table_elem_bits": widths,
                "branch": flow.short(branch),
                "evidence": [flow.short(item) for item in evidence],
            })
    return facts


def _empty_sinks():
    """返回没有可观察写入的空分类结果。"""
    return {"abi_returns": [], "state_writes": [], "indexed_accesses": []}


def _alignment_mask(flow, ident, source):
    """只接受立即数或唯一整寄存器常量，可含一次全宽取反。低位必须连续清零。"""
    if source["kind"] == "register":
        reg = source["register"]
        for inverted in (False, True):
            defs = flow.flow.defs(ident, reg)
            if len(defs) != 1:
                return None
            ident = next(iter(defs))
            load = flow.code.get(ident)
            if (not load or load["gaps"] or load.get("width_bits") != 64
                    or load.get("write_width_bits") != 64 or flow.single_register_write(ident) != reg):
                return None
            if _operation(load) == "copy" and load["operands"][0]["kind"] == "immediate":
                mask = _immediate(load, 0)
                if inverted and mask is not None:
                    mask = ~mask
                break
            if (inverted or _operation(load) != "not" or len(load["operands"]) != 1
                    or load["operands"][0].get("register") != reg or not _reads_destination(load)
                    or flow.function.get("possible_interior_entry")):
                return None
    elif source["kind"] == "immediate":
        mask = _immediate(flow.code[ident], 0)
    else:
        return None
    return mask if mask is not None and mask < 0 and (-mask & (-mask - 1)) == 0 else None


def _stack_depth(flow, ident):
    """沿唯一的已知 SP 调整追到入口。释放未分配的槽或累计超出 Go 的有符号栈偏移时停止。"""
    deltas = []
    for _ in range(_LIMITS["address_hops"]):
        defs = flow.flow.defs(ident, "SP")
        if len(defs) != 1:
            break
        ident = next(iter(defs))
        if ident == flow.function["id"]:
            depth = 0
            for delta in reversed(deltas):
                depth -= delta
                if not stack_depth_in_range(flow.function, depth):
                    return None
            return depth
        ins = flow.code.get(ident)
        if not ins or (change := stack_change(ins)) is None:
            break
        deltas.append(change)
    return None


def _saved_stack(flow, frame):
    """核验零帧叶函数在入口保存 SP，对齐后分配暂存区，并在每个 RET 前原样恢复。"""
    fn = flow.function
    if (not flow.order or eligible_frame(fn) != 0 or not plain_entry(fn) or fn.get("possible_interior_entry")
            or not any("SP" in ins["writes"] and _operation(ins) == "and" for ins in flow.code.values())):
        return {}
    if (not frame or not frame.get("complete") or fn["symbol"].get("linkage") != "package"
            or fn["symbol"].get("static") or fn["symbol"].get("package")):
        return {}
    if not matches_arg_size(fn, frame_extent(frame)):
        return {}
    edges = defaultdict(list)
    for edge in fn["edges"]:
        if edge["from"] in flow.reachable:
            if (edge.get("unresolved_reason") or edge.get("to") == fn["entry"]
                    or edge["kind"] not in ("return", "jump", "next", "taken", "fallthrough")
                    or edge["kind"] != "return" and edge.get("to") not in flow.reachable):
                return {}
            edges[edge["from"]].append(edge)
    if edges.keys() != flow.reachable:
        return {}
    restores = set()
    saved = None
    for block, outgoing in edges.items():
        if not any(e["kind"] == "return" for e in outgoing):
            continue
        code = flow.blocks[block]["instructions"]
        if len(code) < 2 or not resolved_exit(outgoing, flow.blocks[block], "return"):
            return {}
        restore = code[-2]
        if not (source := _stack_source(flow, restore["id"], "SP", 0, 0, False)):
            return {}
        reg = source[0]
        defs = flow.flow.defs(restore["id"], reg)
        if reg not in GPRS or reg == "SP" or len(defs) != 1:
            return {}
        save = next(iter(defs))
        if (saved and save != saved or flow.block_of.get(save) != fn["entry"]
                or _stack_source(flow, save, reg, 0, 0, False) != ("SP", 0, 0)
                or flow.flow.defs(save, "SP") != {fn["id"]}):
            return {}
        saved = save
        restores.add(restore["id"])
    if not saved:
        return {}

    # 只让入口块中唯一一次掩码之后的减栈量提供可写字节。向下取整产生的空隙不可用。
    slots = {}
    depth = slack = 0
    previous = fn["id"]
    for ident, ins in flow.code.items():
        if _operation(ins) == "call" or ins["gaps"]:
            return {}
        # 显式变更 SP 后，伪 FP 和具名 SP 的编码偏移不再等同于入口偏移。
        if slack and any((operand.get("symbol") or {}).get("pseudo") in ("SP", "FP") for operand in ins["operands"]):
            return {}
        if "SP" not in ins["writes"] or ident in restores:
            continue
        if (flow.block_of[ident] != fn["entry"] or flow.position[ident] <= flow.position[saved]
                or ins.get("width_bits") != 64 or ins.get("write_width_bits") != 64 or not _reads_destination(ins)
                or flow.flow.defs(ident, "SP") != {previous}):
            return {}
        previous = ident
        if _operation(ins) == "and" and not slack:
            mask = _alignment_mask(flow, ident, ins["operands"][0])
            if mask is None or not -(1 << 31) <= mask < -1:
                return {}
            slack = -mask - 1
            continue
        delta = _stack_addend(ins)
        if not slack or delta is None or delta >= 0:
            return {}
        depth -= delta
        if not stack_depth_in_range(fn, depth + slack):
            return {}
        slots[ident] = (depth, slack)
    return slots


def _saved_stack_slot(flow, ident, access, slots):
    address = access["address"]
    if (not slots or address.get("base") != "SP" or address.get("symbol") or not simple_address(address)
            or access.keys() & {"stack_delta", "lanes", "count_register", "mask"} or unknown_memory(flow.code[ident])):
        return None
    definitions = flow.flow.defs(ident, "SP")
    if len(definitions) != 1 or not (bounds := slots.get(next(iter(definitions)))):
        return None
    depth, slack = bounds
    offset, bits = address.get("offset", 0), access["width_bits"]
    if type(offset) is int and offset >= 0 and type(bits) is int and 0 < bits <= (depth - offset) * 8:
        return {"offset_min": offset - depth - slack, "offset_max": offset - depth}


def _stack_addend(ins):
    """按目标运算位宽还原显式地址加减的立即数。"""
    op = _operation(ins)
    if op in ("add", "sub") and ins["operands"][0]["kind"] == "immediate" and _reads_destination(ins):
        delta = _immediate(ins, 0)
        if delta is not None:
            return delta if op == "add" else -delta
    return None


def _stack_source(flow, ident, base, low, high, stable_sp):
    """反查一次完整的地址写入。区间表示当前访存相对来源寄存器的位移。"""
    ins = flow.code.get(ident)
    if (not ins or ins["gaps"] or ins.get("write_width_bits") != 64
            or not ins["operands"] or base not in ins["writes"]):
        return None
    op, source = _operation(ins), ins["operands"][0]
    if op == "copy" and ins["width_bits"] == 64 and source["kind"] == "register":
        return source["register"], low, high
    if base == "SP":
        return None  # 显式调整栈顶会改变当前帧边界。
    if stable_sp and op == "exchange" and ins.get("width_bits") == 64:
        operands = ins["operands"]
        if len(operands) != 2 or any(o.get("kind") != "register" for o in operands):
            return None
        pair = {o["register"] for o in operands}
        if len(pair) == 2 and base in pair and "SP" not in pair and pair <= GPRS:
            return (pair - {base}).pop(), low, high
        return None
    if op == "address" and simple_address(source, allow_immediate=True) and not source.get("symbol"):
        delta = source.get("offset", 0)
        return source.get("base"), low + delta, high + delta
    if (delta := _stack_addend(ins)) is not None:
        return base, low + delta, high + delta
    if op == "and" and _reads_destination(ins):
        mask = _alignment_mask(flow, ident, source)
        if mask is not None:
            # 向下取整 0 到 N-1 字节，不假定入口的对齐方式。
            return base, low + mask + 1, high
    return None


def _stack_alias(flow, ident, base, offset, bits, local_bytes, stable_sp, entry_alignment):
    """所有可达定义都要追溯到已知栈根。交换回边可重复，位移变化的回边不能收敛。"""
    low = high = offset
    # 仅对裸 SP 重定位后的访存应用入口对齐。原始栈地址别名和多来源合流仍保留一般区间。
    aligned_sp = base == "SP" and offset >= 0 and entry_alignment > 1
    modulus = 1
    residue = 0
    # 单定义地址链不需要建图。分支合流时才检查每一条来源及可达环。
    for depth in range(_LIMITS["address_hops"]):
        definitions = flow.flow.defs(ident, base)
        if base not in GPRS or not definitions:
            return None
        if len(definitions) > 1:
            if not stable_sp:
                return None
            break
        ident = next(iter(definitions))
        if ident == flow.function["id"]:
            if modulus > 1:
                # 入口和掩码结果均对齐，二者之差只可能是共同对齐量的倍数。
                low += (residue - low) % modulus
                high -= (high - residue) % modulus
                if low > high:
                    return None
            if base != "SP" or low < 0 or high * 8 + bits > local_bytes * 8:
                return None
            return {"offset": low} if low == high else {"offset_min": low, "offset_max": high}
        source = _stack_source(flow, ident, base, low, high, stable_sp)
        if source is None:
            return None
        if aligned_sp and low == high and source[1] < source[2] and _operation(flow.code[ident]) == "and":
            # 向下取整的窗口宽度就是掩码对齐量。保留掩码之后各常量位移的和。
            modulus = min(entry_alignment, source[2] - source[1] + 1)
            residue = low
        base, low, high = source
    else:
        return None
    budget = _LIMITS["address_hops"] - depth
    pending = [(ident, base, low, high)]
    users = defaultdict(set)
    visited, rooted, origins = set(), set(), set()
    while pending:
        state = pending.pop()
        site, reg, low, high = state
        if reg not in GPRS or len(visited) >= budget:
            return None
        visited.add(state)
        definitions = flow.flow.defs(site, reg)
        if not definitions or len(definitions) > budget:
            return None
        for definition in definitions:
            if definition == flow.function["id"]:
                if reg != "SP" or low < 0 or high * 8 + bits > local_bytes * 8:
                    return None
                rooted.add(state)
                origins.add((low, high))
                continue
            source = _stack_source(flow, definition, reg, low, high, stable_sp)
            if source is None:
                return None
            parent = (definition, *source)
            if parent not in visited and parent not in users:
                pending.append(parent)
            users[parent].add(state)
    # 一条路径到 SP 不能证明另一条纯寄存器环有初值。
    pending = list(rooted)
    while pending:
        for child in users.get(pending.pop(), ()):
            if child not in rooted:
                rooted.add(child)
                pending.append(child)
    if visited != rooted:
        return None
    low = min(x[0] for x in origins)
    high = max(x[1] for x in origins)
    return {"offset": low} if low == high else {"offset_min": low, "offset_max": high}


def _sp_displacement(flow, up, down, local_bytes):
    """已核对直线入口。唯一一对物理 SP 加减须按顺序使用入口和抬升后的栈顶。"""
    from effects import check_direct_effects

    fn = flow.function
    if (fn["symbol"].get("abi", "") not in ("", "ABI0")
            or flow.flow.defs(up["id"], "SP") != {fn["id"]}
            or flow.flow.defs(down["id"], "SP") != {up["id"]}
            or any(ins["gaps"] or ins.get("traps") or ins.get("macro_id")
                   or ins.get("source_file") != fn.get("source_file") or ins["op"] in IMPLICIT_CALL_PSEUDOS
                   or ident != flow.order[-1] and (ins.get("flow") not in ("", "next")
                       or operation_of(ins["op"]) in ("call", "return", "jump", "branch"))
                   for ident, ins in flow.code.items())):
        return None
    try:
        for ins in (up, down):
            check_direct_effects(ins, ins["flow"])
        delta = _stack_addend(up)
        if (delta is not None and 0 <= delta <= local_bytes and _stack_addend(down) == -delta
                and all(literal_immediate(ins["operands"][0]["raw"]) == delta for ins in (up, down))):
            return up["id"], delta
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def _stack_local(flow, ident, access, local_bytes, stable_sp, entry_alignment, displaced):
    """反向累计相对入口 SP 的位移区间。只有整个区间的全部访问都在帧内才归为局部。"""
    address = access["address"]
    if not simple_address(address):
        return None
    symbol = address.get("symbol")
    bits = access["width_bits"]
    if flow.arch != "amd64" or bits <= 0 or access.get("lanes"):
        return None
    if symbol:
        # 具名 SP 相对局部帧上界寻址，裸 SP 相对当前栈顶寻址。
        if "inconsistent-stack-offset" in flow.code[ident]["gaps"]:
            return None
        if symbol.get("pseudo") != "SP" or not symbol.get("name") or address.get("base"):
            return None
        offset = local_bytes + address_offset(address)
        if not (0 <= offset and offset * 8 + bits <= local_bytes * 8):
            return None
        if _stack_depth(flow, ident) is not None:
            return {"offset": offset}
        return None
    low = address.get("offset", 0)
    base = address.get("base")
    if base == FRAME_POINTER and stable_sp and flow.flow.defs(ident, base) == {flow.function["id"]}:
        # 正帧序言先保存 BP 再分配局部区。只认入口定义。
        fn = flow.function
        offset = local_bytes + low
        if (not fn.get("possible_interior_entry") and plain_entry(fn)
                and "NOFRAME" not in (fn.get("text_flags") or ())
                and (fn.get("symbol") or {}).get("abi", "") in ("", "ABI0")
                and local_bytes % STACK_ALIGNMENT == 0 and stack_depth_in_range(fn, 0)
                and 0 <= offset and offset * 8 + bits <= local_bytes * 8):
            return {"offset": offset}
        return None
    if base == "SP":
        if displaced and flow.flow.defs(ident, "SP") == {displaced[0]}:
            ins = flow.code[ident]
            rule = lookup(ins["op"], ins["operands"], ins.get("encoding_evidence"))
            pos = access.get("operand")
            if (not rule or rule.memory_bit_index or rule.operation != _operation(ins)
                    or type(pos) is not int or not 0 <= pos < len(rule.roles)
                    or address != ins["operands"][pos] or not simple_load_address(address)
                    or access["access"] != rule.roles[pos] or access.keys() & {"mask", "stack_delta", "count_register"}
                    or type(bits) is not int or bits != rule.width_bits or bits != ins["width_bits"]
                    or ins.get("write_width_bits") != rule.write_width_bits
                    or low < 0 or (displaced[1] + low) * 8 + bits > local_bytes * 8):
                return None
            return {"offset": displaced[1] + low}
        depth = _stack_depth(flow, ident)
        delta = access.get("stack_delta", 0)
        if depth is not None:
            # 入栈先分配，出栈先读。普通访存不得越过当前 SP 或原局部帧上界。
            if delta <= depth and low >= min(delta, 0) and (low - depth) * 8 + bits <= local_bytes * 8:
                return {"offset": low - depth}
            return None
        if "stack_delta" in access:
            return None
        # 从函数内部进入时，可能绕过保存与对齐 SP 的操作，不能沿普通入口反推来源。
        if flow.function.get("possible_interior_entry"):
            return None
    if not local_bytes:
        return None
    return _stack_alias(flow, ident, base, low, bits, local_bytes, stable_sp, entry_alignment)


def _ascending_guard(flow, code):
    """从比较和条件边取得继续迭代的边类型、寄存器与正上界。"""
    if len(code) < 2:
        return
    compare, branch = code[-2:]
    guard = _RULES["ascending_index_guards"].get(branch["op"])
    if (not guard or _operation(branch) != "branch"
            or _operation(compare) != "compare" or compare["width_bits"] != 64
            or len(compare["operands"]) != 2 or not branch["reads"]
            or any(flow.flow.defs(branch["id"], f) != {compare["id"]} for f in branch["reads"])):
        return
    index = compare["operands"][guard[1]].get("register")
    limit = integer_immediate(compare["operands"][1 - guard[1]], compare)
    if index not in GPRS or index == "SP" or limit is None or not 0 < limit <= 0x7fffffff:
        return
    return guard[0], index, limit, compare


def _ascending_index(flow, loop, previous, back):
    """单块自循环中，比较指令使用本轮唯一递增后的值。出口必须恰好命中上界。"""
    block = loop["header"]
    if (block == flow.function["entry"] or len(loop["entries"]) != 1 or len(loop["exits"]) != 1
            or len(loop["back_edges"]) != 1 or loop["entries"][0]["from"] not in flow.reachable):
        return
    code = flow.blocks[block]["instructions"]
    if len(code) < 3 or any(i["gaps"] or unknown_memory(i) for i in code):
        return
    guard = _ascending_guard(flow, code)
    if not guard or back != [guard[0]]:
        return
    _, index, limit, compare = guard
    writers = [i for i in code if index in i["writes"]]
    if len(writers) != 1:
        return
    writer, = writers
    update = writer["id"]
    if (flow.single_register_write(update) != index or writer["width_bits"] != 64
            or index not in writer["reads"] or flow.flow.defs(compare["id"], index) != {update}):
        return
    op = _operation(writer)
    step = 1 if op == "inc" else _immediate(writer, 0) if op == "add" else None
    if step is None or not 0 < step <= 0x7fffffff:
        return

    pred = loop["entries"][0]["from"]
    tail = flow.blocks[pred]["instructions"][-1]
    if flow.single_register_write(tail["id"]) == index and _zeroing(tail):
        start, initial = 0, tail["id"]
    elif pred in previous:
        reg, initial, start, target = previous[pred]
        if reg != index or target != block:
            return
    else:
        return
    if (start >= limit or (limit - start) % step
            or flow.flow.defs(update, index) != {initial, update}):
        return
    previous[block] = index, update, limit, loop["exits"][0]["to"]
    return index, start, limit - step, update, initial


def _countdown_evidence(*instructions):
    """核对计数、步长和地址计算中使用的字面量及位移。"""
    for ins in instructions:
        for arg in ins["operands"]:
            if arg["kind"] == "immediate":
                value = integer_immediate(arg)
                if value is None or literal_immediate(arg.get("raw"), grouped=True) != value:
                    return False
            elif arg["kind"] == "memory":
                if not simple_load_address(arg, sp=True):
                    return False
            elif arg["kind"] != "register":
                return False
    return True


def _count_ceiling(flow, code, register, loops):
    """正计数可由常量给出，也可来自遇到上界即退出的倍增循环。其他出口只会提前结束。"""
    value = _loaded_multiplier(code, 64)
    if value is not None:
        return value
    if (_operation(code) != "shr" or code["width_bits"] != 64 or len(code["operands"]) != 2 or not _reads_destination(code)
            or (drop := _immediate(code, 0)) is None or not 0 < drop < 64):
        return
    defs = flow.flow.defs(code["id"], register)
    if len(defs) != 2 or not defs <= flow.code.keys():
        return
    initial, grow = sorted((flow.code[d] for d in defs), key=lambda i: _operation(i) == "shl")
    start = _loaded_multiplier(initial, 64)
    if (not start or (start >> drop) == 0 or _operation(grow) != "shl" or grow["width_bits"] != 64
            or len(grow["operands"]) != 2 or not _reads_destination(grow)
            or (shift := _immediate(grow, 0)) is None or not 0 < shift < 64
            or flow.flow.defs(grow["id"], register) != defs):
        return
    latch, dest = flow.block_of[grow["id"]], flow.block_of[code["id"]]
    for loop in loops:
        header = loop["header"]
        if (header == latch or loop["back_edges"] != [{"from": latch, "to": header}]
                or flow.successors(latch) != [(header, "jump")] or len(loop["entries"]) != 1
                or loop["entries"][0]["from"] != flow.block_of[initial["id"]]
                or loop["entries"][0]["to"] != header or dest in loop["blocks"]):
            continue
        body = set(loop["blocks"])
        if (flow.blocks[loop["entries"][0]["from"]]["instructions"][-1]["flow"] == "call"
                or flow.function["entry"] in body
                or any(e["from"] not in body for e in flow.function["edges"] if e.get("to") == dest)
                or any(i["gaps"] or register in i["writes"] and i["id"] != grow["id"]
                       for b in body for i in flow.blocks[b]["instructions"])):
            return
        guard = _ascending_guard(flow, flow.blocks[header]["instructions"])
        if not guard:
            return
        edge, index, cap, cmp = guard
        if (index != register or flow.flow.defs(cmp["id"], register) != defs
                or any((d in body) != (kind == edge) for d, kind in flow.successors(header))
                or start >= cap or not _countdown_evidence(initial, grow, cmp)):
            return
        # 只接受恰能到达守卫的序列。每次严格增加且不回绕，等值退出和大小比较都成立。
        while start < cap:
            start <<= shift
        if start == cap:
            return cap >> drop


def _countdown_slots(flow, loops, single, size):
    """单块循环先写一个完整元素，再递增栈指针别名并递减计数。只证明地址范围，不推断写入值。"""
    fn = flow.function
    if (not plain_entry(fn) or "NOFRAME" in (fn.get("text_flags") or ()) or fn.get("unproven_frame_offsets")
            or size % STACK_ALIGNMENT or not stack_depth_in_range(fn, 0)):
        return {}
    slots = {}
    for block, loop in single.items():
        code = flow.blocks[block]["instructions"]
        if (len(code) != 4 or len(loop["entries"]) != 1 or len(loop["exits"]) != 1
                or block == fn["entry"] or loop["exits"][0]["kind"] != "fallthrough"
                or (block, "taken") not in flow.successors(block)
                or any(i["gaps"] for i in code)):
            continue
        store, step, dec, branch = code
        if (not _zero_test(branch, False) or flow.flow.defs(branch["id"], "ZF") != {dec["id"]}
                or dec["width_bits"] != 64 or _stack_addend(dec) != -1 or step["width_bits"] != 64
                or store["writes"] or len(store["memory"]) != 1 or _operation(store) not in ("copy", "move")):
            continue
        access, site = store["memory"][0], store["id"]
        addr, bits = access["address"], access["width_bits"]
        base, count = flow.single_register_write(step["id"]), flow.single_register_write(dec["id"])
        if (access["access"] != "write" or access.get("lanes") or not simple_address(addr) or addr.get("symbol")
                or address_offset(addr) or bits <= 0 or bits % 8 or _stack_addend(step) != bits // 8
                or base == count or base not in GPRS or count not in GPRS or addr.get("base") != base):
            continue
        pred = loop["entries"][0]["from"]
        before = flow.blocks[pred]["instructions"]
        if any(i["gaps"] or "SP" in i["writes"] for i in before):
            continue
        pointers = flow.flow.defs(site, base)
        seeds = flow.flow.defs(dec["id"], count)
        if (len(pointers) != 2 or len(seeds) != 2 or pointers != flow.flow.defs(step["id"], base)
                or step["id"] not in pointers or dec["id"] not in seeds):
            continue
        origin, = pointers - {step["id"]}
        seed, = seeds - {dec["id"]}
        if (flow.block_of.get(origin) != pred or flow.block_of.get(seed) != pred
                or flow.flow.defs(origin, "SP") != {fn["id"]}):
            continue
        pointer = flow.code[origin]
        if (_operation(pointer) != "address" or pointer["write_width_bits"] != 64
                or bits != store["write_width_bits"] or not _countdown_evidence(flow.code[seed], pointer, store, step, dec)):
            continue
        limit = _count_ceiling(flow, flow.code[seed], count, loops)
        if not limit or limit * bits > size * 8:
            continue
        span = {"address": pointer["operands"][0], "width_bits": limit * bits}
        slot = _stack_local(flow, origin, span, size, True, 1, None)
        if slot and "offset" in slot:
            low = slot["offset"]
            slots[site] = {"offset_min": low, "offset_max": low + (limit - 1) * (bits // 8)}
    if slots:
        from cpg import reverse_postorder

        # 完整复核转移后才判断哪些块不能到达写点。可返回写点的路径必须有唯一标签行。
        incoming = direct_predecessors(fn, flow.blocks, conditional_only=False)
        if not incoming or not _verified_accesses(fn, flow.code.values(), registers=True):
            return {}
        if any(len(b["labels"]) > 1 for b in flow.blocks.values()):
            parents = {k: [e["from"] for e in edges] for k, edges in incoming.items()}
            parents[None] = [flow.block_of[i] for i in slots]
            if any(len(flow.blocks[k]["labels"]) > 1 for k in reverse_postorder(None, parents)[1:]):
                return {}
    return slots


def _bounded_countdown_index_slots(flow, loops, size):
    """固定帧内递减计数（DECQ/SUBQ $1 + JNS/JGE 等）与比例变址 `offset(SP)(idx*scale)` 栈局部访问。"""
    fn = flow.function
    guards = _RULES["countdown_index_guards"]
    slots = {}
    for loop in loops:
        header = loop["header"]
        entries, backs = loop.get("entries") or (), loop.get("back_edges") or ()
        if header == fn["entry"] or len(entries) != 1 or len(backs) != 1:
            continue
        pred, latch = entries[0]["from"], backs[0]["from"]
        body = set(loop["blocks"])
        if pred not in flow.reachable or pred in body or latch not in body:
            continue
        if (any(e.get("unresolved_reason") for e in fn["edges"] if e["from"] in body)
                or any(i["gaps"] or "SP" in i["writes"] or _operation(i) == "call" or i["op"] in IMPLICIT_CALL_PSEUDOS
                       for b in body for i in flow.blocks[b]["instructions"])):
            continue
        latch_ins = flow.blocks[latch]["instructions"]
        if len(latch_ins) < 2:
            continue
        dec, branch = latch_ins[-2], latch_ins[-1]
        if (dec["gaps"] or uses_high_byte(dec) or dec.get("width_bits") != 64 or dec.get("write_width_bits") != 64):
            continue
        idx = flow.single_register_write(dec["id"])
        if not idx or idx not in GPRS or idx == "SP":
            continue
        dec_op = _operation(dec)
        dec_args = dec.get("operands") or ()
        is_dec = (dec_op == "dec" and len(dec_args) == 1 and dec_args[0].get("kind") == "register"
                  and flow.unit(dec_args[0]["register"]) == idx)
        is_sub1 = (_stack_addend(dec) == -1 and len(dec_args) == 2
                   and dec_args[1].get("kind") == "register" and flow.unit(dec_args[1]["register"]) == idx)
        if not (is_dec or is_sub1):
            continue
        guard_edge = guards.get(branch["op"])
        succs = flow.successors(latch)
        if (not guard_edge or branch["gaps"] or branch.get("undefined_flag_inputs")
                or len(succs) != 2 or {k for _, k in succs} != {"taken", "fallthrough"}
                or any((dest in body) != (kind == guard_edge and dest == header) for dest, kind in succs)):
            continue
        flag_reads = [f for f in branch["reads"] if f in FLAGS]
        if (not flag_reads or any(f not in dec["writes"] or f in dec.get("undefined_flags", ())
                                  or flow.flow.defs(branch["id"], f) != {dec["id"]} for f in flag_reads)):
            continue
        if any(idx in i["writes"] and i["id"] != dec["id"] for b in body for i in flow.blocks[b]["instructions"]):
            continue
        defs = flow.flow.defs(dec["id"], idx)
        if len(defs) != 2 or dec["id"] not in defs:
            continue
        init_id, = defs - {dec["id"]}
        init_ins = flow.code.get(init_id)
        if (not init_ins or flow.block_of.get(init_id) != pred or init_ins["gaps"] or uses_high_byte(init_ins)
                or flow.single_register_write(init_id) != idx or _operation(init_ins) != "copy"
                or init_ins.get("width_bits") not in (32, 64) or init_ins.get("write_width_bits") not in (32, 64)):
            continue
        init_args = init_ins.get("operands") or ()
        if len(init_args) != 2 or init_args[0].get("kind") != "immediate":
            continue
        init_val = integer_immediate(init_args[0], init_ins)
        init_raw = init_args[0].get("raw", "")
        lit = literal_immediate(init_raw) if isinstance(init_raw, str) and init_raw.strip() else None
        if type(init_val) is not int or (lit is not None and lit != init_val) or not 0 <= init_val <= 0x7fffffff:
            continue
        for b in body:
            for ins in flow.blocks[b]["instructions"]:
                if b == latch and flow.position[ins["id"]] >= flow.position[dec["id"]]:
                    continue
                if len(ins["memory"]) != 1:
                    continue
                access = ins["memory"][0]
                address = access["address"]
                scale = address.get("scale", 1)
                offset = address.get("offset", 0)
                ident = ins["id"]
                if (address.get("base") != "SP" or address.get("index") != idx or scale not in (1, 2, 4, 8)
                        or address.get("symbol") or address.get("shift") or "stack_delta" in access
                        or access.get("lanes") or access["width_bits"] <= 0
                        or access["access"] not in ("read", "write", "read-write")
                        or type(offset) is not int or offset < 0
                        or flow.flow.defs(ident, idx) != defs or _stack_depth(flow, ident) != 0):
                    continue
                high = offset + init_val * scale
                if high * 8 + access["width_bits"] <= size * 8:
                    slots[ident] = {"offset_min": offset, "offset_max": high}
    return slots


def _indexed_frame_slots(flow, loops, size):
    """固定帧内的递增、递减计数及裸 SP 变址。每处地址独立核对完整访问宽度。"""
    if not size or flow.arch != "amd64" or flow.function.get("possible_interior_entry"):
        return {}
    slots = _bounded_countdown_index_slots(flow, loops, size)
    single = {row["header"]: row for row in loops if len(row["blocks"]) == 1}
    if not single:
        return slots
    slots.update(_countdown_slots(flow, loops, single, size))
    if (not any("SP" in i["reads"] and i["memory"] for i in flow.code.values())
            or any("SP" in i["writes"] for i in flow.code.values())
            or any(e.get("unresolved_reason") and e["from"] in flow.reachable for e in flow.function["edges"])):
        return slots
    back = defaultdict(list)
    for edge in flow.function["edges"]:
        if edge["from"] == edge.get("to"):
            back[edge["from"]].append(edge["kind"])
    previous = {}
    for block in sorted(single, key=lambda k: flow.position[flow.blocks[k]["instructions"][0]["id"]]):
        bounds = _ascending_index(flow, single[block], previous, back[block])
        if not bounds:
            continue
        index, start, last, update, initial = bounds
        for ins in flow.blocks[block]["instructions"]:
            ident = ins["id"]
            if ident == update:
                break
            if len(ins["memory"]) != 1:
                continue
            access = ins["memory"][0]
            address = access["address"]
            if (address.get("base") != "SP" or address.get("index") != index or address.get("symbol")
                    or address.get("shift") or address.get("scale", 1) != 1 or "stack_delta" in access
                    or access.get("lanes") or access["width_bits"] <= 0
                    or access["access"] not in ("read", "write", "read-write")
                    or flow.flow.defs(ident, index) != {initial, update} or _stack_depth(flow, ident) != 0):
                continue
            offset = address.get("offset", 0)
            if type(offset) is int and 0 <= start + offset and (last + offset)*8 + access["width_bits"] <= size*8:
                slots[ident] = {"offset_min": start + offset, "offset_max": last + offset}
    return slots


def _global_origin(symbol, offset):
    return None, {"kind": "global", "symbol": dict(symbol), "offset": offset,
                  "candidates": [], "offsets": [], "indirect": False, "ambiguous": False}


def _symbol_address(flow, ident, register=None):
    """沿唯一整字复制链回溯 SB 地址。结果写点从写指令开始，访存从其基址寄存器开始。"""
    if flow.arch != "amd64":
        return None
    verify = register is not None
    for _ in range(_LIMITS["address_hops"]):
        if register is not None:
            definitions = flow.flow.defs(ident, register)
            if len(definitions) != 1:
                break
            ident, = definitions
            if ident not in flow.code or flow.single_register_write(ident) != register:
                break
        ins = flow.code[ident]
        if ins["gaps"] or len(ins["operands"]) != 2 or ins.get("write_width_bits") != 64:
            break
        source, dest = ins["operands"]
        if verify:
            from effects import check_direct_effects
            if (not ident.startswith(flow.function["id"] + "/") or register not in GPRS or register == "SP"
                    or dest.get("raw") != register or dest.get("register") != register
                    or ins["flow"] not in ("", "next") or source["kind"] == "register" and (
                        source.get("register") not in GPRS or source.get("raw") != source.get("register"))):
                break
            check_direct_effects(ins, ins["flow"])
        if _operation(ins) == "address":
            symbol = source.get("symbol") or {}
            if (simple_address(source, allow_immediate=not verify) and not source.get("base")
                    and _global_symbol(symbol) and (not verify or simple_load_address(source, sb=True))):
                return {"instruction": flow.short(ident), "symbol": dict(symbol), "offset": address_offset(source)}
            break
        if (_operation(ins) != "copy" or ins["width_bits"] != 64 or ins.get("extension")
                or source.get("kind") != "register" or _reads_destination(ins)):
            break
        register = flow.unit(source["register"])
    return None


def _verified_accesses(fn, instructions, *, registers=False):
    """核对原文、操作数与可选原始字节，整条路径只复核一次编码上下文。"""
    from effects import _check_spelling
    encoded = False
    try:
        for ins in instructions:
            _check_spelling(ins, registers=registers)
            # 反向核对原文寄存器，避免把改写目的寄存器伪装成一次内存访问。
            if registers and any(a["kind"] != "register" and a["raw"].upper() in GPRS for a in ins["operands"]):
                return False
            if "encoding_evidence" in ins:
                encoded = True
                if not verified_instruction(ins):
                    return False
        return not encoded or encoding_context(fn)
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def _global_alias(flow, ident, address):
    """只有直线路径的 LEAQ、整字转存和定址读写可合并位移，不推断对象属性或容量。"""
    fn, ins = flow.function, flow.code[ident]
    base = address.get("base")
    if (flow.arch != "amd64" or base not in GPRS or base == "SP" or not plain_entry(fn)
            or fn.get("possible_interior_entry") or ins["gaps"] or address.get("kind") != "memory"
            or not simple_load_address(address) or len(ins["memory"]) != 1 or address not in ins["operands"]
            or not _verified_accesses(fn, (ins,))):
        return
    try:
        root = _symbol_address(flow, ident, base)
    except (KeyError, TypeError, ValueError, IndexError):
        return
    if not root:
        return
    start, end = flow.position.get(flow.long(root["instruction"])), flow.position[ident]
    if start is None or not 0 < end - start <= _LIMITS["address_hops"]:
        return
    for pos in range(start, end + 1):
        item = flow.code[flow.order[pos]]
        if (item.get("flow") not in ("", "next") or item.get("macro_id")
                or item.get("source_file") != fn.get("source_file") or not item["id"].startswith(fn["id"] + "/")):
            return
    offset = root["offset"] + address_offset(address)
    if not -(1 << 31) <= offset < (1 << 31):
        return
    symbol = root["symbol"]
    if offset:
        symbol["offset"] = offset
    else:
        symbol.pop("offset", None)
    return _global_origin(symbol, offset)


def symbol_returns(fn, flow, frame):
    """计划复算仅在有取址证据时重查写点，复用当前图的值流与槽位识别。"""
    frame = applicable_frame(fn, frame)
    if not frame or not frame.get("results") or not any(
        _operation(ins) == "address" and ins["operands"] and _global_symbol(ins["operands"][0].get("symbol") or {})
        for block in fn["blocks"] for ins in block["instructions"]
    ):
        return []
    return [s for s in _sinks(FunctionFlow(fn, flow), frame)["abi_returns"] if s.get("symbol_address")]


def _straight_frame(flow, frame):
    """只在普通入口、整个函数按文本顺序直达返回时依赖局部槽值。"""
    fn, blocks = flow.function, flow.function["blocks"]
    sym, edges = fn.get("symbol") or {}, fn.get("edges") or []
    if (not frame or frame.get("complete") is not True or fn.get("possible_interior_entry")
            or not plain_entry(fn) or "NOFRAME" in (fn.get("text_flags") or ())
            or sym.get("linkage") != "package" or sym.get("package") or sym.get("static") or sym.get("offset")
            or fn.get("args_size_omitted") or not matches_arg_size(fn, frame_extent(frame))
            or not stack_depth_in_range(fn, 0) or frame_bytes(fn) % STACK_ALIGNMENT
            or len(edges) != len(blocks) or len(flow.reachable) != len(blocks)
            or fn["entry"] != blocks[0]["id"] or not resolved_exit(edges[-1:], blocks[-1], "return")
            or _operation(blocks[-1]["instructions"][-1]) != "return"):
        return False
    if not all(e["kind"] == "next" and e["from"] == a["id"] and e.get("to") == b["id"]
               and not e.get("unresolved_reason") and not e.get("target_kind")
               and flow.block_number(a["id"]) < flow.block_number(b["id"])
               for e, a, b in zip(edges, blocks, blocks[1:])):
        return False
    # 排除重叠写、寄存器改写时也依赖中间指令，包括重载到实际访问之间的指令。
    return _verified_accesses(fn, flow.code.values(), registers=True)


def _saved_pointer(flow, frame, store, load):
    """由同址保存点回查直接 FP 指针载入。只沿保存时的寄存器定义回溯。"""
    sp = flow.flow.defs(store, "SP")
    write = flow.code[store]
    reg = write["operands"][0].get("register")
    defs = flow.flow.defs(store, reg)
    if len(sp) != 1 or sp != flow.flow.defs(load, "SP") or len(defs) != 1:
        return None
    read = flow.code.get(next(iter(defs)))
    if not read or not _frame_transfer(flow, read, write, 8):
        return None
    src = read["operands"][0]
    slot = _frame_slot(frame, "params", src)
    if slot and _param_kind(slot, src) in _POINTER_KINDS and simple_load_address(src):
        return store, reg
    return None


def _local_word(ins, access, stack, local_bytes):
    """仅直接裸 SP 的整字保存和读取能参与转发，精确偏移由 _stack_local 证明。"""
    off = stack.get("offset")
    if (type(off) is not int or off % 8 or not 0 <= off <= local_bytes - 8
            or ins["gaps"] or ins["op"] not in _RULES["frame_copy_moves"] or len(ins["memory"]) != 1
            or len(ins["operands"]) != 2 or ins.get("width_bits") != 64 or ins.get("write_width_bits") != 64
            or access["width_bits"] != 64 or access["address"].get("base") != "SP"
            or not simple_load_address(access["address"])):
        return None
    return off


def _sinks(flow, frame, loops=()):
    """分类全部可观察写入：ABI 返回槽写入、经指针参数的业务状态写入，以及带变址的表访问。"""
    result = {"abi_returns": [], "state_writes": [], "indexed_accesses": []}
    local_bytes = frame_bytes(flow.function) or 0
    saved = None
    spills, reloads, can_forward = {}, {}, None
    # 多来源证明要求帧基固定，防止写点落在已释放的区间。
    writers = [ins for ins in flow.code.values() if "SP" in ins["writes"]] if local_bytes else []
    stable_sp = bool(local_bytes) and not writers
    displaced = None
    if (len(writers) == 2 and [_operation(ins) for ins in writers] == ["add", "sub"]
            and all(ins.get("width_bits") == ins.get("write_width_bits") == 64 for ins in writers)):
        can_forward = _straight_frame(flow, frame)
        if can_forward:
            displaced = _sp_displacement(flow, *writers, local_bytes)
    indexed = _indexed_frame_slots(flow, loops, local_bytes) if stable_sp else {}
    fn = flow.function
    entry_alignment = 1
    if (local_bytes and not stable_sp and local_bytes % STACK_ALIGNMENT == 0
            and frame and frame.get("complete") and eligible_frame(fn) == local_bytes
            and fn["symbol"].get("linkage") == "package" and not fn["symbol"].get("static")
            and not fn.get("macro_incomplete")
            and not any(e.get("unresolved_reason") or e.get("target_kind") in ("indirect", "pc-relative")
                        for e in fn.get("edges", ()))):
        entry_alignment = STACK_ALIGNMENT
    for ident in flow.order:
        ins = flow.code[ident]
        if (ins["gaps"] or ins.get("macro_id")
                or ins.get("source_file") != fn.get("source_file")):
            can_forward = False
            reloads.clear()
        elif spills and "SP" in ins["writes"]:
            spills.clear()
        for access in ins["memory"]:
            if access["access"] == "prefetch":
                continue
            address = access["address"]
            resolved = _resolved_result_slot(flow, frame, ident, address)
            slot = resolved[0] if resolved else _frame_slot(frame, "params", address)
            mode, bits = access["access"], access["width_bits"]
            if slot:
                writing = "write" in mode
                if writing:
                    can_forward = False
                if not writing and not _fixed_fp_access(frame, ins, access):
                    continue
                fp_offset = resolved[1] if resolved else address_offset(address)
                start, inside, beyond = _slot_bounds(slot, fp_offset, bits)
                if resolved and writing:
                    store = {"instruction": flow.short(ident), "result": slot["name"],
                             "offset": start, "width_bits": bits, "slot_bits": slot["size"] * 8}
                    if start == 0 and store["slot_bits"] == store["width_bits"] == 64:
                        if origin := _symbol_address(flow, ident):
                            store["symbol_address"] = origin
                    result["abi_returns"].append(store)
                # 读改写只记一次，沿用参数写宽度未知时的保守处理。
                if beyond or (not resolved and not inside):
                    evidence = {"instruction": flow.short(ident), "slot": slot["name"],
                                "group": "results" if resolved else "params",
                                "width_bits": bits, "slot_bits": slot["size"] * 8}
                    if mode != "write":  # 保持已有纯写诊断格式。
                        evidence["access"] = mode
                    result.setdefault("slot_overflows", []).append(evidence)
                continue
            if (_fixed_fp_access(frame, ins, access) and isinstance(frame.get("params"), list)
                    and isinstance(frame.get("results"), list)):
                # 起点在帧外或对齐填充内。无对应槽，保留下方的数据读和状态写。
                result.setdefault("slot_overflows", []).append({
                    "instruction": flow.short(ident), "group": "frame", "access": mode,
                    "fp_offset": address_offset(address), "width_bits": bits,
                })
            if data_index(address):
                result["indexed_accesses"].append({"instruction": flow.short(ident), "access": access["access"],
                                                   "width_bits": access["width_bits"], "index": address.get("index")})
            stack = _stack_local(flow, ident, access, local_bytes, stable_sp,
                                 entry_alignment, displaced)
            # 对齐整字之间必不重叠。其余写入可能覆盖已存的槽或尚未读取的 FP 参数。
            if local_bytes and can_forward is not False:
                off = _local_word(ins, access, stack, local_bytes) if stack else None
                if mode == "write" and off is not None:
                    spills[off] = ident
                elif "write" in mode:
                    can_forward = False
                elif mode == "read" and off in spills:
                    if can_forward is None:
                        can_forward = _straight_frame(flow, frame)
                    if can_forward and (source := _saved_pointer(flow, frame, spills[off], ident)):
                        reloads[ident] = source
            if stack is None and indexed:
                stack = indexed.get(ident)
            if stack is None and not local_bytes and address.get("base") == "SP":
                if saved is None:
                    saved = _saved_stack(flow, frame)
                stack = _saved_stack_slot(flow, ident, access, saved)
            variable = {key: access[key] for key in ("element_bits", "count_register", "direction_flag", "lanes", "mask")
                        if key in access}
            if stack is None:
                through, origin = _address_origin(flow, ident, address, frame, reloads)
                multi = (list(origin["candidates"])
                         if origin.get("kind") == "multi-param" and origin.get("candidates") else None)
                extra_origin = {"through_params": multi} if multi else {}
                if "read" in access["access"]:
                    result.setdefault("data_reads", []).append({
                        "instruction": flow.short(ident), "width_bits": access["width_bits"],
                        "through_param": through, **extra_origin, "origin": origin, **variable,
                    })
            if "write" in access["access"] and stack is not None:
                # 栈上局部暂存既不是 ABI 结果，也不是外部状态。
                result.setdefault("stack_writes", []).append({
                    "instruction": flow.short(ident), "width_bits": access["width_bits"],
                    **stack,
                })
            elif "write" in access["access"]:
                result["state_writes"].append({
                    "instruction": flow.short(ident),
                    "width_bits": access["width_bits"],
                    "through_param": through,
                    **extra_origin,
                    "origin": origin, **variable,
                })
    return result


def _exit_returns(flow, frame):
    """对每个正常出口核对是否写全了 ABI 结果槽。

    正向必经分析：块入口"一定已写"的字节是各前驱出口的交集，函数入口为空集；块内写入并入出口。
    每个结果槽用位图记录，只覆盖了槽内一部分的写回不算写全。
    单列跳出函数的指令。缺帧、无正常出口或仍须核对外跳目标时，不推断结果已写全。
    """
    slots = (frame or {}).get("results") or []
    results = [slot["name"] for slot in slots]
    summary = {
        "results": [
            {"name": slot["name"], "type": slot.get("type", ""), "size": slot["size"]}
            for slot in slots
        ],
        "frame_complete": bool(frame) and bool(frame.get("complete", True)),
        "exits": [],
        "tail_exits": [],
        "all_exits_return": None,
    }
    if not flow.code:
        return summary
    reachable = [block for block in flow.blocks if block in flow.reachable]
    instructions = {block: flow.blocks[block]["instructions"] for block in reachable}
    # 可达前驱和外跳只取决于控制流，不随写入集合变化。CALL 的返回路径由 next 边表示。
    previous = defaultdict(list)
    tails = set()
    for edge in flow.function.get("edges") or []:
        src, dst = edge["from"], edge.get("to")
        if src not in instructions:
            continue
        if dst in instructions:
            previous[dst].append(src)
        elif edge["kind"] in ("jump", "taken") and dst not in flow.blocks:
            tails.add(src)
    summary["tail_exits"] = [flow.short(instructions[b][-1]["id"]) for b in reachable if b in tails and instructions[b]]
    if not summary["frame_complete"]:
        return summary
    whole = {slot["name"]: (1 << slot["size"]) - 1 for slot in slots}
    written = {
        block: [(name, ((1 << inside) - 1) << start)
                for ins in instructions[block] for access in ins["memory"] if "write" in access["access"]
                for resolved in [_resolved_result_slot(flow, frame, ins["id"], access["address"])] if resolved
                for slot, fp_offset in [resolved]
                for name in [slot["name"]]
                for start, inside, _ in [_slot_bounds(slot, fp_offset, access["width_bits"])] if inside]
        for block in reachable
    }
    # 乐观初值：先假设每块出口都已写全，迭代中收缩到真实的一定已写字节。
    covered = {block: dict(whole) for block in reachable}

    def before_block(block):
        """返回块入口一定已写的字节。函数入口尚无写入，即使有回边指向它也一样。"""
        if block == flow.function["entry"] or not previous[block]:
            return {}
        certain = dict(whole)
        for parent in previous[block]:
            certain = {name: mask & covered[parent].get(name, 0) for name, mask in certain.items()}
        return certain

    def after_block(block):
        certain = before_block(block)
        for name, mask in written[block]:
            certain[name] = certain.get(name, 0) | mask
        return certain

    changed = True
    while changed:
        changed = False
        for block in reachable:
            certain = after_block(block)
            if certain != covered[block]:
                covered[block] = certain
                changed = True
    for block in reachable:
        # RET 总是基本块的最后一条指令，块内其余写入都在它之前。
        if instructions[block] and instructions[block][-1].get("flow") == "return":
            summary["exits"].append({
                "instruction": flow.short(instructions[block][-1]["id"]),
                "missing": sorted(name for name, mask in whole.items() if covered[block].get(name, 0) != mask),
            })
    summary["exits"].sort(key=lambda exit_: (int(exit_["instruction"].split("/")[0][1:]), int(exit_["instruction"].rsplit("/i", 1)[1])))
    # 没有写全的槽保留它的写回指令与槽内区间，供逐槽核对。
    incomplete = {name for exit_ in summary["exits"] for name in exit_["missing"]}
    if incomplete:
        summary["all_exits_return"] = False
    elif summary["exits"] and not tails:
        summary["all_exits_return"] = True
    summary["partial_writes"] = [
        {"instruction": flow.short(ident), "result": slot["name"], "offset": start, "width_bits": inside * 8,
         "slot_bits": slot["size"] * 8}
        for ident in flow.order for access in flow.code[ident]["memory"] if "write" in access["access"]
        for resolved in [_resolved_result_slot(flow, frame, ident, access["address"])] if resolved
        for slot, fp_offset in [resolved] if slot["name"] in incomplete
        for start, inside, _ in [_slot_bounds(slot, fp_offset, access["width_bits"])]
    ]
    return summary


def _result_values(flow, frame):
    """每个结果槽的全部写回指令，以及读取值是否为常量；用于核对布尔等取值约定。"""
    values = {}
    for store, name, slot, width in _result_stores(flow, frame):
        values.setdefault(name, []).append({
            "instruction": flow.short(store), "width_bits": width, "slot_bits": slot["size"] * 8,
            "constant": _constant_source(flow, store),
        })
    return values


def build_regions(function, flow, facts, frame=None):
    """沿自然循环整理关键区域：入口、出口条件、循环携带值、直接成员与嵌套循环、区域内的写入点与操作事实。"""
    loops = [region for region in function.get("regions") or [] if region.get("kind") == "loop"]
    sinks = _sinks(flow, frame, loops)
    nested = defaultdict(list)
    for loop in loops:
        for other in loops:
            if other is not loop and loop["header"] in other["blocks"]:
                nested[other["id"]].append(loop)
    regions = []
    for loop in loops:
        members = set(loop["blocks"])
        nested_blocks = sorted({block for inner in nested[loop["id"]] for block in inner["blocks"]})
        for block in nested_blocks:
            members.discard(block)
        inside = [ident for ident in loop["instructions"] if flow.block_of.get(ident) in members]
        regions.append({
            "id": loop["id"],
            "kind": "loop",
            "header": loop["header"],
            "blocks": sorted(members),
            "block_count": len(members),
            "all_blocks": sorted(loop["blocks"]),
            "nested": [inner["id"] for inner in nested[loop["id"]]],
            "nested_blocks": nested_blocks,
            "entries": [entry["from"] for entry in loop["entries"] if entry.get("from") not in members],
            "exit_conditions": [flow.short(item) for item in (loop.get("loop_domain") or {}).get("conditions", [])],
            "exits": [{"from": exit_["from"], "kind": exit_["kind"]} for exit_ in loop["exits"]],
            "loop_carried": loop["loop_carried"],
            "live_in": loop["live_in"],
            "live_out": loop["live_out"],
            "instruction_ids": inside,
            "instruction_count": len(inside),
            "sinks": {
                "abi_returns": [item for item in sinks["abi_returns"] if _in_blocks(flow, item["instruction"], members)],
                "state_writes": [item for item in sinks["state_writes"] if _in_blocks(flow, item["instruction"], members)],
            },
            "operations": [],
            "gaps": [gap for gap in loop.get("gaps", []) if gap.get("block") in members or gap.get("instruction") in inside],
            "source": loop.get("source"),
        })
    regions.sort(key=lambda region: (len(region["blocks"]), region["id"]))
    return regions, sinks, loops


def _in_blocks(flow, short_id, members):
    ident = f"{flow.function['id']}/{short_id}"
    return flow.block_of.get(ident) in members


def select_site(sites, wanted, site_id=None):
    """把 `slice-<wanted>` 解析到唯一站点：先按站点 ID，再按操作名。

    一个操作名对应多个站点且未给出站点 ID 时不选择，由调用方列出全部候选；`brief.py` 的区域查询与
    `plan9_plan.py` 的计划校验共用这一条匹配规则。
    """
    candidates = [fact for fact in sites if wanted in (fact.get("site_id"), fact["operation"])
                  and (not site_id or fact.get("site_id") == site_id)]
    return candidates[0] if len(candidates) == 1 else None


def slice_extent(flow, fact):
    """切片的完整范围：证据指令加它们读取值的到达定义、所在块、输入值和切片外的消费者，均不截断。

    `slice_of` 的摘要展示和 `brief.py --region` 的按需回查共用这份计算，保证两者对切片范围的理解一致。
    """
    evidence = [f"{flow.function['id']}/{short}" for short in fact.get("evidence", []) if f"{flow.function['id']}/{short}" in flow.position]
    body = set(evidence)
    for ident in evidence:
        for value in flow.code[ident]["reads"]:
            body.update(flow.defs(ident, value))
    inputs, consumers = set(), set()
    for ident in body:
        for value in flow.code[ident]["reads"]:
            for definition in flow.defs(ident, value):
                if definition not in body:
                    inputs.add(value)
        for value in flow.code[ident]["writes"]:
            consumers.update(use for use in flow.uses(ident, value) if use not in body)
    return {
        "instructions": sorted(body, key=flow.position.get),
        "blocks": sorted({flow.block_of[ident] for ident in body}),
        "inputs": sorted(value for value in inputs if flow.is_register(value)),
        "consumers": sorted(consumers, key=flow.position.get),
        "source": _source_range(flow, body),
    }


def slice_of(flow, fact):
    """把一条操作事实整理成切片：证据指令、其前驱定义、输出与切片外的消费者。

    摘要展示只保留前 24 条指令和前 12 个消费者；完整集合始终可由 `slice_extent` 重算，不得把截断当作全集。
    """
    extent = slice_extent(flow, fact)
    return {
        "id": "slice-" + fact["site_id"],
        "kind": "slice",
        "operation": fact["operation"],
        "site_id": fact["site_id"],
        "blocks": extent["blocks"],
        "instructions": [flow.short(ident) for ident in extent["instructions"]][:24],
        "inputs": extent["inputs"],
        "consumers": [flow.short(ident) for ident in extent["consumers"]][:12],
        "source": extent["source"],
    }


def _source_range(flow, idents):
    lines = [flow.code[ident]["line"] for ident in idents]
    return {"file": flow.function["file"], "first_line": min(lines), "last_line": max(lines)} if lines else None


def frame_extent(frame):
    """ABI0 参数及返回槽的最远末端。槽位已计入结果区前的对齐，不补齐尾部。"""
    return max((s["offset"] + s["size"] for group in ("params", "results") for s in frame.get(group) or ()), default=0)


def applicable_frame(function, frame):
    """宿主帧按 ABI0 的 FP 布局给出，只对 ABI0 入口成立；寄存器 ABI 的入口不借用参数名和结果槽。

    消费宿主帧的入口统一经过这里，避免非 ABI0 入口把 ABI0 布局当作槽位证据。
    """
    if function.get("unproven_frame_offsets") or function.get("symbol", {}).get("abi", "") not in ("", "ABI0"):
        return None
    return frame


def data_tables(fn, data_reads):
    """把函数引用的只读静态表整理成结构化条目：小端十六进制内容、整型视图和引用站点的偏移与位宽。

    表内容由 Go 侧按文件提取并挂在 `static_bytes` 上，只含同一文件内以字面量完整初始化的 RODATA 表。
    引用站点直接取 `_sinks` 已记录的全局读取，整型视图只提供能整除表长的位宽。
    """
    reads = [read for read in data_reads or () if (read.get("origin") or {}).get("kind") == "global"]
    tables = []
    for name, hex_bytes in sorted((fn.get("static_bytes") or {}).items()):
        raw = bytes.fromhex(hex_bytes)
        refs = []
        for read in reads:
            origin = read["origin"]
            symbol = origin.get("symbol") or {}
            # 同文件可能有同名的外部符号，只关联静态 `<>` 表自己的读取。
            if symbol.get("name") == name and symbol.get("static") is True:
                refs.append({"op": read["instruction"], "offset": origin.get("offset", 0),
                             "width_bits": read.get("width_bits")})
        refs.sort(key=lambda ref: (int(ref["op"].split("/")[0][1:]), int(ref["op"].rsplit("/i", 1)[1])))
        views = {}
        for bits in (8, 16, 32, 64):
            width = bits // 8
            if len(raw) % width == 0:
                views[f"u{bits}"] = [int.from_bytes(raw[i:i + width], "little") for i in range(0, len(raw), width)]
        tables.append({"symbol": name, "size": len(raw), "hex": hex_bytes, "refs": refs, **views})
    return tables


def analyze(function, flow, frame=None, *, include_slices=True):
    """对一个汇编函数求操作事实、关键区域、可观察写入与出口返回；非 amd64、没有可达指令或构建下不生效时只返回空结果。"""
    frame = applicable_frame(function, frame)
    empty = {"results": [], "frame_complete": bool(frame) and bool(frame.get("complete", True)), "exits": [], "tail_exits": [],
             "all_exits_return": None, "oversized": [], "result_values": {}}
    if function.get("goarch") != "amd64" or not function.get("reachable_blocks") or function.get("build_active") is False:
        return {"facts": [], "regions": [], "sinks": _empty_sinks(), "exits": empty}
    reachable = set(function["reachable_blocks"])
    required = {"id", "reads", "writes", "memory"}
    complete = all(
        required <= ins.keys()
        for block in function["blocks"] if block["id"] in reachable
        for ins in block["instructions"]
    )
    if not complete:
        # 冻结或手工构造的 CPG 可能没有数据流标注，此时不产出事实，也不猜测。
        return {"facts": [], "regions": [], "sinks": _empty_sinks(), "exits": empty}
    ff = FunctionFlow(function, flow)
    frame = _stable_value_fields(ff, frame)
    facts = _hash_facts(ff, frame) + _first_difference_facts(ff) + _code_pack_facts(ff) + _compare_equal_facts(ff)
    facts += _byte_transfer_facts(ff, frame) + _permutation_facts(ff, frame) + _array_xor_facts(ff, frame)
    facts += whole_facts(ff, frame, _WHOLE)
    regions, sinks, loops = build_regions(function, ff, facts, frame)
    facts += _search_facts(ff, frame, loops) + _accumulate_facts(ff, frame, loops) + _lookup_facts(ff)
    seen = defaultdict(int)
    by_block = defaultdict(set)
    for fact in facts:
        anchor = ff.short(fact["anchor"])
        if regions:
            by_block[ff.block_of.get(ff.long(anchor))].add(fact["operation"])
        seen[anchor] += 1
        fact["anchor"] = anchor
        fact["site_id"] = f"{fact['operation']}@{anchor}" + (f"#{seen[anchor]}" if seen[anchor] > 1 else "")
        if include_slices:
            fact["slice"] = slice_of(ff, fact)
    # 只合并直接成员。共享同一块的非嵌套区域都保留该块的操作。
    for region in regions:
        region["operations"] = sorted({op for block in region["blocks"] for op in by_block.get(block, ())})
    exits = _exit_returns(ff, frame)
    # 写回越过结果槽末端：按槽内起点算，宽度等于槽宽但从槽中间开始的写同样越界。
    exits["oversized"] = [
        {"instruction": item["instruction"], "result": item["result"], "width_bits": item["width_bits"], "slot_bits": item["slot_bits"]}
        for item in sinks["abi_returns"] if item["offset"] * 8 + item["width_bits"] > item["slot_bits"]
    ]
    exits["result_values"] = _result_values(ff, frame)
    return {"facts": facts, "regions": regions, "sinks": sinks, "exits": exits}
