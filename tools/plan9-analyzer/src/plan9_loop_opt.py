"""Single-function structural optimization hints, memory strides, alias risks, and Go preconditions."""

import re
from collections import Counter, defaultdict, deque

from plan9_isa import GPRS, VECTOR_UNITS, VECTOR_WIDTHS
from plan9_regions import store_params

CROSS_ISA_PRIMITIVE_KINDS = frozenset({
    "aes-dec-pair",
    "aes-enc-final-round",
    "aes-enc-pair",
    "byte-shuffle-xor",
    "byte-shuffle-xor-pair",
    "carryless-mul-xor",
    "carryless-mul-xor-pair",
    "crc32c-chain",
    "highest-set-bit-index",
    "lowest-set-bit-index",
    "masked-crc32c",
    "packed-madd-accumulate",
    "popcnt-accumulate",
    "vector-add-xor",
    "vector-add-xor-byte-shuffle",
    "vector-add-xor-rotate",
    "vector-andnot-sub",
    "vector-byte-equal-mask",
    "vector-dot-u8-i8",
    "vector-dot-u8-i8-chain",
    "vector-dot-u8-i8-sum",
    "vector-gf2p8-affine-pair",
    "vector-interleave-high",
    "vector-interleave-low",
    "vector-interleave-pair",
    "vector-rotate-left",
    "vector-rotate64-half",
    "vector-rotate64-one",
    "vector-u64-accumulate",
    "vector-xor-gf2p8-affine-pair",
    "vector-xor-three",
    "vector-xor-three-shift-right",
    "word-byte-reversal",
    "word-rotate-left",
    "word-rotate-right",
    "word-rotate-xor",
    "word-trailing-zero-count",
    "xor-popcount",
})

_ADMITTED_CALL_STATUSES = frozenset({
    "direct", "cross-package-direct", "function-value-dispatch", "cross-package-dispatch",
})

_UNREACHED = 1 << 30


def _block_index(block_id):
    if isinstance(block_id, str) and block_id.startswith("b") and block_id[1:].isdigit():
        return int(block_id[1:])
    return _UNREACHED


def _successors(fn):
    """函数控制流图的后继表。缺少入口或边表时返回 None，调用方退回块号排序。"""
    fn = fn or {}
    edges = fn.get("edges")
    if not fn.get("entry") or not edges:
        return None
    table = defaultdict(list)
    for edge in edges:
        if edge.get("to"):
            table[edge["from"]].append(edge["to"])
    return table


def _entry_distances(entry, successors):
    """从函数入口出发的广度优先块距离，不可达的块不在表中。"""
    distances = {entry: 0}
    queue = deque([entry])
    while queue:
        block = queue.popleft()
        for target in successors.get(block, ()):
            if target not in distances:
                distances[target] = distances[block] + 1
                queue.append(target)
    return distances


def _reachable(successors, starts, stop=None):
    """从 `starts` 沿后继可达的块（含起点）。`stop` 只作为终点，不再从它向外扩展。"""
    seen = set()
    stack = list(starts)
    while stack:
        block = stack.pop()
        if block in seen:
            continue
        seen.add(block)
        if block != stop:
            stack.extend(successors.get(block, ()))
    return seen


def _value_unit(value):
    return value.rsplit(":", 1)[-1] if isinstance(value, str) and ":" in value else ""


def _is_vector_op(op):
    if op.get("lane_effect") or (op.get("width") or 0) >= 128 or (op.get("write_width") or 0) >= 128:
        return True
    for side in ("reads", "writes"):
        if any(reg in VECTOR_UNITS or reg in VECTOR_WIDTHS for reg in (op.get(side) or ())):
            return True
    for operand in op.get("operands") or ():
        if operand.get("register") in VECTOR_WIDTHS:
            return True
    return False


def _op_vec_width(op):
    widths = [w for w in (op.get("width") or 0, op.get("write_width") or 0) if w >= 128]
    for operand in op.get("operands") or ():
        reg = operand.get("register")
        if reg in VECTOR_WIDTHS:
            widths.append(VECTOR_WIDTHS[reg])
    return max(widths, default=0)


def _execution_order(stats, successors, distances):
    """按执行顺序排循环。能到达另一个循环头、且不被它到达的循环排在前面；不可比较的按入口距离、块号。

    汇编块按源码位置编号，循环的物理位置不代表执行顺序，所以只在缺少控制流图时才退回块号排序。
    """
    rank = [
        ((distances or {}).get(item["header"], _UNREACHED), _block_index(item["header"]), item["header"])
        for item in stats
    ]
    if successors is None:
        return [item for _, item in sorted(zip(rank, stats), key=lambda pair: pair[0])]
    reach = [_reachable(successors, item["blocks"]) for item in stats]
    precedes = defaultdict(list)
    pending = [0] * len(stats)
    for i, a in enumerate(stats):
        for j, b in enumerate(stats):
            if i != j and b["header"] in reach[i] and a["header"] not in reach[j]:
                precedes[i].append(j)
                pending[j] += 1
    # 严格先后关系是偏序，不会成环；成环或并列都按 rank 取下一个。
    ready = sorted((i for i, count in enumerate(pending) if not count), key=rank.__getitem__)
    ordered = []
    while ready:
        i = ready.pop(0)
        ordered.append(i)
        later = []
        for j in precedes[i]:
            pending[j] -= 1
            if not pending[j]:
                later.append(j)
        ready = sorted([*ready, *later], key=rank.__getitem__)
    return [stats[i] for i in ordered] if len(ordered) == len(stats) else sorted(
        stats, key=lambda item: rank[stats.index(item)],
    )


def _scalar_role(item, main, successors, distances):
    """标量循环相对首个向量循环的位置。能到达向量循环头的是对齐前导，只能从向量循环退出路径到达的是标量尾部。

    两个方向都可达（如嵌套）或都不可达时退回入口距离，再退回块号。
    """
    if successors is not None:
        leads_to_main = main["header"] in _reachable(successors, item["blocks"])
        follows_main = item["header"] in _reachable(successors, main["blocks"])
        if follows_main and not leads_to_main:
            return "scalar-tail"
        if leads_to_main and not follows_main:
            return "align-prolog"
    if distances:
        return "align-prolog" if (
            distances.get(item["header"], _UNREACHED) < distances.get(main["header"], _UNREACHED)
        ) else "scalar-tail"
    return "align-prolog" if _block_index(item["header"]) < _block_index(main["header"]) else "scalar-tail"


def _loop_roles(loops, ops, successors=None, distances=None):
    by_block = defaultdict(list)
    for op in ops:
        by_block[op.get("block")].append(op)

    stats = []
    for region in loops:
        header = region.get("header") or ""
        blocks = list(region.get("blocks") or ())
        loop_ops = [op for blk in blocks for op in by_block.get(blk, ())]
        vec_insns = sum(1 for op in loop_ops if _is_vector_op(op))
        total_insns = len(loop_ops)
        max_vec = max((_op_vec_width(op) for op in loop_ops), default=0)
        stats.append({
            "region_id": "loop-" + header,
            "header": header,
            "vec_insns": vec_insns,
            "scalar_insns": total_insns - vec_insns,
            "total_insns": total_insns,
            "max_vec_width": max_vec,
            "blocks": blocks,
        })
    stats = _execution_order(stats, successors, distances)

    # stats 已按执行顺序排好，首个向量循环就是标量循环划分前导与尾部的参照。
    main = next((item for item in stats if item["vec_insns"] > 0), None)
    out = []
    for item in stats:
        if item["vec_insns"] > 0:
            role = "vector-main"
        elif main is None:
            role = "scalar-main"
        else:
            role = _scalar_role(item, main, successors, distances)
        out.append({
            "region_id": item["region_id"],
            "header": item["header"],
            "role": role,
            "vec_insns": item["vec_insns"],
            "scalar_insns": item["scalar_insns"],
            "total_insns": item["total_insns"],
            "max_vec_width": item["max_vec_width"],
            "blocks": item["blocks"],
        })
    return out


def _immediate_value(op):
    src = op.get("src")
    if isinstance(src, str) and src.startswith("const:"):
        try:
            return int(src[6:])
        except ValueError:
            pass
    for arg in op.get("operands") or ():
        if arg.get("kind") == "immediate" and type(arg.get("value")) is int:
            if arg.get("offset", arg.get("value")) == arg.get("value"):
                return arg["value"]
    return None


def _constant_gpr_step(op, reg):
    writes = op.get("writes") or {}
    if reg not in writes or op.get("memory") == "read-write":
        return None
    kind = op.get("kind")
    if kind in ("inc", "dec"):
        old = op.get("lhs", op.get("old"))
        return (1 if kind == "inc" else -1) if old is None or _value_unit(old) == reg else None
    if kind in ("add", "sub"):
        old = op.get("lhs", op.get("old"))
        if old is not None and _value_unit(old) != reg:
            return None
        val = _immediate_value(op)
        if val is None or val == 0:
            return None
        return val if kind == "add" else -val
    if kind == "address":
        # LEA 只算地址不访存：基址是同一变量的旧值、无变址、偏移是非零常量时，它就是指针步进。
        if (op.get("index") is None and _value_unit(op.get("base")) == reg
                and isinstance(op.get("offset"), int) and op["offset"] != 0):
            return op["offset"]
    return None


def _per_iteration_steps(writers, steps, header, successors):
    """每次迭代对同一变量的净步长，分支互斥时给出各分支的候选。无法确定时返回 None。

    同一块内的多个写入点顺序叠加，直接求和。分布在多个块时，只有各写入块互不到达
    （都不经块头就能到达其他写入块）才算互斥分支；块头支配循环内所有块，它带写入点时同样不算互斥。
    """
    by_block = defaultdict(list)
    for op, step in zip(writers, steps):
        by_block[op.get("block")].append(step)
    if len(by_block) == 1:
        return [sum(steps)]
    if header in by_block or successors is None:
        return None
    for block in by_block:
        reached = _reachable(successors, [block], stop=header)
        if any(other in reached for other in by_block if other != block):
            return None
    return [sum(per_block) for per_block in by_block.values()]


def _memory_strides(loops, ops, successors=None):
    by_block = defaultdict(list)
    for op in ops:
        by_block[op.get("block")].append(op)

    strides = []
    for region in sorted(loops, key=lambda r: (_block_index(r.get("header")), r.get("header") or "")):
        header = region.get("header") or ""
        loop_id = "loop-" + header
        blocks = list(region.get("blocks") or ())
        loop_ops = [op for blk in blocks for op in by_block.get(blk, ())]
        carried_gprs = sorted({
            reg for reg in (region.get("loop_carried") or ())
            if isinstance(reg, str) and reg in GPRS and reg != "SP"
        })
        for reg in carried_gprs:
            writers = [op for op in loop_ops if reg in (op.get("writes") or ())]
            if not writers:
                continue
            steps = [_constant_gpr_step(op, reg) for op in writers]
            if any(step is None for step in steps):
                continue
            per_iteration = _per_iteration_steps(writers, steps, header, successors)
            if per_iteration is None:
                continue
            if len(per_iteration) == 1:
                reg_step, step_range = per_iteration[0], None
            else:
                # 各互斥分支步长不同但同向时给区间，step_bytes 取下界，不夸大最小步长；各分支相等时就是精确值。
                signs = {(step > 0) - (step < 0) for step in per_iteration}
                if len(signs) != 1 or 0 in signs:
                    continue
                magnitudes = [abs(step) for step in per_iteration]
                low, high = min(magnitudes), max(magnitudes)
                reg_step = low if 1 in signs else -low
                step_range = None if low == high else (low, high)
            if reg_step == 0:
                continue

            base_ops = [
                op for op in loop_ops
                if op.get("memory") in ("read", "write", "read-write") and _value_unit(op.get("base")) == reg
            ]
            index_ops = [
                op for op in loop_ops
                if op.get("memory") in ("read", "write", "read-write") and _value_unit(op.get("index")) == reg
            ]
            grouped = defaultdict(list)
            for op in base_ops:
                grouped[reg_step].append(op)
            for op in index_ops:
                scale = op.get("scale") or 1
                grouped[reg_step * scale].append(op)
            for eff_step, matched in sorted(grouped.items()):
                if eff_step == 0:
                    continue
                widths = sorted({op.get("width") or 0 for op in matched if (op.get("width") or 0) > 0})
                row = {
                    "loop_id": loop_id,
                    "register": reg,
                    "step_bytes": abs(eff_step),
                    "signed_step_bytes": eff_step,
                    "direction": "forward" if eff_step > 0 else "backward",
                    "access_widths": widths,
                    "ops": sorted({op["id"] for op in matched if op.get("id")}),
                }
                if step_range:
                    scale = abs(eff_step) // step_range[0]
                    row["step_range"] = [step_range[0] * scale, step_range[1] * scale]
                strides.append(row)
    return strides


def _is_pointer_or_slice_param(param, value_ptr_params):
    typ = (param.get("type") or "").strip()
    name = param.get("name") or ""
    if typ.startswith(("[]", "*")) or typ == "unsafe.Pointer":
        return True
    return bool(name and name in value_ptr_params)


def _alias_risks(host, sinks):
    frame = (host or {}).get("frame") or {}
    params = frame.get("params") or ()
    value_ptr_params = {
        vp.get("param") for vp in (frame.get("value_pointers") or ()) if vp.get("param")
    }
    ptr_params = []
    seen = set()
    for item in params:
        name = item.get("name") or ""
        if name and name not in seen and _is_pointer_or_slice_param(item, value_ptr_params):
            seen.add(name)
            ptr_params.append(name)
    if len(ptr_params) < 2:
        return []

    write_counts = Counter()
    for write in (sinks or {}).get("state_writes") or ():
        for through in store_params(write):
            if not isinstance(through, str) or not through:
                continue
            root = through.split(".", 1)[0]
            if root in seen:
                write_counts[root] += 1

    out = []
    for pname in sorted(write_counts):
        out.append({
            "written_param": pname,
            "other_params": sorted(other for other in ptr_params if other != pname),
            "writes_count": write_counts[pname],
            "reason": "overlapping-pointer-or-slice-params",
        })
    return out


# Go 运算符按长度降序排列，切分时先匹配最长的。
_GO_OPERATORS = (
    "<<=", ">>=", "&^=", "...", "<<", ">>", "&^", "<-", "&&", "||", ">=", "<=", "==", "!=", "++", "--",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
)
_GO_COMPARES = frozenset((">=", "<=", "==", "!=", ">", "<"))
_MIRRORED = {">": "<", "<": ">", ">=": "<=", "<=": ">="}
_NEGATED = {">": "<=", "<": ">=", ">=": "<", "<=": ">", "==": "!=", "!=": "=="}
_INT_LITERAL = re.compile(r"^(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|\d[\d_]*)$")
# len 与 cap 的结果是 int：整型右移到边界值时加一或减一会溢出，这种字面量不移位。
_INT_SHIFT_LIMIT = {">": 2**63 - 1, "<": -(2**63)}
# 比较与逻辑运算符的优先级低于算术运算符：操作数里含它们时，括号决定结合顺序。
_LOW_PRECEDENCE = frozenset(("&&", "||")) | _GO_COMPARES


def _literal_end(text, start):
    """返回从 start 开始的字符串或字符字面量的结束位置。"""
    quote = text[start]
    if quote == "`":
        end = text.find("`", start + 1)
        return len(text) if end < 0 else end + 1
    index = start + 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text[index] == quote:
            return index + 1
        else:
            index += 1
    return len(text)


def _go_tokens(text):
    """把 Go 表达式切成 (类别, 文本) 序列，类别为 word、literal 或 op；空白与注释丢弃。"""
    tokens = []
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if char.isspace():
            index += 1
        elif text.startswith("//", index):
            end = text.find("\n", index)
            index = size if end < 0 else end
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = size if end < 0 else end + 2
        elif char in "\"'`":
            end = _literal_end(text, index)
            tokens.append(("literal", text[index:end]))
            index = end
        elif char.isalnum() or char == "_":
            start = index
            while index < size and (text[index].isalnum() or text[index] == "_"):
                index += 1
            tokens.append(("word", text[start:index]))
        else:
            for operator in _GO_OPERATORS:
                if text.startswith(operator, index):
                    tokens.append(("op", operator))
                    index += len(operator)
                    break
            else:
                tokens.append(("op", char))
                index += 1
    return tokens


def _join_tokens(tokens):
    """按最少空格拼回表达式：两个单元直接相连会粘成别的单元时才补一个空格，字符串与字符字面量原样保留。"""
    out, previous = "", None
    for token in tokens:
        if previous is not None and _glued(previous, token):
            out += " "
        out += token[1]
        previous = token
    return out


def _glued(left, right):
    """两个单元不补空格直接相连会粘成一个单元或改变含义时返回 True。"""
    if left[0] != "op" or right[0] != "op":
        return left[0] != "op" and right[0] != "op"
    return _go_tokens(left[1] + right[1]) != [left, right]


def _top_level_ops(tokens):
    """括号外层的运算符序列；括号不配对时返回 None。"""
    ops, depth = [], 0
    for kind, value in tokens:
        if kind == "op" and value in "([{":
            depth += 1
        elif kind == "op" and value in ")]}":
            depth -= 1
            if depth < 0:
                return None
        elif kind == "op" and depth == 0:
            ops.append(value)
    return None if depth else ops


def _split_tokens(tokens, separators):
    """按括号外层的 separators 切成若干段；括号不配对时返回 None。"""
    parts, current, depth = [], [], 0
    for kind, value in tokens:
        if kind == "op" and value in "([{":
            depth += 1
        elif kind == "op" and value in ")]}":
            depth -= 1
            if depth < 0:
                return None
        if kind == "op" and depth == 0 and value in separators:
            parts.append(current)
            current = []
        else:
            current.append((kind, value))
    if depth:
        return None
    parts.append(current)
    return parts


def _parenthesized(tokens):
    """整段表达式被一对括号包住时返回 True。"""
    return len(tokens) >= 3 and tokens[0] == ("op", "(") and tokens[-1] == ("op", ")") and _top_level_ops(tokens[1:-1]) is not None


def _strip_parens(tokens):
    """去掉包住整个表达式的括号对。"""
    while _parenthesized(tokens):
        tokens = tokens[1:-1]
    return tokens


def _strip_operand_parens(tokens):
    """去掉包住整个操作数的括号对；操作数里含比较或逻辑运算符时括号必须保留，`(a > b) == (c > d)` 不是 `a > b == c > d`。"""
    while _parenthesized(tokens) and not _LOW_PRECEDENCE.intersection(_top_level_ops(tokens[1:-1]) or ()):
        tokens = tokens[1:-1]
    return tokens


def _int_value(tokens):
    """单个整数字面量的值（Go 的 0 前缀八进制也算），其余返回 None。"""
    if len(tokens) != 1 or tokens[0][0] != "word" or not _INT_LITERAL.match(tokens[0][1]):
        return None
    text = tokens[0][1]
    try:
        return int(text, 8) if text.startswith("0") and text.isdigit() else int(text, 0)
    except ValueError:
        return None


def _integer_operands(left, right):
    """比较两侧都是整型：任一侧在自己的最外层调用 len 或 cap（比较两侧同型），或两侧都是整数字面量。

    嵌在别的调用或下标里的 len 说明不了外侧的类型，例如 `m[len(k)] > 8`。
    """
    for side in (left, right):
        depth = 0
        for index, (kind, value) in enumerate(side):
            if kind == "op" and value in "([{":
                depth += 1
            elif kind == "op" and value in ")]}":
                depth -= 1
            elif not depth and kind == "word" and value in ("len", "cap") and index + 1 < len(side) and side[index + 1] == ("op", "("):
                return True
    return _int_value(left) is not None and _int_value(right) is not None


def _comparison(tokens):
    """顶层恰有一个比较运算符时返回 (左, 运算符, 右)，其余返回 None。"""
    ops = _top_level_ops(tokens)
    picks = [value for value in ops or () if value in _GO_COMPARES]
    if ops is None or len(picks) != 1:
        return None
    left, right = _split_tokens(tokens, (picks[0],))
    return (left, picks[0], right) if left and right else None


def _conjunctions(tokens):
    """顶层纯合取按 && 拆成各项；含 ||、括号不配对或不是合取时返回 None。"""
    ops = _top_level_ops(tokens)
    if ops is None or "||" in ops:
        return None
    parts = _split_tokens(tokens, ("&&",))
    return parts if parts and len(parts) > 1 else None


def _comparison_text(left, op, right):
    """把比较写成唯一形式：镜像写法翻成左侧为表达式，右侧字面量写成十进制，整型比较的 > 与 < 化为 >= 与 <=。

    只对能证明是整型的比较移位：浮点的 `x > 16` 与 `x >= 17` 不等价。
    """
    left, right = _strip_operand_parens(left), _strip_operand_parens(right)
    left_text, right_text = _join_tokens(left), _join_tokens(right)
    if _int_value(left) is not None and _int_value(right) is None:
        left, right, op = right, left, _MIRRORED[op]
        left_text, right_text = right_text, left_text
    value = _int_value(right)
    if value is not None:
        right_text = str(value)
        if _integer_operands(left, right) and value != _INT_SHIFT_LIMIT.get(op):
            if op == ">":
                op, right_text = ">=", str(value + 1)
            elif op == "<":
                op, right_text = "<=", str(value - 1)
    return f"{left_text} {op} {right_text}"


def _guard_forms(condition, branch):
    """一个词法守卫的规范文本。else 分支的守卫取反：简单比较换成取反后的比较，其余写成 !(...)；
    then 分支的顶层合取拆成单项。各项再去掉多余括号并归一比较写法。"""
    tokens = _strip_parens(_go_tokens(condition))
    if not tokens:
        return []
    # 前置的 !(...) 等价于 else 分支的守卫：去掉取反后按取反的分支处理；取反的不是括号整体时原样保留。
    marks = 0
    while tokens[:1] == [("op", "!")]:
        marks += 1
        tokens = tokens[1:]
    if marks and _parenthesized(tokens):
        tokens, branch = _strip_parens(tokens), branch != bool(marks % 2)
    else:
        tokens = [("op", "!")] * marks + tokens
    if not branch:
        parts = _comparison(tokens)
        if parts and (parts[1] in ("==", "!=") or _integer_operands(parts[0], parts[2])):
            return [_comparison_text(parts[0], _NEGATED[parts[1]], parts[2])]
        return ["!(" + _join_tokens(tokens) + ")"]
    forms = []
    for part in _conjunctions(tokens) or [tokens]:
        part = _strip_parens(part)
        if not part:
            continue
        parts = _comparison(part)
        forms.append(_comparison_text(*parts) if parts else _join_tokens(part))
    return forms


def _format_guards(site):
    """调用点的守卫文本：各层词法守卫归一化后取集合，then 分支的顶层合取按单项计。"""
    texts = []
    for guard in site.get("guards") or ():
        if (guard.get("condition") or "").strip():
            texts.extend(_guard_forms(guard["condition"], guard.get("branch", True)))
    return sorted(set(texts))


def _go_preconditions(callers, dispatches, call_status, unknown_calls, function_value_uses):
    sites = [*(callers or ()), *(dispatches or ())]
    complete = (
        call_status in _ADMITTED_CALL_STATUSES
        and not unknown_calls
        and not function_value_uses
        and bool(sites)
    )
    per_caller = []
    guard_sets = []
    for site in sites:
        guards = _format_guards(site)
        guard_sets.append(set(guards))
        entry = {
            "package": site.get("package", ""),
            "function": site.get("function", ""),
            "file": site.get("file", ""),
            "line": site.get("line", 0),
            "guards": guards,
        }
        if site.get("variable"):
            entry["variable"] = site["variable"]
        if site.get("via"):
            entry["via"] = site["via"]
        per_caller.append(entry)
    per_caller.sort(key=lambda item: (item["package"], item["file"], item["line"], item["function"]))
    guaranteed = []
    if complete and guard_sets and all(guard_sets):
        common = set.intersection(*guard_sets)
        guaranteed = sorted(common)
    return {
        "complete": complete,
        "caller_count": len(sites),
        "guaranteed": guaranteed,
        "per_caller": per_caller,
    }


def _consecutive_offset_run(mem_ops, width_bytes):
    by_offset = defaultdict(list)
    for op in mem_ops:
        off = op.get("offset")
        if type(off) is int:
            by_offset[off].append(op["id"])
    offsets = sorted(by_offset)
    best = []
    for start in offsets:
        run = []
        cur = start
        while cur in by_offset:
            run.append(cur)
            cur += width_bytes
        if len(run) > len(best):
            best = run
    if len(best) < 2:
        return 1, []
    return len(best), sorted({oid for off in best for oid in by_offset[off]})


def _unroll_hints(loops, ops, facts):
    by_block = defaultdict(list)
    for op in ops:
        by_block[op.get("block")].append(op)

    facts_by_block = defaultdict(list)
    for fact in facts or ():
        if fact.get("certainty") == "unknown":
            continue
        blocks = {fact["block"]} if fact.get("block") else {
            oid.split("/", 1)[0] for oid in (fact.get("operations") or ()) if "/" in oid
        }
        for blk in blocks:
            facts_by_block[blk].append(fact)

    hints = []
    for region in sorted(loops, key=lambda r: (_block_index(r.get("header")), r.get("header") or "")):
        header = region.get("header") or ""
        loop_id = "loop-" + header
        blocks = list(region.get("blocks") or ())
        loop_ops = [op for blk in blocks for op in by_block.get(blk, ())]

        mem_groups = defaultdict(list)
        vec_groups = defaultdict(list)
        max_vec = max((_op_vec_width(op) for op in loop_ops), default=0)

        for op in loop_ops:
            mode = op.get("memory")
            width_bits = op.get("width") or 0
            # 同一基址（可带同一变址与比例）下的常量偏移序列才算连续访存，变址不同或访存符号的不参与。
            if (mode in ("read", "write", "read-write") and width_bits >= 8
                    and width_bits % 8 == 0 and op.get("base")):
                mem_groups[(
                    mode, _value_unit(op.get("base")), _value_unit(op.get("index")),
                    op.get("scale") or 1, width_bits // 8,
                )].append(op)
            kind = op.get("kind")
            if (_is_vector_op(op) and width_bits >= 128
                    and kind not in ("copy", "move", "zero", "zero-upper", "nop")):
                vec_writes = tuple(sorted(reg for reg in (op.get("writes") or ()) if reg in VECTOR_UNITS))
                if vec_writes:
                    vec_groups[(op.get("block"), kind, width_bits)].append((op["id"], vec_writes))

        best_factor = 1
        best_ops = []
        best_kind = ""
        best_width = max_vec

        for (_, _, _, _, width_bytes), group_ops in sorted(mem_groups.items()):
            factor, ev_ops = _consecutive_offset_run(group_ops, width_bytes)
            if factor > best_factor:
                best_factor, best_ops = factor, ev_ops
                best_kind = "vector-memory-unroll" if width_bytes >= 16 else "scalar-memory-unroll"
                best_width = max(best_width, width_bytes * 8 if width_bytes >= 16 else 0)

        for (_, kind_name, width_bits), items in sorted(vec_groups.items()):
            distinct = {writes for _, writes in items}
            if len(items) >= 2 and len(distinct) >= 2 and len(items) > best_factor:
                best_factor = len(items)
                best_ops = sorted({oid for oid, _ in items})
                best_kind = "vector-lane-unroll"
                best_width = max(best_width, width_bits)

        primitives = sorted({
            fact["kind"]
            for blk in blocks
            for fact in facts_by_block.get(blk, ())
            if fact.get("kind") in CROSS_ISA_PRIMITIVE_KINDS
        })
        if best_factor < 2 and not primitives:
            continue
        if not best_kind and primitives:
            best_kind = "cross-isa-primitive-loop"
        hints.append({
            "loop_id": loop_id,
            "factor": best_factor,
            "kind": best_kind,
            "vector_width": best_width,
            "evidence_ops": best_ops,
            "cross_isa_primitives": primitives,
        })
    return hints


def analyze_optimization(
    fn,
    ops,
    regions,
    host,
    callers=(),
    dispatches=(),
    sinks=None,
    *,
    facts=(),
    call_status="",
    unknown_calls=(),
    function_value_uses=(),
):
    """Extract deterministic loop-optimization structure, stride, alias, and precondition summaries."""
    loops = [region for region in (regions or ()) if region.get("kind") == "loop"]
    ops_list = list(ops or ())
    successors = _successors(fn)
    distances = _entry_distances(fn["entry"], successors) if successors is not None else None
    return {
        "loop_roles": _loop_roles(loops, ops_list, successors, distances),
        "memory_strides": _memory_strides(loops, ops_list, successors),
        "alias_risks": _alias_risks(host, sinks),
        "go_preconditions": _go_preconditions(
            callers, dispatches, call_status, unknown_calls, function_value_uses,
        ),
        "unroll_hints": _unroll_hints(loops, ops_list, facts),
    }
