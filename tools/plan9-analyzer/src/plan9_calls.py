"""为直接调用确定正常返回时的帧基址和可保留寄存器。原图保留调用的通用缺口。"""

from collections import defaultdict, deque
from pathlib import PurePosixPath

from analyzer_common import align_up, go_abi_slot
from go_signature import blank_identifier_count, compare_go_signatures, parse_go_signature
from plan9_gc_safety import fp_address, offset as address_offset, simple_address
from plan9_vnni import encoding_context, encoding_successor, verified_instruction
from plan9_isa import (
    ABI0_CALL, ABI0_COMPLEX_COMPONENTS, ABI0_FIELD_SEPARATOR, ABI0_INTEGER_SIZES, ABI0_MAX_ARRAY_STRUCT_PARTS,
    ABI0_STACK_MAPS, MEMORY_ORDERING, STACK_ALIGNMENT,
    FLAGS, FRAME_POINTER, GPRS, IMPLICIT_CALL_PSEUDOS, LEAF_ALLOWED, LEAF_CLOBBERS, LEAF_REQUIRED,
    MASK_UNITS, RETURN_BYTES, VECTOR_UNITS,
    integer_immediate, literal_immediate, preserves_vector_low, simple_load_address, unit,
)

# 单个函数反查依赖时允许的节点访问次数。超过即撤回全部返回定义，并显式报告。
DEPENDENCY_BUDGET = 400_000
_MEMORY, _UNDEFINED, _CONDITIONAL = 1, 2, 4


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
    """复核有序块的唯一标签、顺序边和直接转移。CALL 仅记录正常返回的下一块。"""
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
        if kind not in ("return", "call"):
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
        elif flow in ("taken", "jump", "call"):
            if (len(end["operands"]) != 1 or end["operation"] != ("branch" if flow == "taken" else flow)
                    or any(e.get("opcode") != end["op"] or e["line"] != end["line"] for e in edges.values())):
                return
            if flow == "call":
                if (conditional_only or edges.keys() != {"call", "next"} or not direct_symbol(end)
                        or edges["call"].get("to") or edges["call"].get("target_kind") != "symbol"
                        or edges["call"].get("target") != end["operands"][0].get("raw")):
                    return
                continue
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


def _stack_layout(function, blocks, succ, reached, *, pushes=None, named=None):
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
                if pushes is not None and ins["operation"] == "push":
                    pushes[ins["id"]] = -depth
                # 缺固定帧信息时不能证明整体偏移溢出，也不影响单条压栈的已知效果。
                if frame_bytes(function) is not None and not stack_depth_in_range(function, depth):
                    invalid.add(name)
                    if name in reached and depth > 0:
                        overflows.append(ins)
            elif ("SP" in ins["writes"] and ins["operation"] not in ("call", "return")
                  and name in reached and name not in first_unproven):
                # 普通寄存器写会移动实际 SP，汇编器不会同步修正符号位移。该指令自身仍用先前的 SP。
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


def mark_normal_returns(function, blocks, by_source, reached):
    """正常返回后的 SP 记作新的逻辑帧基址，不与调用前的物理地址等同。"""
    if function["goarch"] != "amd64":
        return
    direct = []
    frame_intact = True
    for block in reached:
        instructions = blocks[block]["instructions"]
        for ins in instructions:
            if ins["operation"] == "call":
                outgoing = by_source[block]
                if (ins is instructions[-1] and ins["flow"] == "call" and direct_symbol(ins)
                        and ins["gaps"] == ["call-effects-require-summary"]
                        and len(outgoing) == 2 and not any(e.get("unresolved_reason") for e in outgoing)
                        and outgoing[0]["kind"] == "call" and not outgoing[0].get("to")
                        and outgoing[0].get("target_kind", "symbol") == "symbol"
                        and outgoing[1]["kind"] == "next" and outgoing[1].get("to") in reached):
                    direct.append(ins)
                    continue
            if "SP" in ins["writes"] or unknown_clobber(ins):
                frame_intact = False
    for ins in direct:
        ins["call_effect"] = {"restores_frame_base": frame_intact}


def call_push_offsets(function, blocks):
    """仅按直接调用正常返回的路径核对压栈位置。调用前后的槽值、寄存器和物理 SP 仍未知。"""
    if (not plain_entry(function) or function.get("possible_interior_entry")
            or not stack_depth_in_range(function, 0)
            or direct_predecessors(function, blocks, conditional_only=False) is None):
        return {}
    returns = set()
    succ = defaultdict(set)
    for edge in function["edges"]:
        if edge.get("to"):
            succ[edge["from"]].add(edge["to"])
        elif edge["kind"] == "return":
            returns.add(edge["from"])
    calls = False
    for block in blocks.values():
        for ins in block["instructions"]:
            if ins["operation"] == "call":
                # call_effect 由 mark_normal_returns 检查正常后继后重建，不能据此认定已恢复入口帧。
                summary = ins.get("callee_summary") or {}
                if (not ins.get("call_effect") or not ins.get("callee") or not local_transfer(function, ins)
                        or summary.get("gaps") != [] or not isinstance(summary.get("outputs"), list)
                        or "SP" in summary["outputs"]):
                    return {}
                calls = True
            elif ins["gaps"] or ("SP" in ins["writes"] and ins["operation"] not in ("push", "pop")):
                return {}
    if not calls or not returns:
        return {}
    offsets = {}
    ends, invalid, unproven, _ = _stack_layout(function, blocks, succ, blocks, pushes=offsets)
    if invalid or unproven or any(ends[r] for r in returns):
        return {}
    return offsets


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
    """只在同包 ABI0 汇编之间使用局部摘要。跨 ABI 的包装代码可能重置 X15。"""
    if function["goarch"] != "amd64" or function["symbol"].get("abi", "") not in ("", "ABI0"):
        return False
    target = direct_symbol(ins)
    return bool(target and not target.get("package") and target.get("linkage") in ("bare", "package")
                and target.get("abi", "") in ("", "ABI0"))


def abi0_move_effect(ident):
    """调用时的栈依次提供目标、源及字节数。复制允许重叠，起点在先前的写入之后。"""
    return {"instruction": ident, "operation": "abi0_memmove", "args": ["dst", "src", "byte_count"],
            "read": "src[:byte_count]", "write": "dst[:byte_count]", "overlap": True}


def _straight_copy_encodings(function):
    """只核对普通寄存器搬运和基址读取。每段原始字节须唯一顺序到达下一块，最终是源码 RET。"""
    blocks = function["blocks"]
    if (not encoding_context(function) or function["entry"] != blocks[0]["id"]
            or len(function["edges"]) != len(blocks)):
        return False
    edges = defaultdict(list)
    for edge in function["edges"]:
        edges[edge["from"]].append(edge)
    if not resolved_exit(edges[blocks[-1]["id"]], blocks[-1], "return"):
        return False
    previous = None
    for pos, block in enumerate(blocks):
        last = block["instructions"][-1]
        for ins in block["instructions"]:
            if "SP" in ins["reads"] or "SP" in ins["writes"]:
                return False
            if "encoding_evidence" not in ins:
                if ins["flow"] and not (ins is last and ins["flow"] == "return" and pos == len(blocks) - 1):
                    return False
                previous = None
                continue
            if (ins is not last or pos == len(blocks) - 1 or ins["operation"] != "copy"
                    or not verified_instruction(ins) or len(ins["operands"]) != 2):
                return False
            source, dest = ins["operands"]
            if dest.get("register") not in GPRS or not (
                    source.get("register") in GPRS or source["kind"] == "memory" and source.get("base") in GPRS
                    and simple_load_address(source)):
                return False
            parts = ins["encoding_evidence"]
            if parts[0].get("raw_prev_id") != previous or ins.get("column") != parts[0].get("column"):
                return False
            previous = parts[-1]["id"]
            if any(not part["id"].startswith(function["id"] + "/")
                   or part.get("source_file") != ins.get("source_file")
                   or part.get("macro_id") != ins.get("macro_id") for part in parts):
                return False
        if pos + 1 < len(blocks):
            outgoing = edges[block["id"]]
            if (len(outgoing) != 1 or "encoding_evidence" not in last
                    or not encoding_successor(last, outgoing[0], blocks[pos + 1])):
                return False
    return True


def _uninterrupted_leaf(function):
    """Go 判断自动 NOSPLIT 时遍历整个 TEXT，包括不可达调用。"""
    encoded = False
    for block in function["blocks"]:
        for ins in block["instructions"]:
            if (ins["gaps"] or ins["operation"] in ("call", "opaque") or ins["op"] == ABI0_CALL
                    or ins["op"] in IMPLICIT_CALL_PSEUDOS):
                return False
            encoded |= "encoding_evidence" in ins
    return not encoded or _straight_copy_encodings(function)


def eligible_frame(function, *, infer_leaf=False):
    flags = set(function.get("text_flags") or ())
    size = frame_bytes(function)
    symbol = function.get("symbol")
    if (infer_leaf and "NOSPLIT" not in flags and size == 0 and plain_entry(function)
            and _uninterrupted_leaf(function)):
        flags.add("NOSPLIT")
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


def _struct_parts(slot):
    """只展开逐字段紧密覆盖的整数结构体。偏移来自 go/types，不拆解汇编标识符。"""
    fields = slot["fields"]
    start, size = slot["offset"], slot["size"]
    if (type(start) is not int or type(size) is not int or start < 0 or size <= 0
            or not isinstance(fields, list) or not fields or slot.get("unnamed") or "complex_kind" in slot):
        return None
    # 已有纯标量结构体不受展开预算约束。含数组时对整个槽计数，不能逐字段重置。
    arrays = any(isinstance(f, dict) and "array_length" in f for f in fields)
    limit = ABI0_MAX_ARRAY_STRUCT_PARTS if arrays else len(fields)
    parts = []
    offset, align = start, 1
    for field in fields:
        if not isinstance(field, dict):
            return None
        array = "array_length" in field
        keys = {"array_length", "element_size"} if array else {"size"}
        count = field.get("array_length", 1)
        name, width = field.get("name"), field.get("element_size" if array else "size")
        if (field.keys() != {"name", "offset"} | keys
                or not isinstance(name, str) or not name.isidentifier() or name == "_"
                or type(count) is not int or not 0 <= count <= limit - len(parts)
                or type(width) is not int or width not in ABI0_INTEGER_SIZES
                or type(field.get("offset")) is not int or field["offset"] != offset or offset % width):
            return None
        align = max(align, width)
        for index in range(count):
            member = name + ABI0_FIELD_SEPARATOR + str(index) if array else name
            parts.append({"name": slot["name"] + ABI0_FIELD_SEPARATOR + member,
                          "offset": offset, "size": width, "struct_field": member})
            offset += width
    # 零长数组仍参与对齐，非空结构体末尾的零宽字段会引入未覆盖的填充。
    if fields[-1].get("array_length") == 0 or offset != start + size or start % align or size % align:
        return None
    return parts


def _component(slot):
    return "complex_kind" in slot or "struct_field" in slot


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


def _tail_jump(block, edge, private):
    """同一个跳转必须在指令、符号和控制边上指向相同的零偏移目标。"""
    ins = block["instructions"][-1]
    sym = direct_symbol(ins)
    if not sym or not simple_load_address(ins["operands"][0], sb=True):
        return False
    text = sym["name"] + "<>(SB)" if private else "·" + sym["name"] + "(SB)"
    raw = ins["operands"][0]["raw"]
    return (ins["operation"] == "jump" and ins.get("flow") == "jump" and ins["args"] == [raw]
            and ins.get("text") == ins["op"] + " " + raw
            and sym.get("static", False) is private and "".join(raw.split()) == text
            and edge == {"from": block["id"], "to": "", "kind": "jump", "line": ins["line"],
                         "opcode": ins["op"], "target": raw, "target_kind": "symbol"})


def _tail_block(fn):
    """允许条件分支跳过一条备用尾跳。只取已核实直接到达的末块，不推断备用路径。"""
    blocks = fn["blocks"]
    if (len(blocks) not in (1, 3) or fn["entry"] != blocks[0]["id"]
            or any(not b["reachable"] or not b["instructions"] for b in blocks)):
        return
    edges = {(e["from"], e["kind"]): e for e in fn["edges"]}
    tail = blocks[-1]
    if not _tail_jump(tail, edges.get((tail["id"], "jump")), True):
        return
    if len(blocks) == 1:
        return tail if len(fn["edges"]) == 1 else None
    head, other, _ = blocks
    guard, alt = head["instructions"], other["instructions"]
    if (len(fn["edges"]) != 4 or len(edges) != 4 or len(guard) != 2 or len(alt) != 1
            or any(b["labels"] for b in blocks) or not _tail_jump(other, edges.get((other["id"], "jump")), False)
            or alt[0].get("callee") or direct_symbol(alt[0])["name"] == fn["name"]):
        return
    test, branch = guard
    target = edges.get((head["id"], "taken"), {})
    fall = edges.get((head["id"], "fallthrough"))
    distance = (branch["operands"][0].get("symbol") or {}).get("offset") if branch["operands"] else None
    if (test["operation"] not in ("compare", "test") or test.get("flow") or branch["operation"] != "branch"
            or branch.get("flow") != "taken" or len(branch["operands"]) != 1 or not branch["reads"]
            or not set(branch["reads"]) <= set(test["writes"]) or target.get("to") != tail["id"]
            or target.get("target_kind") != "pc-relative" or target.get("unresolved_reason") or target.get("unresolved")
            or branch["operands"][0].get("kind") != "symbol"
            or target.get("target") not in (f"{distance}(PC)", f"{distance} ( PC )")
            or branch.get("text") != branch["op"] + " " + target["target"]
            or fall != {"from": head["id"], "to": other["id"], "kind": "fallthrough", "line": branch["line"],
                        "opcode": branch["op"], "target_line": alt[0]["line"]}):
        return
    ids = [i["id"] for b in blocks for i in b["instructions"]]
    positions = {iid: pos for pos, iid in enumerate(ids)}
    if len(positions) == len(ids) and branch_target(target, branch, {b["id"]: b for b in blocks}, positions):
        return tail


def tail_result_entry(fn):
    """仅证明入口指针到写入点的传递。结果值未证时仍须逐项验证基址的到达定义。"""
    if not _entry_layout(fn, aligned=True) or eligible_frame(fn) != 0 or not matches_arg_size(fn, 0):
        return False
    blocks = {b["id"]: b for b in fn["blocks"]}
    preds = direct_predecessors(fn, blocks, conditional_only=False)
    return bool(preds and not preds[fn["entry"]] and all(
        not (i["gaps"] and _reasons(i) - _VALUE_GAPS) and i["operation"] != "call"
        and not i.get("encoding_evidence") and "SP" not in i["writes"]
        for b in blocks.values() for i in b["instructions"]))


def _tail_result_slot(fn, host):
    """尾跳不建立新 ABI 帧。按本入口的声明核对唯一结果的槽名和字节布局。"""
    frame = host.get("frame") or {}
    signature = parse_go_signature(host.get("signature"), with_names=True)
    if (host.get("role") != "declaration" or host.get("assembly") != [fn["id"]]
            or not signature or frame.get("complete") is not True or len(frame.get("results") or ()) != 1
            or fn.get("unproven_frame_offsets") or type(fn.get("args_size")) is not int):
        return
    cursor, names = 0, []
    for group, stem in (("params", "arg"), ("results", "ret")):
        slots = frame.get(group) or []
        group_names = fp_slot_names(slots, stem, declared=signature["names"][group])
        if group_names is None:
            return
        names.extend(group_names)
        cursor = align_up(cursor, RETURN_BYTES)
        for slot, typ in zip(slots, signature[group]):
            layout = go_abi_slot(typ)
            if (not layout or not isinstance(slot.get("type"), str) or go_abi_slot(slot["type"]) != layout
                    or type(slot.get("size")) is not int or type(slot.get("offset")) is not int
                    or slot["size"] != layout[0] or slot["offset"] != align_up(cursor, layout[1])):
                return
            cursor = slot["offset"] + slot["size"]
    if len(names) == len(set(names)) and matches_arg_size(fn, cursor):
        return names[-1], frame["results"][0]


def tail_result_source(fn, host, jump):
    """只取同块紧邻直接私有尾跳的整字 FP 取址。调用者独立核对所有入边。"""
    if (eligible_frame(fn) != 0 or not plain_entry(fn) or fn["symbol"].get("static")
            or fn["symbol"].get("linkage") != "package" or not local_transfer(fn, jump)
            or any(i["gaps"] or i.get("encoding_evidence") or i.get("macro_id")
                   or "SP" in i["writes"] or i["operation"] == "call"
                   for b in fn["blocks"] for i in b["instructions"])):
        return
    block = _tail_block(fn)
    if not block:
        return
    code = block["instructions"]
    if len(code) < 2 or code[-1] is not jump or any(i.get("flow") for i in code[:-1]):
        return
    lea = code[-2]
    if lea["operation"] != "address" or lea["write_width_bits"] != 64 or len(lea["operands"]) != 2:
        return
    src, dst = lea["operands"]
    reg = dst.get("register")
    if (reg not in GPRS or reg in ("SP", FRAME_POINTER) or dst.get("raw") != reg or lea["writes"] != [reg]
            or not fp_address(src) or not simple_load_address(src)):
        return
    checked = _tail_result_slot(fn, host)
    if not checked:
        return
    name, slot = checked
    if src["symbol"]["name"] == name and address_offset(src) == slot["offset"]:
        return reg, {"function": fn["id"], "instruction": lea["id"][len(fn["id"]) + 1:],
                     "offset": slot["offset"], "width_bits": slot["size"] * 8}


def frame_copy_slots(frame, group, code):
    """展开已由 go/types 核实的结构体字段及复数分量，保留签名中的逻辑槽。"""
    slots = frame[group]
    if not any("complex_kind" in slot or "fields" in slot for slot in slots):
        return slots
    # asmdecl 的 FP 名称在参数区和结果区共享。这里只预留名字，空白标量仍须在转调时核实。
    names, structs = [], {}
    for item in (*frame["params"], *frame["results"]):
        display = item["name"]
        name = item.get("fp_name", display)
        if (not isinstance(display, str) or not display or display == "_"
                or not isinstance(name, str) or not name):
            return None
        # go/types 只为具名槽发布结构字段和复数拆分信息。
        if ("fields" in item or "complex_kind" in item) and name != display:
            return None
        names.append(name)
        if "fields" in item:
            fields = _struct_parts(item)
            if not fields:
                return None
            structs[item["name"]] = fields
            names.extend(field["name"] for field in fields)
            # asmdecl 为数组本身也保留名称，即使长度为零。
            names.extend(item["name"] + ABI0_FIELD_SEPARATOR + f["name"]
                         for f in item["fields"] if "array_length" in f)
        if "complex_kind" in item:
            names.extend(item["name"] + suffix for suffix in ABI0_COMPLEX_COMPONENTS)
    if len(names) != len(set(names)):
        return None
    parts = []
    for slot in slots:
        if "fields" in slot:
            parts.extend(structs[slot["name"]])
            continue
        if "complex_kind" not in slot:
            parts.append(slot)
            continue
        size, offset, name = slot["size"], slot["offset"], slot["name"]
        component_names = [name + suffix for suffix in ABI0_COMPLEX_COMPONENTS]
        i = 2 * len(parts)
        if (type(size) is not int or size not in (8, 16) or type(offset) is not int
                or offset < 0 or offset % (size // 2) or i >= len(code)
                or slot["complex_kind"] != f"complex{size * 8}"
                or (slot["type"] != slot["complex_kind"] and "." not in slot["type"])
                or slot.get("unnamed")):
            return None
        # 单次等宽搬移仍用整槽。拆分时只接受按实部、虚部连续传送的两个半槽。
        if code[i].get("width_bits") == size * 8:
            parts.append(slot)
        else:
            half = size // 2
            for index, part in enumerate(component_names):
                parts.append({"name": part, "size": half, "offset": offset + index * half,
                              "complex_kind": slot["complex_kind"]})
    return parts


def frame_copy_addresses(slot, src, dst, from_fp, *, require_name=False):
    """核对 FP 和 SP 同偏移。组件展开和最终转调证明还须核对 FP 符号。"""
    fp, sp = (src, dst) if from_fp else (dst, src)
    symbol = fp.get("symbol") or {}
    if not (fp_address(fp)
            and simple_address(sp) and sp.get("base") == "SP" and not sp.get("symbol")
            and address_offset(fp) == slot["offset"] == address_offset(sp)):
        return False
    return not (require_name or _component(slot)) or (
        symbol.get("name") == slot.get("fp_name", slot["name"])
        and not (set(symbol) - {"name", "pseudo", "offset"})
        and symbol.get("offset", 0) == slot["offset"]
        and all(type(v) is int for v in (address_offset(fp), address_offset(sp), symbol.get("offset", 0)))
    )


def _forward_slots(fn, host, facts, call):
    """沿用当前图的搬运事实，绑定调用点和整段指令，补核具名 FP 与可见改写。"""
    frame = host["frame"]
    signature = parse_go_signature(host["signature"], with_names=True)
    groups = ("params", "results")
    copies = [fact for fact in facts if fact["operation"] == "abi0-frame-copy"]
    if (not signature or frame["complete"] is not True
            or [f["group"] for f in copies] != [g for g in groups if frame[g]]):
        return None
    body = host["call_body"]
    blank = body.get("blank_param_offset")
    # 旧提取器也会把 _ 写成 argN，只有当前两份签名和独立的槽位证明同时匹配才可采用。
    if "blank_param_offset" in body:
        target = parse_go_signature(body["signature"], with_names=True)
        if (type(blank) is not int or blank < 0 or blank in body["pointer_params"]
                or not target or not any(s["offset"] == blank and a == b == "_" for s, a, b in zip(
                    frame["params"], signature["names"]["params"], target["names"]["params"]))
                or blank_identifier_count(host["signature"]) != 1 or blank_identifier_count(body["signature"]) != 1):
            return None
    elif blank_identifier_count(host["signature"]):
        return None
    params = fp_slot_names(frame["params"], "arg", declared=signature["names"]["params"], blank_offset=blank)
    results = fp_slot_names(frame["results"], "ret", declared=signature["names"]["results"])
    if params is None or results is None or len(set(params + results)) != len(params) + len(results):
        return None
    result = {"call": call["id"], "target": body}
    prefix = fn["id"] + "/"
    for group, block in zip(groups, fn["blocks"]):
        result[group] = []
        code = block["instructions"][:-1]
        slots = frame_copy_slots(frame, group, code)
        if slots is None or len(frame[group]) != len(signature[group]) or len(code) != 2 * len(slots):
            return None
        if not slots:
            continue
        fact = copies.pop(0)
        # 只展开无指针的组件。不得让拆开的字段或分量代替指针槽的证据。
        component_offsets = {s["offset"] for s in slots if _component(s)}
        if component_offsets and component_offsets.intersection(body["pointer_" + group]):
            return None
        returning = group == "results"
        if (fact["certainty"] != "observed" or fact["after_normal_return"] is not returning
                or prefix + fact["call_site"] != call["id"]
                or [prefix + ident for ident in fact["evidence"]] != [i["id"] for i in code]
                or len(fact["slots"]) != len(slots)):
            return None
        for slot, copy, load, store in zip(slots, fact["slots"], code[::2], code[1::2]):
            reg = load["operands"][1]["register"]
            if (any(type(x) is not int for x in (slot["offset"], slot["size"], copy["offset"], copy["bytes"]))
                    or (copy["offset"], copy["bytes"]) != (slot["offset"], slot["size"])
                    or not frame_copy_addresses(slot, load["operands"][0], store["operands"][1], not returning,
                                                require_name=True)
                    or reg in ("SP", FRAME_POINTER)
                    or load["writes"] != [reg] or store["writes"] or load["flow"] or store["flow"]
                    or load["operation"] != "copy" or store["operation"] != "copy"):
                return None
            if _component(slot) and (
                    reg not in GPRS or store["operands"][0].get("register") != reg or load["op"] != store["op"]
                    or any(move["width_bits"] != slot["size"] * 8 or move["write_width_bits"] != slot["size"] * 8
                           for move in (load, store))):
                return None
            result[group].append({"offset": slot["offset"], "size": slot["size"],
                                  "load": load["id"], "store": store["id"]})
    return result


def _forward_target(fn, host, call, body):
    """将唯一声明、汇编入口和本包 ABI0 目标绑定到已核实的 Go 定义。"""
    sym = fn["symbol"]
    target = direct_symbol(call)
    package = PurePosixPath(fn["file"]).parent
    return (fn["build_active"] is True and host["goarch"] == "amd64" and host["role"] == "declaration"
            and not host.get("receiver") and host["assembly"] == [fn["id"]]
            and host["name"] == fn["name"] == sym["name"]
            and sym["linkage"] == "package" and sym["pseudo"] == "SB" and not sym.get("package")
            and not sym.get("static") and not sym.get("offset") and local_transfer(fn, call)
            and target["linkage"] == "package" and not target.get("static")
            and host["name"] != target["name"] == body["function"]
            and PurePosixPath(body["file"]).parent == package == PurePosixPath(host["file"]).parent
            and type(body["line"]) is int and type(body["end_line"]) is int and 0 < body["line"] <= body["end_line"]
            and compare_go_signatures(body["signature"], host["signature"])["verdict"] == "compatible")


def _entry_stack_maps(fn):
    """仅接受首条指令之前完整的参数图与无本地指针图，不推断其他 PCDATA 的活跃范围。"""
    directives = fn.get("stack_metadata")
    if fn.get("has_stack_metadata") is not True or not isinstance(directives, list) or len(directives) != len(ABI0_STACK_MAPS):
        return False
    seen = set()
    for directive in directives:
        if (directive["op"] != "FUNCDATA" or type(directive["before"]) is not int or directive["before"] != 0):
            return False
        index, target = directive["operands"]
        key = index.get("value")
        if (type(key) is not int or key not in ABI0_STACK_MAPS or key in seen
                or index["kind"] != "immediate" or literal_immediate(index["raw"]) != key
                or target["kind"] != "memory" or set(target) != {"raw", "kind", "symbol"}
                or target["symbol"] != {"name": ABI0_STACK_MAPS[key], "linkage": "bare", "pseudo": "SB"}
                or "".join(target["raw"].split()) != ABI0_STACK_MAPS[key] + "(SB)"):
            return False
        seen.add(key)
    return True


def abi0_forward_effect(fn, host, facts):
    """转调的是原 Go 实现，结果仅在正常返回后定义。实参以外不允许有活跃指针或额外局部槽。"""
    proof = go_call_forwarding(fn, host, facts)
    if not proof:
        return None
    body = proof["target"]
    size = fn.get("args_size")
    try:
        pointers = body["pointer_params"]
        if (fn.get("text_flags") or body["pointer_results"] != [] or not isinstance(pointers, list)
                or type(size) is not int or size <= 0 or frame_bytes(fn) != -(-size // STACK_ALIGNMENT) * STACK_ALIGNMENT
                or any(type(p) is not int for p in pointers) or pointers != sorted(set(pointers))
                or not set(pointers).issubset(slot["offset"] for slot in proof["params"] if slot["size"] >= RETURN_BYTES)
                or not _entry_stack_maps(fn)):
            return None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return {**proof, "effects": "invoke-original-go-body", "on_normal_return": "copy-results",
            "may_not_return": True, "memory": "may-read-write", "clobbers": "all-registers-and-flags",
            "stack_maps": fn["stack_metadata"]}


def go_call_forwarding(fn, host, facts):
    """已核验的同包 Go 实现与单次 ABI0 调用的槽位对应。仅描述正常返回，不改变调用效果。"""
    body = (host or {}).get("call_body")
    if not body or not fn:
        return None
    try:
        first, last = fn["blocks"]
        site, follow, exit_edge = fn["edges"]
        call, ret = first["instructions"][-1], last["instructions"][-1]
        if not _forward_target(fn, host, call, body):
            return None
        # GO_ARGS 和 NO_LOCAL_POINTERS 会留下栈元数据。允许这种图，不据此推断指针图正确。
        if (fn.get("possible_interior_entry") or fn.get("caller_live_out") or fn.get("unproven_frame_offsets")
                or fn.get("macro_incomplete") or fn.get("macro_calls") or fn.get("block_alignment")
                or fn.get("source_file", fn["file"]) != fn["file"] or fn.get("args_size_omitted")
                or set(fn.get("text_flags") or ()) - {"NOSPLIT"}
                or not (plain_entry(fn) or fn.get("has_stack_metadata") is True)
                or fn["entry"] != first["id"] or first["id"] == last["id"]
                or fn["reachable_blocks"] != [first["id"], last["id"]]
                or not resolved_exit([exit_edge], last, "return") or ret["operation"] != "return"
                or ret["op"] != "RET" or ret["flow"] != "return" or ret["reads"] or ret["writes"] or ret["memory"]):
            return None
        for block in fn["blocks"]:
            if not block["reachable"] or block.get("labels"):
                return None
            for n, ins in enumerate(block["instructions"]):
                if (ins["id"] != f'{fn["id"]}/{block["id"]}/i{n}' or ins.get("macro_id")
                        or ins.get("source_file", fn["file"]) != fn["file"] or "encoding_evidence" in ins
                        or ins.get("undefined_flags") or (ins is not call and ins["gaps"])):
                    return None
        if (call["op"] != ABI0_CALL or call["operation"] != "call" or call["flow"] != "call" or call.get("callee")
                or call["call_resolution"] != "ambiguous-or-external"
                or call["gaps"] != ["call-effects-require-summary"]
                or call["call_effect"].get("restores_frame_base") is not True or len(call["call_effect"]) != 1
                or site["kind"] != "call" or site["to"] or site["target_kind"] != "symbol"
                or site["target"] != call["operands"][0]["raw"]
                or follow["kind"] != "next" or follow["to"] != last["id"]
                or follow["target_line"] != last["instructions"][0]["line"]
                or any(e["from"] != first["id"] or e["opcode"] != call["op"] or e["line"] != call["line"]
                       or e.get("unresolved_reason") or e.get("unresolved") for e in (site, follow))):
            return None
        # 两侧都没有槽位时，区域分析不会生成整槽搬运事实，单独核对空帧。
        if (not host["frame"]["params"] and not host["frame"]["results"]
                and (frame_bytes(fn) != 0 or not matches_arg_size(fn, 0))):
            return None
        return _forward_slots(fn, host, facts, call)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None


def private_call_scope(function):
    """检查汇编入口和符号，返回显式写集合。缺证据时沿用全部隐式改写。

    栈分裂只可能发生在调用方进入正文之前。这里仅判断正文内直接调用的前后关系，
    不推断跨调用方序言的值。被调者还须通过 leaf_registers 的 NOSPLIT 与出口检查。
    """
    if (not plain_entry(function) or frame_bytes(function) is None
            or function.get("symbol", {}).get("abi", "") not in ("", "ABI0")
            or any(e.get("unresolved_reason") or e["kind"] not in
                   ("return", "next", "taken", "fallthrough", "jump", "call")
                   or (e["kind"] not in ("return", "call") and not e.get("to"))
                   for e in function["edges"])):
        return None
    writes = set()
    for block in function["blocks"]:
        if block["id"] not in function["reachable_blocks"]:
            continue
        for ins in block["instructions"]:
            if ins.get("encoding_evidence"):
                return None
            if ins["operation"] == "call":
                if not (ins.get("callee") and ins.get("call_effect") and local_transfer(function, ins)):
                    return None
                continue
            if ins["gaps"]:
                return None
            writes.update(ins["writes"])
            for operand in ins["operands"]:
                # 非私有符号的地址、读写和隐式常量池都可能经 GOT。TLS 访问还可能被改写。
                if "float" in operand or operand.get("index") == "TLS" or operand.get("base") == "TLS":
                    return None
                symbol = operand.get("symbol") or {}
                if symbol.get("pseudo") == "SB" and not (
                    symbol.get("static") is True and not operand.get("index") and not operand.get("base")
                    and operand["kind"] == "memory"
                ):
                    return None
    return writes


def leaf_registers(function, *, infer_leaf=False):
    """汇总所有可达路径的改写并集。非叶、外跳和不透明形态都无法缩小改写范围。"""
    size = eligible_frame(function, infer_leaf=infer_leaf)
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
    writes, reads = set(LEAF_CLOBBERS), set()
    # Go 汇编器扫描整个 TEXT 决定是否为零帧函数建立 BP，包括不可达调用。
    if not size and not any(
        i["gaps"] or i["operation"] in ("call", "opaque")
        for b in function["blocks"] if b["id"] not in reached for i in b["instructions"]
    ):
        writes.discard(FRAME_POINTER)  # 下方仍会合并可达指令的显式改写。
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


def return_definitions(function, outgoing):
    """在任一出口可见的定义必须保留，仅所有正常出口均定义的寄存器可供调用后使用。"""
    origins = {}
    for edge in function["edges"]:
        if edge["kind"] != "return" or edge["from"] not in outgoing:
            continue
        for reg, choices in outgoing[edge["from"]].items():
            if reg != "@memory":
                origins.setdefault(reg, set()).update(choices)
    possible = {r: sorted(s - {function["id"]}) for r, s in origins.items() if s - {function["id"]}}
    definite = {r: sites for r, sites in possible.items()
                if function["id"] not in origins[r] and r not in LEAF_CLOBBERS
                and (r in GPRS or r in VECTOR_UNITS or r in MASK_UNITS)}
    return {"possible": possible, "definite": definite}


def _touches_memory(ins):
    """与 cpg.touches_memory 同一口径：访问范围未知、排序未决或有非预取访存。"""
    return memory_barrier(ins) or any(access["access"] != "prefetch" for access in ins["memory"])


def _result_register(ins):
    """指令结果所在的值单元。条件结果的标志位另有定义，只有结果寄存器以源非零为前提。"""
    if ins["roles"] and ins["roles"][-1] in ("write", "read-write") and ins["operands"]:
        return unit(ins["operands"][-1].get("register") or "")
    return None


def _closure(code, block_of, reaching, control, entry, roots, budget=DEPENDENCY_BUDGET):
    """从根节点反向汇总依赖，节点是 (指令, 值)。

    节点 (指令, 值) 表示该指令供给或读取这个值：供给时展开到它读到的其他值，读取时追到达定义。
    部分写与 SSE 窄写的旧值在读集合里，随同上溯；None 表示只看控制条件。
    访存指令另经 @memory 链追到可能到达它的写入，写入再展开到地址和数据，栈槽中转的依赖因此不丢。
    每个节点返回 (入口寄存器位集, 入口标志位集, 控制条件位集, 特征位)，特征位含数据读、
    未定义标志输入和条件结果。预算耗尽返回 None。
    """
    bits = {}

    def bit(name):
        return 1 << bits.setdefault(name, len(bits))

    def local(node):
        ident, value = node
        ins = code[ident]
        conditions = 0
        for branch in control.get(block_of[ident], ()):
            conditions |= bit(branch)
        if value is None:
            return 0, 0, conditions, 0
        if value == "@memory":
            # 内存链上的节点都算读取内存；到达定义里有入口时即依赖调用方的内存。
            return 0, 0, conditions, _MEMORY
        inherited = bit(value) if entry in reaching.get(node, ()) else 0
        registers, flags = (0, inherited) if value in FLAGS else (inherited, 0)
        marks = _MEMORY if any("read" in access["access"] for access in ins["memory"]) else 0
        if value in ins.get("undefined_flag_inputs", ()):
            marks |= _UNDEFINED
        if ins.get("result_requires_nonzero") and value == _result_register(ins):
            marks |= _CONDITIONAL
        return registers, flags, conditions, marks

    def precedents(node):
        ident, value = node
        ins = code[ident]
        for branch in control.get(block_of[ident], ()):
            for flag in code.get(branch, {}).get("reads", ()):
                yield branch, flag
        if value is None:
            return
        # 清高段只经下方同一单元的到达定义追溯低段，控制依赖不变。
        if value in ins["writes"] and not preserves_vector_low(ins):
            for read in ins["reads"]:
                if read != value:
                    yield ident, read
        if value in ins["reads"]:
            for definition in reaching.get(node, ()):
                if definition != entry:
                    yield definition, value
        if value == "@memory":
            # 写入改变内存：它的地址和数据都是后续读取的来源。读取和排序不改变内存，只沿链上溯。
            if any("write" in access["access"] for access in ins["memory"]):
                for read in ins["reads"]:
                    yield ident, read
        if _touches_memory(ins):
            for definition in reaching.get((ident, "@memory"), ()):
                if definition != entry:
                    yield definition, "@memory"

    # 每个节点向前驱拉取汇总；前驱先入队算出自己的汇总，变化后再通知后继。回边与自引用靠不动点收敛。
    summary, successors, own = {}, defaultdict(set), {}
    queue, queued = deque(roots), set(roots)
    visits = 0
    while queue:
        node = queue.popleft()
        queued.discard(node)
        visits += 1
        if visits > budget:
            return None
        base = own.get(node)
        if base is None:
            base = own[node] = local(node)
        total = list(base)
        for parent in precedents(node):
            successors[parent].add(node)
            for index, value in enumerate(summary.get(parent, ())):
                total[index] |= value
            if parent not in summary and parent not in queued:
                queued.add(parent)
                queue.append(parent)
        if tuple(total) == summary.get(node):
            continue
        summary[node] = tuple(total)
        for follower in successors[node]:
            if follower not in queued:
                queued.add(follower)
                queue.append(follower)
    return summary, bits


def _decode(bits, mask):
    return sorted(name for name, index in bits.items() if mask >> index & 1)


def _leaf_store(function):
    """仅收录入口即写、随后直接返回的普通叶。调用点另核对该入口基址的唯一定义。"""
    if (len(function["blocks"]) != 1 or not plain_entry(function) or eligible_frame(function) != 0
            or function.get("possible_interior_entry")):
        return
    block = function["blocks"][0]
    if len(block["instructions"]) != 2 or not resolved_exit(function["edges"], block, "return"):
        return
    ins, ret = block["instructions"]
    if (ret["operation"] != "return" or ret.get("macro_id") or ins.get("macro_id")
            or ins["operation"] != "copy" or ins["roles"] != ["read", "write"]
            or len(ins["operands"]) != 2 or len(ins["memory"]) != 1):
        return
    src, dst = ins["operands"]
    if src.get("kind") != "register" or src.get("raw") != src.get("register"):
        return
    access = ins["memory"][0]
    address = access["address"]
    base = address.get("base")
    if (access.get("operand") != 1 or access["access"] != "write" or address != dst
            or base not in GPRS or base in LEAF_CLOBBERS or not simple_load_address(address)):
        return
    from effects import check_direct_effects
    try:
        check_direct_effects(ins, "")
    except ValueError:
        return
    return {"base": base, "offset": address.get("offset", 0), "width_bits": access["width_bits"]}


def return_dependencies(function, blocks, order, reaching, control, returns):
    """按返回寄存器从每个出口反查依赖，并把依赖未定义标志输入或条件结果的返回定义撤回。

    reaching 是本函数的到达定义索引 {(指令, 值): (定义, ...)}，control 是 {块: (分支, ...)}。
    其余寄存器的依赖写入 returns["dependencies"]；内存写入的地址、数据和控制依赖合并为
    returns["write_dependencies"]。不展开调用链。
    """
    code = {i["id"]: i for b in order for i in blocks[b]["instructions"]}
    block_of = {i["id"]: b for b in order for i in blocks[b]["instructions"]}
    definite = returns.get("definite", {})
    # 返回定义以 (站点, 寄存器) 为根；写点以它读到的地址、数据为根，没有读寄存器时只带控制条件。
    roots = {(site, register) for register, group in definite.items() for site in group}
    writers = [ident for ident, ins in code.items() if any("write" in access["access"] for access in ins["memory"])]
    roots.update((ident, value) for ident in writers for value in code[ident]["reads"])
    roots.update((ident, None) for ident in writers if not code[ident]["reads"])
    result = _closure(code, block_of, reaching, control, function["id"], sorted(roots), DEPENDENCY_BUDGET)
    returns["definite"] = {}
    if result is None:
        returns["exhausted"] = True
        return
    summary, bits = result
    dependencies, unproven = {}, []
    for register, group in sorted(definite.items()):
        total = [0, 0, 0, 0]
        for node in group:
            for index, value in enumerate(summary[node, register]):
                total[index] |= value
        registers, flags, conditions, marks = total
        if marks & (_UNDEFINED | _CONDITIONAL):
            unproven.append(register)
            continue
        dependencies[register] = {
            "registers": _decode(bits, registers), "flags": _decode(bits, flags),
            "memory": bool(marks & _MEMORY), "conditions": _decode(bits, conditions),
        }
    returns["definite"] = {r: group for r, group in definite.items() if r in dependencies}
    returns["dependencies"] = dependencies
    if unproven:
        returns["unproven"] = unproven
    if writers:
        total = [0, 0, 0, 0]
        for ident in writers:
            for node in [(ident, value) for value in code[ident]["reads"]] + [(ident, None)]:
                for index, value in enumerate(summary.get(node, ())):
                    total[index] |= value
        registers, flags, conditions, marks = total
        returns["write_dependencies"] = {
            "registers": _decode(bits, registers), "flags": _decode(bits, flags),
            "memory": bool(marks & _MEMORY), "conditions": _decode(bits, conditions),
            "unresolved": bool(marks & (_UNDEFINED | _CONDITIONAL)),
        }
        if store := _leaf_store(function):
            returns["write_dependencies"]["store"] = store
