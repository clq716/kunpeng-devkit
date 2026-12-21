"""识别 Plan 9 汇编中对 Go 结构体指针槽位的直接写操作，防止绕过 Go GC 写屏障。"""

from collections import defaultdict

from plan9_flow import ValueFlow

MOVE = {"amd64": "MOVQ", "arm64": "MOVD"}
ADD_IMMEDIATE = {"amd64": {"ADDQ", "SUBQ"}, "arm64": {"ADD", "SUB"}}
ADDRESS = {"amd64": "LEAQ"}


def offset(address):
    """提取内存操作数（或其符号字段）上的字节偏移量，缺失时返回 0。"""
    return address.get("offset", address.get("symbol", {}).get("offset", 0))


def simple_address(address, *, allow_immediate=False):
    """判断操作数是否为不含变址寄存器和移位的简单基址加偏移寻址。"""
    kind = address.get("kind")
    return (kind == "memory" or allow_immediate and kind == "immediate") and not (
        address.get("index") or address.get("shift"))


def fp_address(operand):
    """不带基址和变址的直接 FP 槽位。"""
    return (simple_address(operand) and not operand.get("base")
            and (operand.get("symbol") or {}).get("pseudo") == "FP")


def parameter_slots(host):
    """按 `FP 偏移` 分组索引 Go 宿主函数的 GC 指针槽位元数据。

    槽位由 ABI0 帧布局决定，与汇编操作数里的参数名无关，与宿主帧 `frame.params` 同按偏移定位。
    """
    slots = defaultdict(list)
    for slot in host.get("gc_pointer_slots", []):
        slots[slot["param_fp_offset"]].append(slot)
    return slots


def argument_load(ins, register, move, slots):
    """判断指令是否从栈帧 `FP` 加载已知指针参数到目标寄存器，命中返回槽位键。"""
    if ins["op"] != move or len(ins["operands"]) != 2:
        return
    source, destination = ins["operands"]
    if destination.get("register") == register and simple_address(source) and source.get("symbol", {}).get("pseudo") == "FP":
        key = offset(source)
        if key in slots:
            return key


def origins(ins, register, arch, code, flow, slots, seeds, seen):
    """沿到达定义边反向追溯基址寄存器的参数来源与累计位移，逐条产出 `(槽位键, 位移, 确定性)`。"""
    site = ins["id"], register
    if site in seen:
        return
    seen = seen | {site}
    for ident in flow.defs(ins["id"], register):
        parent = code.get(ident)
        if not parent:
            continue
        if parent["gaps"]:
            # 未建模指令会保守截断到达定义，此时用已加载过的参数寄存器种子兜底标为 possible。
            for key in seeds.get(register, ()):
                yield key, 0, "possible"
            continue
        key = argument_load(parent, register, MOVE[arch], slots)
        if key is not None:
            yield key, 0, "typed"
            continue
        args = parent["operands"]
        if len(args) not in (2, 3) or args[-1].get("register") != register:
            continue
        first = args[0]
        op = parent["op"]
        delta = 0
        if op == MOVE[arch] and len(args) == 2 and first["kind"] == "register":
            base = first.get("register")
        elif (len(args) == 2 and not first.get("symbol") and simple_address(first, allow_immediate=True)
              and (op == ADDRESS.get(arch) or (parent.get("operation") == "address"
                   and parent.get("write_width_bits") == 64 and parent.get("roles") == ["address", "write"]))):
            base = first.get("base")
            delta = offset(first)
        elif op in ADD_IMMEDIATE[arch] and first["kind"] == "immediate" and type(first.get("value")) is int:
            base = args[-2].get("register") if len(args) == 3 else register
            delta = first["value"] * (-1 if op.startswith("SUB") else 1)
        else:
            continue
        if base:
            for key, displacement, certainty in origins(parent, base, arch, code, flow, slots, seeds, seen):
                yield key, displacement + delta, certainty


def annotate_gc_pointer_writes(graph, flow=None):
    """扫描所有可达汇编内存写指令，将命中 Go 结构体指针槽位的风险写标注到指令节点。"""
    hosts = defaultdict(list)
    for host in graph.get("go_hosts", []):
        if slots := parameter_slots(host):
            for target in host.get("assembly", []):
                hosts[target].append((host["id"], slots))
    if not hosts:
        return
    # 槽位来自 ABI0 帧。只对有槽位的函数取可达指令，反查时仍保留所有到达该指令的定义。
    targets = [fn for fn in graph["functions"] if fn["goarch"] in MOVE and fn["id"] in hosts
               and fn.get("symbol", {}).get("abi", "") in ("", "ABI0")]
    if not targets:
        return

    def instructions(fn):
        return (ins for block in fn["blocks"] if block.get("reachable") for ins in block["instructions"])

    if flow is None:
        # origins 只查询 defs，递归也只会落到当前函数的 code 内，无需为整包的控制流等边建表。
        sites = {ins["id"] for fn in targets for ins in instructions(fn)}
        flow = ValueFlow({"edges": (e for e in graph["edges"] if e["kind"] == "reaching_def" and e["to"] in sites)})
        del sites
    for function in targets:
        arch = function["goarch"]
        code = {ins["id"]: ins for ins in instructions(function)}
        for host_id, slots in hosts[function["id"]]:
            seeds = defaultdict(set)
            for ins in code.values():
                args = ins["operands"]
                dest = args[-1].get("register") if args else None
                key = argument_load(ins, dest, MOVE[arch], slots) if dest else None
                if key is not None:
                    seeds[dest].add(key)
            for store in code.values():
                for effect in store["memory"]:
                    address = effect["address"]
                    if (
                        effect["access"] not in {"write", "read-write", "unknown"}
                        or not effect["width_bits"]
                        or not simple_address(address)
                        or address.get("symbol")
                        or not (base := address.get("base"))
                    ):
                        continue
                    matches = {}
                    for key, displacement, certainty in origins(
                        store, base, arch, code, flow, slots, seeds, set()
                    ):
                        start = displacement + offset(address)
                        end = start + (effect["width_bits"] + 7) // 8
                        for slot in slots[key]:
                            if start < slot["offset"] + slot["size"] and slot["offset"] < end:
                                identity = key, slot["offset"]
                                if identity not in matches or certainty == "typed":
                                    matches[identity] = {
                                        **slot,
                                        "certainty": certainty,
                                        "host_id": host_id,
                                        "store_offset": start,
                                        "store_width_bits": effect["width_bits"],
                                    }
                    if matches:
                        store.setdefault("gc_pointer_writes", []).extend(matches[k] for k in sorted(matches))
