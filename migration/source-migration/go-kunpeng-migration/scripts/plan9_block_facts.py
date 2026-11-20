#!/usr/bin/env python3
"""Extract conservative source-level register, memory and flag facts from a Plan 9 CFG."""

import argparse
from collections import defaultdict, deque
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

from plan9_workspace import matches_cfg_source

SCHEMA_VERSION = 1
FLAGS = ("CF", "PF", "AF", "ZF", "SF", "OF")
WIDTH = {"B": 8, "W": 16, "L": 32, "Q": 64}
GPR = re.compile(r"(?:[ABCD]X|SI|DI|SP|BP|R(?:8|9|1[0-5]))\Z")
XMM = re.compile(r"X(?:[0-9]|1[0-5])\Z")
NUMBER = r"[+-]?(?:0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+|[0-9]+)"
SYMBOL = r"[^\W\d][\w·.／∕]*|[·.][\w·.／∕]+"
CONDITIONS = {}
for aliases, flags, predicate in (
    ("E EQ Z", "ZF", "ZF == 1"), ("NE NZ", "ZF", "ZF == 0"),
    ("G GT NLE", "ZF SF OF", "ZF == 0 and SF == OF"),
    ("GE NL", "SF OF", "SF == OF"), ("L LT NGE", "SF OF", "SF != OF"),
    ("LE NG", "ZF SF OF", "ZF == 1 or SF != OF"),
    ("A HI NBE", "CF ZF", "CF == 0 and ZF == 0"),
    ("AE CC NB NC", "CF", "CF == 0"),
    ("B CS C NAE LO", "CF", "CF == 1"),
    ("BE LS NA", "CF ZF", "CF == 1 or ZF == 1"),
    ("O OS", "OF", "OF == 1"), ("NO OC", "OF", "OF == 0"),
    ("S MI", "SF", "SF == 1"), ("NS PL", "SF", "SF == 0"),
    ("P PE PS", "PF", "PF == 1"), ("NP PO PC", "PF", "PF == 0"),
):
    for alias in aliases.split():
        CONDITIONS[alias] = (flags.split(), predicate)


class FactsError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise FactsError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def number(raw):
    if not re.fullmatch(NUMBER, raw):
        return None
    if re.fullmatch(r"[+-]?0[0-9]+", raw):
        return int(raw, 8) if re.fullmatch(r"[+-]?0[0-7]+", raw) else None
    try:
        return int(raw, 10) if re.fullmatch(r"[+-]?[0-9]+", raw) else int(raw, 0)
    except ValueError:
        return None


def operand(raw):
    compact = re.sub(r"\s+", "", raw)
    if GPR.fullmatch(compact) or XMM.fullmatch(compact):
        return {"kind": "gpr" if GPR.fullmatch(compact) else "xmm", "name": compact}
    low = re.fullmatch(r"([ABCD])[LH]", compact)
    if low:
        return {"kind": "gpr", "name": low[1] + "X", "width": 8,
                "offset": 8 if compact.endswith("H") else 0}
    if compact.startswith("$"):
        immediate = number(compact[1:])
        if immediate is not None:
            return {"kind": "imm", "value": immediate}
        return {"kind": "unknown"}
    address = re.fullmatch(r"([^()]*)\(([^()]+)\)(?:\(([^()]+)\))?", compact)
    if address:
        prefix, base, index = address.groups()
        scale = 1
        if "*" in base and index is None:
            base, index = None, base
        if index:
            scaled = re.fullmatch(r"([^*]+)\*([1248])", index)
            if scaled:
                index, scale = scaled[1], int(scaled[2])
            if not GPR.fullmatch(index) or index == "SP":
                return {"kind": "unknown"}
        if base is not None and not (GPR.fullmatch(base) or base in ("FP", "SB")):
            return {"kind": "unknown"}
        displacement = number(prefix) if prefix else 0
        symbol = None
        if displacement is None:
            symbolic = re.fullmatch(rf"({SYMBOL})(<>|)([+-].+)?", prefix)
            if not symbolic:
                return {"kind": "unknown"}
            symbol = symbolic[1] + symbolic[2]
            displacement = number(symbolic[3]) if symbolic[3] else 0
            if displacement is None:
                return {"kind": "unknown"}
        if base in ("FP", "SB") and (symbol is None or index is not None):
            return {"kind": "unknown"}
        if base == "SP" and symbol is not None:
            base = "pseudo-SP"
        if symbol is not None and base not in ("FP", "SB", "pseudo-SP"):
            return {"kind": "unknown"}
        return {"kind": "mem", "address": {"expression": raw, "base": base, "index": index,
                                             "scale": scale, "displacement": displacement,
                                             "symbol": symbol}}
    if re.fullmatch(SYMBOL, compact):
        return {"kind": "label"}
    return {"kind": "unknown"}


def fits(value, kinds, width=None):
    return value["kind"] in kinds and ("width" not in value or value["width"] == width)


def access(register, width, offset=0, **extra):
    return {"register": register, "width_bits": width, "offset_bits": offset, **extra}


def ordered_flags(values):
    return [flag for flag in FLAGS if flag in values]


class Instruction:
    def __init__(self, entry, ordinal):
        self.fact = {**entry, "index": ordinal, "status": "known", "register_reads": [],
                     "register_writes": [], "memory_effects": [],
                     "flags": {"uses": [], "defines": [], "undefined": []}}

    def address(self, value, kind=None, width=None):
        address = value["address"]
        for field in ("base", "index"):
            register = address[field]
            if register and GPR.fullmatch(register):
                self.record("register_reads", access(register, 64))
        if kind:
            self.fact["memory_effects"].append({"kind": kind, "width_bits": width,
                                                "address": address})

    def record(self, key, value):
        if value not in self.fact[key]:
            self.fact[key].append(value)

    def read(self, value, width, **extra):
        if value["kind"] in ("gpr", "xmm"):
            self.record("register_reads", access(value["name"], width, value.get("offset", 0),
                                                  **extra))
        elif value["kind"] == "mem":
            self.address(value, "read", width)

    def write(self, value, width, **extra):
        if value["kind"] in ("gpr", "xmm"):
            if value["kind"] == "gpr" and width == 32 and "when" not in extra:
                extra["zero_extends_to_bits"] = 64
            self.record("register_writes", access(value["name"], width, value.get("offset", 0),
                                                   **extra))
        else:
            self.address(value, "write", width)

    def flags(self, uses=(), defines=(), undefined=(), constants=None):
        self.fact["flags"] = {"uses": ordered_flags(uses), "defines": ordered_flags(defines),
                              "undefined": ordered_flags(undefined)}
        if constants:
            self.fact["flags"]["constants"] = constants

    def condition(self, suffix, *, branch):
        used, predicate = CONDITIONS[suffix]
        self.flags(uses=used)
        self.fact["condition"] = {"kind": "branch" if branch else "move", "predicate": predicate}

    def unknown(self, reason, flags=FLAGS):
        self.fact["status"] = "unknown"
        self.fact["unknown_reason"] = reason
        self.fact["flags"]["may_clobber"] = list(flags)


def binary_integer(i, stem, width, args):
    if len(args) != 2:
        return False
    left, right = args
    if stem in ("CMP", "TEST"):
        # Plan 9 CMP's register/immediate order differs from arithmetic.
        if not (fits(left, ("gpr", "mem", "imm"), width)
                and fits(right, ("gpr", "mem", "imm"), width)
                and (left["kind"] == "gpr" or right["kind"] == "gpr"
                     or {left["kind"], right["kind"]} == {"mem", "imm"})):
            return False
    elif not (fits(left, ("gpr", "mem", "imm"), width)
              and fits(right, ("gpr", "mem"), width)
              and not (left["kind"] == right["kind"] == "mem")):
        return False
    is_zero_idiom = stem in ("XOR", "SUB") and left == right and left["kind"] == "gpr"
    if not is_zero_idiom:
        i.read(left, width)
        if stem != "MOV":
            i.read(right, width)
    if stem not in ("CMP", "TEST"):
        i.write(right, width)
    if stem in ("AND", "OR", "XOR", "TEST"):
        i.flags(defines=("CF", "PF", "ZF", "SF", "OF"), undefined=("AF",),
                constants={"CF": 0, "OF": 0})
    elif stem != "MOV":
        i.flags(uses=("CF",) if stem in ("ADC", "SBB") else (), defines=FLAGS)
    return True


def integer(i, op, args):
    match = re.fullmatch(r"(MOV|ADD|ADC|SUB|SBB|AND|OR|XOR|CMP|TEST|INC|DEC|NEG|NOT|SHL|SHR|SAR|BSF|BSR)([BWLQ])", op)
    if not match:
        return False
    stem, size = match.groups()
    width = WIDTH[size]
    if stem == "MOV" and size == "Q" and len(args) == 2:
        left, right = args
        if left["kind"] == "xmm" and fits(right, ("gpr", "mem"), width):
            i.read(left, width)
            i.write(right, width)
            return True
        if right["kind"] == "xmm" and fits(left, ("gpr", "mem", "xmm"), width):
            i.read(left, width)
            i.write(right, width, zero_extends_to_bits=128)
            return True
    if stem in ("MOV", "ADD", "ADC", "SUB", "SBB", "AND", "OR", "XOR", "CMP", "TEST"):
        return binary_integer(i, stem, width, args)
    if stem in ("INC", "DEC", "NEG", "NOT"):
        if len(args) != 1 or not fits(args[0], ("gpr", "mem"), width):
            return False
        i.read(args[0], width)
        i.write(args[0], width)
        if stem != "NOT":
            i.flags(defines=FLAGS if stem == "NEG" else FLAGS[1:])
        return True
    if stem in ("BSF", "BSR"):
        if (width < 16 or len(args) != 2 or not fits(args[0], ("gpr", "mem"), width)
                or not fits(args[1], ("gpr",), width)):
            return False
        i.read(args[0], width)
        i.write(args[1], width, undefined_when="source == 0")
        i.flags(defines=("ZF",), undefined=("CF", "PF", "AF", "SF", "OF"))
        return True
    if width < 32 or len(args) != 2 or args[0]["kind"] != "imm" or not fits(args[1], ("gpr", "mem"), width):
        return False
    shift = args[0]["value"]
    if not 0 < shift < width:
        return False
    i.read(args[1], width)
    i.write(args[1], width)
    i.flags(defines=("CF", "PF", "ZF", "SF", "OF") if shift == 1 else ("CF", "PF", "ZF", "SF"),
            undefined=("AF",) if shift == 1 else ("AF", "OF"))
    return True


def other(i, op, args):
    cmov = re.fullmatch(r"CMOV([WLQ])([A-Z]+)", op)
    if cmov and cmov[2] in CONDITIONS:
        width = WIDTH[cmov[1]]
        if len(args) != 2 or not fits(args[0], ("gpr", "mem"), width) or not fits(args[1], ("gpr",), width):
            return False
        # CMOV reads its memory source irrespective of the flag condition.
        i.read(args[0], width)
        i.read(args[1], width, when="condition_false")
        i.write(args[1], width, when="condition_true")
        if width == 32:
            i.record("register_writes", access(args[1]["name"], 32, 32, constant=0))
        i.condition(cmov[2], branch=False)
        return True
    if op in ("SHRXQ", "BZHIQ") and len(args) == 3:
        count, source, dest = args
        if not (fits(count, ("gpr",), 64) and fits(source, ("gpr", "mem"), 64) and fits(dest, ("gpr",), 64)):
            return False
        i.read(count, 8 if op == "BZHIQ" else 6)
        i.read(source, 64)
        i.write(dest, 64)
        if op == "BZHIQ":
            i.flags(defines=("CF", "ZF", "SF", "OF"), undefined=("AF", "PF"), constants={"OF": 0})
        return True
    if op in ("LEAQ", "PREFETCHT0"):
        if op == "PREFETCHT0" and len(args) == 1 and args[0]["kind"] == "mem":
            i.address(args[0], "prefetch")
            return True
        if op == "LEAQ" and len(args) == 2 and args[0]["kind"] == "mem" and fits(args[1], ("gpr",), 64):
            i.address(args[0])
            i.write(args[1], 64)
            return True
        return False
    if len(args) != 2:
        return False
    left, right = args
    if op == "MOVOU" and fits(left, ("mem", "xmm"), 128) and fits(right, ("mem", "xmm"), 128):
        if left["kind"] == right["kind"] == "mem":
            return False
        i.read(left, 128)
        i.write(right, 128)
        return True
    if op == "PCMPEQB" and fits(left, ("mem", "xmm"), 128) and right["kind"] == "xmm":
        i.read(left, 128)
        i.read(right, 128)
        i.write(right, 128)
        return True
    if op == "PMOVMSKB" and left["kind"] == "xmm" and fits(right, ("gpr",), 32):
        i.read(left, 128)
        i.write(right, 32)
        return True
    if op == "PSRLDQ" and left["kind"] == "imm" and 0 <= left["value"] <= 255 and right["kind"] == "xmm":
        if left["value"] < 16:
            i.read(right, 128)
        i.write(right, 128)
        return True
    if op == "CRC32L" and fits(left, ("gpr", "mem"), 32) and fits(right, ("gpr",), 32):
        i.read(left, 32)
        i.read(right, 32)
        i.write(right, 32)
        return True
    extend = re.fullmatch(r"MOV([BW])([WLQ])[SZ]X", op)
    if extend:
        source_width, dest_width = (WIDTH[ch] for ch in extend.groups())
        if source_width < dest_width and fits(left, ("mem", "gpr"), source_width) and fits(right, ("gpr",), dest_width):
            i.read(left, source_width)
            i.write(right, dest_width)
            return True
    return False


def instruction(entry, ordinal, arch):
    i = Instruction(entry, ordinal)
    op = entry["op"]
    args = [operand(raw) for raw in entry["args"]]
    if arch != "amd64":
        i.unknown("unsupported-architecture", flags=())
    elif op in ("CALL", "CALLQ", "LCALL"):
        i.unknown("call-effects-outside-function")
    elif op in ("BYTE", "WORD", "LONG", "QUAD", "DWORD"):
        i.unknown("opaque-encoding")
    elif op in ("RET", "RETQ") and not args:
        i.fact["implicit_effects_excluded"] = ["return-stack-and-abi"]
    elif op in ("NOP", "UNDEF", "UD2") and not args:
        pass
    elif op in ("JMP", "JMPQ") and len(args) == 1 and (
        args[0]["kind"] == "label" or
        args[0]["kind"] == "mem" and args[0]["address"]["base"] == "SB"
    ):
        pass
    elif op.startswith("J") and op[1:] in CONDITIONS and len(args) == 1 and args[0]["kind"] == "label":
        i.condition(op[1:], branch=True)
    elif not (integer(i, op, args) or other(i, op, args)):
        i.unknown("unsupported-opcode-or-form")
    return i.fact


def flag_source(block, item, status):
    return (status, block, item["line"], item["index"])


def transfer_flags(state, block, *, link=False):
    for item in block["instructions"]:
        flags = item["flags"]
        if link:
            flags["reaching"] = {
                name: [describe_source(source) for source in sorted(state[name])]
                for name in flags["uses"]
            }
        for status, affected in (("defined", flags["defines"]), ("undefined", flags["undefined"]),
                                 ("unknown", flags.get("may_clobber", ()))):
            for name in affected:
                state[name] = {flag_source(block["id"], item, status)}
    return state


def describe_source(source):
    status, block, line, index = source
    result = {"status": status}
    if block:
        result.update(block=block, line=line, instruction_index=index)
    return result


def flag_links(blocks, edges, entry, arch):
    names = FLAGS if arch == "amd64" else ()
    by_id = {block["id"]: block for block in blocks}
    successors = defaultdict(set)
    opaque_ingress = any(
        edge.get("unresolved_reason") and edge["kind"] in ("taken", "jump", "unresolved")
        for edge in edges
    )
    for edge in edges:
        if edge["to"] and edge["kind"] != "call":
            successors[edge["from"]].add(edge["to"])
    incoming = {
        key: {
            name: ({("function-entry", "", 0, 0)} if key == entry else set())
                  | ({("unknown-ingress", "", 0, 0)} if opaque_ingress else set())
            for name in names
        }
        for key in by_id
    }
    ready = deque(by_id if opaque_ingress else [entry])
    queued = set(ready)
    visited = set()
    while ready:
        key = ready.popleft()
        queued.remove(key)
        visited.add(key)
        outgoing = transfer_flags(dict(incoming[key]), by_id[key])
        for nxt in sorted(successors[key]):
            changed = nxt not in visited
            for name in names:
                if not outgoing[name] <= incoming[nxt][name]:
                    incoming[nxt][name].update(outgoing[name])
                    changed = True
            if changed and nxt not in queued:
                ready.append(nxt)
                queued.add(nxt)

    for key, block in by_id.items():
        state = {
            name: candidates or {("unreachable-in-cfg", "", 0, 0)}
            for name, candidates in incoming[key].items()
        }
        transfer_flags(state, block, link=True)


def register_bits(ref):
    offset = ref["offset_bits"]
    width = ref.get("zero_extends_to_bits", ref["width_bits"])
    return ((1 << width) - 1) << offset


def bit_ranges(mask):
    offset = 0
    while mask:
        while not (mask & 1):
            mask >>= 1
            offset += 1
        width = 0
        while mask & 1:
            mask >>= 1
            width += 1
        yield offset, width
        offset += width


def summarize(block):
    defined = defaultdict(int)
    recorded = defaultdict(int)
    register_inputs = []
    flag_inputs = set()
    flags_defined = set()
    memory = []
    unknown = []
    for item in block["instructions"]:
        line, index = item["line"], item["index"]
        flags = item["flags"]
        if item["status"] == "unknown":
            unknown.append({"line": line, "instruction_index": index, "reason": item["unknown_reason"]})
            defined.clear()
            flags_defined.clear()
        for ref in item["register_reads"]:
            name = ref["register"]
            missing = register_bits(ref) & ~defined[name] & ~recorded[name]
            for offset, width in bit_ranges(missing):
                register_inputs.append(access(name, width, offset, line=line, instruction_index=index))
            recorded[name] |= missing
        for ref in item["register_writes"]:
            if "when" not in ref:
                defined[ref["register"]] |= register_bits(ref)
        flag_inputs.update(set(flags["uses"]) - flags_defined)
        flags_defined.update(flags["defines"] + flags["undefined"])
        memory.extend({**effect, "line": line, "instruction_index": index}
                      for effect in item["memory_effects"])
    block.update(register_reads_before_definition=register_inputs,
                 flags_read_before_definition=ordered_flags(flag_inputs),
                 memory_effects=memory, may_have_unknown_effects=bool(unknown),
                 unknown_instructions=unknown)


def validate_function(function, line_count):
    blocks, edges = function.get("blocks"), function.get("edges")
    require(isinstance(blocks, list) and blocks and all(isinstance(b, dict) for b in blocks)
            and isinstance(edges, list) and all(isinstance(e, dict) for e in edges),
            "CFG function requires nonempty blocks and an edges array")
    keys = set()
    for block in blocks:
        key = block.get("id")
        require(isinstance(key, str) and key and key not in keys, "Invalid or repeated CFG block ID")
        keys.add(key)
        first, last = block.get("start_line"), block.get("end_line")
        require(type(first) is int and type(last) is int and 1 <= first <= last <= line_count,
                "Invalid source span for CFG block " + key)
        items = block.get("instructions")
        require(isinstance(items, list) and items, "Missing CFG instructions in block " + key)
        for item in items:
            require(isinstance(item, dict) and type(item.get("line")) is int
                    and 1 <= item["line"] <= line_count and isinstance(item.get("op"), str)
                    and isinstance(item.get("args"), list) and all(isinstance(a, str) for a in item["args"])
                    and isinstance(item.get("text"), str), "Invalid CFG instruction in block " + key)
    require(isinstance(function.get("entry"), str) and function["entry"] in keys,
            "Invalid CFG function entry")
    for edge in edges:
        source, target = edge.get("from"), edge.get("to")
        require(isinstance(source, str) and source in keys and isinstance(target, str)
                and (target == "" or target in keys) and isinstance(edge.get("kind"), str)
                and type(edge.get("line")) is int and 1 <= edge["line"] <= line_count,
                "Invalid CFG edge")
    return blocks, edges


def function_facts(function, arch, line_count):
    source_blocks, source_edges = validate_function(function, line_count)
    blocks = [
        {**block, "instructions": [instruction(item, index, arch)
                                    for index, item in enumerate(block["instructions"])]}
        for block in source_blocks
    ]
    edges = [dict(item) for item in source_edges]
    flag_links(blocks, edges, function["entry"], arch)
    by_id = {block["id"]: block for block in blocks}
    for block in blocks:
        summarize(block)
    for edge in edges:
        last = by_id[edge["from"]]["instructions"][-1]
        if edge["kind"] in ("taken", "fallthrough") and edge["line"] == last["line"]:
            condition = last.get("condition")
            if condition and condition["kind"] == "branch":
                edge["condition"] = {
                    "opcode": last["op"], "predicate": condition["predicate"],
                    "holds": edge["kind"] == "taken", "flags": last["flags"]["uses"],
                    "reaching": last["flags"]["reaching"],
                }
    return blocks, edges


def absolute(raw):
    path = Path(raw).absolute()
    require(".." not in path.parts, "Paths with parent traversal are unsupported: " + str(path))
    return path


@contextmanager
def open_dir(path, *, create=False):
    # Walking with dir_fd prevents following a symlink even when a component
    # changes between selection and open.
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_regular(path):
    with open_dir(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "Expected regular file: " + str(path))
            return stream.read()


def publish(path, data):
    """Install a complete immutable snapshot, allowing concurrent identical writers."""
    with open_dir(path.parent, create=True) as parent:
        temporary = ".facts-" + uuid.uuid4().hex + ".tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            try:
                os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            except FileExistsError:
                require(read_regular(path) == data, "Published block facts differ: " + str(path))
        finally:
            os.unlink(temporary, dir_fd=parent)


def pin_facts(work, data):
    path = Path(work) / "asm_graph" / "semantics" / "facts" / (digest(data) + ".facts.json")
    publish(path, data)
    return path


def select_function(cfg, selector):
    functions = cfg.get("functions")
    require(isinstance(functions, list) and all(isinstance(f, dict) for f in functions),
            "CFG requires a functions array")
    matches = [f for f in functions if f.get("id") == selector]
    if not matches:
        matches = [f for f in functions if f.get("name") == selector]
    require(len(matches) == 1, "Function must match one exact CFG ID or unambiguous symbol: " + selector)
    function = matches[0]
    for name in ("id", "name", "file"):
        require(isinstance(function.get(name), str) and bool(function[name]),
                "CFG function has invalid " + name)
    return function


def run(args, *, cfg_data=None, cfg=None, output=None):
    project = absolute(args.project_root)
    work = absolute(args.work_dir)
    cfg_path = absolute(args.cfg)
    require(work != project and project not in work.parents,
            "Work directory must be outside the project source tree")
    for path in (project, work):
        with open_dir(path):
            pass

    if cfg is None:
        cfg_data = read_regular(cfg_path)
        cfg = json.loads(cfg_data)
    require(isinstance(cfg, dict), "CFG must be a JSON object")
    function = select_function(cfg, args.function)
    key = digest(function["id"].encode("utf-8"))
    directory = output.parent if output is not None else work / "asm_graph" / "semantics" / "facts"
    require(output != cfg_path and directory != project and project not in directory.parents,
            "Facts output must be outside the project and distinct from the CFG input")
    require(directory == work or work in directory.parents, "Facts output must remain in the work directory")
    relative_source = function["file"]
    source_path = absolute(project / relative_source)
    require(source_path.suffix == ".s", "Selected CFG source is not an assembly .s file")
    source_digests = cfg.get("source_sha256")
    require(isinstance(source_digests, dict) and isinstance(source_digests.get(relative_source), str),
            "CFG lacks a source SHA-256 for " + relative_source)
    source_data = read_regular(source_path)
    sha256 = digest(source_data)
    require(matches_cfg_source(source_data, source_digests[relative_source]), "Source SHA-256 differs from CFG: " + str(source_path))

    arch = function.get("goarch") or cfg.get("goarch")
    require(isinstance(arch, str) and arch in ("amd64", "arm64"), "Invalid function architecture")
    blocks, edges = function_facts(function, arch, source_data.count(b"\n") + 1)
    diagnostics = cfg.get("diagnostics", [])
    require(isinstance(diagnostics, list) and all(isinstance(d, dict) for d in diagnostics),
            "CFG diagnostics must be an array")
    source_diagnostics = [item for item in diagnostics if item.get("file") == relative_source]
    partial = (
        arch != "amd64" or source_diagnostics or any(b["may_have_unknown_effects"] for b in blocks)
        or any(e.get("unresolved_reason") for e in edges)
    )
    status = "partial" if partial else "complete"
    artifact = {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "scope": "Go Plan 9 source instructions and arithmetic flags; excludes implicit return stack and ABI operations",
        "function": {**{field: function[field] for field in ("id", "name", "file", "line", "entry")},
                     "goarch": arch},
        "cfg": {"path": str(cfg_path), "sha256": digest(cfg_data), "status": cfg.get("status"),
                "module": cfg.get("module"), "source_revision": cfg.get("source_revision"),
                "diagnostics": source_diagnostics},
        "source": {"path": str(source_path), "sha256": sha256},
        "blocks": blocks,
        "edges": edges,
    }
    data = (json.dumps(artifact, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if output is None:
        output = pin_facts(work, data)
    else:
        publish(output, data)
    return {"status": status, "facts": str(output), "function_id": function["id"], "function_key": key}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cfg", required=True)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--function", required=True, help="exact CFG function ID or an unambiguous symbol")
    args = parser.parse_args()
    try:
        print(json.dumps(run(args), ensure_ascii=False))
    except (FactsError, OSError, KeyError, UnicodeError, json.JSONDecodeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
