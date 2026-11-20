"""Observe active lanes at a linked candidate data instruction during its real entry test."""

import hashlib
import json
import os
from pathlib import Path
import re


def reduction_operand(asm):
    """Decode integer horizontal reductions with distinct input and scalar-result registers."""
    match = re.fullmatch(r"([su](?:max|min)v) ([bhsd])(\d+),\s*(p\d+),\s*z(\d+)\.\2", asm.lower().strip())
    if not match or match[3] == match[5]:
        return None
    return {"predicate": match[4], "lane_bytes": {"b": 1, "h": 2, "s": 4, "d": 8}[match[2]],
            "reduction": {"operation": match[1], "source": "z" + match[5], "result": "z" + match[3]}}


def predicate_operand(asm):
    # Predicated data transfer/compute, excluding predicate setup, counts and hints.
    op, _, operands = asm.lower().strip().partition(" ")
    if op.startswith("prf") or not re.search(r"\bz\d+\b", operands):
        return None
    element = re.search(r"\bz\d+\.([bhsd])\b", operands)
    if not element:
        return None
    pred = re.search(r"\bp(\d+)/(?:m|z)\b", operands)
    if not pred and op.startswith(("st", "ld")):
        pred = re.search(r",\s*p(\d+)\s*,", operands)
    if not pred:
        return None
    return "p" + pred[1], {"b": 1, "h": 2, "s": 4, "d": 8}[element[1]]


def full_vector_operand(asm):
    """For unpredicated operations, sample an actual stored value or computed result."""
    op, _, operands = asm.lower().strip().partition(" ")
    transfer = re.fullmatch(r"(z\d+)\s*,\s*\[[^\]]+\]", operands)
    if op in ("ldr", "str") and transfer:
        return {"register": transfer[1], "after": op == "ldr"}
    # These operations consume vector data. Constant/immediate setup and predicate
    # bookkeeping need a separate actual data instruction. Reject zeroing idioms too.
    data_ops = {"add", "sub", "mul", "and", "orr", "eor", "bic", "fadd", "fsub", "fmul",
                "zip1", "zip2", "uzp1", "uzp2", "trn1", "trn2", "tbl", "ext", "rev"}
    if op not in data_ops or re.search(r"\bp\d+", operands):
        return None
    registers = re.findall(r"\b(z\d+)\b", operands)
    if len(registers) < 2 or not operands.startswith(registers[0] + "."):
        return None
    if op in {"eor", "sub", "fsub", "bic"} and len(registers) > 2 and registers[1] == registers[2]:
        return None
    return {"register": registers[0], "after": True}


def active_lanes(raw, width):
    return sum(bool(raw[n // 8] & (1 << (n % 8))) for n in range(0, 8 * len(raw), width))


def linked_sites(mapping, disassembly, target, symbol, *, paired=False):
    """Intersect GNU instruction decoding with the locked Go assembler's source line table."""
    locations = {}
    base = None
    actual = None
    match_symbol = re.compile(re.escape(symbol) + r"(?:\.abi\d+)?$")
    for line in mapping.splitlines():
        if line.startswith("TEXT "):
            header = re.fullmatch(r"TEXT (\S+)\(SB\) (.+)", line)
            actual = header[1] if (header and match_symbol.fullmatch(header[1])
                                    and Path(header[2]).name == Path(target["file"]).name) else None
            base = None
            continue
        row = re.match(r"\s*(\S+):(\d+)\s+(0x[0-9a-fA-F]+)\s+([0-9a-fA-F]{8})\b", line)
        if actual and row:
            addr = int(row[3], 16)
            if base is None:
                base = addr
            if (Path(row[1]).name == Path(target["file"]).name
                    and target["first_line"] <= int(row[2]) <= target["last_line"]):
                locations[addr] = (actual, addr - base, row[4].lower())
    sites = []
    for line in disassembly.splitlines():
        row = re.match(r"\s*([0-9a-f]+):\s*([0-9a-f]{8})\s+(.*)", line)
        if not row or int(row[1], 16) not in locations:
            continue
        name, offset, word = locations[int(row[1], 16)]
        asm = " ".join(row[3].split())
        parsed = predicate_operand(asm)
        data = ({"predicate": parsed[0], "lane_bytes": parsed[1]} if parsed else
                full_vector_operand(asm) if paired else None)
        data = data or reduction_operand(asm)
        if word == row[2] and data:
            sites.append(dict(symbol=name, address=int(row[1], 16), offset=offset, word=word, asm=asm, **data))
    if not sites:
        raise ValueError("No eligible linked SVE data instruction in " + symbol +
                         ". For an unpredicated kernel freeze a second distinct activity_input.")
    return sites


def frame_name(name):
    value = re.sub(r"\.abi(?:internal|\d+)$", "", name or "", flags=re.I)
    return re.sub(r"\.\(\*?([^().]+)\)\.", r".\1.", value)


def register_bytes(gdb, name):
    value = gdb.parse_and_eval("$" + name)
    # Predicate registers are byte arrays; GDB exposes Z registers as vector views.
    # Using the register's own byte view works for both stripped C and Go DWARF.
    raw = value if value.type.code == gdb.TYPE_CODE_ARRAY else value["b"]["u"]
    return bytes(int(raw[n]) for n in range(value.type.sizeof))


ACTIVITY_MARKER = "PLAN9_SVE_ACTIVITY "


def gdb_main(gdb):
    from plan9_vector_use import named_test
    request = json.loads(Path(os.environ.pop("PLAN9_ACTIVITY_REQUEST")).read_text())
    gdb.execute("unset environment PLAN9_ACTIVITY_REQUEST")
    if hashlib.sha256(Path(os.environ["PLAN9_ENTRY_INPUT"]).read_bytes()).hexdigest() != request["input_sha256"]:
        raise ValueError("The observed workload differs from the frozen input")
    gdb.execute("set pagination off")
    gdb.execute("set confirm off")
    gdb.execute("handle SIGURG nostop noprint pass")
    gdb.execute("starti", to_string=True)
    exe = Path(f"/proc/{gdb.selected_inferior().pid}/exe")
    if hashlib.sha256(exe.read_bytes()).hexdigest() != request["binary_sha256"]:
        raise ValueError("Debugger opened a different ARM64 executable")
    targets, observations, points = {}, {}, {}
    for target, sites in request["sites"].items():
        for site in sites:
            name = site["symbol"]
            if "'" in name or "\n" in name:
                raise ValueError("Invalid linked symbol")
            base = int(gdb.parse_and_eval("&'" + name + "'"))
            pc = base + site["offset"]
            current = bytes(gdb.selected_inferior().read_memory(pc, 4))
            if current[::-1].hex() != site["word"]:
                raise ValueError("The loaded instruction differs from the sampled binary")
            targets.setdefault(pc, []).append((target, site))
            if pc not in points:
                points[pc] = gdb.Breakpoint("*" + hex(pc), internal=True)
    while points:
        gdb.execute("continue", to_string=True)
        if not gdb.selected_thread():
            break
        pc = int(gdb.parse_and_eval("$pc"))
        if pc not in points:
            raise ValueError("Unexpected stop before observing candidate data")
        pending = []
        frames = []
        frame = gdb.newest_frame()
        while frame and len(frames) < 128:
            frames.append(frame_name(frame.name()))
            frame = frame.older()
        if request["entry"] not in frames or not named_test(gdb, request["test"]):
            continue
        for target, site in targets[pc]:
            if target in observations:
                continue
            if "predicate" in site:
                raw = register_bytes(gdb, site["predicate"])
                if raw and active_lanes(raw, site["lane_bytes"]):
                    pending.append((target, dict(site=site, predicate_hex=raw.hex(), vl_bytes=8 * len(raw), stack=frames)))
            else:
                event = dict(site=site, stack=frames, vl_bytes=int(gdb.parse_and_eval("$vg")) * 8)
                if not site["after"]:
                    event["data_sha256"] = hashlib.sha256(register_bytes(gdb, site["register"])).hexdigest()
                pending.append((target, event))
        if not pending:
            continue
        if not request["positive"]:
            raise ValueError("The original mode executed the candidate SVE data operation")
        thread = gdb.selected_thread().ptid
        gdb.execute("set scheduler-locking step")
        for near in (pc, pc + 4):
            if near in points:
                points[near].enabled = False
        gdb.execute("stepi", to_string=True)
        if gdb.selected_thread().ptid != thread or int(gdb.parse_and_eval("$pc")) != pc + 4:
            raise ValueError("The observed SVE data instruction did not complete")
        for target, event in pending:
            if event["site"].get("after"):
                raw = register_bytes(gdb, event["site"]["register"])
                if len(raw) != event["vl_bytes"]:
                    raise ValueError("Unexpected vector register width")
                event["data_sha256"] = hashlib.sha256(raw).hexdigest()
            observations[target] = event
        for address in list(points):
            if all(target in observations for target, _ in targets[address]):
                points.pop(address).delete()
            else:
                points[address].enabled = True
        gdb.execute("set scheduler-locking off")
    if request["positive"] and observations.keys() == request["sites"].keys():
        # The ungdb'd differential already ran to completion on this ELF. End this sample
        # immediately rather than tracing a second complete business workload.
        gdb.execute("kill", to_string=True)
    elif int(gdb.parse_and_eval("$_exitcode")) != 0:
        raise ValueError("The observed differential failed")
    if request["positive"] and not request.get("allow_partial") and set(observations) != set(request["sites"]):
        raise ValueError("The real entry did not execute all required SVE regions with nonzero active lanes")
    raw = json.dumps(observations).encode()
    Path(request["output"]).write_bytes(raw)
    context = {key:request[key] for key in ("binary_sha256", "input_sha256", "entry", "test", "mode")}
    print(ACTIVITY_MARKER + json.dumps(dict(context, trace_sha256=hashlib.sha256(raw).hexdigest())), flush=True)


def measure(ws, output, binary, checkout, go, env, args, spec, mode, targets):
    import shutil
    import subprocess
    from plan9_entry_bench import selection_pattern
    from plan9_resources import asm_symbol_name
    from plan9_workspace import read_json, ref, sha256_file, verify_ref, write_json

    bindings, sites = {}, {}
    for region, target in targets.items():
        directory = checkout / Path(target["file"]).parent
        package = subprocess.check_output([go, "list", *args, "-f", "{{.ImportPath}}", "."],
                                          cwd=directory, env=env, text=True, timeout=60).strip()
        symbol = package + "." + asm_symbol_name(target["symbol"])
        selection = "^" + re.escape(symbol) + r"(\.abi[0-9]+)?$"
        mapping = subprocess.check_output([go, "tool", "objdump", "-s", selection, binary],
                                          cwd=directory, env=env, text=True, timeout=60)
        dumps = []
        for name in re.findall(r"^TEXT (\S+)\(SB\) ", mapping, re.M):
            dumps.append(subprocess.check_output(["objdump", "-d", "--disassemble=" + name, binary],
                                                 env=env, text=True, timeout=60))
        disassembly = "\n".join(dumps)
        sites[region] = linked_sites(mapping, disassembly, target, symbol, paired=bool(spec.get("activity_input")))
        from plan9_vector_use import has_escape
        if mode != "original" and not has_escape(disassembly):
            report = output / (mode + "-rejected-" + str(len(bindings)) + ".json")
            write_json(report, dict(binary_sha256=sha256_file(binary), region=region, target=target,
                                    symbol=symbol, mapping=mapping, disassembly=disassembly))
            raise ValueError("The linked SVE computation has no data exit to a store, return or control decision: "
                             + symbol + ". See " + str(report))
        bindings[region] = dict(target=target, symbol=symbol, mapping=mapping, disassembly=disassembly)
    entry = spec["entry"]
    directory = checkout / spec["package"]
    if spec.get("archive"):
        archive = read_json(verify_ref(ws, spec["archive"]))
        first = read_json(verify_ref(ws, archive["resources"]["plan"]))["first_entry"]
        entry, directory = first["symbol"], checkout / Path(first["file"]).parent
    entry_package, package_name = subprocess.check_output([go, "list", *args, "-f", "{{.ImportPath}} {{.Name}}", "."],
                                                          cwd=directory, env=env, text=True, timeout=60).split()
    public = frame_name(entry_package + "." + entry.removeprefix(entry_package + ".").removeprefix(package_name + "."))
    from plan9_gdb_edges import terminate_debug_session
    debugger = shutil.which("gdb")
    if not debugger:
        raise ValueError("Native SVE observation requires GDB with AArch64 SVE register support")
    call = [debugger, "-nx", "-nh", "--batch", "-q", "-iex", "set auto-load off", "-ex",
            "source " + str(Path(__file__).resolve()), "--args", binary, "-test.v", "-test.count=1",
            "-test.run=" + selection_pattern(spec["test"])]

    def sample(prefix, points, fixture, *, allow_partial=False):
        path = output / (prefix + "-sve.json")
        req = output / (prefix + "-sve-request.json")
        log = output / (prefix + "-sve.log")
        write_json(req, dict(sites=points, entry=public, positive=mode != "original", allow_partial=allow_partial,
                             input_sha256=fixture["sha256"], binary_sha256=sha256_file(binary),
                             mode=mode, test=spec["test"], output=str(path)))
        environment = {**env, "PLAN9_ACTIVITY_REQUEST": str(req), "PLAN9_ENTRY_INPUT": str(verify_ref(ws, fixture))}
        with log.open("wb") as stream:
            proc = subprocess.Popen(call, cwd=checkout / spec["package"], env=environment, stdout=stream,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = proc.wait(timeout=120)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                terminate_debug_session(proc)
                raise ValueError("Interrupted SVE observation; see " + str(log))
        if code or not path.is_file():
            raise ValueError("Native SVE observation failed; inspect " + str(log))
        return {"log": ref(ws, log), "trace": ref(ws, path)}

    secondary = spec.get("activity_input")
    if secondary and secondary["sha256"] == spec["input"]["sha256"]:
        raise ValueError("A separate vector witness needs a different frozen input")
    proof = sample(mode, sites, spec["input"], allow_partial=bool(secondary and mode != "original"))
    events = read_json(verify_ref(ws, proof["trace"]))
    unpredicated = {key: [event["site"]] for key, event in events.items() if "register" in event["site"]}
    if unpredicated:
        proof["paired"] = sample(mode + "-paired", unpredicated, spec["activity_input"])
        proof["paired"]["input"] = spec["activity_input"]
    missing = {key: value for key, value in sites.items() if key not in events}
    additional = {}
    if missing and mode != "original":
        proof["additional"] = sample(mode + "-activity", missing, secondary)
        proof["additional"]["input"] = secondary
        additional = read_json(verify_ref(ws, proof["additional"]["trace"]))
        if any("register" in event["site"] for event in additional.values()):
            raise ValueError("An unpredicated region needs actual data on both frozen inputs")
    if mode != "original":
        from plan9_vector_use import find_effect
        proof["effects"] = {}
        for index, (region, event) in enumerate((events | additional).items()):
            candidates = ([spec["input"]] if region in events else []) + ([secondary] if secondary else [])
            for number, fixture in enumerate(candidates):
                prefix = f"{mode}-effect-{index}-input{number}"
                try:
                    result = find_effect(ws, output, go, {**env, "PLAN9_ENTRY_INPUT": str(verify_ref(ws, fixture))},
                                         checkout / spec["package"], binary, public, spec["test"], sites[region],
                                         event["site"], prefix, region)
                    result["input"] = fixture
                    proof["effects"][region] = result
                    break
                except ValueError as error:
                    if number == len(candidates)-1:
                        raise
                    # Retain the original attempts verbatim; the separate witness cannot certify this input.
                    failure = output / (prefix + "-failure.json")
                    write_json(failure, dict(input=fixture, region=region, error=str(error),
                                             evidence=[ref(ws, item) for item in sorted(output.glob(prefix+"-*"))]))
                    proof.setdefault("primary_effect_unproven", {})[region] = ref(ws, failure)
    proof.update(bindings=bindings, binary_sha256=sha256_file(binary), input_sha256=spec["input"]["sha256"],
                 test=spec["test"], entry=public)
    return proof


def verify(ws, proof, binary, spec, mode, targets, *, vl=None):
    from plan9_workspace import read_json, verify_ref

    if (proof["binary_sha256"] != binary["sha256"] or proof["input_sha256"] != spec["input"]["sha256"]
            or proof["test"] != spec["test"] or set(proof["bindings"]) != set(targets)):
        raise ValueError("SVE observation identifies a different candidate, test or workload")
    log = verify_ref(ws, proof["log"]).read_text()
    if mode == "original" and not re.search(r"(?m)^[ \t]*--- PASS: " + re.escape(spec["test"]) + r"(?: |$)", log):
        raise ValueError("The observed production-entry test did not pass")
    def activity(reference, fixture):
        raw = verify_ref(ws, reference["trace"]).read_bytes()
        expected = dict(binary_sha256=binary["sha256"], input_sha256=fixture["sha256"], entry=proof["entry"],
                        test=spec["test"],mode=mode,trace_sha256=hashlib.sha256(raw).hexdigest())
        output = verify_ref(ws, reference["log"]).read_text()
        rows = [json.loads(line[len(ACTIVITY_MARKER):]) for line in output.splitlines() if line.startswith(ACTIVITY_MARKER)]
        if rows != [expected]:
            raise ValueError("Native activity evidence disagrees with the binary, workload or selected entry")
        return json.loads(raw)
    verify_ref(ws, spec["input"])
    events = activity(proof, spec["input"])
    missing = set(targets) - set(events)
    if not set(events) <= set(targets) or mode == "original" and events:
        raise ValueError("Unexpected active regions in the primary entry")
    secondary = spec.get("activity_input")
    if missing and mode != "original":
        if not secondary or proof.get("additional", {}).get("input") != secondary:
            raise ValueError("A primary input with no activity requires an independent frozen observation")
        if not re.search(r"(?m)^[ \t]*--- PASS: " + re.escape(spec["test"]) + r"(?: |$)", log):
            raise ValueError("The primary fixture with missing vector activity did not complete normally")
        verify_ref(ws, secondary)
        verify_ref(ws, proof["additional"]["log"])
        other = activity(proof["additional"], secondary)
        if set(other) != missing or any("register" in event["site"] for event in other.values()):
            raise ValueError("Incomplete independent activity witness")
        events = events | other
    elif "additional" in proof:
        raise ValueError("Unexpected supplemental vector activity")
    from plan9_vector_use import has_escape, verify_effect
    if set(proof.get("effects", {})) != set(events):
        raise ValueError("Missing evidence that the observed vector data affected the public result")
    for key, event in events.items():
        if not has_escape(proof["bindings"][key]["disassembly"]):
            raise ValueError("Observed SVE data never contributes to a candidate output")

    paired = {}
    unpredicated = {key for key, event in events.items() if "register" in event["site"]}
    if unpredicated:
        second = proof["paired"]
        if second["input"] != spec.get("activity_input") or second["input"]["sha256"] == spec["input"]["sha256"]:
            raise ValueError("Unpredicated work requires a distinct frozen input")
        verify_ref(ws, second["input"])
        verify_ref(ws, second["log"])
        paired = activity(second, second["input"])
        if set(paired) != unpredicated:
            raise ValueError("Missing paired SVE data observations")
    for key, target in targets.items():
        binding = proof["bindings"][key]
        if binding["target"] != target:
            raise ValueError("Activity belongs to a different generated source range")
        sites = linked_sites(binding["mapping"], binding["disassembly"], target, binding["symbol"], paired=bool(spec.get("activity_input")))
        if key in events:
            event = events[key]
            site = event["site"]
            effect = proof["effects"][key]
            if effect["site"] not in sites or ("register" in effect["site"] and effect["site"] != site):
                raise ValueError("The vector intervention did not address the observed source region")
            from plan9_entry_trace import elf_instruction
            for sampled in (site, effect["site"]):
                _, word = elf_instruction(verify_ref(ws, binary), sampled["address"])
                if word != sampled["word"]:
                    raise ValueError("The sampled instruction differs from the ARM64 executable")
            if effect.get("occurrence") not in (1, 2, 8, 32):
                raise ValueError("Invalid active occurrence for the vector observation")
            fixture = effect.get("input")
            if not fixture or fixture not in (spec["input"], secondary):
                raise ValueError("The causal test did not use a frozen input")
            verify_ref(ws, fixture)
            if key in missing and fixture != secondary:
                raise ValueError("A supplemental run cannot certify primary activity")
            primary_failure = proof.get("primary_effect_unproven", {}).get(key)
            if primary_failure:
                failed = read_json(verify_ref(ws, primary_failure))
                if (fixture == spec["input"] or failed["input"] != spec["input"] or failed["region"] != key
                        or key in missing or not failed["evidence"]):
                    raise ValueError("Misattributed primary causal evidence")
                for reference in failed["evidence"]:
                    verify_ref(ws, reference)
            elif fixture != spec["input"] and key not in missing:
                raise ValueError("Missing primary causal attempt")
            verify_effect(ws, effect, effect["site"], binary["sha256"], fixture["sha256"], spec["test"], proof["entry"],
                          separate_input=(fixture != spec["input"]))
            if (site not in sites or proof["entry"] not in event["stack"] or vl is not None and event["vl_bytes"] != vl
                    or not 16 <= event["vl_bytes"] <= 256 or event["vl_bytes"] % 16):
                raise ValueError("Linked candidate, stack or vector length differs from the processing observation")
            if key in paired:
                other = paired[key]
                if (other["site"] != site or other["vl_bytes"] != event["vl_bytes"]
                        or proof["entry"] not in other["stack"] or other["data_sha256"] == event["data_sha256"]
                        or any(not re.fullmatch(r"[0-9a-f]{64}", row["data_sha256"]) for row in (event, other))):
                    raise ValueError("Unpredicated operation did not process different data from the two entry inputs")
                continue
            pred = bytes.fromhex(event["predicate_hex"])
            if len(pred) * 8 != event["vl_bytes"] or not active_lanes(pred, site["lane_bytes"]):
                raise ValueError("Missing positive lanes at the linked SVE processing instruction")


if __name__ == "__main__":
    import sys
    import gdb
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    gdb_main(gdb)
