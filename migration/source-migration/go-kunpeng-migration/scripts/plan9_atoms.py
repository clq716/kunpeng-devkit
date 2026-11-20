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

from plan9_atoms_cases import instruction_cases, sequence_cases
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
    from plan9_atom_wide import add_wide_forms as add_indexed_forms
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
    names = json.loads((ASSETS / "rules" / "atoms-mnemonics.json").read_text())["mnemonics_by_id"]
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


def decoded(form, args):
    if not isinstance(args, (list, tuple)) or len(args) != len(form.args):
        return None
    values = {}
    for name, kind, arg in zip("abcde", form.args, args):
        value = parse_arg(kind, arg)
        if value is None:
            return None
        values[name] = value
    if form.op.startswith(("VPGATHER", "VGATHER")):
        vectors = [
            v.get("chunks", v.get("index_chunks", ()))[0]
            for v in values.values()
            if "chunks" in v or "index_chunks" in v
        ]
        if len(vectors) != len(set(vectors)) or any(int(vec[1:]) > 15 for vec in vectors):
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
        "positive_args": sample_args(form),
        "acceptance_id": form.id + ".accept",
        "output_arguments": sorted(fields(form)),
        "condition_meanings": {k: CONDITIONS[k] for k in requirements(form) if k in CONDITIONS},
        "status": "requires-evidence",
        "scope": "instruction",
    }


def match_instruction(op, args):
    """Exact syntactic candidates only; successful emission also requires source facts."""
    return [record(form) for form in catalogue()[2].get(op, ()) if decoded(form, args) is not None]


def coverage():
    rows, names, _, table = catalogue()
    by_corpus = defaultdict(list)
    for f in table.values():
        cases = instruction_cases(f, sample_args(f), requirements(f))
        entry = {**record(f), "acceptance": cases, "near_miss_args": cases["source_negatives"][0]["args"]}
        for i in f.corpus:
            by_corpus[i].append(entry)
    for seq in all_sequences():
        entry = sequence_record(seq)
        entry["acceptance"] = sequence_cases(seq, sample_sequence(seq), entry["requires"])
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
                "acceptance": {
                    "positive": "check-cases",
                    "near_miss": "check-cases",
                    "target_assembly": "check-cases --go /path/to/go",
                    "host_functional": "stage-5",
                    "target_status": "not-run",
                },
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


def emit_atom(rule_id, op, args, bindings, evidence):
    form = catalogue()[3].get(rule_id)
    if form is None or op != form.op or (operands := decoded(form, args)) is None:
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
    return expand(form, operands, bindings)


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
            if v.get("index"):
                args_out["idx"] = bound(v["index"], ARM_GPR)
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
        "acceptance_id": seq.id + ".accept",
        "source_steps": list(seq.steps),
        "status": "requires-evidence",
        "implementation": seq.implementation or "inline",
        "requires": [
            *seq.conditions.split(),
            "no_external_middle_entry",
            "temp_available",
            *("corpus:" + i for i in seq.corpus.split()),
        ],
    }


def sequence_args(seq, instructions):
    if len(seq.steps) != len(instructions):
        return None
    values = {}
    for (ops, pattern), ins in zip(seq.steps, instructions):
        args = ins.get("args", [])
        if ins.get("op") not in ops.split("|") or len(pattern.split()) != len(args):
            return None
        for spec, arg in zip(pattern.split(), args):
            if ":" not in spec:
                if not arg.startswith("$") or not INTEGER.fullmatch(arg[1:]):
                    return None
                n = number(arg[1:])
                if (n & ((1 << 64) - 1)) != (((-4095) if spec == "errno" else int(spec)) & ((1 << 64) - 1)):
                    return None
                continue
            field, kind = spec.split(":")
            val = parse_arg(kind, arg)
            if val is None or (field in values and values[field] != val):
                return None
            values[field] = val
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
    from plan9_atom_wide import raw_vnni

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
        from plan9_atom_wide import raw_vnni

        raw = raw_vnni(instructions)
        return emit_atom(rule_id.removesuffix(".raw"), raw["op"], raw["args"], bindings, evidence)
    seq = next(s for s in multi_forms(instructions) if s.id == rule_id)
    vals = sequence_args(seq, instructions)
    target = seq.target
    if seq.implementation == "branch-signed-greater":
        target = block_code(seq.implementation, {"lhs": "{lhs}", "rhs": "{rhs}", "target": "{exit}"})
    form = Form(tuple(seq.corpus.split()), "", (), tuple(target), (), seq.implementation, ())
    return expand(form, vals, bindings)


def block_code(name, values):
    text = (ASSETS / "blocks" / (name + ".s.tmpl")).read_text(encoding="utf-8")

    def sub(m):
        return str(values[m[1]])

    return [
        re.sub(r"\{\{(\w+)\}\}", sub, line.strip())
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("//")
    ]


def sample_args(form):
    """Materialize the positive fixture; choose independent source registers for distinct inputs."""
    args = []
    for index, kind in enumerate(form.args):
        if kind in ("x0", "colon", "countcx"):
            args.append({"x0": "X0", "colon": "AX:DX", "countcx": "CX"}[kind])
        elif kind in ("scaleimm", "reduceimm", "nibble"):
            args.append("$8")
        elif kind in ("roundimm", "strimm"):
            args.append("$0")
        elif kind in LIMITS:
            lo, hi = LIMITS[kind]
            args.append("$" + str(min(hi, max(lo, 3))))
        elif kind.startswith("vsib"):
            args.append("(SI)(" + kind[-1].upper() + "3*2)")
        elif kind in VEC_WIDTH:
            args.append({1: "X", 2: "Y", 4: "Z"}[VEC_WIDTH[kind]] + str((1, 0, 2, 3, 4)[index]))
        elif kind in ("k", "kx"):
            args.append("K" + str(index + 1))
        else:
            args.append(
                {
                    "g": ["BX", "AX", "DX"],
                    "b": ["BL", "AL", "DL"],
                    "hi": ["BH", "AH", "DH"],
                    "cl": ["CL"] * 3,
                    "x": ["X1", "X0", "X2"],
                    "label": ["test_target"] * 5,
                    "mem": ["16(SI)"] * 5,
                    "idx": ["16(SI)(DI*4)"] * 5,
                    "ptr": ["(SI)"] * 5,
                    "pc": ["2(PC)"] * 5,
                }[kind][index]
            )
    return args


def case_bindings():
    result = {
        "AX": "R0",
        "BX": "R1",
        "CX": "R2",
        "DX": "R3",
        "SI": "R4",
        "DI": "R5",
        "BP": "R6",
        "tmp": "R7",
        "tmp2": "R8",
        "tmp3": "R9",
        "tmp4": "R10",
        "tmp5": "R11",
        "X0": "V0",
        "X1": "V1",
        "X2": "V2",
        "vec": "V3",
        "vec2": "V4",
        "CF": "R12",
        "PF": "R13",
        "ZF": "R14",
        "AF": "R15",
        "SF": "R16",
        "OF": "R17",
        "DF": "R19",
        "pc_label": "test_target",
        "slot": "spill-8(SP)",
        "label": "rule_case",
    }

    for i in range(5):
        for key, reg in (
            ("X" + str(i), i),
            ("Y" + str(i) + ".high", i + 5),
            ("Z" + str(i) + ".q2", i + 10),
            ("Z" + str(i) + ".q3", i + 15),
        ):
            result[key] = "V" + str(reg)
    result.update(
        vec="V20",
        vec2="V21",
        vec3="V22",
        vec4="V23",
        vec5="V24",
        fp="V25",
        fp2="V26",
        fp3="V27",
        fp4="V28",
        fp5="V29",
        DAZ="R16",
        vec6="V28",
        vec7="V29",
        vec8="V30",
        tmp6="R26",
    )
    result.update({"K" + str(i): "R" + str(i + 19) for i in range(1, 8)})
    result["address"] = "R25"
    return result


def sample_sequence(seq):
    inputs = []
    gprs = iter(("BX", "AX", "DX", "CX", "SI", "DI"))
    xmm = iter(("X1", "X0", "X2", "X3", "X4"))
    regs = {}
    for ops, pattern in seq.steps:
        args = []
        for spec in pattern.split():
            if ":" not in spec:
                args.append("$-4095" if spec == "errno" else "$" + spec)
                continue
            name, kind = spec.split(":")
            if name not in regs:
                regs[name] = {"mem": "(SI)" if name == "left" else "(DI)", "label": "test_target"}.get(kind)
                if kind == "g":
                    regs[name] = next(gprs)
                if kind == "x":
                    regs[name] = next(xmm)
            args.append(regs[name])
        inputs.append({"op": ops.split("|")[0], "args": args})
    return inputs


def all_sequences():
    from plan9_atoms_sequences import SEQUENCES

    seqs = list(SEQUENCES)
    for prefix in ("REP", "REPN"):
        for op in catalogue()[2]:
            if item := repeat_form([{"op": prefix}, {"op": op}]):
                seqs.append(item)
    return seqs


def require_evidence_rejection(case, proof, emit, *inputs):
    key = case["withhold"]
    incomplete = {k: v for k, v in proof.items() if k != key}
    try:
        emit(*inputs, incomplete)
    except ValueError as exc:
        if "missing source evidence for " + key != str(exc):
            raise ValueError("wrong rejection for " + case["id"] + ": " + str(exc)) from exc
    else:
        raise ValueError("absent evidence accepted: " + case["id"])


def check_cases(go=None):
    """Run on the project toolchain; source-form checks, binding checks and optional real assembly."""
    import os
    import subprocess
    import tempfile

    table = catalogue()[3]
    bindings = case_bindings()
    hosts = ['#include "textflag.h"']
    for index, (ident, form) in enumerate(table.items()):
        cases = instruction_cases(form, sample_args(form), requirements(form))
        pos = cases["positive"]
        args = pos["args"]
        if ident not in {r["rule_id"] for r in match_instruction(form.op, args)}:
            raise ValueError("positive source form rejected: " + pos["id"])
        for case in cases["source_negatives"]:
            if ident in {r["rule_id"] for r in match_instruction(case["op"], case["args"])}:
                raise ValueError("near miss accepted: " + case["id"])
        if ident in {r["rule_id"] for r in match_instruction(form.op, [*args, "(SB)"])}:
            raise ValueError("invalid arity accepted: " + ident)
        proof = {key: "generated rule acceptance fixture" for key in pos["evidence_keys"]}
        require_evidence_rejection(
            cases["evidence_negative"],
            proof,
            emit_atom,
            ident,
            form.op,
            args,
            bindings,
        )
        local = bindings
        if form.op in ("VZEROUPPER", "VZEROALL"):
            local = dict(bindings)
            for i in range(16):
                local["X" + str(i)] = "V" + str(i)
                local["Y" + str(i) + ".high"] = "V" + str(16 + i)
        asm = emit_atom(ident, form.op, args, local, proof)
        if not asm or any("{{" in line or "// SVE:" in line for line in asm):
            raise ValueError("incomplete rendering: " + ident)
        hosts.extend([f"TEXT ·atom{index}(SB), NOSPLIT, $16-0", *asm, "test_target:", "RET"])
    seqs = all_sequences()
    for i, seq in enumerate(seqs):
        src = sample_sequence(seq)
        record = sequence_record(seq)
        cases = sequence_cases(seq, src, record["requires"])
        proof = {key: "generated multi-instruction CFG fixture" for key in cases["positive"]["evidence_keys"]}
        for case in cases["source_negatives"]:
            if seq.id in {r["rule_id"] for r in match_sequence(case["source"])}:
                raise ValueError("near miss accepted: " + case["id"])
        require_evidence_rejection(cases["evidence_negative"], proof, emit_sequence, seq.id, src, bindings)
        asm = emit_sequence(seq.id, src, bindings, proof)
        if any(r["rule_id"] == seq.id for r in match_sequence([*src, {"op": "NOP", "args": []}])):
            raise ValueError("sequence footprint not enforced for " + seq.id)
        hosts.extend([f"TEXT ·sequence{i}(SB), NOSPLIT, $16-0", *asm, "test_target:", "RET"])
    for case in json.loads((ASSETS / "rules" / "atoms-cases.json").read_text())["cases"]:
        hits = {r["rule_id"] for r in match_instruction(case["op"], case["args"])}
        for forbidden in case.get("reject", []):
            if forbidden in hits:
                raise ValueError("semantic near miss: " + forbidden)
        if ident := case.get("select"):
            form = table[ident]
            proof = {key: "named regression fixture" for key in requirements(form)}
            assembly = emit_atom(ident, case["op"], case["args"], bindings, proof)
            if assembly != case["expected"]:
                raise ValueError("wrong output for " + ident + " " + str(assembly))
    if go:
        with tempfile.TemporaryDirectory(prefix="plan9-atom-cases-") as name:
            directory = Path(name)
            source = directory / "atoms_arm64.s"
            source.write_text("\n".join(hosts) + "\n")
            env = {**os.environ, "GOOS": "linux", "GOARCH": "arm64"}
            goroot = subprocess.check_output([go, "env", "GOROOT"], env=env, text=True).strip()
            cmd = [
                go,
                "tool",
                "asm",
                "-I",
                str(Path(goroot) / "pkg/include"),
                "-o",
                str(directory / "atoms.o"),
                str(source),
            ]
            subprocess.run(cmd, env=env, check=True)
    return {
        "forms_checked": len(table),
        "sequences_checked": len(seqs),
        "target_assembly": "passed" if go else "not-run",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    cov = actions.add_parser("coverage")
    cov.add_argument("--id")
    cov.add_argument(
        "--strict", action="store_true", help="Exit unsuccessfully while any D/E row has no executable form"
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
    check = actions.add_parser("check-cases")
    check.add_argument("--go", help="Also assemble every actual generated positive form with this Go")
    args = parser.parse_args()
    try:
        if args.action == "coverage":
            result = coverage()
            if args.id:
                result = [r for r in result if r["id"] == args.id]
        elif args.action == "explain":
            result = explain(args.opcode, args.arg)
        elif args.action == "match":
            result = match_instruction(args.opcode, args.arg)
        elif args.action == "check-cases":
            result = check_cases(args.go)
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
