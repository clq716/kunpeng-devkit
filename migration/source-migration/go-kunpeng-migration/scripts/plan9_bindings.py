"""Bind indexed operands and protect the host registers used after a block."""

import re

import plan9_emit as backend


def fail(message):
    raise backend.Plan9Error(message, "invalid_block_contract")


def register_name(value):
    """Account for W/X and F/V/Z aliases in declared live-register checks."""
    if not isinstance(value, str):
        fail("Register names must be strings")
    match = re.fullmatch(r"([RWXFVZP])(\d+)", value.upper())
    if not match:
        fail("Invalid live register: " + value)
    family, number = match.groups()
    limit = 15 if family == "P" else 30 if family in "RWX" else 31
    if int(number) > limit:
        fail("Invalid live register: " + value)
    return ("R" if family in "RWX" else "V" if family in "FVZ" else "P") + str(int(number))


def bind_value(name, spec, value):
    kind = spec["type"]
    if kind in ("uint", "offset"):
        minimum = spec.get("min", 0 if kind == "uint" else -(1 << 31))
        maximum = spec.get("max", (1 << 31) - 1)
        if type(value) is not int or not minimum <= value <= maximum:
            fail(f"{name} must be an integer in [{minimum}, {maximum}]")
        return str(value)
    if not isinstance(value, str):
        fail(name + " must be a string")
    if kind == "label":
        if not backend.IDENTIFIER.fullmatch(value):
            fail("Invalid label " + name)
        return value
    pattern = {"gpr": r"R(\d+)", "vector": r"V(\d+)", "predicate": r"P(\d+)"}[kind]
    match = re.fullmatch(pattern, value)
    limit = {"gpr": 26, "vector": 31, "predicate": 7}[kind]
    if not match or int(match[1]) > limit or (kind == "gpr" and int(match[1]) == 18):
        fail("Invalid or reserved register for " + name)
    if str(int(match[1])) != match[1]:
        fail("Register numbers must use canonical spelling")
    return value


def check_host_label(asm, slot, label, *, separate_exit=False):
    """Locate a continuation in the original host TEXT, outside generated slots."""
    sections = re.split(r"(?m)^\s*TEXT\s+", asm)
    marker = re.compile(r"(?m)^[ \t]*// BLOCK: " + re.escape(slot) + r"[ \t]*$")
    hosts = [section for section in sections[1:] if marker.search(section)]
    if len(hosts) != 1:
        raise ValueError("Expected one host TEXT containing slot " + slot)
    (host,) = hosts
    target = re.compile(r"(?m)^[ \t]*" + re.escape(label) + r"[ \t]*:[ \t]*(?://[^\n]*)?$")
    labels = list(target.finditer(host))
    if len(labels) != 1:
        raise ValueError("Expected one retained host label in the same TEXT: " + label)
    if separate_exit:
        start, end = marker.search(host), labels[0]
        between = host[min(start.end(), end.end()) : max(start.start(), end.start())]
        lines = [line.partition("//")[0].strip() for line in between.splitlines()]
        if not any(line and not line.endswith(":") for line in lines):
            raise ValueError(
                "The width fallback must have its own continuation, distinct from the slot and its normal exit"
            )


def expand_block(root, entry, instance):
    bindings = instance.get("bindings")
    if not isinstance(bindings, dict) or set(bindings) != set(entry["parameters"]):
        fail("Bindings must match parameters of " + entry["id"])
    values = {name: bind_value(name, spec, bindings[name]) for name, spec in entry["parameters"].items()}
    for group in entry.get("distinct", []):
        registers = [register_name(values[name]) for name in group]
        if len(set(registers)) != len(registers):
            fail("Conflicting bindings in " + entry["id"] + ": " + ", ".join(group))
    checked = instance.get("conditions_checked")
    if not isinstance(checked, dict) or set(checked) != set(entry["conditions"]):
        fail("Provide conditions_checked evidence for every condition of " + entry["id"])
    if any(not isinstance(value, str) or not value.strip() for value in checked.values()):
        fail("Condition evidence must be nonempty text")
    live = instance.get("live_registers")
    if not isinstance(live, list) or type(instance.get("live_flags")) is not bool:
        fail("Declare live_registers and live_flags for each block")
    writes = {
        register_name(values[name])
        for name in entry["outputs"] + entry["clobbers"]
        if entry["parameters"][name]["type"] in ("gpr", "vector", "predicate")
    }
    conflict = writes.intersection(register_name(value) for value in live)
    if conflict:
        fail("Block overwrites protected live registers: " + ", ".join(sorted(conflict)))
    if instance["live_flags"] and entry["flags"] != "preserve":
        fail("Block overwrites live condition flags: " + entry["id"])
    for name, spec in entry["parameters"].items():
        value = values[name]
        if spec["type"] == "gpr":
            values[name + "_x"] = "x" + value[1:]
            values[name + "_w"] = "w" + value[1:]
        elif spec["type"] == "vector":
            values[name + "_z"] = "z" + value[1:]
            values[name + "_d"] = "d" + value[1:]
            values[name + "_s"] = "s" + value[1:]
            values[name + "_f"] = "F" + value[1:]
        elif spec["type"] == "predicate":
            values[name + "_p"] = value.lower()
    source = backend.asset_path(root, entry["file"]).read_text(encoding="utf-8")
    if "{{ORDERED_WRITER}}" in source:
        # Mixed encoders share the standalone append primitive and its physical
        # register roles. Its branch labels must be local to the nested invocation.
        writer = backend.asset_path(root, "bitstream-append-lsb-scalar.s.tmpl").read_text(encoding="utf-8")
        writer = writer.replace("{{label}}_", "{{label}}_append_")
        source = source.replace("{{ORDERED_WRITER}}", writer.rstrip())
    expanded = backend.PLACEHOLDER.sub(lambda match: values[match[1]], source)
    return expanded, {
        "id": instance["id"],
        "template_id": entry["id"],
        "corpus_ids": entry["corpus_ids"],
        "bindings": bindings,
        "conditions_checked": checked,
        "live_registers": live,
        "live_flags": instance["live_flags"],
        "source": instance.get("source"),
        "template_sha256": backend.digest(backend.json_bytes(entry) + source.encode("utf-8")),
        "rendered_sha256": backend.digest(expanded),
        "validation": entry["validation"],
    }
