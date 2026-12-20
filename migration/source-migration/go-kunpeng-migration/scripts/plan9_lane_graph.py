"""按单精度通道核验一段有序蝶形运算。只比较值的来源，不在宿主机求浮点值。"""

import re

from plan9_isa import GPRS, VECTOR_WIDTHS, integer_immediate, literal_immediate


_LANES = 256 // 32
_BYTES = 256 // 8
_PERMUTES = {"permute", "permute-128", "shuffle-pair"}
_ARITHMETIC = {"float-add", "float-sub", "float-mul", "float-addsub"}


def valid_layout(spec):
    """每层按连续倍增的距离分组，向量地址互不覆盖且位移可编码。"""
    required = {"at", "vectors", "spacing", "pairs"}
    if not isinstance(spec, dict) or not required <= spec.keys() <= required | {"scale", "discarded"}:
        return False
    role, count, spacing, pairs = (spec[k] for k in ("at", "vectors", "spacing", "pairs"))
    if (not isinstance(role, str) or not role.isidentifier()
            or type(count) is not int or not 1 <= count <= 32 or count & (count - 1)
            or type(spacing) is not int or spacing < _BYTES or spacing % _BYTES or count * spacing > 1 << 31
            or not isinstance(pairs, list) or not 1 <= len(pairs) < (count * _LANES).bit_length()):
        return False
    if "scale" in spec and (not isinstance(spec["scale"], str) or not re.fullmatch("[0-9a-f]{8}", spec["scale"])):
        return False
    prev = 0
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2:
            return False
        step, order = pair
        if (type(step) is not int or not 0 < step < count * _LANES or step & (step - 1)
                or prev and step != 2 * prev or order not in ("low-first", "high-first")):
            return False
        prev = step
    extra = spec.get("discarded", 0)
    return type(extra) is int and 0 <= extra <= count * _LANES * len(pairs) and extra % _LANES == 0


def _target(spec):
    """输入编号从零开始，-1 代表经静态字节核验的广播值。每条算术边须恰好消费一次。"""
    size = spec["vectors"] * _LANES
    nodes = {}

    def node(kind, left, right):
        key = kind, left, right
        nodes[key] = size + len(nodes)
        return nodes[key]

    values = list(range(size))
    if "scale" in spec:
        values = [node("float-mul", value, -1) for value in values]
    for step, order in spec["pairs"]:
        for start in range(0, size, 2 * step):
            for i in range(start, start + step):
                low, high = values[i], values[i + step]
                left, right = (low, high) if order == "low-first" else (high, low)
                values[i] = node("float-add", left, right)
                values[i + step] = node("float-sub", low, high)
    return nodes, values


def _vector(arg):
    name = arg.get("register")
    if (arg.get("kind") != "register" or arg.keys() - {"kind", "register", "register_class", "raw"}
            or VECTOR_WIDTHS.get(name) != 256 or arg.get("raw", name) != name):
        raise ValueError("expected a full YMM register")
    return name


def _permute(lane, sources):
    """lane_map 指向输入操作数和其中的通道号，128 位分组须整体复制。"""
    step = lane["lane_bits"] // 32
    if step not in (1, 4) or len(lane["lane_map"]) * step != _LANES:
        raise ValueError("invalid permutation width")
    out = []
    for source, index in lane["lane_map"]:
        if not 0 <= index < _LANES // step:
            raise ValueError("invalid permutation index")
        out.extend(sources[source][index * step:(index + 1) * step])
    if out in sources.values():
        raise ValueError("redundant permutation")
    return out


def _arithmetic(lane, sources, nodes):
    left, right = (sources[i] for i in lane["source_order"])
    cycle = lane.get("lane_cycle", [lane["operation"]])
    keys = [(cycle[i % len(cycle)], a, b) for i, (a, b) in enumerate(zip(left, right))]
    live = {key for key in keys if key in nodes}
    if lane["lane_bits"] != 32 or len(set(keys)) != _LANES or not live:
        raise ValueError("unproven vector arithmetic")
    result = []
    for key in keys:
        kind, a, b = key
        if key in live:
            result.append(nodes.pop(key))
        elif kind in ("float-add", "float-sub") and (kind, b, a) in live:
            # 同一向量中反序计算的冗余通道只可被后续排列丢弃，不能再作输入或写回。
            result.append(None)
        else:
            raise ValueError("unexpected arithmetic operand order")
    return result


def matches(spec, code, base, static_check, checked_roles):
    """核验已隔离的直线段。外层负责控制流、基址角色绑定、进入次数和跨段寄存器活性。"""
    if (not valid_layout(spec) or not isinstance(base, str) or base not in GPRS or base == "SP"
            or not isinstance(code, (list, tuple))):
        return False
    count, spacing = spec["vectors"], spec["spacing"]
    discarded = spec.get("discarded", 0)
    # 每个向量内部配对层最多一次选取对端、一次合并。跨向量的层直接运算。
    shuffles = 2 * count * sum(step < _LANES for step, _ in spec["pairs"])
    fixed = 2 * count + ("scale" in spec) + count * (len(spec["pairs"]) + ("scale" in spec)) + discarded // _LANES
    if not fixed <= len(code) <= fixed + shuffles:
        return False
    nodes, target = _target(spec)
    registers, loads, stores = {}, set(), set()
    scale = spec.get("scale")
    try:
        for ins in code:
            op, args, memory = ins["op"], ins["operands"], ins["memory"]
            kind = ins["operation"]
            if (kind not in _PERMUTES and kind not in _ARITHMETIC and op not in ("VMOVUPS", "VBROADCASTSS")
                    or not 2 <= len(args) <= 4 or "encoding_evidence" in ins or ins["write_width_bits"] != 256):
                return False
            roles = checked_roles(ins)
            if roles != ("read",) * (len(args) - 1) + ("write",):
                return False
            if op in ("VMOVUPS", "VBROADCASTSS"):
                pos = int(args[1]["kind"] == "memory")
                address = args[pos]
                reg = _vector(args[1 - pos])
                width = 32 if op == "VBROADCASTSS" else 256
                if (len(args) != 2 or address["kind"] != "memory" or ins["width_bits"] != width
                        or memory != [dict(operand=pos, address=address, width_bits=width, access=roles[pos])]):
                    return False
                if op == "VBROADCASTSS":
                    if pos or scale is None or not static_check(ins, scale):
                        return False
                    registers[reg] = [-1] * _LANES
                    scale = None
                    continue
                offset = address.get("offset", 0)
                if (address.keys() - {"kind", "base", "offset", "raw"} or address.get("base") != base
                        or type(offset) is not int or not 0 <= offset < count * spacing or offset % spacing):
                    return False
                start = offset // spacing * _LANES
                if pos:
                    if len(loads) != count or offset in stores or registers[reg] != target[start:start + _LANES]:
                        return False
                    stores.add(offset)
                else:
                    if offset in loads:
                        return False
                    loads.add(offset)
                    registers[reg] = list(range(start, start + _LANES))
                continue
            lane = ins["lane_effect"]
            if (memory or ins["width_bits"] != 256 or "mask" in lane
                    or kind in _ARITHMETIC and (lane.get("rounding") != "mxcsr" or lane.get("exceptions") != "mxcsr")):
                return False
            first = int(kind in _PERMUTES)
            sources = {i: registers[_vector(args[i])] for i in range(first, len(args) - 1)}
            if kind in _PERMUTES:
                control = integer_immediate(args[0])
                if control is None or "raw" in args[0] and literal_immediate(args[0]["raw"]) != control:
                    return False
                result = _permute(lane, sources)
            else:
                result = _arithmetic(lane, sources, nodes)
                discarded -= result.count(None)
            registers[_vector(args[-1])] = result
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False
    return not nodes and scale is None and discarded == 0 and len(stores) == count
