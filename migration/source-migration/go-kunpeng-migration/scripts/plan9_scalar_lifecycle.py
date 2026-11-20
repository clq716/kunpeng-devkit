"""Observe a no-argument ABI0 scalar initializer and its later ordinary public consumer."""

import json
import os
import re
import struct
from pathlib import Path

from plan9_entry_trace import elf_instruction, mapping_matches
from plan9_init_edges import checked as go_command
from plan9_init_edges import package
from plan9_workspace import (
    WorkspaceError,
    read_json,
    sha256_file,
    verify_ref,
    write_json,
)

WIDTHS = {
    t: n
    for n, types in (
        (1, ("bool", "uint8", "int8", "byte")),
        (2, ("uint16", "int16")),
        (4, ("uint32", "int32", "rune")),
        (8, ("uint64", "int64", "int", "uint", "uintptr")),
    )
    for t in types
}
RUNS = ("control", "intervention", "repeat")


def binding(task, function, entry, *, regional=False):
    source = next((f for f in task["functions"] if f["id"] == function), {})
    matches = [
        r
        for r in task.get("business_entry_review", [])
        if r.get("next_action") == "plan_initialization_and_public_cache_consumption"
        and r["function_id"] == function
        and (r["consumer"]["file"], r["consumer"]["symbol"]) == (entry["file"], entry["symbol"])
    ]
    if (
        len(matches) != 1
        or regional
        or source.get("sve_regions")
        or source.get("loop_candidates")
        or not task.get("runtime_context")
    ):
        raise WorkspaceError(
            "A scalar initialization witness needs a single frozen startup write and public cache reader, "
            "without vector or loop obligations"
        )
    return matches[0]


def scalar_width(root, target, name, go, env, tags):
    info = package(root, Path(target["file"]).parent, str(go), env, tags)
    if target["file"] not in info.pop("SFiles"):
        raise WorkspaceError("The production Go build did not select this initializer assembly")
    helper = Path(__file__).with_name("plan9-init-edge") / "main.go"
    pkg = {**info, "Producers": [name], "Entries": {}}
    host = {**env, "GO111MODULE": "off", "GOWORK": "off"}
    host.pop("GOARCH", None)
    host.pop("GOOS", None)
    result = json.loads(
        go_command([go, "run", str(helper)], root, host, json.dumps({"Root": str(root), "Packages": [pkg]}))
    )
    symbol = info["Path"] + "." + name
    width = WIDTHS.get(result["Scalars"].get(symbol))
    if not width:
        raise WorkspaceError(
            "Require an unambiguous no-argument integer/boolean ABI0 result in the selected Go declaration"
        )
    return width


def sites(assembly):
    blocks = {}
    for text in re.split(r"(?m)(?=^TEXT )", assembly):
        lines = text.splitlines()
        if not lines:
            continue
        head = re.fullmatch(r"TEXT (\S+)\(SB\) (.+)", lines[0])
        if not head:
            continue
        rows = []
        for line in lines[1:]:
            m = re.match(r"\s*(\S+):(\d+)\s+(0x[0-9a-f]+)\s+([0-9a-f]{8})\b", line)
            if m:
                rows.append(dict(symbol=head[1], file=m[1], line=int(m[2]), pc=int(m[3], 16), word=m[4]))
        blocks[head[1]] = rows
    return blocks


def memory(word):
    w = int(word, 16)
    if w & 0x3F000000 != 0x39000000 or (w >> 22 & 3) not in (0, 1):
        return None
    size = 1 << (w >> 30 & 3)
    return {
        "load": bool(w >> 22 & 1),
        "base": w >> 5 & 31,
        "reg": w & 31,
        "width": size,
        "offset": (w >> 10 & 4095) * size,
    }


def refs(rows, address, width, load):
    found = []
    for a, b, c in zip(rows, rows[1:], rows[2:]):
        x, y = int(a["word"], 16), int(b["word"], 16)
        op = memory(c["word"])
        if (
            not op
            or (op["width"], op["load"]) != (width, load)
            or b["pc"] != a["pc"] + 4
            or c["pc"] != b["pc"] + 4
            or x & 0x9F000000 != 0x90000000
            or y & 0xFF000000 != 0x91000000
            or (y >> 5 & 31) != (x & 31)
            or (y & 31) != op["base"]
        ):
            continue
        displacement = (x >> 5 & 0x7FFFF) << 2 | (x >> 29 & 3)
        if displacement & (1 << 20):
            displacement -= 1 << 21
        final = (
            (a["pc"] & ~4095)
            + (displacement << 12)
            + ((y >> 10 & 4095) << (12 if y >> 22 & 1 else 0))
            + op["offset"]
        )
        if final == address:
            found.append(c)
    return found


def scalar_leaf(producer):
    addresses = {row["pc"] for row in producer}
    for row in producer:
        word = int(row["word"], 16)
        if word & 0x1E000000 == 0x04000000:
            raise WorkspaceError(
                "Use the vector consumption gate for an implementation containing SVE instructions"
            )
        if word & 0xFC000000 == 0x94000000 or word & 0xFE000000 == 0xD6000000 and word != 0xD65F03C0:
            raise WorkspaceError(
                "The scalar initializer proof requires a leaf without other callees or computed branches"
            )
        if word & 0xFC000000 == 0x14000000:
            bits, value = 26, word & 0x3FFFFFF
        elif word & 0xFF000010 == 0x54000000 or word & 0x7E000000 == 0x34000000:
            bits, value = 19, word >> 5 & 0x7FFFF
        elif word & 0x7E000000 == 0x36000000:
            bits, value = 14, word >> 5 & 0x3FFF
        else:
            continue
        signed = value - (1 << bits) if value & (1 << (bits - 1)) else value
        if row["pc"] + signed * 4 not in addresses:
            raise WorkspaceError("Branch escapes the observed scalar initializer")


def request(ws, folder, plan, spec, target, spec_ref, env):
    from plan9_public_dispatch import package_name
    from plan9_resources import asm_symbol_name

    task = read_json(verify_ref(ws, plan["task_plan"]))
    review = binding(task, spec["function_id"], spec["entry"], regional=bool(plan.get("regional_sve")))
    if review != plan.get("initialization"):
        raise WorkspaceError("Resource plan and lifecycle review disagree")
    p, c = review["producer"], review["consumer"]
    tree, go = spec["result_tree"], Path(plan["go"])
    binary = folder / "selected.bin"
    with binary.open("rb") as stream:
        header = stream.read(20)
    if header[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<HH", header, 16) != (2, 183):
        raise WorkspaceError("The minimum lifecycle trace supports a native ARM64 ET_EXEC production ELF")
    name = asm_symbol_name(target["symbol"])
    width = scalar_width(folder / "selected", target, name, go, env, task["build_context"]["tags"])
    full = package_name(ws, tree, target["file"]) + "." + name
    cache = p["package"] + "." + p["cache"]
    public = c["package"] + "." + c["symbol"]
    symbols = (folder / "lifecycle-nm.log").read_text()
    cells = re.findall(r"(?m)^\s*([0-9a-f]+)\s+(\d+)\s+[BD]\s+" + re.escape(cache) + r"$", symbols)
    if len(cells) != 1 or int(cells[0][1]) != width:
        raise WorkspaceError("Require one scalar ELF storage cell of the same width as the assembly return")
    address = int(cells[0][0], 16)
    blocks = sites((folder / "linked.log").read_text())
    target_candidates = [rs for n, rs in blocks.items() if n == full or n == full + ".abi0"]
    if len(target_candidates) != 1 or not target_candidates[0]:
        raise WorkspaceError("The production ELF does not contain the selected initializer assembly")
    producer = target_candidates[0]
    scalar_leaf(producer)
    if Path(producer[0]["file"]).name != Path(target["file"]).name:
        raise WorkspaceError("Initializer PC must identify the selected assembly source")
    return_sites = [
        (a, b)
        for a, b in zip(producer, producer[1:])
        if b["word"] == "d65f03c0"
        and (op := memory(a["word"]))
        and not op["load"]
        and (op["base"], op["offset"], op["width"]) == (31, 8, width)
    ]
    if not return_sites:
        raise WorkspaceError("Require a linked scalar ABI0 store to the return slot immediately before RET")
    init = re.compile(re.escape(p["package"]) + r"\.init(?:\.\d+|\.func\d+)?$")
    stores = [
        site
        for n, body in blocks.items()
        if init.fullmatch(n)
        for site in refs(body, address, width, False)
        if Path(site["file"]).name == Path(p["file"]).name and site["line"] == p["line"]
    ]
    public_bodies = [blocks[n] for n in (public, "main.main") if n in blocks]
    loads = [site for body in public_bodies for site in refs(body, address, width, True)]
    consumer_lines = [
        s
        for body in public_bodies
        for s in body
        if Path(s["file"]).name == Path(c["file"]).name and s["line"] == c["line"]
    ]
    if len(stores) != 1 or len(loads) != 1 or not consumer_lines:
        raise WorkspaceError(
            "Cannot identify a unique real init store, public/client load and public source location"
        )
    uses = [r for r in consumer_lines if r["symbol"] == loads[0]["symbol"] and r["pc"] >= loads[0]["pc"]]
    if not uses:
        raise WorkspaceError("Observe public consumption at or after its load in this production path")

    def site(row):
        offset, word = elf_instruction(binary, row["pc"])
        if word != row["word"]:
            raise WorkspaceError("The decoded lifecycle instruction differs from the production ELF")
        return {**row, "file_offset": offset}

    return {
        "spec_sha256": spec_ref["sha256"],
        "binary_sha256": sha256_file(binary),
        "tree": tree,
        "cell": address,
        "name": cache,
        "width": width,
        "public": public,
        "public_file": c["file"],
        "public_line": c["line"],
        "producer": site(producer[0]),
        "returns": [{"result": site(a), "ret": site(b)} for a, b in return_sites],
        "store": site(stores[0]),
        "load": site(loads[0]),
        "use": site(uses[0]),
    }


def paths():
    return [
        "lifecycle-nm.log",
        "lifecycle-request.json",
        "linked.log",
        *[label + suffix for label in RUNS for suffix in (".log", ".json", ".out")],
    ]


def record(ws, folder, plan, spec, target, spec_ref, env, runtime):
    from plan9_public_dispatch import package_name, run
    from plan9_resources import asm_symbol_name

    go = Path(plan["go"])
    binary = folder / "selected.bin"
    p = plan["initialization"]["producer"]
    c = plan["initialization"]["consumer"]
    target_name = package_name(ws, spec["result_tree"], target["file"]) + "." + asm_symbol_name(target["symbol"])
    pattern = (
        "^("
        + re.escape(target_name)
        + r"(\.abi0)?|"
        + re.escape(p["package"])
        + r"\.init(\.\d+|\.func\d+)?|"
        + re.escape(c["package"] + "." + c["symbol"])
        + r"|main\.main)$"
    )
    run([go, "tool", "objdump", "-s", pattern, binary], folder, env, folder / "linked.log")
    run([go, "tool", "nm", "-size", binary], folder, env, folder / "lifecycle-nm.log")
    req = folder / "lifecycle-request.json"
    write_json(req, request(ws, folder, plan, spec, target, spec_ref, env))
    for label in RUNS:
        tracer = Path(__file__).with_name("plan9_scalar_trace.py")
        run(
            [
                "gdb",
                "-nx",
                "-nh",
                "-batch",
                "-iex",
                "set auto-load off",
                "-ex",
                "set startup-with-shell off",
                "-x",
                tracer,
                "--args",
                binary,
                verify_ref(ws, spec["input"]),
                folder / (label + ".out"),
            ],
            folder,
            {**runtime, **spec["env"], "PLAN9_LIFECYCLE_REQUEST": str(req), "PLAN9_LIFECYCLE_RUN": label},
            folder / (label + ".log"),
        )


def validate(ws, folder, plan, spec, target, spec_ref):
    from plan9_vector_activity import frame_name

    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", ""),
        "GOROOT": str(Path(plan["go"]).parent.parent),
        "GOENV": "off",
        "GOFLAGS": "",
        "GOWORK": "off",
        "GOOS": "linux",
        "GOARCH": "arm64",
        "GOTOOLCHAIN": "local",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        **read_json(verify_ref(ws, plan["task_plan"]))["build_context"]["env"],
    }
    req = request(ws, folder, plan, spec, target, spec_ref, env)
    if req != read_json(folder / "lifecycle-request.json"):
        raise WorkspaceError("The lifecycle trace does not bind this production build")
    controls = []
    for label in RUNS:
        hit = read_json(folder / (label + ".json"))
        marker = "PLAN9_SCALAR_LIFECYCLE " + sha256_file(folder / (label + ".json"))
        if (
            (folder / (label + ".log")).read_text().splitlines().count(marker) != 1
            or hit.get("exit_code") != 0
            or hit.get("run") != label
            or hit.get("request") != sha256_file(folder / "lifecycle-request.json")
        ):
            raise WorkspaceError("Require the recorded natural process completion and native lifecycle evidence")
        events = hit["events"]
        matching = [pair for pair in req["returns"] if pair["result"]["pc"] == events["result"]["pc"]]
        if len(matching) != 1:
            raise WorkspaceError("Trace did not reach a linked scalar return")
        selected = {**req, **matching[0]}
        if list(events) != ["producer", "result", "ret", "store", "load", "use"] or any(
            events[k]["word"] != selected[k]["word"]
            or events[k]["pc"] != selected[k]["pc"]
            or not mapping_matches(events[k]["mapping"], selected[k]["pc"], selected[k]["file_offset"])
            for k in events
        ):
            raise WorkspaceError("All six lifecycle events must execute in their real production ELF")
        if (
            frame_name(events["producer"]["frames"][0]) != frame_name(req["producer"]["symbol"])
            or not any(n in ("runtime.doInit", "runtime.doInit1") for n in events["producer"]["frames"])
            or "main.main" in events["producer"]["frames"]
            or not any(n in ("runtime.doInit", "runtime.doInit1") for n in events["store"]["frames"])
            or "main.main" in events["store"]["frames"]
            or "main.main" not in events["load"]["frames"]
            or req["public"] not in events["use"]["frames"]
            or "main.main" not in events["use"]["frames"]
            or not events["use"]["file"].endswith("/" + req["public_file"])
            and events["use"]["file"] != req["public_file"]
            or events["use"]["line"] != req["public_line"]
        ):
            raise WorkspaceError(
                "Observed initialization, ordinary main and real public source frames must match the route"
            )
        natural = events["result"]["value"]
        exposed = int(natural == 0) if label == "intervention" else natural
        if (
            events["result"]["address"] != events["producer"]["sp"] + 8
            or events["ret"]["natural"] != natural
            or events["ret"]["exposed"] != exposed
            or any(events[k]["address"] != req["cell"] or events[k]["value"] != exposed for k in ("store", "load"))
        ):
            raise WorkspaceError("The actual ABI result must propagate through one cache cell to its consumer")
        output = sha256_file(folder / (label + ".out"))
        if label == "intervention":
            if output == spec["expected"]["sha256"]:
                raise WorkspaceError("Changing the producer result did not change ordinary public output")
        elif output != spec["expected"]["sha256"]:
            raise WorkspaceError("Clean ordinary output differs from the frozen expected result")
        controls.append((natural, events["result"]["pc"]))
    if len(set(controls)) != 1 or sha256_file(folder / "baseline.out") != spec["expected"]["sha256"]:
        raise WorkspaceError("Original and repeated ordinary results must agree before attributing the cache path")
