"""汇编函数的值流切片、操作事实与区域划分。

在代码属性图的到达定义边上做前向、反向追踪，把"哪个值流向哪个写入点"整理成脚本可以核对的事实：
操作事实描述一段计算的算法形态（位置哈希、校验累加、首次差异、查表拼位、字节查找），
区域描述循环与分支的边界、出口条件和可观察结果（ABI 返回槽写入与业务状态写入分开标注）。
追踪遇到未建模指令即停止并记为缺口，不做语义猜测。
"""

import re
from collections import defaultdict, deque

SIZE_BITS = {"B": 8, "W": 16, "L": 32, "Q": 64}
CRC_HASH = re.compile(r"^CRC32([BWLQ])$")
VECTOR_EQUAL = re.compile(r"^V?PCMPEQ([BWDQ])$")
BIT_SCAN = re.compile(r"^(?:BSF|BSR|TZCNT|LZCNT)([BWLQ])$")
VARIABLE_LEFT_SHIFT = re.compile(r"^(?:V?PSLLV[WDQ]|SHL[BWLQ]|SHLX[BWLQ]|SHLD[BWLQ])$")
IMMEDIATE_RIGHT_SHIFT = re.compile(r"^(?:V?PSRL[WDQ]|SHR[BWLQ])$")
ACCUMULATE = re.compile(r"^(?:V?(?:P?OR|PXOR|PADD|PADDD|PADDQ)[A-Z]*|XOR[BWLQ]|ADD[BWLQ])$")
SCALAR_COMPARE = re.compile(r"^(?:CMP|TEST)[BWLQ]$")
# 通用寄存器名：排除标志位与栈指针，向量寄存器在 CPG 里统一成 Z 编号。
_GPR = {
    "amd64": re.compile(r"^(?:[ABCD]X|[SD]I|BP|R\d+)$"),
    "arm64": re.compile(r"^R\d+$"),
}
_VECTOR = re.compile(r"^[VFZ]\d+$")
MAX_SITES = 8


class FunctionFlow:
    """单个汇编函数的指令索引与值流查询，在 ValueFlow 之上提供程序顺序与寄存器分类。"""

    def __init__(self, function, flow):
        self.function = function
        self.flow = flow
        self.arch = function["goarch"]
        self.blocks = {block["id"]: block for block in function["blocks"]}
        self.reachable = set(function.get("reachable_blocks") or self.blocks)
        self.code = {}
        self.order = []
        self.block_of = {}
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

    def defs(self, use, value):
        """返回到达某处使用的全部定义指令 ID，函数入口带入的值不计。"""
        entry = self.function["id"]
        return sorted((d for d in self.flow.defs(use, value) if d != entry and d in self.code), key=self.position.get)

    def uses(self, definition, value):
        return sorted(self.flow.uses(definition, value), key=self.position.get)

    def single_register_write(self, ident):
        """指令恰好写一个寄存器且无缺口时返回该寄存器，否则返回 None。"""
        ins = self.code[ident]
        written = [name for name in ins["writes"] if self.is_register(name)]
        return written[0] if len(written) == 1 and not ins["gaps"] else None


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
    """从一处使用出发，沿"只写一个寄存器"的指令反向追溯定义，产出 `(定义指令, 寄存器, 路径)`。"""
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
            if flow.single_register_write(definition) == value and len(path) < max_hops:
                for source in flow.code[definition]["reads"]:
                    if flow.is_register(source) and source != "SP":
                        queue.append((definition, source, path + [definition]))


def _immediate(ins, index):
    operand = ins["operands"][index] if len(ins["operands"]) > index else {}
    value = operand.get("value")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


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
            # 累加器清零起始的 CRC 是纯哈希；从参数或上一次 CRC 带入的累加器是校验和。
            accumulator = operands[1]["register"]
            zero = [d for d in flow.defs(ident, accumulator) if _zeroing(flow.code[d])]
            sites.append({"kind": "crc32c", "instruction": ident, "zero": zero[0] if zero else None, "out": accumulator,
                          "key_bits": SIZE_BITS[match[1]]})
        elif ins["op"] in {"IMULL", "IMULQ"} and operands and operands[-1].get("kind") == "register":
            constant = _hash_multiplier(flow, ins)
            if constant is not None:
                sites.append({"kind": "multiply", "instruction": ident, "zero": None, "out": operands[-1]["register"],
                              "key_bits": SIZE_BITS[ins["op"][-1]], "constant": constant})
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


def _hash_facts(flow):
    """产出位置哈希事实（哈希结果被当作表索引消费）与校验累加事实（CRC 结果被带入或返回）。"""
    facts = []
    checksum_sites = []
    for site in _hash_sites(flow):
        accesses, masks = _table_accesses(flow, site)
        if accesses:
            # 哈希结果被当作表索引消费：位置哈希，而不是校验和。
            facts.append(_position_hash_fact(flow, site, accesses, masks))
        elif site["kind"] == "crc32c" and site["zero"] is None:
            # 累加器从参数或上一次 CRC 带入且不作表索引：校验和累加。
            checksum_sites.append(site["instruction"])
    if checksum_sites and not any(fact["operation"] == "hash-table-index" for fact in facts):
        facts.append({
            "operation": "crc32c-update",
            "evidence": [flow.short(site) for site in checksum_sites[:MAX_SITES]],
            "sites": len(checksum_sites),
            "bytes_per_step": sorted({
                SIZE_BITS[CRC_HASH.fullmatch(flow.code[site]["op"])[1]] // 8 for site in checksum_sites
            }),
        })
    return [fact for fact in facts if fact]


def _position_hash_fact(flow, site, accesses, masks):
    """把一处哈希及其表访问整理成位置哈希事实，记录表项位宽、读写次序与基址寄存器。"""
    order = sorted((access["instruction"], access) for access in accesses)
    reads = [ident for ident, access in order if "read" in access["access"]]
    writes = [ident for ident, access in order if "write" in access["access"]]
    evidence = [item for item in ([site["zero"], site["instruction"]] if site["zero"] else [site["instruction"]])]
    evidence += [ident for ident in order[0][1]["path"] if ident not in evidence]
    evidence += [ident for ident in (reads[:1] + writes[:1]) if ident not in evidence]
    return {
        "operation": "hash-table-index",
        "hash": site["kind"],
        "key_bits": site["key_bits"],
        "table_elem_bits": sorted({access["width_bits"] for access in accesses}),
        "table_base": sorted({access["base"] for access in accesses if access["base"]}),
        "reads": len(reads),
        "writes": len(writes),
        "first_access": "read" if reads and (not writes or reads[0] < writes[0]) else "write",
        "masks": sorted(set(masks)),
        "evidence": [flow.short(ident) for ident in evidence[:MAX_SITES]],
    }


def _two_streams(flow, ident):
    """判断异或指令的两个来源是否取自两条不同的数据流（基址或变址不同）。"""
    streams = set()
    ins = flow.code[ident]
    for index, operand in enumerate(ins["operands"]):
        if operand.get("kind") == "memory":
            streams.add((operand.get("base"), operand.get("index")))
        elif operand.get("kind") == "register":
            for definition, _, _ in backward(flow, ident, operand["register"], 2):
                source = flow.code[definition]
                for access in source["memory"]:
                    if access["access"] == "read":
                        streams.add((access["address"].get("base"), access["address"].get("index")))
    return len(streams) >= 2


def _equality_source(flow, ident, register):
    """反向查找位扫描源寄存器的相等判断来源：向量相等比较，或两条数据流的异或。"""
    for definition, _, path in backward(flow, ident, register, 5):
        ins = flow.code[definition]
        if match := VECTOR_EQUAL.fullmatch(ins["op"]):
            return {"kind": "vector", "bits": SIZE_BITS[match[1]], "instruction": definition, "path": path}
        if ins["op"].startswith("XOR") and len(ins["operands"]) == 2 and _two_streams(flow, definition):
            width = SIZE_BITS.get(ins["op"][-1], 64)
            return {"kind": "xor", "bits": width, "instruction": definition, "path": path}
    return None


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
            "element_bits": equality["bits"],
            "scan_bits": SIZE_BITS[match[1]],
            "compare": equality["kind"],
            "result_use": result_use,
            "bound": "unknown",
            "evidence": [flow.short(item) for item in dict.fromkeys(evidence)],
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
    """产出查表拼位事实：按索引取表项，右移拆出码长，数据左移后按位累加并写回。"""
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
            "table_elem_bits": widths or [flow.code[ident]["width_bits"]],
            "length_shifts": sorted({
                _immediate(flow.code[item], 0) for item in extracts if _immediate(flow.code[item], 0) is not None
            }),
            "write_back": "store" if stored else "not-found",
            "bit_order": "unknown",
            "residual_bits": "unknown",
            "evidence": [flow.short(item) for item in dict.fromkeys(evidence)][:MAX_SITES],
        })
    return facts


def _frame_slot(frame, group, address):
    """按偏移判断某次 FP 相对访存落在哪个参数或返回值槽位。"""
    symbol = address.get("symbol") or {}
    if not frame or symbol.get("pseudo") != "FP":
        return None
    offset = address.get("offset", symbol.get("offset", 0))
    for slot in frame.get(group) or []:
        if slot["offset"] <= offset < slot["offset"] + slot["size"]:
            return slot["name"]
    return None


def _origin_param(flow, ident, register, frame):
    """追踪寄存器的来源，返回它最终装入自哪个栈帧参数。"""
    if not register:
        return None
    for definition, _, _ in backward(flow, ident, register, 5):
        ins = flow.code[definition]
        if len(ins["memory"]) == 1 and ins["memory"][0]["access"] == "read":
            name = _frame_slot(frame, "params", ins["memory"][0]["address"])
            if name:
                return name
    return None


def _flag_definition(flow, branch):
    """找出条件分支直接依赖的比较指令（同块内最近的标志位定义）。"""
    candidates = [
        definition
        for flag in flow.code[branch]["reads"]
        for definition in flow.defs(branch, flag)
        if flow.block_of[definition] == flow.block_of[branch]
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
            if slot["offset"] <= offset < slot["offset"] + slot["size"] and _SCALAR_TYPES.fullmatch(slot["type"]):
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


def _search_facts(flow, frame, loops):
    """产出字节查找事实：循环内把带变址读入的数据与某个标量参数比较并据此分支，按不同目标参数数区分单、多目标。

    只识别标量比较；指针、长度一类参数参与的边界比较不算查找目标。
    """
    targets = defaultdict(set)
    evidence = defaultdict(list)
    scans = defaultdict(set)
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
        scans[loop["id"]].add(_scan_direction(flow, loop, flow.unit(stream[0].get("index"))))
        for operand in needles:
            name = _scalar_param(flow, compare, operand["register"], frame)
            if name:
                targets[loop["id"]].add(name)
                evidence[loop["id"]] = [compare, ident]
    facts = []
    for loop_id, names in targets.items():
        count = len(names)
        facts.append({
            "operation": "find-byte" if count == 1 else "find-any-two" if count == 2 else "find-any",
            "targets": [count],
            "scan": sorted(scans[loop_id]),
            "target_params": sorted(names),
            "element_bits": 8,
            "region": loop_id,
            "evidence": [flow.short(item) for item in evidence[loop_id]],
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


def _drives_branch(flow, ident, value):
    """判断一个寄存器的值是否经比较或测试指令直接决定同一基本块内的条件分支。"""
    for use, _, _ in forward(flow, ident, value, 4):
        if not _DECISION.fullmatch(flow.code[use]["op"]):
            continue
        block = flow.block_of[use]
        if any(
            flow.block_of[other] == block and flow.position[other] > flow.position[use]
            and flow.code[other].get("flow") in ("taken", "fallthrough")
            for other in flow.blocks[block]["instructions"]
            for other in [other["id"]]
        ):
            return True
    return False


def _lookup_facts(flow):
    """产出按索引取表事实，并为"下标取自位域、表项直接决定分支"的取表产出表项分派事实（多级解码表）。"""
    loads = _indexed_loads(flow)
    if not loads:
        return []
    dispatch = []
    for ident in loads:
        value = _loaded_register(flow, ident)
        if value and _drives_branch(flow, ident, value):
            dispatch.append(ident)
    widths = sorted({
        access["width_bits"] for ident in loads for access in flow.code[ident]["memory"]
        if access["access"] == "read" and (access["address"].get("index") or "GATHER" in flow.code[ident]["op"])
    })
    facts = [{
        "operation": "indexed-lookup",
        "table_elem_bits": widths,
        "sites": len(loads),
        "dispatch_sites": len(dispatch),
        "evidence": [flow.short(ident) for ident in dispatch[:MAX_SITES] or loads[:MAX_SITES]],
    }]
    entries = [ident for ident in dispatch if _indexed_by_bits(flow, ident)]
    if entries:
        facts.append({
            "operation": "table-entry-dispatch",
            "table_elem_bits": sorted({
                access["width_bits"] for ident in entries for access in flow.code[ident]["memory"] if access["access"] == "read"
            }),
            "sites": len(entries),
            "evidence": [flow.short(ident) for ident in entries[:MAX_SITES]],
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
                    result["abi_returns"].append({"instruction": flow.short(ident), "result": slot,
                                                  "width_bits": access["width_bits"]})
                continue
            if _frame_slot(frame, "params", address):
                continue
            if address.get("index"):
                result["indexed_accesses"].append({"instruction": flow.short(ident), "access": access["access"],
                                                   "width_bits": access["width_bits"], "index": address.get("index")})
            if "write" in access["access"]:
                result["state_writes"].append({
                    "instruction": flow.short(ident),
                    "width_bits": access["width_bits"],
                    "through_param": _origin_param(flow, ident, address.get("base"), frame),
                })
    return result


def build_regions(function, flow, facts, frame=None):
    """沿自然循环整理关键区域：入口、出口条件、循环携带值、区域内的写入点与操作事实，并标注嵌套关系。"""
    loops = [region for region in function.get("regions") or [] if region.get("kind") == "loop"]
    sinks = _sinks(flow, frame)
    owners = {block: loop for loop in loops for block in loop["blocks"]}
    nested = defaultdict(list)
    for loop in loops:
        for other in loops:
            if other is not loop and loop["header"] in other["blocks"]:
                nested[other["id"]].append(loop)
    regions = []
    for loop in loops:
        members = set(loop["blocks"])
        for inner in nested[loop["id"]]:
            members -= set(inner["blocks"])
        inside = [ident for ident in loop["instructions"] if flow.block_of.get(ident) in members and ident in flow.position]
        regions.append({
            "id": loop["id"],
            "kind": "loop",
            "header": loop["header"],
            "blocks": sorted(members),
            "nested": [inner["id"] for inner in nested[loop["id"]]],
            "entries": [entry["from"] for entry in loop["entries"] if entry.get("from") not in members],
            "exit_conditions": [flow.short(item) for item in (loop.get("loop_domain") or {}).get("conditions", [])],
            "exits": [{"from": exit_["from"], "kind": exit_["kind"]} for exit_ in loop["exits"]],
            "loop_carried": loop["loop_carried"],
            "live_in": loop["live_in"],
            "live_out": loop["live_out"],
            "instructions": len(inside),
            "sinks": {
                "abi_returns": [item for item in sinks["abi_returns"] if _in_blocks(flow, item["instruction"], members)],
                "state_writes": [item for item in sinks["state_writes"] if _in_blocks(flow, item["instruction"], members)],
            },
            "operations": [
                fact["operation"] for fact in facts
                if any(_in_blocks(flow, evidence, members) for evidence in fact.get("evidence", []))
            ],
            "gaps": [gap for gap in loop.get("gaps", []) if gap.get("block") in members or gap.get("instruction") in inside],
            "source": loop.get("source"),
        })
    regions.sort(key=lambda region: (len(region["blocks"]), region["id"]))
    return regions, sinks, loops


def _in_blocks(flow, short_id, members):
    ident = f"{flow.function['id']}/{short_id}"
    return flow.block_of.get(ident) in members


def slice_of(flow, fact):
    """把一条操作事实整理成切片：证据指令、其前驱定义、输出与区域外的消费者。"""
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
        "id": "slice-" + fact["operation"],
        "kind": "slice",
        "operation": fact["operation"],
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
    """对一个汇编函数求操作事实与关键区域；非 amd64 或没有可达指令时只返回空结果。"""
    if function.get("goarch") != "amd64" or not function.get("reachable_blocks"):
        return {"facts": [], "regions": [], "sinks": _empty_sinks()}
    complete = all(
        {"id", "reads", "writes", "memory"} <= set(ins)
        for block in function["blocks"] if block["id"] in function["reachable_blocks"]
        for ins in block["instructions"]
    )
    if not complete:
        # 冻结或手工构造的 CPG 可能没有数据流标注，此时不产出事实，也不猜测。
        return {"facts": [], "regions": [], "sinks": _empty_sinks()}
    ff = FunctionFlow(function, flow)
    facts = _hash_facts(ff) + _first_difference_facts(ff) + _code_pack_facts(ff)
    lookup = _lookup_facts(ff)
    regions, sinks, loops = build_regions(function, ff, facts + lookup, frame)
    facts += _search_facts(ff, frame, loops)
    # 同一算法形态的多处出现合并成一条事实，属性取并集，便于匹配器按属性核对。
    merged = []
    by_operation = defaultdict(list)
    for fact in facts:
        by_operation[fact["operation"]].append(fact)
    for operation, group in by_operation.items():
        base = {key: value for key, value in group[0].items() if key not in ("evidence", "region")}
        for key in ("targets", "scan", "table_elem_bits", "masks", "length_shifts", "bytes_per_step", "target_params"):
            if any(key in fact for fact in group):
                base[key] = sorted({item for fact in group for item in fact.get(key, [])})
        base["sites"] = len(group)
        base["evidence"] = [item for fact in group for item in fact["evidence"]][:MAX_SITES]
        if operation == "first-difference":
            base["element_bits"] = min(fact["element_bits"] for fact in group)
        base["slices"] = [slice_of(ff, fact) for fact in group[:3]]
        merged.append(base)
    return {"facts": merged + lookup, "regions": regions, "sinks": sinks}
