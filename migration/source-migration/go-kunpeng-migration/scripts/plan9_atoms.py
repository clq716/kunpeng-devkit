#!/usr/bin/env python3
"""Query exact amd64 forms and bind their ARM64 expansions against source evidence."""

import argparse
from collections import defaultdict
import csv
from functools import lru_cache
import json
from pathlib import Path
import re
import string

from plan9_atoms_forms import (
    FORMS,
    add,
    scalar_forms,
    control_forms,
    vector_forms,
    extended_forms,
    scalar_flag_forms,
    remaining_forms,
    widening_and_permute,
    vex_group_forms,
)

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets" / "plan9-arm64"
CSV = ROOT / "source-migration-scan" / "references" / "go-plan9-amd64-arm64-mapping.csv"
WORD_REG = r"(?:AX|BX|CX|DX|SI|DI|BP|R(?:[89]|1[0-5]))"
XMM = r"X(?:[0-9]|1[0-5])"
VEC_WIDTH = {"x": 1, "y": 2, "z": 4, "ex": 1, "ey": 2, "ez": 4}
MEMORY = re.compile(
    r"(?P<offset>-?(?:0x[0-9a-fA-F]+|[0-9]+))?\((?P<base>"
    + WORD_REG
    + r")\)(?:\((?P<index>"
    + WORD_REG
    + r")\*(?P<scale>[1248])\))?"
)
LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ARM_GPR = re.compile(r"R(?:[0-9]|1[0-7]|19|2[0-6])")
ARM_VEC = re.compile(r"V(?:[0-9]|[12][0-9]|3[01])")
INTEGER = re.compile(r"-?(?:0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+|[0-9]+)")
BYTE_GPRS = {
    "AL": "AX",
    "BL": "BX",
    "CL": "CX",
    "DL": "DX",
    "SIB": "SI",
    "DIB": "DI",
    "BPB": "BP",
    **{"R%dB" % i: "R%d" % i for i in range(8, 16)},
}
HIGH_GPRS = {"AH": "AX", "BH": "BX", "CH": "CX", "DH": "DX"}
VIRTUAL = {"CF", "PF", "AF", "ZF", "SF", "OF", "DF", "DAZ"}
LIMITS = {
    "u8": (0, 255),
    "one": (1, 1),
    "zero": (0, 0),
    "imm16": (-32768, 65535),
    "imm32": (-(1 << 31), (1 << 31) - 1),
    "imm": (-(1 << 63), (1 << 64) - 1),
    "parimm": (0, 7),
    "in16": (1, 15),
    "in32": (1, 31),
    "in64": (1, 63),
    "over64": (64, 255),
}

CONDITIONS = {
    "flags_dead_or_rebuilt": "Every live source result flag (and any host NZCV clobber) is dead or independently maintained on all outgoing edges.",
    "comparison_flags_contract": "NZCV represents the matched-width comparison, CF is inverse C for subtraction; PF/AF and any other live flags are separately maintained.",
    "add_flags_contract": "NZCV maps the live ADD carry, overflow, sign and zero outputs; PF/AF dead or independently maintained.",
    "test_flags_contract": "N/Z represent the tested width and C/V are cleared; PF/AF are dead or independently maintained.",
    "carry_is_x86_cf": "Entry NZCV.C contains x86 CF for addition.",
    "carry_is_no_borrow": "Entry NZCV.C contains 1 minus x86 CF for subtraction.",
    "upper_state_contract": "Legacy upper vector state and VEX zeroed upper lanes are unobserved or maintained by the host.",
    "ordinary_memory": "Every effective address and full access width is valid ordinary memory, with the source's ordering, aliasing and failure contract.",
    "no_lock": "The source does not carry LOCK or require atomic read-modify-write.",
    "no_rep": "The instruction has no pending REP/REPN prefix.",
    "nonzero_input": "The source operand is nonzero on all incoming edges.",
    "source_opcode_verified": "The source CPU/build selects these extended semantics for this encoding.",
    "asimd_available": "The project assembler accepts these exact ASIMD forms and the executed path supports them.",
    "aes_available": "The dispatch path has the AES extension.",
    "crc32_available": "The dispatch path has CRC32C and uses the raw Castagnoli update.",
    "fp_environment_contract": "Source and target obey the corpus row's rounding, input/intermediate range, NaN, FTZ/DAZ and exception visibility contract.",
    "fpsr_qc_unobserved": "The FPSR cumulative saturation flag is dead or independently preserved.",
    "aligned32": "The complete 32-byte operand is 32-byte aligned on every admitted path.",
    "aligned16": "The complete memory operand is 16-byte aligned on every admitted path.",
    "local_target": "The label is an established local CFG target.",
    "resolved_pc_target": "The relative PC is resolved in the source CFG and bound to its actual target label.",
    "abi0_epilogue": "The return is an ordinary ABI0 epilogue with live return slots and stack state already handled.",
    "execution_hint_only": "Only the processor hint behavior is observable.",
    "cache_hint_only": "Only the prefetch hint is observable; the address is valid for this hint.",
    "instruction_size_unobserved": "No patch site, instruction byte length or timing requirement is observable.",
    "logical_stack_slot": "The source save/restore, depth and independently allocated ABI-local slot are proved.",
    "virtual_parity": "PF is a separately allocated 0/1 architectural parity flag.",
    "virtual_carry": "CF is a separately allocated 0/1 architectural carry flag.",
    "virtual_flags": "All named virtual x86 flags are separately allocated 0/1 values with the recorded producer.",
    "virtual_direction": "DF is a separately allocated 0/1 direction flag.",
    "temp_available": "Scratch registers and generated label namespace are private to this replacement.",
    "outputs_contract": "Any live x86 flags not explicitly represented and target NZCV effects have been handled.",
    "prefix_contract": "Prefix and instruction form are confirmed from the source CFG.",
}


def number(s):
    if not INTEGER.fullmatch(s):
        raise ValueError("not an integer literal")
    return int(s, 0) if re.match(r"-?0[xXoObB]", s) else int(s, 10)


def parse_arg(kind, s):
    if not isinstance(s, str) or not s or len(s) > 256:
        return None
    if kind == "colon":
        parts = s.split(":")
        if len(parts) == 2 and all(re.fullmatch(WORD_REG, r) for r in parts):
            return {"pair": parts}
        return None
    if kind == "countcx":
        return {"reg": "CX"} if s == "CX" else None
    if kind == "x0":
        return {"chunks": ["X0"]} if s == "X0" else None
    if kind == "strimm" and s.startswith("$") and INTEGER.fullmatch(s[1:]):
        n = number(s[1:])
        return {"imm": n} if n in (0, 64) else None
    if kind in VEC_WIDTH:
        width = VEC_WIDTH[kind]
        prefix = {1: "X", 2: "Y", 4: "Z"}[width]
        maxreg = 31 if kind.startswith("e") or width == 4 else 15
        if re.fullmatch(prefix + r"(?:0|[1-9][0-9]?)", s) and int(s[1:]) <= maxreg:
            num = s[1:]
            return {
                "chunks": (["X" + num, "Y" + num + ".high", "Z" + num + ".q2", "Z" + num + ".q3"])[:width]
            }
        return None
    if kind in ("k", "kx") and re.fullmatch("K[0-7]" if kind == "k" else "K[1-7]", s):
        return {"reg": s}
    if kind in ("g", "b", "hi", "cl"):
        if kind == "g" and re.fullmatch(WORD_REG, s) or kind == "x" and re.fullmatch(XMM, s):
            return {"reg": s}
        aliases = (
            HIGH_GPRS if kind == "hi" else BYTE_GPRS if kind == "b" else {"CL": "CX"} if kind == "cl" else {}
        )
        if s in aliases:
            return {"reg": aliases[s]}
    if kind.startswith("vsib") and kind[-1] in "xyz":
        sz = kind[-1].upper()
        m = re.fullmatch(
            r"(-?(?:0x[0-9a-fA-F]+|[0-9]+))?(?:\(("
            + WORD_REG
            + r")\))?\(("
            + sz
            + r"(?:0|[1-9][0-9]?))\*([1248])\)",
            s,
        )
        if m and -(1 << 31) <= number(m[1] or "0") < (1 << 31):
            v = parse_arg("e" + kind[-1], m[3])
            if v:
                return {
                    "base": m[2],
                    "disp": number(m[1] or "0"),
                    "shift": int(m[4]).bit_length() - 1,
                    "index_chunks": v["chunks"],
                }
        return None
    if kind in ("scaleimm", "reduceimm", "nibble") and s.startswith("$") and INTEGER.fullmatch(s[1:]):
        n = number(s[1:])
        ok = 0 <= n <= 255 and (
            n <= 15 if kind == "nibble" else n & 15 == 8 if kind == "reduceimm" else n & 12 == 8
        )
        return {"imm": n} if ok else None
    if kind == "roundimm" and s.startswith("$") and INTEGER.fullmatch(s[1:]):
        n = number(s[1:])
        return {"imm": n} if 0 <= n <= 255 and not n & 4 else None
    if kind in LIMITS and s.startswith("$") and INTEGER.fullmatch(s[1:]):
        n = number(s[1:])
        low, high = LIMITS[kind]
        if low <= n <= high:
            return {"imm": n}
    if kind in ("ptr", "mem", "idx"):
        m = MEMORY.fullmatch(s)
        if m:
            off = number(m["offset"] or "0")
            if (
                bool(m["index"]) == (kind == "idx")
                and -(1 << 31) <= off < (1 << 31)
                and (kind != "ptr" or off == 0)
            ):
                return {
                    "base": m["base"],
                    "index": m["index"],
                    "disp": off,
                    "shift": (int(m["scale"] or 1)).bit_length() - 1,
                }
    if (
        kind == "label"
        and LABEL.fullmatch(s)
        and not re.fullmatch(WORD_REG, s)
        and s not in ("SP", "FP", "PC", "SB")
    ):
        return {"label": s}
    if kind == "pc" and re.fullmatch(r"-?[0-9]+\(PC\)", s):
        return {"pc": s}
    return None


@lru_cache(maxsize=256)
def block_lines(name, pairs):
    return tuple(block_code(name, dict(pairs)))


BLOCK_PARAMETERS = {
    "lea-indexed": {
        "base": "{base}",
        "index": "{idx}",
        "result": "{b}",
        "offset": "{disp}",
        "shift": "{shift}",
    },
    "zero-high-u64": {
        "count": "{a}",
        "value": "{b}",
        "result": "{c}",
        "index": "{tmp}",
        "mask": "{tmp2}",
        "label": "{label}",
    },
    "crc32c-word": {"data": "{a}", "crc": "{b}"},
    "trailing-zero-u64": {"value": "{a}", "result": "{b}"},
    "zero-extend-u32": {"source": "{a}", "result": "{b}"},
    "shift-right-u64": {"count": "{a}", "value": "{b}", "result": "{c}"},
    "increment-u32": {"address": "{tmp2}", "scratch": "{tmp}"},
    "mul-even-u32-to-u64": {
        "left": "{a}",
        "right": "{b}",
        "result": "{vec}",
        "lane_a": "{tmp}",
        "lane_b": "{tmp2}",
    },
}


def lines(form, imm=0):
    from plan9_atoms_wide import portable_go_vectors

    if form.implementation in BLOCK_PARAMETERS:
        code = list(block_lines(form.implementation, tuple(BLOCK_PARAMETERS[form.implementation].items())))
        if form.implementation == "increment-u32":
            code.insert(0, "ADD ${disp}, {base}, {tmp2}")
        if form.implementation == "mul-even-u32-to-u64":
            code.append("VMOV {vec}.B16, {c}.B16")
        return code
    return portable_go_vectors(form.code(imm) if callable(form.code) else form.code)


@lru_cache(maxsize=8192)
def fields(form, imm=0):
    return {name for line in lines(form, imm) for _, name, _, _ in string.Formatter().parse(line) if name}


def indexed_memory_forms():
    """Compute a scaled effective address before the data operation; keep its original access width."""
    present = {(f.op, f.args, f.corpus[0]) for f in FORMS}
    for form in FORMS.copy():
        if form.op.startswith("LEA") or sum(x in ("mem", "ptr") for x in form.args) != 1:
            continue
        index = next(i for i, k in enumerate(form.args) if k in ("mem", "ptr"))
        name = "abcde"[index]
        for kind in ("mem", "idx"):
            args = tuple(kind if i == index else k for i, k in enumerate(form.args))
            if (form.op, args, form.corpus[0]) in present:
                continue

            def address(imm, form=form, name=name, kind=kind):
                start = (
                    ["ADD {idx}<<{shift}, {base}, {address}"] if kind == "idx" else ["MOVD {base}, {address}"]
                )
                start.append("ADD ${disp}, {address}, {address}")
                data = [
                    instruction.replace("{" + name + "}", "({address})")
                    .replace("{base}", "{address}")
                    .replace("{disp}", "0")
                    for instruction in lines(form, imm)
                ]
                return start + data

            add(" ".join(form.corpus), form.op, " ".join(args), address, " ".join(form.requires))
            present.add((form.op, args, form.corpus[0]))


def alias_forms():
    # Exact Go cmd/asm aliases and equivalent verified AVX forms. Keep the source spelling in the receipt.
    from dataclasses import replace

    aliases = {
        "MOVBEQ": "MOVBEQQ",
        "MOVBEL": "MOVBELL",
        "MOVBEW": "MOVBEWW",
        "PADDL": "PADDD",
        "JPS": "JP JPE",
        "JPC": "JNP JPO",
        "JEQ": "JE JZ",
        "JNE": "JNZ",
        "JLT": "JL JNGE",
        "JLE": "JNG",
        "JGT": "JG JNLE",
        "JGE": "JNL",
        "JHI": "JA JNBE",
        "JLS": "JBE JNA",
        "JCS": "JC JB JLO JNAE",
        "JCC": "JAE JNB JNC JHS",
        "JMI": "JS",
        "JPL": "JNS",
        "JOS": "JO",
        "JOC": "JNO",
        "COMISS": "VCOMISS",
        "COMISD": "VCOMISD",
        "UCOMISS": "VUCOMISS",
        "UCOMISD": "VUCOMISD",
    }
    for i, form in enumerate(FORMS.copy()):
        for alias in aliases.get(form.op, "").split():
            FORMS.append(replace(form, op=alias))
        if form.op in ("MOVO", "MOVOA") and form.corpus == ("V126",):
            also = "V02" if form.args[0] in ("ptr", "mem") else "V03"
            FORMS[i] = replace(form, corpus=("V126", also))
        # In real Go legacy CMPPS/CMPPD the immediate is the last operand.
        if form.corpus == ("V108",) and form.op in ("CMPPS", "CMPPD"):

            def ordered_imm(imm, old=form.code):
                swaps = {"{b": "{a", "{c": "{b"}
                return [re.sub(r"\{[bc](?=\d*\})", lambda m: swaps[m[0]], line) for line in old(imm)]

            FORMS[i] = replace(form, args=("x", "x", "parimm"), code=ordered_imm)


@lru_cache(maxsize=1)
def catalogue():
    scalar_forms()
    control_forms()
    vector_forms()
    extended_forms()
    scalar_flag_forms()
    remaining_forms()
    widening_and_permute(add)
    from plan9_atoms_float import scalar_float_forms

    scalar_float_forms(add)
    from plan9_atom_lanes import add_lane_forms
    from plan9_atoms_wide import add_wide_forms
    from plan9_atoms_indexed import add_wide_forms as add_indexed_forms
    from plan9_atom_bits import add_bit_forms

    add_lane_forms(add)
    add_indexed_forms(add)
    add_bit_forms(add)
    add_wide_forms(add)
    vex_group_forms()
    indexed_memory_forms()
    alias_forms()
    rows = {}
    with CSV.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            rows[row["id"]] = row
    names = json.loads((ASSETS / "atoms" / "mnemonics.json").read_text())["mnemonics_by_id"]
    if set(names) != set(rows):
        raise ValueError("corpus and mnemonic index have different IDs")
    by_op = defaultdict(list)
    by_id = {}
    for form in FORMS:
        if form.id in by_id or not all(i in rows for i in form.corpus):
            raise ValueError("invalid or duplicate atomic form " + form.id)
        by_op[form.op].append(form)
        by_id[form.id] = form
    return rows, names, by_op, by_id


# A direct text query has no CPG. Passing a graph node with missing operands
# must still fail the graph match rather than selecting this compatibility path.
_TEXT_QUERY = object()


def graph_arg(kind, raw, node):
    """Bind a CPG v1 operand, rejecting contradictions with the recorded source span."""
    if not isinstance(raw, str) or not isinstance(node, dict) or not isinstance(node.get("raw"), str):
        return None
    # Drop the SDK's punctuation spacing, keeping separate identifiers and
    # integer tokens separate (e.g. "A X" must not turn into register AX).
    if any(re.search(r"(?<=\w)\s+(?=\w)", text) for text in (raw, node["raw"])):
        return None
    spelling = "".join(raw.split())
    if not spelling or len(spelling) > 256 or spelling != "".join(node["raw"].split()):
        return None
    tag = node.get("kind")

    if tag == "register":
        reg = node.get("register")
        if not isinstance(reg, str) or any(
            node.get(k) for k in ("symbol", "base", "index", "scale", "offset")
        ):
            return None
        if node.get("shift"):
            # The v1 assembly AST represents AX:DX as a register with a ": DX" shift.
            if kind != "colon" or not isinstance(node["shift"], str):
                return None
            pair = reg + "".join(node["shift"].split())
            return parse_arg(kind, pair) if spelling == pair else None
        if spelling.upper() != reg:
            return None
        if kind in ("g", "countcx"):
            family = "general-purpose"
        elif kind in ("b", "cl", "hi"):
            family = "sub-register"
        elif kind in VEC_WIDTH or kind == "x0":
            family = "vector"
        elif kind in ("kx", "k"):
            family = "mask"
        else:
            return None
        if node.get("register_class", family) != family:
            return None
        return parse_arg(kind, reg)

    if tag == "immediate":
        if (
            node.get("symbol")
            or node.get("base")
            or node.get("index")
            or node.get("float")
            or node.get("literal")
        ):
            return None
        value = node.get("value")
        if type(value) is not int or not spelling.startswith("$") or not INTEGER.fullmatch(spelling[1:]):
            return None
        literal = number(spelling[1:])
        # Positive high-bit literals are stored in the SDK's signed int64 field.
        if value != literal and not (value < 0 and 0 <= literal < 1 << 64 and literal == value + (1 << 64)):
            return None
        return parse_arg(kind, "$" + str(literal if literal >= 1 << 63 else value))

    if tag == "symbol" and kind == "label":
        symbol = node.get("symbol")
        if not isinstance(symbol, dict) or any(v for k, v in symbol.items() if k != "name"):
            return None
        return parse_arg(kind, spelling) if spelling == symbol.get("name") else None

    if tag != "memory" or node.get("symbol") or node.get("shift"):
        return None
    base, index = node.get("base"), node.get("index")
    offset, scale = node.get("offset", 0), node.get("scale", 0)
    if type(offset) is not int or type(scale) is not int:
        return None
    if kind == "pc":
        if base != "PC" or index or scale or not re.fullmatch(r"-?[0-9]+\(PC\)", spelling):
            return None
        return {"pc": spelling} if int(spelling[:-4]) == offset else None
    if kind not in ("mem", "ptr", "idx") and not kind.startswith("vsib"):
        return None
    if (
        base is not None
        and (not isinstance(base, str) or not re.fullmatch(WORD_REG, base))
        or not -(1 << 31) <= offset < (1 << 31)
    ):
        return None
    if (index is not None and (not isinstance(index, str) or scale not in (1, 2, 4, 8))) or (
        not index and scale
    ):
        return None
    values = {"base": base, "disp": offset, "shift": (scale or 1).bit_length() - 1}
    if kind.startswith("vsib"):
        vector = parse_arg("e" + kind[-1], index)
        if not vector:
            return None
        values["index_chunks"] = vector["chunks"]
    else:
        if not base or index and not re.fullmatch(WORD_REG, index):
            return None
        values["index"] = index
    # The lexical decoder also checks the exact rule shape (base, ptr, indexed
    # or VSIB). Only the graph's verified coordinates reach target bindings.
    return values if parse_arg(kind, spelling) == values else None


def decoded(form, args, operands=_TEXT_QUERY):
    if not isinstance(args, (list, tuple)) or len(args) != len(form.args):
        return None
    values = {}
    if operands is not _TEXT_QUERY and (not isinstance(operands, list) or len(operands) != len(args)):
        return None
    for index, (name, kind, arg) in enumerate(zip("abcde", form.args, args)):
        value = parse_arg(kind, arg) if operands is _TEXT_QUERY else graph_arg(kind, arg, operands[index])
        if value is None:
            return None
        values[name] = value
    if form.op.startswith(("VPGATHER", "VGATHER")):
        vectors = [
            v.get("chunks", v.get("index_chunks", ()))[0]
            for v in values.values()
            if "chunks" in v or "index_chunks" in v
        ]
        if len(vectors) != len(set(vectors)) or (
            "kx" not in form.args and any(int(vec[1:]) > 15 for vec in vectors)
        ):
            return None
    if any(values[left] == values[right] for left, right in form.distinct):
        return None
    return values


@lru_cache(maxsize=None)
def requirements(form):
    keys = list(form.requires)
    if callable(form.code) or any(
        name.startswith(("tmp", "vec", "fp")) or name == "label" for name in fields(form)
    ):
        keys.append("temp_available")
    if (
        "outputs_contract" not in keys
        and any(line.split(" ", 1)[0] in ("CMP", "CMPW", "FCMPS", "FCMPD") for line in lines(form))
        and not any(
            k in keys
            for k in (
                "flags_dead_or_rebuilt",
                "comparison_flags_contract",
                "add_flags_contract",
                "test_flags_contract",
                "virtual_flags",
            )
        )
    ):
        keys.append("outputs_contract")
    return [*dict.fromkeys(keys), *("corpus:" + i for i in form.corpus)]


@lru_cache(maxsize=None)
def record(form):
    return {
        "rule_id": form.id,
        "corpus_ids": list(form.corpus),
        "op": form.op,
        "operands": list(form.args),
        "requires": requirements(form),
        "implementation": form.implementation or "inline",
        "output_arguments": sorted(fields(form)),
        "condition_meanings": {k: CONDITIONS[k] for k in requirements(form) if k in CONDITIONS},
        "status": "requires-evidence",
        "scope": "instruction",
    }


def match_instruction(op, args, *, operands=_TEXT_QUERY):
    """Match concrete forms; the migration pipeline supplies typed assembly AST operands."""
    return [record(form) for form in catalogue()[2].get(op, ()) if decoded(form, args, operands) is not None]


def coverage():
    rows, names, _, table = catalogue()
    by_corpus = defaultdict(list)
    for f in table.values():
        entry = record(f)
        for i in f.corpus:
            by_corpus[i].append(entry)
    for seq in all_sequences():
        entry = sequence_record(seq)
        for i in seq.corpus.split():
            by_corpus[i].append(entry)
    result = []
    for i, row in rows.items():
        forms = by_corpus[i]
        covered_ops = set()
        for item in forms:
            if item["scope"] == "instruction":
                covered_ops.add(item["op"].split(".")[0])
            else:
                for ops, _ in item["source_steps"]:
                    covered_ops.update(ops.split("|"))
        family_names = {"VFPCLASSPS", "VFPCLASSPD"} if i == "V119" else set()
        unbound = sorted(set(names[i]) - covered_ops - family_names)
        if i.startswith("M"):
            status, reason = "host-metadata", row["conditions"]
        elif row["category"] == "U":
            status, reason = "corpus-gap", row["conditions"]
        elif forms:
            status, reason = (
                "has-executable-forms",
                "Only listed operand forms, predicates and effects are implemented.",
            )
        else:
            status, reason = "implementation-gap", row["arm64_plan9_or_expansion"]
        result.append(
            {
                "id": i,
                "category": row["category"],
                "status": status,
                "reason": reason,
                "forms": forms,
                "source_forms": row["amd64_plan9"],
                "catalogued_mnemonics": len(names[i]),
                "mnemonics": names[i],
                "conditions": row["conditions"],
                "parent_id": row["parent_id"],
                "unbound_mnemonics": unbound if forms else names[i],
                "family_names_without_encoding": sorted(family_names),
                "operand_forms": [
                    {"id": f["rule_id"], "pattern": f.get("operands", f.get("source_steps"))} for f in forms
                ],
                "source_form_policy": "Only the listed opcode, operand types, prefix and value predicates may be emitted.",
                "vector_conditions": row["vector_route_conditions"],
                "evidence_ids": row["evidence_ids"],
            }
        )
    return result


def explain(op, args):
    """Account for a particular source form, including forms with a known name but no implementation."""
    matches = match_instruction(op, args)
    candidate_ids = {f["rule_id"] for f in matches}
    by_id = []
    for row in coverage():
        related = op.split(".")[0] in row["mnemonics"] or any(f.get("op") == op for f in row["forms"])
        if not related:
            continue
        actual = [f["rule_id"] for f in row["forms"] if f["rule_id"] in candidate_ids]
        if actual:
            status = "requires-evidence"
        elif row["category"] == "U":
            status = "corpus-gap"
        elif row["status"] == "host-metadata":
            status = "host-metadata"
        elif any(f["scope"] != "instruction" for f in row["forms"]):
            status = "check-region-or-instruction-sequence"
        else:
            status = "no-concrete-implementation"
        by_id.append(
            {
                "corpus_id": row["id"],
                "status": status,
                "matches": actual,
                "source_contract": row["source_forms"],
                "registered_operands": [f["operands"] for f in row["forms"] if f.get("op") == op],
                "conditions": row["conditions"],
            }
        )
    return {"source": {"op": op, "args": args}, "matches": matches, "coverage": by_id}


def emit_atom(rule_id, op, args, bindings, evidence, *, operands=_TEXT_QUERY):
    form = catalogue()[3].get(rule_id)
    if form is None or op != form.op or (bound_operands := decoded(form, args, operands)) is None:
        raise ValueError("source opcode or operands do not match " + str(rule_id))
    if not isinstance(evidence, dict) or not isinstance(bindings, dict):
        raise ValueError("bindings and evidence must be objects")
    missing = [
        key
        for key in requirements(form)
        if not isinstance(evidence.get(key), str) or not evidence[key].strip()
    ]
    if missing:
        raise ValueError("missing source evidence for " + ", ".join(missing))
    return expand(form, bound_operands, bindings)


def expand(form, operands, bindings):
    used = {}

    def bound(source, regclass):
        target = bindings.get(source)
        if not isinstance(target, str) or not regclass.fullmatch(target):
            raise ValueError(f"invalid {source} binding ({target!r})")
        if target in used and used[target] != source:
            raise ValueError(f"distinct live values {source} and {used[target]} share {target}")
        used[target] = source
        return target

    args_out = {}
    imm = 0
    for name, v in operands.items():
        if "pair" in v:
            args_out["pair_dst"], args_out["pair_src"] = [bound(r, ARM_GPR) for r in v["pair"]]
        elif "chunks" in v:
            for i, source in enumerate(v["chunks"]):
                args_out[name + str(i)] = bound(source, ARM_VEC)
            args_out[name] = args_out[name + "0"]
        elif "reg" in v:
            r = v["reg"]
            args_out[name] = bound(r, ARM_VEC if re.fullmatch(XMM, r) else ARM_GPR)
        elif "imm" in v:
            n = v["imm"]
            imm = n
            args_out["imm"] = n
            args_out[name] = "$" + str(n)
            for bits in (32, 64):
                args_out["count" + str(bits)] = n % bits
                args_out["rot" + str(bits)] = (-n) % bits
            args_out.update({f"sel{j}": (n >> (2 * j)) & 3 for j in range(4)})
        elif "base" in v:
            base = bound(v["base"], ARM_GPR) if v["base"] else "ZR"
            args_out.update(base=base, disp=v["disp"], shift=v["shift"])
            args_out[name] = (str(v["disp"]) if v["disp"] else "") + f"({base})"
            args_out[name + "_base"] = base
            if v.get("index"):
                args_out["idx"] = bound(v["index"], ARM_GPR)
                args_out[name + "_idx"] = args_out["idx"]
            for i, part in enumerate(v.get("index_chunks", ())):
                args_out["idx" + str(i)] = bound(part, ARM_VEC)
        elif "label" in v:
            dest = bindings.get("target:" + v["label"], v["label"])
            if not isinstance(dest, str) or not LABEL.fullmatch(dest):
                raise ValueError("invalid local target")
            args_out[name] = dest
    for field in fields(form, imm) - args_out.keys():
        if field in ("label", "pc_label"):
            value = bindings.get(field)
            if not isinstance(value, str) or not LABEL.fullmatch(value):
                raise ValueError("missing/invalid " + field)
            args_out[field] = value
        elif state := re.fullmatch(r"state_(lo|hi)([0-9]|1[0-5])", field):
            source = ("X" + state[2]) if state[1] == "lo" else "Y" + state[2] + ".high"
            args_out[field] = bound(source, ARM_VEC)
        elif field == "address":
            args_out[field] = bound(field, ARM_GPR)
        elif field == "slot":
            value = bindings.get(field)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_]\w*-\d+\(SP\)", value):
                raise ValueError("expected named negative local stack slot")
            args_out[field] = value
        elif field == "X0":
            args_out[field] = bound("X0", ARM_VEC)
        elif (
            field.startswith(("tmp", "vec"))
            or field.startswith("fp")
            or field in VIRTUAL
            or re.fullmatch(WORD_REG, field)
        ):
            if field.startswith("fp"):
                args_out[field] = "F" + bound(field, ARM_VEC)[1:]
            else:
                args_out[field] = bound(field, ARM_VEC if field.startswith("vec") else ARM_GPR)
        else:
            raise ValueError("unbound expansion value " + field)
    return [line.format_map(args_out) for line in lines(form, imm)]


def sequence_record(seq):
    return {
        "rule_id": seq.id,
        "corpus_ids": seq.corpus.split(),
        "scope": "instruction-sequence",
        "source_steps": list(seq.steps),
        "value_links": list(seq.links),
        "control_links": list(seq.control_links),
        "status": "requires-evidence",
        "implementation": seq.implementation or "inline",
        "requires": [
            *seq.conditions.split(),
            "no_external_middle_entry",
            "temp_available",
            *("corpus:" + i for i in seq.corpus.split()),
        ],
    }


def bind_sequence_step(seq, role, ins, values):
    ops, pattern = seq.steps[role]
    args = ins.get("args", [])
    operands = ins.get("operands", _TEXT_QUERY)
    if ins.get("op") not in ops.split("|") or len(pattern.split()) != len(args):
        return None
    if operands is not _TEXT_QUERY and (not isinstance(operands, list) or len(operands) != len(args)):
        return None
    bound = dict(values)
    for i, (spec, arg) in enumerate(zip(pattern.split(), args)):

        def decode(kind):
            if operands is _TEXT_QUERY:
                return parse_arg(kind, arg)
            return graph_arg(kind, arg, operands[i])

        if ":" not in spec:
            val = decode("imm")
            expected = -4095 if spec == "errno" else int(spec)
            if val is None or (val["imm"] - expected) % (1 << 64):
                return None
            continue
        field, kind = spec.split(":")
        val = decode(kind)
        if val is None and kind == "mem" and seq.corpus == "S160":
            val = decode("idx")
        if val is None or (field in bound and bound[field] != val):
            return None
        bound[field] = val
    return bound


def sequence_args(seq, instructions):
    if len(seq.steps) != len(instructions):
        return None
    values = {}
    for role, ins in enumerate(instructions):
        values = bind_sequence_step(seq, role, ins, values)
        if values is None:
            return None
    if seq.id.startswith("V145") and any(
        values[a] == values[b] for a, b in (("subject", "r1"), ("subject", "r2"), ("r1", "r2"))
    ):
        return None
    return values


def repeat_form(instructions):
    if len(instructions) != 2:
        return None
    prefix, body = instructions
    if prefix.get("op") not in ("REP", "REPN") or prefix.get("args") or body.get("args"):
        return None
    op = body.get("op", "")
    if not re.fullmatch(r"(?:MOVS|STOS|LODS|SCAS|CMPS)[BWLQ]", op):
        return None
    compare = op.startswith(("SCAS", "CMPS"))
    if prefix["op"] == "REPN" and not compare:
        return None
    base = next(f for f in catalogue()[2][op] if not f.args)
    from plan9_atoms_sequences import Sequence

    source = [("REP" if prefix["op"] == "REP" else "REPN", ""), (op, "")]
    corpus = "C20" if op.endswith("Q") else "C52"
    target = ["CBZ {CX}, {label}_done", "{label}_repeat:", *base.code, "SUB $1, {CX}, {CX}"]
    if compare:
        target += ["BNE {label}_done" if prefix["op"] == "REP" else "BEQ {label}_done"]
    target += ["CBNZ {CX}, {label}_repeat", "{label}_done:"]
    return Sequence(
        corpus + "." + prefix["op"].lower() + "." + op.lower(),
        corpus,
        tuple(source),
        tuple(target),
        " ".join(k for k in base.requires if k != "no_rep") + " no_observable_partial_fault",
    )


def multi_forms(instructions):
    from plan9_atoms_sequences import SEQUENCES

    repeat = repeat_form(instructions)
    return [*SEQUENCES, repeat] if repeat else SEQUENCES


def match_sequence(instructions):
    """Return candidates for an ordered CFG path; prove entries and exits before lowering."""
    from plan9_atoms_indexed import raw_vnni

    raw = raw_vnni(instructions)
    if raw:
        return [
            dict(
                r,
                rule_id=r["rule_id"] + ".raw",
                scope="encoded-sequence",
                requires=r["requires"] + ["unique_raw_decode", "no_external_middle_entry"],
            )
            for r in match_instruction(raw["op"], raw["args"])
            if "V153" in r["corpus_ids"]
        ]
    return [
        sequence_record(s) for s in multi_forms(instructions) if sequence_args(s, instructions) is not None
    ]


def emit_sequence(rule_id, instructions, bindings, evidence):
    from plan9_atoms_forms import Form

    chosen = next((r for r in match_sequence(instructions) if r["rule_id"] == rule_id), None)
    if chosen is None:
        raise ValueError("unmatched multi-instruction form " + rule_id)
    for key in chosen["requires"]:
        if not isinstance(evidence.get(key), str) or not evidence[key].strip():
            raise ValueError("missing source evidence for " + key)
    if chosen["scope"] == "encoded-sequence":
        from plan9_atoms_indexed import raw_vnni

        raw = raw_vnni(instructions)
        return emit_atom(rule_id.removesuffix(".raw"), raw["op"], raw["args"], bindings, evidence)
    seq = next(s for s in multi_forms(instructions) if s.id == rule_id)
    vals = sequence_args(seq, instructions)
    target = seq.target
    if seq.corpus == "S160":
        # Nonzero XOR bounds the bit index to [0, 63], so both SHRL and SHRQ
        # produce exactly the same byte position. Compute each address in its
        # own source order, including the first load's update of value.
        loads = []
        for name, dest in (("left", "{value}"), ("right", "{tmp2}")):
            location = vals[name]
            address = "{" + name + "}"
            if location.get("index"):
                loads.append(f"ADD {{{name}_idx}}<<{location['shift']}, {{{name}_base}}, {{tmp}}")
                address = (str(location["disp"]) if location["disp"] else "") + "({tmp})"
            loads.append("MOVD " + address + ", " + dest)
        target = (*loads, *target[2:])
    if seq.implementation == "branch-signed-greater":
        target = block_code(seq.implementation, {"lhs": "{lhs}", "rhs": "{rhs}", "target": "{exit}"})
    form = Form(tuple(seq.corpus.split()), "", (), tuple(target), (), seq.implementation, ())
    return expand(form, vals, bindings)


def block_code(name, values):
    text = (ASSETS / "optimizations" / "regions" / (name + ".s.tmpl")).read_text(encoding="utf-8")

    def sub(m):
        return str(values[m[1]])

    return [
        re.sub(r"\{\{(\w+)\}\}", sub, line.strip())
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("//")
    ]


def all_sequences():
    from plan9_atoms_sequences import SEQUENCES

    seqs = list(SEQUENCES)
    for prefix in ("REP", "REPN"):
        for op in catalogue()[2]:
            if item := repeat_form([{"op": prefix}, {"op": op}]):
                seqs.append(item)
    return seqs


def domain_declarations():
    """Declare the operand value domains as data, mirroring the parser behavior.

    Dual-track: the declarations are the library's authority for what each
    operand kind accepts, while parse_arg stays the executor. verify_domain_
    behavior() samples boundaries so the two cannot drift silently.
    """
    return {
        "ranges": {name: [low, high] for name, (low, high) in LIMITS.items()},
        "immediate_predicates": {
            "scaleimm": "0 <= n <= 255 and n & 12 == 8",
            "reduceimm": "0 <= n <= 255 and n & 15 == 8",
            "nibble": "0 <= n <= 15",
            "roundimm": "0 <= n <= 255 and n & 4 == 0",
        },
        "register_aliases": {
            "byte": dict(BYTE_GPRS),
            "high": dict(HIGH_GPRS),
            "count": {"CL": "CX"},
        },
        "vector_widths": dict(VEC_WIDTH),
        "vector_register_limits": {"x": 15, "y": 15, "z": 31, "ex": 31, "ey": 31, "ez": 31},
        "structural": [
            "mem", "ptr", "idx", "label", "pc", "colon", "countcx", "x0", "k", "kx",
            "strimm", "vsib",
        ],
    }


_IMMEDIATE_SAMPLES = {
    "scaleimm": ([8, 24], [0, 12]),
    "reduceimm": ([8, 24], [0, 15]),
    "nibble": ([0, 15], [16, -1]),
    "roundimm": ([0, 8], [4, 255]),
}


def verify_domain_behavior(declarations=None):
    """Sample declared boundaries through parse_arg; declarations and behavior must agree."""
    declarations = declarations or domain_declarations()
    for name, (low, high) in declarations["ranges"].items():
        for text in (f"${low}", f"${high}"):
            if parse_arg(name, text) is None:
                raise ValueError(f"domain {name}: boundary {text} unexpectedly rejected")
        if low > -(1 << 63) and parse_arg(name, f"${low - 1}") is not None:
            raise ValueError(f"domain {name}: below-range ${low - 1} unexpectedly accepted")
        if high < (1 << 64) - 1 and parse_arg(name, f"${high + 1}") is not None:
            raise ValueError(f"domain {name}: above-range ${high + 1} unexpectedly accepted")
    for group, aliases in declarations["register_aliases"].items():
        kind = {"byte": "b", "high": "hi", "count": "cl"}[group]
        for alias, canonical in aliases.items():
            if parse_arg(kind, alias) != {"reg": canonical}:
                raise ValueError(f"alias domain {group}: {alias} no longer binds {canonical}")
    limits = declarations["vector_register_limits"]
    for kind, width in declarations["vector_widths"].items():
        prefix = {1: "X", 2: "Y", 4: "Z"}[width]
        limit = limits[kind]
        if parse_arg(kind, f"{prefix}0") is None:
            raise ValueError(f"vector domain {kind}: {prefix}0 unexpectedly rejected")
        if limit + 1 <= 31 and parse_arg(kind, f"{prefix}{limit + 1}") is not None:
            raise ValueError(f"vector domain {kind}: {prefix}{limit + 1} unexpectedly accepted")
    for kind, (_accepted, rejected) in _IMMEDIATE_SAMPLES.items():
        for value in rejected:
            if parse_arg(kind, f"${value}") is not None:
                raise ValueError(f"immediate predicate {kind}: ${value} unexpectedly accepted")
        accepted, _ = _IMMEDIATE_SAMPLES[kind]
        for value in accepted:
            if parse_arg(kind, f"${value}") is None:
                raise ValueError(f"immediate predicate {kind}: ${value} unexpectedly rejected")
    return True


def export_library(output=None, *, check=False):
    """Serialize the atom library manifest, or verify the committed copy is current.

    atoms.json is generated data: the authoritative sources remain the mapping
    CSV, the mnemonic index and the FORMS catalogue. Regenerating and comparing
    keeps the committed manifest honest without hand edits; the domains section
    declares operand value domains, and --check also samples their declared
    boundaries against the parser behavior (dual-track: declarations are the
    library authority, parse_arg stays the executor).
    """
    rows, names, _, table = catalogue()
    corpus = coverage()
    for row in corpus:
        for form in row["forms"]:
            source = table.get(form["rule_id"])
            if source is not None:
                form["distinct"] = [list(pair) for pair in source.distinct]
    document = json.loads(
        json.dumps(
            {
                "schema_version": 1,
                "generated_by": "plan9_atoms.py export",
                "domains": domain_declarations(),
                "corpus": corpus,
            },
            ensure_ascii=False,
        )
    )
    target = Path(output) if output else Path(__file__).resolve().parents[1] / "assets" / "plan9-arm64" / "atoms" / "atoms.json"
    if check:
        committed = json.loads(target.read_text(encoding="utf-8"))
        if committed != document:
            raise ValueError(f"atoms.json is stale; regenerate with: plan9_atoms.py export --output {target}")
        verify_domain_behavior(document.get("domains"))
        return {"status": "current", "path": str(target), "corpus_ids": len(document["corpus"])}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "written", "path": str(target), "corpus_ids": len(document["corpus"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    cov = actions.add_parser("coverage")
    cov.add_argument("--id")
    cov.add_argument(
        "--strict", action="store_true", help="Exit unsuccessfully while any D/E row has no executable form"
    )
    export = actions.add_parser("export")
    export.add_argument("--output", type=Path, help="Write the atom library manifest here")
    export.add_argument(
        "--check", action="store_true", help="Verify the committed manifest matches the current corpus"
    )
    match = actions.add_parser("match")
    match.add_argument("--opcode", required=True)
    match.add_argument("--arg", action="append", default=[])
    explain_parser = actions.add_parser(
        "explain", help="Separate missing operand forms, corpus gaps and pending conditions"
    )
    explain_parser.add_argument("--opcode", required=True)
    explain_parser.add_argument("--arg", action="append", default=[])
    emit = actions.add_parser("emit")
    emit.add_argument("--spec", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "coverage":
            result = coverage()
            if args.id:
                result = [r for r in result if r["id"] == args.id]
        elif args.action == "export":
            result = export_library(args.output, check=args.check)
        elif args.action == "explain":
            result = explain(args.opcode, args.arg)
        elif args.action == "match":
            result = match_instruction(args.opcode, args.arg)
        else:
            spec = json.loads(args.spec.read_text())
            if "instructions" in spec:
                result = emit_sequence(
                    spec["rule_id"], spec["instructions"], spec["bindings"], spec["evidence"]
                )
            else:
                result = emit_atom(
                    spec["rule_id"], spec["op"], spec["args"], spec["bindings"], spec["evidence"]
                )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if (
            args.action == "coverage"
            and args.strict
            and any(
                row["status"] == "implementation-gap" or row["forms"] and row["unbound_mnemonics"]
                for row in result
            )
        ):
            return 1
        return 0
    except (KeyError, OSError, ValueError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
