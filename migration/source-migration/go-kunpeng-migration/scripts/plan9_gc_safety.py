"""Identify assembly stores to pointer words of typed Go state arguments."""

from collections import defaultdict

from plan9_flow import ValueFlow

MOVE = {"amd64": "MOVQ", "arm64": "MOVD"}
ADD_IMMEDIATE = {"amd64": {"ADDQ", "SUBQ"}, "arm64": {"ADD", "SUB"}}
ADDRESS = {"amd64": "LEAQ"}


def offset(address):
    return address.get("offset", address.get("symbol", {}).get("offset", 0))


def simple_address(address):
    return address.get("kind") == "memory" and not (address.get("index") or address.get("shift"))


def parameter_slots(host):
    slots = defaultdict(list)
    for slot in host.get("gc_pointer_slots", []):
        slots[slot["param"], slot["param_fp_offset"]].append(slot)
    return slots


def argument_load(ins, register, move, slots):
    if ins["op"] != move or len(ins["operands"]) != 2:
        return
    source, destination = ins["operands"]
    pseudo = source.get("symbol", {})
    if destination.get("register") == register and simple_address(source) and pseudo.get("pseudo") == "FP":
        key = pseudo.get("name"), offset(source)
        if key in slots:
            return key


def origins(ins, register, arch, code, flow, slots, seeds, seen):
    site = ins["id"], register
    if site in seen:
        return
    seen = seen | {site}
    for ident in flow.defs(ins["id"], register):
        parent = code.get(ident)
        if not parent:
            continue
        if parent["gaps"]:
            # Unknown effects conservatively kill reaching definitions in the CPG.
            # A previously loaded state register can still denote that argument.
            for key in seeds.get(register, ()):
                yield key, 0, "possible"
            continue
        if key := argument_load(parent, register, MOVE[arch], slots):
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
        elif op == ADDRESS.get(arch) and len(args) == 2 and simple_address(first) and not first.get("symbol"):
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
    """Attach exact typed fields and conservative provenance to risky writes."""
    hosts = defaultdict(list)
    for host in graph.get("go_hosts", []):
        if slots := parameter_slots(host):
            for target in host.get("assembly", []):
                hosts[target].append((host["id"], slots))
    if not hosts:
        return
    flow = flow if flow is not None else ValueFlow(graph)
    for function in graph["functions"]:
        arch = function["goarch"]
        if arch not in MOVE or function["id"] not in hosts:
            continue
        code = {
            ins["id"]: ins
            for block in function["blocks"]
            if block.get("reachable")
            for ins in block["instructions"]
        }
        for host_id, slots in hosts[function["id"]]:
            seeds = defaultdict(set)
            for ins in code.values():
                args = ins["operands"]
                dest = args[-1].get("register") if args else None
                if dest and (key := argument_load(ins, dest, MOVE[arch], slots)):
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
