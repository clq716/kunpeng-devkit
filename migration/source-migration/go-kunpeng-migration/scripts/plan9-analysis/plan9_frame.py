"""单函数 Plan 9 TEXT 帧布局、入口契约、栈深偏移与纯 JMP 转发辅助。"""

from collections import defaultdict
from pathlib import PurePosixPath

from plan9_gc_safety import offset as address_offset, simple_address
from plan9_isa import (
    CPU_QUERIES, CPU_REGISTER_READS, COUNTER_READS, FLAGS, FRAME_POINTER, GPRS,
    IMPLICIT_CALL_PSEUDOS, LEAF_ALLOWED, LEAF_REQUIRED, MEMORY_ORDERING, RETURN_BYTES, SEGMENT_REGISTERS,
    STACK_ALIGNMENT, SYSTEM_BARE_BARRIERS, SYSTEM_FLAGS_STACK_OPS, SYSTEM_NONSTANDARD_TLS_OPS,
    SYSTEM_PRIMITIVE_OPS, SYSTEM_REGISTERS, THREAD_LOCAL_LOAD, integer_immediate, literal_immediate,
    simple_load_address,
)

_LEAF_IMPLICIT_CLOBBERS = frozenset({"SP", FRAME_POINTER, "R14", "R15", "MXCSR", "DF", *FLAGS})


def frame_bytes(function):
    """固定 TEXT 帧大小，无法确定时与零帧区分。"""
    text = (function.get("frame") or "").strip()
    if not text.startswith("$"):
        return None
    size, sep, args = text[1:].partition("-")
    if sep and not args.strip().isdecimal():
        return None
    try:
        value = int(size.strip(), 0)
    except ValueError:
        return None
    return value if value >= 0 else None


def frame_imports(host):
    """跨包补帧只支持声明中直接引用的别名.类型及其单层指针。"""
    frame = host.get("frame") or {}
    imports = host.get("imports") or {}
    paths = {}
    for group in ("params", "results"):
        for slot in frame.get(group) or ():
            name = slot["type"]
            alias, dot, typ = name.removeprefix("*").partition(".")
            if not name.startswith("*") and alias == host.get("package"):
                continue
            if dot and alias in imports and typ.isidentifier():
                paths[name] = imports[alias]
    return paths


def matches_arg_size(fn, expected):
    """区分合法省略、旧图遗漏及与显式参数区矛盾的帧。"""
    size = fn.get("args_size")
    omitted = fn.get("args_size_omitted", False)
    frame = fn.get("frame", "")
    if not isinstance(frame, str):
        return False
    # 分离旧图中附在帧后的参数区。帧本身可以带负号，例如 "$ - 0"。
    raw = frame.strip().removeprefix("$").lstrip()
    _, sep, suffix = raw.removeprefix("-").partition("-")
    if omitted is True:
        return "args_size" not in fn and not sep
    return (omitted is False and type(size) is int and size == expected
            and (not sep or literal_immediate("$" + suffix) == size))


def _aligned_layout(function):
    """按标签核对块间对齐填充。不为前缀、编码拼接或 PC 位移证明邻接。"""
    alignment = function.get("block_alignment")
    if function.get("goarch") != "amd64" or not isinstance(alignment, dict) or not alignment:
        return False
    blocks = function.get("blocks") or []
    labels = {b["id"] for b in blocks if b.get("labels") and b["id"] != function.get("entry")}
    if not alignment.keys() <= labels:
        return False
    if any(type(n) is not int or not 8 <= n <= 2048 or n & (n - 1) for n in alignment.values()):
        return False
    for e in function.get("edges") or ():
        if e.get("kind") in ("jump", "taken") and e.get("target_kind") != "local-label":
            return False
    return all(not i.get("encoding_evidence") and not i.get("repeat")
               and i.get("operation") not in (None, "lock-prefix", "repeat-prefix")
               for b in blocks for i in b["instructions"])


def resolved_exit(edges, block, kind):
    """唯一出边与无参末条的块、操作码和源行都必须一致。"""
    if len(edges) != 1 or not block["instructions"]:
        return False
    edge, ins = edges[0], block["instructions"][-1]
    return (edge["kind"] == kind and edge["from"] == block["id"]
            and edge.get("opcode") == ins["op"] and edge.get("line") == ins["line"]
            and not any(edge.get(k) for k in ("to", "target", "target_kind", "target_line", "unresolved", "unresolved_reason"))
            and not ins["operands"] and not ins.get("args") and isinstance(ins.get("text"), str)
            and ins["text"].strip() == ins["op"])


def _entry_layout(function, *, aligned):
    """普通入口要求指令次序完整。仅在不依赖机器指令邻接时允许已核对的对齐填充。"""
    order = function.get("complete_instruction_order") is True
    if "block_alignment" in function:
        order = aligned and not order and _aligned_layout(function)
    return (order
            and function.get("has_stack_metadata") is False and not function.get("macro_incomplete")
            and set(function.get("text_flags") or ()) <= LEAF_ALLOWED)


def plain_entry(function, *, kernel=False):
    """整核匹配不能跳过对齐块内的指令缺口。"""
    return (_entry_layout(function, aligned=kernel) and ("block_alignment" not in function
            or all(not i.get("gaps") for b in function["blocks"] for i in b["instructions"])))


def retry_path(function):
    """识别唯一入口、带 taken 自回边的重试块和成功返回块，具体失败条件由指令证据给出。"""
    blocks, edges = function.get("blocks", ()), function.get("edges", ())
    if (len(blocks) != 3 or len(edges) != 4 or not all(b.get("reachable") for b in blocks)
            or any(edge.get("unresolved_reason") for edge in edges)):
        return None
    entry = function.get("entry")
    loop = next((e["to"] for e in edges if e["from"] == entry and e["kind"] == "next"), None)
    done = next((e["from"] for e in edges if e["kind"] == "return"), None)
    if (len({entry, loop, done}) == 3 and {entry, loop, done} == {b["id"] for b in blocks}
            and {(e["from"], e["kind"], e.get("to", "")) for e in edges} == {
                (entry, "next", loop), (loop, "taken", loop), (loop, "fallthrough", done), (done, "return", "")}):
        return entry, loop, done
    return None


def direct_symbol(ins):
    """仅接受零偏移、无基址和变址的具名 SB 目标。"""
    if len(ins["operands"]) != 1:
        return None
    operand = ins["operands"][0]
    symbol = operand.get("symbol") or {}
    raw = operand.get("raw", "")
    if "indirect" in operand or not isinstance(raw, str) or raw.lstrip().startswith("*") or ins.get("memory"):
        return None
    if (simple_address(operand) and not operand.get("base") and not operand.get("offset")
            and symbol.get("pseudo") == "SB" and symbol.get("name") and not symbol.get("offset")):
        return symbol


def direct_predecessors(fn, blocks, *, conditional_only=True):
    """复核有序块的唯一标签、顺序边和块内直接转移。"""
    if (not blocks or fn["entry"] != next(iter(blocks)) or len(blocks) != len(fn["blocks"])
            or set(fn["reachable_blocks"]) != blocks.keys()):
        return
    labels = [label for b in blocks.values() for label in b["labels"]]
    if len(labels) != len(set(labels)):
        return
    order = list(blocks)
    following = dict(zip(order, order[1:]))
    incoming, outgoing = {k: [] for k in order}, {k: {} for k in order}
    for edge in fn["edges"]:
        src, kind, dst = edge["from"], edge["kind"], edge.get("to")
        if (edge.get("unresolved_reason") or edge.get("unresolved") or src not in outgoing
                or kind in outgoing[src]):
            return
        outgoing[src][kind] = edge
        if kind != "return":
            if dst not in incoming:
                return
            incoming[dst].append(edge)
        if kind in ("next", "fallthrough") and (
                following.get(src) != dst or not blocks[dst]["instructions"]
                or edge.get("target_line") != blocks[dst]["instructions"][0]["line"]):
            return
    for key, node in blocks.items():
        edges = outgoing[key]
        code = node["instructions"]
        if not node["reachable"] or not code or any(
                ins.get("flow") or "target" in ins["roles"] or ins["operation"] in ("return", "terminal-trap")
                for ins in code[:-1]):
            return
        end = code[-1]
        flow = end["flow"]
        if flow == "return":
            if end["operation"] != "return" or not resolved_exit(list(edges.values()), node, "return"):
                return
        elif flow in ("taken", "jump"):
            if (len(end["operands"]) != 1 or end["operation"] != ("branch" if flow == "taken" else flow)
                    or any(e.get("opcode") != end["op"] or e["line"] != end["line"] for e in edges.values())):
                return
            if (flow == "jump" and conditional_only
                    or edges.keys() != ({"taken", "fallthrough"} if flow == "taken" else {"jump"})):
                return
            jump = edges[flow]
            label = jump.get("target")
            target = blocks[jump["to"]]
            # 连续标签可来自不同源文件。块只记录首标签行，其他标签由唯一归属定位。
            labels, line = target["labels"], jump.get("target_line")
            if (jump.get("target_kind") != "local-label" or not isinstance(label, str)
                    or label not in labels or conditional_only and len(labels) != 1
                    or type(line) is not int or line <= 0 or label == labels[0] and line != target["start_line"]
                    or end["text"] != end["op"] + " " + label or end["operands"][0].get("raw") != label
                    or end["args"] != [label] or end["operands"][0].get("symbol") != {"name": label}):
                return
        elif (flow != "next" or edges.keys() != {"next"} or "target" in end["roles"]
              or end["operation"] in ("return", "terminal-trap")):
            return
    return incoming


def matches_target(function, target):
    """候选已按架构、目录、符号名和 ABI 分组，再检查定义的包、偏移和链接范围。"""
    declared = function["symbol"]
    package = declared.get("package", "").replace("∕", "/")
    return (not declared.get("offset") and declared.get("name") == target.get("name")
            and (not package or package == target.get("package", "").replace("∕", "/"))
            and declared.get("linkage") == target.get("linkage")
            and bool(declared.get("static")) == bool(target.get("static")))


# 只影响值的缺口：公式未知的指令和传播到的使用者保留已证读写范围。
_VALUE_GAPS = frozenset({"unmodelled-instruction-formula", "depends-on-unknown-value"})
# 只影响访存顺序的缺口：寄存器和已声明的访存不变，但阻断内存稳定性证明。
_ORDERING_GAPS = frozenset({"memory-ordering-barrier", "non-temporal-store-requires-ordering"})


def _reasons(ins):
    return {gap.partition(":")[0] for gap in ins.get("gaps", ())}


def _structure_unknown(ins):
    """未登记的原因一律按结构未知处理，新增缺口名不会自动放宽读写范围。"""
    return bool(_reasons(ins) - _VALUE_GAPS - _ORDERING_GAPS)


def stack_change(ins):
    """返回指令执行后的 SP 增量。栈上内容未证时，已声明的固定增量仍然有效。"""
    if "SP" not in ins.get("writes", ()) or _reasons(ins) - _VALUE_GAPS:
        return None
    if ins.get("operation", ins.get("kind")) == "adjust-stack":
        amount = integer_immediate(ins["operands"][0])
        return -amount if amount is not None and "unmodelled-instruction-formula" not in _reasons(ins) else None
    accesses = ins["memory"] if "operation" in ins else ins.get("accesses", ())
    changes = [row["stack_delta"] for row in accesses if "stack_delta" in row and row.get("operand") is None]
    return changes[0] if len(changes) == 1 else None


def _saved_bp_bytes(function, size):
    """AMD64 序言仅在非 NOFRAME 且有栈帧或调用时保存 BP。"""
    if "NOFRAME" in (function.get("text_flags") or ()):
        return 0
    if size or any(ins.get("operation") == "call" or ins.get("op") in IMPLICIT_CALL_PSEUDOS
                   for block in function.get("blocks") or () for ins in block.get("instructions") or ()):
        return RETURN_BYTES
    return 0


def stack_depth_in_range(function, depth):
    """Go 用 int32 累计栈偏移。仅在最后一个字的边界检查零帧函数是否有隐式调用。"""
    size = frame_bytes(function)
    if size is None or depth < 0 or depth + size >= 1 << 31:
        return False
    return depth + size + RETURN_BYTES < 1 << 31 or not _saved_bp_bytes(function, size)


def _stack_layout(function, blocks, succ, reached, *, named=None):
    """按文本顺序累计栈深，检查所有可达边两端的深度是否一致。"""
    starts, ends, invalid, overflows = {}, {}, set(), []
    first_unproven = {}
    depth = 0
    for name, block in blocks.items():
        starts[name] = depth
        for pos, ins in enumerate(block["instructions"]):
            if named is not None and name in reached:
                # Go 先调整当前指令的具名位移，再累计 PUSH、POP 或 ADJSP。
                for arg in ins["operands"]:
                    symbol = arg.get("symbol")
                    if symbol and symbol.get("pseudo") in ("SP", "FP"):
                        named.append((name, pos, ins, arg, depth))
            delta = stack_change(ins)
            if delta is not None:
                depth -= delta
                # 缺固定帧信息时不能证明整体偏移溢出，也不影响单条压栈的已知效果。
                if frame_bytes(function) is not None and not stack_depth_in_range(function, depth):
                    invalid.add(name)
                    if name in reached and depth > 0:
                        overflows.append(ins)
            elif ("SP" in ins["writes"] and ins["operation"] != "return"
                  and name in reached and name not in first_unproven):
                # 普通寄存器写或未知调用会移动或失证 SP，后续符号位移不能再按静态偏移核对。
                first_unproven[name] = pos + 1
                invalid.update(succ[name])
        ends[name] = depth
    for name in reached:
        invalid.update(child for child in succ[name] if ends[name] != starts[child])
    return ends, invalid, first_unproven, overflows


def check_stack_offsets(function, blocks, succ, reached):
    """Go 按文本顺序调整具名 SP/FP 偏移。跳过调栈指令时，路径深度可能与编码不同。"""
    function.pop("unproven_frame_offsets", None)
    if function["goarch"] != "amd64":
        return
    named = []
    _, invalid, first_unproven, overflows = _stack_layout(function, blocks, succ, reached, named=named)
    for ins in overflows:
        ins["gaps"].append("inconsistent-stack-offset")
    # 合流时只要一条可达路径的深度不符，就不能再按符号名绑定槽。
    pending = list(invalid & reached)
    while pending:
        name = pending.pop()
        first_unproven[name] = 0  # 也可能从回边重新进入首次改写 SP 的块。
        pending.extend(succ[name] - invalid)
        invalid.update(succ[name])
    size = frame_bytes(function)
    bp = None
    for name, pos, ins, arg, depth in named:
        fp = arg["symbol"]["pseudo"] == "FP"
        if name not in first_unproven or pos < first_unproven[name]:
            # 32 位 LEA 允许位移截断。具名 SP 不含保存的 BP，FP 还需越过返回地址。
            if size is None or (ins["operation"] == "address" and ins["write_width_bits"] == 32):
                continue
            adjustment = size + depth
            if fp:
                if bp is None:
                    bp = _saved_bp_bytes(function, size)
                adjustment += bp + RETURN_BYTES
            offset = address_offset(arg)
            if type(offset) is int and -(1 << 31) <= offset + adjustment < 1 << 31:
                continue
        if fp:
            function["unproven_frame_offsets"] = True
        if "inconsistent-stack-offset" not in ins["gaps"]:
            ins["gaps"].append("inconsistent-stack-offset")


def unknown_clobber(ins):
    """寄存器改写范围未知。结构未知才覆盖全部寄存器，公式未知和排序缺口不改写范围外的寄存器。"""
    return _structure_unknown(ins)


def unknown_memory(ins):
    """内存访问范围未知。结构未知可能访问任意内存，公式未知与排序缺口不产生访存。"""
    return _structure_unknown(ins)


_BARRIERS = MEMORY_ORDERING.keys() | {"lock-prefix", "atomic-exchange"}


def memory_barrier(ins):
    """屏障与未决访存都阻断内存稳定性证明。即使报告已说明可见性次序也不能重排。"""
    return ins.get("operation", ins.get("kind")) in _BARRIERS or bool(_reasons(ins) - _VALUE_GAPS)


def external_jump_targets(function):
    """列出当前函数可达路径上直接跳往 SB 符号的目标。解析到本包函数也须核验转发。"""
    if not function.get("edges"):
        return []  # 仅指令指纹的输入可以没有块 ID。
    reached = function.get("reachable_blocks")
    if reached is None:
        # 旧图缺少可达表时仅排除明确不可达的来源。缺少块 ID 仍需提示复核。
        excluded = {b["id"] for b in function.get("blocks", ()) if "id" in b and b.get("reachable") is False}
        reached = {e.get("from") for e in function["edges"]} - excluded
    reached = set(reached)
    return sorted({"".join(e["target"].split()) for e in function.get("edges", ())
                   if e.get("kind") in ("jump", "taken") and e.get("target_kind") == "symbol"
                   and e.get("target") and e.get("from") in reached})


def local_transfer(function, ins):
    """只在同包 ABI0 汇编之间核对纯 JMP 转发。跨 ABI 的包装代码可能重置 X15。"""
    if function["goarch"] != "amd64" or function["symbol"].get("abi", "") not in ("", "ABI0"):
        return False
    target = direct_symbol(ins)
    return bool(target and not target.get("package") and target.get("linkage") in ("bare", "package")
                and target.get("abi", "") in ("", "ABI0"))


def abi0_move_effect(ident):
    """调用时的栈依次提供目标、源及字节数。复制允许重叠，起点在先前的写入之后。"""
    return {"instruction": ident, "operation": "abi0_memmove", "args": ["dst", "src", "byte_count"],
            "read": "src[:byte_count]", "write": "dst[:byte_count]", "overlap": True}


def eligible_frame(function):
    """校验单函数入口架构、TEXT 标志、栈帧和 ABI0 约定。"""
    flags = set(function.get("text_flags") or ())
    size = frame_bytes(function)
    symbol = function.get("symbol")
    if (function.get("goarch") != "amd64" or not LEAF_REQUIRED <= flags <= LEAF_ALLOWED
            or size is None or (size and "NOFRAME" in flags)
            or not isinstance(symbol, dict) or symbol.get("abi", "") not in ("", "ABI0")):
        return None
    return size


def forwards_call(function, ins):
    """只有无帧、无附加指令、目标已解析的单次直接跳转，才原样传递调用上下文。"""
    if (len(function["blocks"]) != 1 or len(function["edges"]) != 1
            or eligible_frame(function) != 0 or not local_transfer(function, ins)):
        return False
    edge = function["edges"][0]
    return (edge["kind"] == "jump" and not edge.get("to") and ins["operation"] == "jump"
            and not ins["gaps"] and len(function["blocks"][0]["instructions"]) == 1)


def go_jump_target(function, host):
    """为未解析的包内纯尾跳提供当前 Go 源码位置。不会建立指令图调用边或推断签名等价。"""
    body = (host or {}).get("jump_body")
    if (not body or not function or not function.get("build_active") or not plain_entry(function)
            or host.get("role") != "declaration" or host.get("receiver") or host.get("goarch") != "amd64"
            or host.get("assembly") != [function["id"]] or host["name"] != function["name"]
            or function["symbol"].get("linkage") != "package"
            or PurePosixPath(body["file"]).parent != PurePosixPath(function["file"]).parent):
        return None
    blocks = function["blocks"]
    if not blocks or not blocks[0]["instructions"]:
        return None
    ins = blocks[0]["instructions"][0]
    if (ins.get("callee") or ins.get("macro_id") or ins.get("source_file", function["file"]) != function["file"]
            or not forwards_call(function, ins)):
        return None
    symbol = direct_symbol(ins)
    if symbol["linkage"] != "package" or symbol.get("static") or symbol["name"] != body["function"]:
        return None
    return {**body, "jump_line": ins["line"]}


def fp_slot_names(slots, stem, *, declared=None, blank_offset=None):
    """核对 asmdecl 名称。旧图只给出的 argN 可能是占位名，不能据此证明 FP 访问。"""
    if declared is not None and len(declared) != len(slots):
        return
    names = []
    anonymous = 0
    for i, slot in enumerate(slots):
        display = slot.get("name")
        name = slot.get("fp_name", display)
        if not isinstance(name, str) or not name or display == "_":
            return
        unnamed = False
        if display == f"arg{i + 1}":
            if "fp_name" not in slot:
                return
            if name == "_":
                if stem != "arg" or blank_offset is None or slot["offset"] != blank_offset:
                    return
            elif name != display:
                if name != (stem + str(i) if i else stem):
                    return
                unnamed = True
                anonymous += 1
        elif "fp_name" in slot:
            return
        if declared is not None and declared[i] != ("" if unnamed else name):
            return
        names.append(name)
    if anonymous in (0, len(slots)):
        return names


def branch_target(edge, branch, blocks, positions):
    """直接 PC 分支按本 TEXT 内的指令序号复核，标签边仍按名称核验。"""
    if edge.get("opcode") != branch["op"]:
        return False
    operand = branch["operands"][0]
    text = edge.get("target")
    if edge.get("target_kind") == "local-label":
        return operand.get("symbol") == {"name": text}
    if (edge.get("target_kind") != "pc-relative" or not isinstance(text, str)
            or branch.get("args") != [text] or edge.get("line") != branch["line"]
            or operand.get("raw") != text or operand.keys() != {"kind", "raw", "symbol"}):
        return False
    target = blocks[edge["to"]]["instructions"]
    raw = text.replace(" ", "")
    if not target or edge.get("target_line") != target[0]["line"] or not raw.endswith("(PC)"):
        return False
    # 提取器已给出完整指令序。PC 指向分支本身，偏移不是字节数。
    distance = positions[target[0]["id"]] - positions[branch["id"]]
    symbol = operand.get("symbol")
    return (isinstance(symbol, dict) and not symbol.keys() - {"name", "pseudo", "offset"}
            and symbol.get("name") == symbol.get("pseudo") == "PC"
            and type(symbol.get("offset", 0)) is int
            and literal_immediate("$" + raw[:-4]) == symbol.get("offset", 0) == distance)


def leaf_registers(function):
    """汇总单函数所有可达路径的读写；含 CALL、间隙、未解析控制边或写 SP 返回 None。"""
    size = eligible_frame(function)
    if size is None:
        return None
    reached = set(function["reachable_blocks"])
    returns, sources = set(), set()
    for edge in function["edges"]:
        if edge["from"] not in reached:
            continue
        sources.add(edge["from"])
        if edge.get("unresolved_reason"):
            return None
        if edge["kind"] == "return":
            returns.add(edge["from"])
        elif edge["kind"] not in ("next", "taken", "fallthrough", "jump") or edge.get("to") not in reached:
            return None
    if not returns or sources != reached:
        return None
    writes, reads = set(_LEAF_IMPLICIT_CLOBBERS), set()
    # Go 汇编器扫描整个 TEXT 决定是否为零帧函数建立 BP，包括不可达指令。
    if not size and not any(
        i["gaps"] or i["operation"] in ("call", "opaque")
        for b in function["blocks"] if b["id"] not in reached for i in b["instructions"]
    ):
        writes.discard(FRAME_POINTER)
    for block in function["blocks"]:
        if block["id"] not in reached:
            continue
        end = block["instructions"][-1]
        if block["id"] in returns and (end["operation"] != "return" or end["operands"]):
            return None
        for ins in block["instructions"]:
            if ins["gaps"] or "SP" in ins["writes"] or ins["operation"] == "call":
                return None
            writes.update(ins["writes"])
            reads.update(ins["reads"])
    return sorted(writes), reads


SCOPE_MODES = ("repo-callstack", "all-go-hosts", "all")
_HW_PROBE_OPS = frozenset({"CPUID", "XGETBV"}).union(CPU_REGISTER_READS, COUNTER_READS, CPU_QUERIES)
_ADMITTED_CALL_STATUSES = frozenset({
    "direct", "cross-package-direct", "function-value-dispatch", "cross-package-dispatch",
})


def _reachable_blocks(function):
    blocks = function.get("blocks") or []
    if "reachable_blocks" in function:
        reached = set(function["reachable_blocks"])
        return [b for b in blocks if b.get("id") in reached]
    return [b for b in blocks if b.get("reachable", True)]


def is_builtin_memmove_only(function):
    """Return True iff the active amd64 function has only a single direct CALL runtime.memmove(SB) -> RET."""
    if not function or function.get("goarch") != "amd64":
        return False
    blocks = _reachable_blocks(function)
    by_id = {b.get("id"): b for b in blocks if b.get("id")}
    calls = [
        (block, ins)
        for block in blocks
        for ins in block.get("instructions") or ()
        if (ins.get("op") == "CALL"
            or ins.get("operation", ins.get("kind")) == "call"
            or ins.get("op") in IMPLICIT_CALL_PSEUDOS)
    ]
    if len(calls) != 1:
        return False
    call_block, ins = calls[0]
    if (ins.get("op") != "CALL" or ins.get("op") in IMPLICIT_CALL_PSEUDOS
            or not call_block.get("instructions")
            or call_block["instructions"][-1].get("id") != ins.get("id")):
        return False
    symbol = direct_symbol(ins)
    if not symbol or symbol.get("package") != "runtime" or symbol.get("name") != "memmove":
        return False
    next_edges = [
        edge for edge in function.get("edges") or ()
        if edge.get("from") == call_block.get("id")
        and edge.get("kind") == "next"
        and not edge.get("unresolved_reason")
    ]
    if len(next_edges) != 1:
        return False
    target = by_id.get(next_edges[0].get("to"))
    if not target or len(target.get("instructions") or ()) != 1:
        return False
    ret = target["instructions"][-1]
    if not ((ret.get("op") == "RET" or ret.get("operation", ret.get("kind")) == "return")
            and not ret.get("operands")):
        return False
    target_edges = [edge for edge in function.get("edges") or () if edge.get("from") == target.get("id")]
    if target_edges and (len(target_edges) != 1 or target_edges[0].get("kind") != "return"
                         or target_edges[0].get("unresolved_reason")):
        return False
    return True


def has_disallowed_calls(function):
    """Return True iff reachable code calls another function or implicit runtime helper other than memmove->RET."""
    blocks = _reachable_blocks(function)
    has_call = any(
        ins.get("op") == "CALL"
        or ins.get("operation", ins.get("kind")) == "call"
        or ins.get("op") in IMPLICIT_CALL_PSEUDOS
        for block in blocks
        for ins in block.get("instructions") or ()
    )
    return has_call and not is_builtin_memmove_only(function)


_NON_EFFECT_RETURN_OPS = frozenset({"RET", "RETQ", "NOP", "NOPW", "NOPL"})


def _is_acyclic_leaf(function):
    """Return True and reachable blocks when an amd64 function has no CALLs, loops, or back-edges."""
    blocks = _reachable_blocks(function)
    has_call = any(
        ins.get("op") == "CALL"
        or ins.get("operation", ins.get("kind")) == "call"
        or ins.get("op") in IMPLICIT_CALL_PSEUDOS
        for block in blocks
        for ins in block.get("instructions") or ()
    )
    if has_call:
        return False, blocks
    if any(r.get("kind") == "loop" for r in function.get("regions") or ()):
        return False, blocks
    order = {b.get("id"): idx for idx, b in enumerate(blocks) if b.get("id")}
    for edge in function.get("edges") or ():
        src, dst = edge.get("from"), edge.get("to")
        if src in order and dst in order and order[dst] <= order[src] and edge.get("kind") in (
                "jump", "taken", "next", "fallthrough"):
            return False, blocks
    return True, blocks


def is_hw_probe_function(function, host, call_status):
    """Return True for package-init CPUID probes and call-free, loop-free hardware register/CPUID readers."""
    if call_status in ("package-init-call", "package-init-call-candidate"):
        return True
    acyclic, blocks = _is_acyclic_leaf(function)
    if not acyclic:
        return False
    return any(ins.get("op") in _HW_PROBE_OPS for block in blocks for ins in block.get("instructions") or ())


def is_x86_system_primitive(function):
    """Return True for non-compute x86 privileged/port/MSR/system-reg/TLS-32/leaf-flags/bare-barrier wrappers."""
    if not function or function.get("goarch") != "amd64":
        return False
    acyclic, blocks = _is_acyclic_leaf(function)
    tls_name = THREAD_LOCAL_LOAD["register"]
    opcodes = []
    for block in blocks:
        for ins in block.get("instructions") or ():
            op = ins.get("op", "")
            opcodes.append(op)
            if op in SYSTEM_PRIMITIVE_OPS:
                return True
            for arg in ins.get("operands") or ():
                kind = arg.get("kind")
                if kind == "register":
                    name = arg.get("register")
                    if name in SYSTEM_REGISTERS or name in SEGMENT_REGISTERS:
                        return True
                elif kind == "symbol":
                    sym = arg.get("symbol") or {}
                    name = sym.get("name")
                    if not sym.get("pseudo") and (name in SYSTEM_REGISTERS or name in SEGMENT_REGISTERS):
                        return True
                    if op in SYSTEM_NONSTANDARD_TLS_OPS and sym == {"name": tls_name}:
                        return True
    if not acyclic:
        return False
    if any(op in SYSTEM_FLAGS_STACK_OPS for op in opcodes):
        return True
    non_ret = [op for op in opcodes if op not in _NON_EFFECT_RETURN_OPS]
    return bool(non_ret) and all(op in SYSTEM_BARE_BARRIERS for op in non_ret)


def classify_function_scope(function, host, call_status, *, scope="repo-callstack", forwarded_host=None):
    """Classify an active amd64 function into in-scope, hw-probe, or out-of-scope under the requested scope mode."""
    if scope not in SCOPE_MODES:
        raise ValueError(f"unsupported scope mode: {scope!r}")
    eff_host = host if (host and host.get("role") == "declaration") else forwarded_host
    if has_disallowed_calls(function):
        default_status, default_reason = "out-of-scope", "has-call"
    elif not eff_host or eff_host.get("role") != "declaration":
        default_status, default_reason = "out-of-scope", "no-go-declaration"
    elif not (eff_host.get("frame") or {}).get("complete"):
        default_status, default_reason = "out-of-scope", "incomplete-go-frame"
    elif is_hw_probe_function(function, eff_host, call_status):
        default_status, default_reason = "hw-probe", "hw-probe"
    elif is_x86_system_primitive(function):
        default_status, default_reason = "out-of-scope", "x86-system-primitive"
    elif call_status in _ADMITTED_CALL_STATUSES:
        default_status, default_reason = "in-scope", "repo-callstack"
    elif call_status == "function-value-only":
        default_status, default_reason = "out-of-scope", "function-value-only"
    elif (eff_host.get("name") or "")[:1].isupper():
        default_status, default_reason = "out-of-scope", "exported-no-repo-caller"
    else:
        default_status, default_reason = "out-of-scope", "no-repo-go-caller"

    if scope == "repo-callstack":
        status, reason = default_status, default_reason
    elif scope == "all-go-hosts":
        if (default_status, default_reason) == ("out-of-scope", "exported-no-repo-caller"):
            status, reason = "in-scope", "exported-go-host"
        else:
            status, reason = default_status, default_reason
    else:
        status, reason = "in-scope", default_reason
    return {
        "status": status,
        "reason": reason,
        "default_status": default_status,
        "default_reason": default_reason,
        "admitted": status == "in-scope",
    }
