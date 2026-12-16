"""汇编函数的值流切片、操作事实与区域划分。

在代码属性图的到达定义边上做前向、反向追踪，把"哪个值流向哪个写入点"整理成脚本可以核对的事实。
每条事实描述一处计算站点（位置哈希、校验累加、首次差异、查表拼位、相等比较、累加归约、字节查找、
按索引取表），带独立的站点 ID，同一函数里的同类操作不合并属性。
区域描述循环的边界、出口条件和可观察结果（ABI 返回槽写入与业务状态写入分开标注），
出口分析给出每个正常出口是否写全了结果槽。
追踪遇到未建模指令即停止并记为缺口，不做语义猜测。
"""

import re
from collections import defaultdict, deque

SIZE_BITS = {"B": 8, "W": 16, "L": 32, "Q": 64}
CRC_HASH = re.compile(r"^CRC32([BWLQ])$")
CRC_STEP = re.compile(r"^CRC32[BWLQ]$")
VECTOR_EQUAL = re.compile(r"^V?PCMPEQ([BWDQ])$")
BIT_SCAN = re.compile(r"^(?:BSF|BSR|TZCNT|LZCNT)([BWLQ])$")
VARIABLE_LEFT_SHIFT = re.compile(r"^(?:V?PSLLV[WDQ]|SHL[BWLQ]|SHLX[BWLQ]|SHLD[BWLQ])$")
IMMEDIATE_RIGHT_SHIFT = re.compile(r"^(?:V?PSRL[WDQ]|SHR[BWLQ])$")
ACCUMULATE = re.compile(r"^(?:V?(?:P?OR|PXOR|PADD|PADDD|PADDQ)[A-Z]*|XOR[BWLQ]|ADD[BWLQ])$")
SCALAR_COMPARE = re.compile(r"^(?:CMP|TEST)[BWLQ]$")
SCALAR_ARITHMETIC = re.compile(r"^(ADD|ADC|ADCX|ADOX|SUB|SBB|XOR|OR|AND|IMUL)([BWLQ])$")
VECTOR_ARITHMETIC = re.compile(r"^V?P(ADD|SUB|XOR|OR|AND)([BWDQ])?$")
BITWISE_NOT = re.compile(r"^NOT[BWLQ]$")
# 通用寄存器名：排除标志位与栈指针，向量寄存器在 CPG 里统一成 Z 编号。
_GPR = {
    "amd64": re.compile(r"^(?:[ABCD]X|[SD]I|BP|R\d+)$"),
    "arm64": re.compile(r"^R\d+$"),
}
_VECTOR = re.compile(r"^[VFZ]\d+$")
MAX_SITES = 8
# 条件分支在两操作数相等（ZF=1）时是否跳转（Go 汇编助记符），决定字节查找的"命中"走哪条边。
_EQUAL_TAKEN = frozenset({"JEQ", "JZ", "JLE", "JLS", "JGE", "JCC", "JHS"})
_EQUAL_FALLTHROUGH = frozenset({"JNE", "JNZ", "JG", "JGT", "JHI", "JL", "JLT", "JLO", "JCS"})
_SCALAR_COMBINE = {"ADD": "add", "ADC": "add", "ADCX": "add", "ADOX": "add", "SUB": "sub", "SBB": "sub",
                   "XOR": "xor", "OR": "or", "AND": "and", "IMUL": "mul"}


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
        if name and re.fullmatch(r"[XYZVF]\d+", name):
            return "Z" + name[1:]
        return name

    def is_register(self, name):
        """判断值名是否为数据或向量寄存器（不含标志位）。"""
        return bool(_GPR[self.arch].fullmatch(name) or _VECTOR.fullmatch(name))

    def is_gpr(self, name):
        return bool(_GPR[self.arch].fullmatch(name))

    def short(self, ident):
        """把完整指令 ID 缩写成 `块/序号`，供摘要引用。"""
        return ident.rsplit("/", 2)[-2] + "/" + ident.rsplit("/", 1)[-1]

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
        """返回基本块的后继 `(目标块, 边类型)`；跳出函数的目标为空串。"""
        return [(edge.get("to") or "", edge["kind"]) for edge in self.function.get("edges") or [] if edge["from"] == block]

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
            loads = any(access["access"] == "read" for access in ins["memory"]) and not ins["op"].startswith("LEA")
            if loads and value not in ins["reads"]:
                continue
            sources = [value] if loads else [source for source in ins["reads"] if flow.is_register(source) and source != "SP"]
            for source in sources:
                queue.append((definition, source, path + [definition]))


def _immediate(ins, index):
    """返回操作数里的立即数，并按目标运算宽度还原成有符号值。"""
    operand = ins["operands"][index] if len(ins["operands"]) > index else {}
    value = operand.get("value")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    width = SIZE_BITS.get(ins["op"][-1], 64) if ins["op"][-1] in SIZE_BITS else 64
    limit = 1 << (width - 1)
    return value - (1 << width) if value >= limit and value < (1 << width) else value


def _zeroing(ins):
    """判断指令是否把目标寄存器清零（自异或或装入立即数 0）。"""
    operands = ins["operands"]
    if ins["op"].startswith("XOR") and len(operands) == 2 and operands[0].get("register") == operands[1].get("register"):
        return True
    return ins["op"].startswith("MOV") and _immediate(ins, 0) == 0 and len(operands) == 2


def _hash_multiplier(flow, ins):
    """返回乘法哈希使用的常量：立即数或经 MOV 装入的不小于 2^16 的奇数。"""
    operands = ins["operands"]
    for index, operand in enumerate(operands):
        value = _immediate(ins, index)
        if value is None and operand.get("kind") == "register":
            for definition in flow.defs(ins["id"], operand["register"])[:2]:
                value = _immediate(flow.code[definition], 0)
        if value is not None and value >= 1 << 16 and value % 2 == 1:
            return value
    return None


def _hash_sites(flow):
    """找出哈希计算点：累加器清零后的 CRC32，或乘以大奇数常量的 IMUL。"""
    sites = []
    for ident in flow.order:
        ins = flow.code[ident]
        operands = ins["operands"]
        if match := CRC_HASH.fullmatch(ins["op"]):
            if len(operands) != 2 or operands[1].get("kind") != "register":
                continue
            # 累加器清零起始的 CRC 是纯哈希；从参数或上一次 CRC 带入的累加器可能是校验和。
            accumulator = operands[1]["register"]
            zero = [d for d in flow.defs(ident, accumulator) if _zeroing(flow.code[d])]
            sites.append({"kind": "crc32c", "instruction": ident, "zero": zero[0] if zero else None, "out": accumulator,
                          "key_bits": SIZE_BITS[match[1]], "init": "zero" if zero else "carried"})
        elif ins["op"] in {"IMULL", "IMULQ"} and operands and operands[-1].get("kind") == "register":
            constant = _hash_multiplier(flow, ins)
            if constant is not None:
                sites.append({"kind": "multiply", "instruction": ident, "zero": None, "out": operands[-1]["register"],
                              "key_bits": SIZE_BITS[ins["op"][-1]], "constant": constant, "init": "unknown"})
    return sites


def _table_accesses(flow, site, max_hops=6):
    """沿哈希结果向前找以它（或其掩码、移位结果）作变址的访存，返回访存与沿途的掩码立即数。"""
    found, masks = [], []
    for use, value, path in forward(flow, site["instruction"], site["out"], max_hops):
        ins = flow.code[use]
        if ins["op"].startswith(("AND", "SHR")) and _immediate(ins, 0) is not None:
            masks.append(_immediate(ins, 0))
        for access in ins["memory"]:
            address = access["address"]
            if access["access"] != "prefetch" and address.get("index") and value in (
                _unit_name(address.get("index")), _unit_name(address.get("base"))
            ):
                found.append({"instruction": use, "path": path + [use], "access": access["access"],
                              "width_bits": access["width_bits"], "base": address.get("base")})
    return found, masks


def _position_hash_fact(flow, site, accesses, masks):
    """把一处哈希及其表访问整理成位置哈希事实，记录键宽、初值、表项位宽、读写次序与基址寄存器。"""
    order = sorted((access["instruction"], access) for access in accesses)
    reads = [ident for ident, access in order if "read" in access["access"]]
    writes = [ident for ident, access in order if "write" in access["access"]]
    evidence = [item for item in ([site["zero"], site["instruction"]] if site["zero"] else [site["instruction"]])]
    evidence += [ident for ident in order[0][1]["path"] if ident not in evidence]
    evidence += [ident for ident in (reads[:1] + writes[:1]) if ident not in evidence]
    return {
        "operation": "hash-table-index",
        "anchor": site["instruction"],
        "hash": site["kind"],
        "key_bits": site["key_bits"],
        "accumulator_init": site["init"],
        "table_elem_bits": sorted({access["width_bits"] for access in accesses}),
        "table_base": sorted({access["base"] for access in accesses if access["base"]}),
        "reads": len(reads),
        "writes": len(writes),
        # 先读后写：同一桶先读出旧值，再写回新位置。
        "first_access": "read" if reads and (not writes or reads[0] < writes[0]) else "write",
        "masks": sorted(set(masks)),
        "evidence": [flow.short(ident) for ident in evidence[:MAX_SITES]],
    }


def _frame_slot(frame, group, address):
    """按偏移判断某次 FP 相对访存落在哪个参数或返回值槽位。"""
    symbol = address.get("symbol") or {}
    if not frame or symbol.get("pseudo") != "FP":
        return None
    offset = address.get("offset", symbol.get("offset", 0))
    for slot in frame.get(group) or []:
        if slot["offset"] <= offset < slot["offset"] + slot["size"]:
            return slot
    return None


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
        if CRC_STEP.fullmatch(ins["op"]):
            continue  # 上一次迭代带进来的中间值
        if BITWISE_NOT.fullmatch(ins["op"]) or _zeroing(ins):
            kinds.add("inverted")
        elif (ins["op"].startswith("MOV") and ins["memory"]) or _immediate(ins, 0) is not None:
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
            if BITWISE_NOT.fullmatch(flow.code[definition]["op"]) and site["instruction"] in flow.defs(definition, register):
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
        "bytes_per_step": [SIZE_BITS[CRC_HASH.fullmatch(flow.code[site["instruction"]]["op"])[1]] // 8],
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
        accesses, masks = _table_accesses(flow, site)
        if accesses:
            # 哈希结果被当作表索引消费：位置哈希，而不是校验和。
            facts.append(_position_hash_fact(flow, site, accesses, masks))
        elif site["kind"] == "crc32c" and site["zero"] is None:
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
            streams.add((flow.unit(operand.get("base")), flow.unit(operand.get("index"))))
        elif operand.get("kind") == "register":
            # 向量寄存器在值流里归并成 Z 单元（Y0 与 X0 同为 Z0）。比较的一侧常经"搬移、对齐移位"才到装载处，回溯四跳。
            for definition, _, _ in backward(flow, ident, flow.unit(operand["register"]), 4):
                for access in flow.code[definition]["memory"]:
                    address = access["address"]
                    if access["access"] == "read" and (address.get("symbol") or {}).get("pseudo") != "FP":
                        streams.add((address.get("base"), address.get("index")))
    return len(streams) >= 2


def _stream_loads(flow, ident):
    """列出比较指令的寄存器操作数在两步内取自数据内存的定义指令，作为比较的证据。"""
    loads = []
    for operand in flow.code[ident]["operands"]:
        if operand.get("kind") == "register":
            loads += [definition for definition, _, _ in backward(flow, ident, flow.unit(operand["register"]), 4)
                      if any(access["access"] == "read" for access in flow.code[definition]["memory"])]
    return loads


def _equality_source(flow, ident, register):
    """反向查找位扫描源寄存器的相等判断来源：向量相等比较，或两条数据流的异或。"""
    for definition, _, path in backward(flow, ident, register, 5):
        ins = flow.code[definition]
        if match := VECTOR_EQUAL.fullmatch(ins["op"]):
            return {"kind": "vector", "bits": SIZE_BITS[match[1]], "instruction": definition, "path": path}
        # 与立即数异或是掩码取反，不是两条数据流的比较；只有两个操作数都是寄存器或内存的异或才算。
        if (
            ins["op"].startswith("XOR") and len(ins["operands"]) == 2
            and all(operand.get("kind") in ("register", "memory") for operand in ins["operands"])
            and _two_streams(flow, definition)
        ):
            width = SIZE_BITS.get(ins["op"][-1], 64)
            return {"kind": "xor", "bits": width, "instruction": definition, "path": path}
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
        if value == out and consumer["op"].startswith(("SHR", "SAR")) and _immediate(consumer, 0) == 3:
            return 8
    return equality["bits"]


def _first_difference_facts(flow):
    """产出首次差异事实：相等比较结果经位扫描得到首个不同位置，并累加到长度。"""
    facts = []
    for ident in flow.order:
        ins = flow.code[ident]
        if not (match := BIT_SCAN.fullmatch(ins["op"])) or len(ins["operands"]) != 2:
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
            if consumer["op"].startswith(("ADD", "ADC", "LEA", "SUB")) and len(consumer["operands"]) == 2:
                accumulate.append(use)
                result_use = "accumulate"
                break
        evidence = equality["path"] + [equality["instruction"], ident] + accumulate[:1]
        facts.append({
            "operation": "first-difference",
            "anchor": ident,
            "element_bits": _scan_resolution(flow, ident, out, equality),
            "scan_bits": SIZE_BITS[match[1]],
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
        if match := VECTOR_EQUAL.fullmatch(ins["op"]):
            kind, bits = "vector", SIZE_BITS[match[1]]
        elif (
            SCALAR_COMPARE.fullmatch(ins["op"]) and len(ins["operands"]) == 2
            and all(operand.get("kind") in ("register", "memory") for operand in ins["operands"])
        ):
            # 与立即数比较（如掩码对全 1）不是两条数据流的比较。
            kind, bits = "scalar", SIZE_BITS[ins["op"][-1]]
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
    scalar = SCALAR_ARITHMETIC.fullmatch(ins["op"])
    if scalar:
        return _SCALAR_COMBINE[scalar[1]], SIZE_BITS[scalar[2]]
    vector = VECTOR_ARITHMETIC.fullmatch(ins["op"])
    if vector:
        return vector[1].lower(), SIZE_BITS.get(vector[2] or "", None)
    return None, None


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
    return facts


def _shift_count_is_register(ins):
    operands = ins["operands"]
    return bool(operands) and operands[0].get("kind") == "register"


def register_of(operand):
    """返回操作数的寄存器名，非寄存器操作数返回 None。"""
    return operand.get("register") if operand.get("kind") == "register" else None


def _unit_name(name):
    """把操作数寄存器名归并到值流使用的逻辑单元。"""
    return "Z" + name[1:] if name and re.fullmatch(r"[XYZVF]\d+", name) else name


def _is_shift_data(ins, register):
    """判断寄存器是否为变 left 移位指令的数据操作数，而不是只提供移位位数。

    Go 汇编里移位位数在前：两操作数形式的数据是目标寄存器，三操作数形式的数据是中间操作数。
    """
    operands = ins["operands"]
    data = [register_of(operand) for operand in operands[1:2] if len(operands) == 3] or [register_of(operands[-1])]
    return bool(data) and register == data[0]


def _code_pack_facts(flow):
    """产出查表拼位事实：按索引取表项，右移拆出码长，数据左移后按位累加并写回。

    位序与入口残余位无法从指令确定，记为未知，交由计划补证。
    """
    facts = []
    for ident in flow.order:
        ins = flow.code[ident]
        indexed = any(
            access["access"] == "read" and access["address"].get("index") for access in ins["memory"]
        ) or "GATHER" in ins["op"]
        if not indexed:
            continue
        # gather 同时回写掩码寄存器，取表项的寄存器是最后一个操作数。
        value = flow.unit(ins["operands"][-1].get("register")) if "GATHER" in ins["op"] else flow.single_register_write(ident)
        if not value:
            continue
        reached = {}
        for use, carried, path in forward(flow, ident, value, 8):
            if use not in reached or len(path) < len(reached[use][0]):
                reached[use] = (path, carried)
        shifts = [
            use for use, (_, carried) in reached.items()
            if VARIABLE_LEFT_SHIFT.fullmatch(flow.code[use]["op"])
            and _shift_count_is_register(flow.code[use]) and _is_shift_data(flow.code[use], carried)
        ]
        extracts = [use for use in reached if IMMEDIATE_RIGHT_SHIFT.fullmatch(flow.code[use]["op"])]
        if not shifts or not extracts:
            continue
        evidence, stored = [ident], None
        for shift in shifts[:2]:
            evidence.append(shift)
            out = flow.single_register_write(shift)
            for use, _, _ in forward(flow, shift, out, 3) if out else ():
                consumer = flow.code[use]
                if ACCUMULATE.fullmatch(consumer["op"]) and len(consumer["operands"]) >= 2:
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
    offset = address.get("offset", (address.get("symbol") or {}).get("offset", 0)) - slot["offset"]
    word = slot["size"] // 3 if kind.startswith("[]") else 8
    if kind.startswith("*"):
        return "pointer"
    if kind.startswith("[]"):
        return {0: "slice-data", word: "length", 2 * word: "capacity"}.get(offset, "slice-header")
    return "integer"


def _address_origin(flow, ident, register, frame, max_hops=24):
    """沿地址血缘反向追踪地址寄存器的来源，返回 `({参数名: [成分种类]}, {经间接指针到达的参数})`。

    只经过寄存器搬移、LEA 的基址（没有基址时取变址）、指针自更新，以及读入值将用作地址时那次读取的地址指针；
    加数、长度和读入的数据不是地址来源，但它们若直接取自参数槽，会作为该参数的一种成分一并记录。
    合流点多条路径都保留。
    """
    found, indirect = {}, set()
    queue = deque([(ident, flow.unit(register), 0, False)])
    seen = set()
    while queue:
        use, value, hops, via_pointer = queue.popleft()
        if hops > max_hops:
            continue
        for definition in flow.defs(use, value):
            if (definition, value) in seen:
                continue
            seen.add((definition, value))
            ins = flow.code[definition]
            for access in ins["memory"]:
                slot = _frame_slot(frame, "params", access["address"]) if access["access"] == "read" else None
                if slot:
                    found.setdefault(slot["name"], set()).add(_param_kind(slot, access["address"]))
                    if via_pointer:
                        indirect.add(slot["name"])
            if flow.single_register_write(definition) != value:
                continue
            operands = ins["operands"]
            loads = bool(ins["memory"]) and not ins["op"].startswith("LEA")
            if ins["op"].startswith("LEA") and operands and operands[0].get("kind") == "memory":
                base = operands[0].get("base") or operands[0].get("index")
                if base:
                    queue.append((definition, flow.unit(base), hops + 1, via_pointer))
            elif loads and value not in ins["reads"]:
                # 纯读取得到的是新值：它将用作地址时，来源是这次读取地址里的指针（经指针参数的间接写入）。
                for access in ins["memory"]:
                    if access["access"] == "read" and access["address"].get("base"):
                        queue.append((definition, flow.unit(access["address"]["base"]), hops + 1, True))
            elif loads:
                queue.append((definition, value, hops + 1, via_pointer))  # 读改写：指针自更新，内存里的是加数
            elif ins["op"].startswith("MOV") and len(operands) == 2 and operands[0].get("kind") == "register":
                queue.append((definition, flow.unit(operands[0]["register"]), hops + 1, via_pointer))
            elif value in ins["reads"]:
                queue.append((definition, value, hops + 1, via_pointer))  # 指针自更新：加数只是偏移
    return {name: sorted(kinds) for name, kinds in found.items()}, indirect


_POINTER_KINDS = {"pointer", "slice-data"}


def _write_origin(flow, ident, address, frame):
    """判断一次业务写入经由哪个参数：只有指针或切片 data 才算；多个候选时标未知并全部保留。"""
    origin, indirect = _address_origin(flow, ident, address.get("base"), frame)
    pointers = sorted(name for name, kinds in origin.items() if _POINTER_KINDS & set(kinds))
    offsets = sorted(name for name, kinds in origin.items() if not _POINTER_KINDS & set(kinds))
    if len(pointers) == 1:
        kinds = origin[pointers[0]]
        return pointers[0], {"kind": "slice-data" if "slice-data" in kinds else "pointer", "candidates": pointers,
                             "offsets": offsets, "indirect": pointers[0] in indirect, "ambiguous": False}
    if pointers:
        return None, {"kind": "unknown", "candidates": pointers, "offsets": offsets, "indirect": bool(indirect), "ambiguous": True}
    kinds = sorted({kind for values in origin.values() for kind in values})
    return None, {"kind": kinds[0] if len(kinds) == 1 else "unknown", "candidates": sorted(origin),
                  "offsets": offsets, "indirect": bool(indirect), "ambiguous": False}


def _flag_definition(flow, branch):
    """找出条件分支直接依赖的比较指令（同块内最近的标志位定义）。"""
    candidates = [
        definition
        for flag in flow.code[branch]["reads"]
        for definition in flow.defs(branch, flag)
        if flow.block_of.get(definition) == flow.block_of[branch]
    ]
    return max(candidates, key=flow.position.get) if candidates else None


_SCALAR_TYPES = re.compile(r"^(?:u?int(?:8|16|32)|byte)$")


def _scalar_param(flow, compare, register, frame):
    """追踪比较操作数的来源，返回它装入自哪个不超过 32 位的标量参数。"""
    for definition, _, _ in backward(flow, compare, register, 4):
        loaded = flow.code[definition]
        if len(loaded["memory"]) != 1 or loaded["memory"][0]["access"] != "read":
            continue
        address = loaded["memory"][0]["address"]
        if (address.get("symbol") or {}).get("pseudo") != "FP" or not frame:
            continue
        offset = address.get("offset", 0)
        for slot in frame.get("params") or []:
            if slot["offset"] <= offset < slot["offset"] + slot["size"] and _SCALAR_TYPES.fullmatch(slot.get("type", "")):
                return slot["name"]
    return None


_FORWARD_UPDATE = re.compile(r"^(?:INC[WLQ]|ADD[WLQ]|LEA[WLQ])$")
_BACKWARD_UPDATE = re.compile(r"^(?:DEC[WLQ]|SUB[WLQ])$")


def _scan_direction(flow, loop, index):
    """根据循环内对流下标的更新方式判断扫描方向：只递增为正向，只递减为反向。"""
    updates = [
        flow.code[ident] for ident in loop["instructions"] if ident in flow.position and index in flow.code[ident]["writes"]
    ]
    if updates and all(_FORWARD_UPDATE.fullmatch(ins["op"]) and (ins["op"].startswith(("INC", "LEA")) or (_immediate(ins, 0) or 0) >= 0) for ins in updates):
        return "forward"
    if updates and all(_BACKWARD_UPDATE.fullmatch(ins["op"]) for ins in updates):
        return "backward"
    return "unknown"


def _first_result_store(flow, block, frame, depth=0):
    """从某块出发沿控制流找第一条写结果槽的指令，返回 `(指令, 槽位名)`。"""
    if depth > 8 or block not in flow.blocks or block not in flow.reachable:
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
    """结果槽存储写入的常量：直接写立即数时取该立即数；读寄存器时要求它只由同一个立即数装入。"""
    ins = flow.code[store]
    direct = [_immediate(ins, index) for index, operand in enumerate(ins["operands"]) if operand.get("kind") == "immediate"]
    if direct:
        return direct[0]
    values = set()
    for register in flow.code[store]["reads"]:
        if not flow.is_register(register):
            continue
        definitions = flow.defs(store, register)
        if not definitions:
            return None
        for definition in definitions:
            if not flow.code[definition]["op"].startswith("MOV") or _immediate(flow.code[definition], 0) is None:
                return None
            values.add(_immediate(flow.code[definition], 0))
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
    by_loop = defaultdict(list)
    for ident in flow.order:
        ins = flow.code[ident]
        if ins.get("flow") not in ("taken", "fallthrough"):
            continue
        owners = [loop for loop in loops if flow.block_of[ident] in loop["blocks"]]
        if not owners:
            continue
        loop = min(owners, key=lambda item: len(item["blocks"]))
        compare = _flag_definition(flow, ident)
        if compare is None:
            continue
        source = flow.code[compare]
        if not SCALAR_COMPARE.fullmatch(source["op"]) or len(source["operands"]) != 2:
            continue
        stream = [operand for operand in source["operands"] if operand.get("kind") == "memory" and operand.get("index")]
        needles = [operand for operand in source["operands"] if operand.get("kind") == "register"]
        if not stream or not needles:
            continue
        names = sorted({name for operand in needles if (name := _scalar_param(flow, compare, operand["register"], frame))})
        if not names:
            continue
        index = flow.unit(stream[0].get("index"))
        body = set(loop["blocks"])
        match_edge = "taken" if ins["op"] in _EQUAL_TAKEN else "fallthrough" if ins["op"] in _EQUAL_FALLTHROUGH else "unknown"
        target = next((to for to, kind in flow.successors(flow.block_of[ident]) if kind == match_edge), "")
        hit = "unknown" if match_edge == "unknown" or not target else "exit-loop" if target not in body else "stay-in-loop"
        returned, selection = "none", "first" if hit == "exit-loop" else "unknown"
        if hit == "exit-loop":
            returned = "other"
            store = _first_result_store(flow, target, frame)
            if store and any(
                flow.is_register(register) and (
                    register == index or any(value == index for _, value, _ in backward(flow, store[0], register, 4))
                )
                for register in flow.code[store[0]]["reads"]
            ):
                returned, selection = "index", "first"
        elif hit == "stay-in-loop":
            # 命中后不退出循环：若命中路径把当前位置存进另一个寄存器并最终返回，就是"最后一次命中"。
            for candidate in flow.blocks[target]["instructions"] if target in flow.blocks else []:
                saved = flow.single_register_write(candidate["id"]) if candidate["id"] in flow.position else None
                if saved and candidate["op"].startswith("MOV") and index in candidate["reads"] and any(
                    use in [store for store, _, _, _ in _result_stores(flow, frame)]
                    for use, _, _ in forward(flow, candidate["id"], saved, 6)
                ):
                    selection = "last"
        by_loop[loop["id"]].append({
            "compare": compare, "branch": ident, "names": names, "index": index, "match_edge": match_edge,
            "hit": hit, "selection": selection, "returned": returned,
            "stream": next((name for name, kinds in _address_origin(flow, compare, stream[0].get("base"), frame)[0].items()
                            if "slice-data" in kinds), None),
        })
    facts = []
    for loop in loops:
        records = by_loop.get(loop["id"])
        if not records:
            continue
        first = records[0]
        # 未命中返回值取自除各命中边以外的循环出口；各出口常量不一致或不是常量时记为未知。
        others = [
            exit_ for exit_ in _loop_exit_stores(flow, loop, frame)
            if (exit_["from"], exit_["kind"]) not in {(flow.block_of[r["branch"]], r["match_edge"]) for r in records}
        ]
        miss_values = {exit_["constant"] for exit_ in others} - {None}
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


# 变长移位：移位位数来自寄存器。解码器按已消费位数从位缓冲取下标时出现；
# 立即数移位不算，取输入的某个子字做哈希、按固定字段取表都会用到。
_VARIABLE_SHIFT = re.compile(r"^(?:V?PSR[LL]V[WDQ]|SH[RL][BWLQ]|SH[RL]X[BWLQ]|RO[LR][BWLQ])$")
_DECISION = re.compile(r"^(?:CMP|TEST)[BWLQ]$|^KTEST[BDQ]$|^VP?(?:TEST|CMP)[A-Z0-9]*$")


def _indexed_loads(flow):
    """列出按变址取数据的指令（普通读取或 gather）。"""
    return [
        ident for ident in flow.order
        if "GATHER" in flow.code[ident]["op"]
        or any(access["access"] == "read" and access["address"].get("index") for access in flow.code[ident]["memory"])
    ]


def _loaded_register(flow, ident):
    """返回按变址取表后存放表项的寄存器；gather 的表项写在最后一个操作数。"""
    ins = flow.code[ident]
    return flow.unit(ins["operands"][-1].get("register")) if "GATHER" in ins["op"] else flow.single_register_write(ident)


def _indexed_by_bits(flow, ident):
    """判断取表的下标是否取自某个寄存器的若干位（移位或掩码得到的位域）。"""
    address = next((access["address"] for access in flow.code[ident]["memory"] if access["address"].get("index")), None)
    index = flow.unit((address or {}).get("index"))
    return bool(index) and any(
        _variable_shift(flow.code[definition]) for definition, _, _ in backward(flow, ident, index, 5)
    )


def _variable_shift(ins):
    """判断指令是否为移位位数取自寄存器的移位。"""
    return bool(
        _VARIABLE_SHIFT.fullmatch(ins["op"]) and ins["operands"] and ins["operands"][0].get("kind") == "register"
    )


def _driving_branch(flow, ident, value):
    """返回由该寄存器的值经比较或测试直接决定的同块条件分支指令 ID，没有则返回 None。"""
    for use, _, _ in forward(flow, ident, value, 4):
        if not _DECISION.fullmatch(flow.code[use]["op"]):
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
            if access["access"] == "read" and (access["address"].get("index") or "GATHER" in ins["op"])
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


def _sinks(flow, frame):
    """分类全部可观察写入：ABI 返回槽写入、经指针参数的业务状态写入，以及带变址的表访问。"""
    result = {"abi_returns": [], "state_writes": [], "indexed_accesses": []}
    for ident in flow.order:
        ins = flow.code[ident]
        for access in ins["memory"]:
            if access["access"] == "prefetch":
                continue
            address = access["address"]
            slot = _frame_slot(frame, "results", address)
            if slot:
                if "write" in access["access"]:
                    result["abi_returns"].append({"instruction": flow.short(ident), "result": slot["name"],
                                                  "width_bits": access["width_bits"], "slot_bits": slot["size"] * 8})
                continue
            if _frame_slot(frame, "params", address):
                continue
            if address.get("index"):
                result["indexed_accesses"].append({"instruction": flow.short(ident), "access": access["access"],
                                                   "width_bits": access["width_bits"], "index": address.get("index")})
            if "write" in access["access"] and (address.get("symbol") or {}).get("pseudo") == "SP":
                # 栈上局部暂存既不是 ABI 结果，也不是外部状态。
                result.setdefault("stack_writes", []).append({"instruction": flow.short(ident), "width_bits": access["width_bits"]})
            elif "write" in access["access"]:
                through, origin = _write_origin(flow, ident, address, frame)
                result["state_writes"].append({
                    "instruction": flow.short(ident),
                    "width_bits": access["width_bits"],
                    "through_param": through,
                    "origin": origin,
                })
    return result


def _exit_returns(flow, frame):
    """对每个正常出口核对是否写全了 ABI 结果槽。

    反向必经分析：块结束时"一定已写"的结果槽是各函数内后继入口的交集，以 RET 结束的块为空集。
    跳出函数的尾调用由被调方写结果，无法静态确认，单列为 tail_exits。栈帧不完整时不做判断。
    """
    results = [slot["name"] for slot in (frame or {}).get("results") or []]
    summary = {
        "results": [
            {"name": slot["name"], "type": slot.get("type", ""), "size": slot["size"]}
            for slot in (frame or {}).get("results") or []
        ],
        "frame_complete": bool(frame) and bool(frame.get("complete", True)),
        "exits": [],
        "tail_exits": [],
        "all_exits_return": None,
    }
    if not summary["frame_complete"] or not flow.code:
        return summary
    reachable = [block for block in flow.blocks if block in flow.reachable]
    instructions = {block: flow.blocks[block]["instructions"] for block in reachable}
    written = {
        block: [
            {
                _frame_slot(frame, "results", access["address"])["name"]
                for access in ins["memory"]
                if "write" in access["access"] and _frame_slot(frame, "results", access["address"])
            }
            for ins in instructions[block]
        ]
        for block in reachable
    }
    # 乐观初值：先假设每块入口都已写全，迭代中收缩到真实的"一定已写"集合。
    covered = {block: set(results) for block in reachable}

    def after_block(block):
        """返回 (块结束时一定已写的结果槽, 是否有跳出函数的边)。"""
        certain, tail = None, False
        for target, kind in flow.successors(block):
            if target in covered:
                certain = set(covered[target]) if certain is None else certain & covered[target]
            elif kind == "return":
                certain = set()
            elif kind not in ("trap", "unresolved"):
                tail = True
        return (set(results) if certain is None else certain), tail

    def before_block(block):
        certain, tail = after_block(block)
        for names in reversed(written[block]):
            certain |= names
        return certain, tail

    changed = True
    while changed:
        changed = False
        for block in reachable:
            certain, _ = before_block(block)
            if certain != covered[block]:
                covered[block] = certain
                changed = True
    for block in reachable:
        certain, tail = before_block(block)
        if tail:
            summary["tail_exits"].append(flow.short(instructions[block][-1]["id"]))
        # RET 总是基本块的最后一条指令，块内其余写入都在它之前。
        if instructions[block] and instructions[block][-1].get("flow") == "return":
            summary["exits"].append({
                "instruction": flow.short(instructions[block][-1]["id"]),
                "missing": sorted(set(results) - certain),
            })
    summary["exits"].sort(key=lambda exit_: (int(exit_["instruction"].split("/")[0][1:]), int(exit_["instruction"].rsplit("/i", 1)[1])))
    summary["all_exits_return"] = all(not exit_["missing"] for exit_ in summary["exits"])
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
    sinks = _sinks(flow, frame)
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


def slice_of(flow, fact):
    """把一条操作事实整理成切片：证据指令、其前驱定义、输出与切片外的消费者。"""
    evidence = [f"{flow.function['id']}/{short}" for short in fact.get("evidence", []) if f"{flow.function['id']}/{short}" in flow.position]
    body = set(evidence)
    for ident in evidence:
        for value in flow.code[ident]["reads"]:
            for definition in flow.defs(ident, value):
                body.add(definition)
    inputs, consumers = set(), set()
    for ident in body:
        for value in flow.code[ident]["reads"]:
            for definition in flow.defs(ident, value):
                if definition not in body:
                    inputs.add(value)
        for value in flow.code[ident]["writes"]:
            consumers.update(use for use in flow.uses(ident, value) if use not in body)
    return {
        "id": "slice-" + fact["site_id"],
        "kind": "slice",
        "operation": fact["operation"],
        "site_id": fact["site_id"],
        "blocks": sorted({flow.block_of[ident] for ident in body}),
        "instructions": [flow.short(ident) for ident in sorted(body, key=flow.position.get)][:24],
        "inputs": sorted(value for value in inputs if flow.is_register(value)),
        "consumers": [flow.short(ident) for ident in sorted(consumers, key=flow.position.get)][:12],
        "source": _source_range(flow, body),
    }


def _source_range(flow, idents):
    lines = [flow.code[ident]["line"] for ident in idents]
    return {"file": flow.function["file"], "first_line": min(lines), "last_line": max(lines)} if lines else None


def analyze(function, flow, frame=None):
    """对一个汇编函数求操作事实、关键区域、可观察写入与出口返回；非 amd64、没有可达指令或构建下不生效时只返回空结果。"""
    empty = {"results": [], "frame_complete": bool(frame) and bool(frame.get("complete", True)), "exits": [], "tail_exits": [],
             "all_exits_return": None, "oversized": [], "result_values": {}}
    if function.get("goarch") != "amd64" or not function.get("reachable_blocks") or function.get("build_active") is False:
        return {"facts": [], "regions": [], "sinks": _empty_sinks(), "exits": empty}
    complete = all(
        {"id", "reads", "writes", "memory"} <= set(ins)
        for block in function["blocks"] if block["id"] in function["reachable_blocks"]
        for ins in block["instructions"]
    )
    if not complete:
        # 冻结或手工构造的 CPG 可能没有数据流标注，此时不产出事实，也不猜测。
        return {"facts": [], "regions": [], "sinks": _empty_sinks(), "exits": empty}
    ff = FunctionFlow(function, flow)
    facts = _hash_facts(ff, frame) + _first_difference_facts(ff) + _code_pack_facts(ff) + _compare_equal_facts(ff)
    regions, sinks, loops = build_regions(function, ff, facts, frame)
    facts += _search_facts(ff, frame, loops) + _accumulate_facts(ff, frame, loops) + _lookup_facts(ff)
    seen = defaultdict(int)
    for fact in facts:
        anchor = ff.short(fact["anchor"])
        seen[anchor] += 1
        fact["anchor"] = anchor
        fact["site_id"] = f"{fact['operation']}@{anchor}" + (f"#{seen[anchor]}" if seen[anchor] > 1 else "")
        fact["slice"] = slice_of(ff, fact)
    # 每个站点归锚点所在的最内层循环区域；嵌套循环的操作不重复计入外层。
    for region in regions:
        region["operations"] = sorted({
            fact["operation"] for fact in facts if ff.block_of.get(ff.long(fact["anchor"])) in set(region["blocks"])
        })
    exits = _exit_returns(ff, frame)
    exits["oversized"] = [
        {"instruction": item["instruction"], "result": item["result"], "width_bits": item["width_bits"], "slot_bits": item["slot_bits"]}
        for item in sinks["abi_returns"] if item["width_bits"] > item["slot_bits"]
    ]
    exits["result_values"] = _result_values(ff, frame)
    return {"facts": facts, "regions": regions, "sinks": sinks, "exits": exits}
