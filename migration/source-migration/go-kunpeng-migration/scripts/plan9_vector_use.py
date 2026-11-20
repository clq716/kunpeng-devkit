"""Prove a sampled vector value changes bytes visible to the caller of the frozen public entry."""

import hashlib
from functools import lru_cache
import json
import os
from pathlib import Path
import re

MARKER = "PLAN9_VECTOR_EFFECT "
MAX_BYTES = 4 * 1024 * 1024


def edit_operand(site):
    if "reduction" in site:
        return site["reduction"]["source"], False
    asm = site["asm"].lower()
    op, _, operands = asm.partition(" ")
    first = re.match(r"\{?\s*([zp]\d+)\b", operands)
    if not first:
        return None
    return first[1], not op.startswith("st")


def has_escape(disassembly):
    """A kernel containing only vector loads/ALU and no observable vector exit cannot affect its caller."""
    for row in disassembly.splitlines():
        match = re.match(r"\s*[0-9a-f]+:\s+[0-9a-f]{8}\s+([.\w]+)\s*(.*)", row.lower())
        if not match:
            continue
        op, args = match.groups()
        if op in ("bl", "blr", "br") or op.startswith(("st", "str")) and re.search(r"\b[zvpq]\d+\b", args):
            return True
        if op in ("cntp", "ptest", "lastb", "lasta", "clastb", "clasta", "incp", "decp", "fmov", "umov", "smov"):
            return True
        if (
            op.startswith(("cmp", "fcm", "match", "nmatch", "brk", "while"))
            and re.match(r"p\d+", args)
            and re.search(r"\b[zw]\d+", args)
        ):
            return True
        if re.match(r"[xwsdhb]\d+\s*,", args) and re.search(r"\b[zvp]\d+", args):
            return True
    return False


def digest(data):
    return hashlib.sha256(data).hexdigest()


def frame_chain(gdb):
    from plan9_vector_activity import frame_name

    frame = gdb.newest_frame()
    while frame:
        yield frame_name(frame.name()), frame
        frame = frame.older()


def named_test(gdb, expected):
    for name, frame in frame_chain(gdb):
        if name == "testing.tRunner":
            t = frame.read_var("t").dereference()["common"]["name"]
            size = int(t["len"])
            return 0 < size < 65536 and t["str"].string(length=size) == expected
    return False


@lru_cache(maxsize=8)
def parameter_names(binary, symbol):
    """DW_AT_variable_parameter distinguishes Go output slots from input parameters."""
    import shutil
    import subprocess

    reader = shutil.which("readelf")
    if not reader:
        return ()
    output = subprocess.run(
        [reader, "--debug-dump=info", "--wide", "--dwarf-depth=3", binary],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=90,
    )
    if output.returncode:
        return ()
    name = re.search(r"(?m)^.*DW_AT_name\s*:\s*(?:\([^)]*\)\s*)?" + re.escape(symbol) + r"\s*$", output.stdout)
    if not name:
        return ()
    body = re.split(r"(?m)^\s*<[01]><", output.stdout[name.end() :], maxsplit=1)[0]
    inputs = []
    for row in re.split(r"(?m)^\s*<2><", body)[1:]:
        if "(DW_TAG_formal_parameter)" not in row.splitlines()[0]:
            continue
        key = re.search(r"(?m)^.*DW_AT_name\s*:\s*(?:\([^)]*\)\s*)?([^\s]+)\s*$", row)
        role = re.search(r"DW_AT_variable_parameter\s*:\s*(?:\(flag\)\s*)?([01])", row)
        if not key or not role:
            return ()
        inputs.append((key[1], role[1] == "1"))
    return tuple(inputs)


def entry_state(gdb, frame, req, fixture_size):
    """Capture formal caller-owned slices and the public ARM64 ABI0 scalar return slots."""
    formal = frame.function().type.fields()
    match, buffers, results = [], {}, {}
    if len(req["parameters"]) != len(formal):
        return match, buffers, results
    offset = 8
    previous_result = False
    for (name, result), field in zip(req["parameters"], formal):
        typ = field.type.strip_typedefs()
        align = 8 if result and not previous_result else min(8, max(1, typ.alignof))
        offset = (offset + align - 1) // align * align
        position = offset
        offset += typ.sizeof
        previous_result = result
        if result:
            if req["stack_abi"] and typ.code in (gdb.TYPE_CODE_INT, gdb.TYPE_CODE_BOOL, gdb.TYPE_CODE_FLT):
                results["result " + name] = (position, typ.sizeof)
            continue
        try:
            if typ.code != gdb.TYPE_CODE_STRUCT or not {"array", "len", "cap"} <= {f.name for f in typ.fields()}:
                continue
            address = int(frame.read_register("sp")) + position
            value = (
                gdb.Value(address).cast(typ.pointer()).dereference() if req["stack_abi"] else frame.read_var(name)
            )
            data = value["array"]
            element = data.type.target().strip_typedefs()
            if element.code not in (gdb.TYPE_CODE_INT, gdb.TYPE_CODE_BOOL, gdb.TYPE_CODE_FLT):
                continue
            size = int(value["len"]) * element.sizeof
            if size <= 0 or size > MAX_BYTES and size != fixture_size:
                continue
            raw = bytes(gdb.selected_inferior().read_memory(int(data), size))
            if size <= MAX_BYTES:
                buffers[name] = (int(data), size)
            if element.sizeof == 1 and size == fixture_size and digest(raw) == req["input_sha256"]:
                match.append(name)
        except (RuntimeError, ValueError, gdb.error):
            continue
    return match, buffers, results


def sampled_bytes(gdb, locations):
    memory = gdb.selected_inferior()
    return {key: bytes(memory.read_memory(start, size)) for key, (start, size) in locations.items()}


def summaries(values):
    return {key: {"size": len(raw), "sha256": digest(raw)} for key, raw in values.items()}


FORMS = ("flip-first", "zero", "ones")


def intervention(raw, active, width, register, form):
    """Alter only architecturally active elements of the one observed value."""
    if form not in FORMS or width not in (1, 2, 4, 8):
        raise ValueError("Unsupported vector intervention")
    is_predicate = register.startswith("p")
    vl = len(raw) * 8 if is_predicate else len(raw)
    if not 16 <= vl <= 256 or vl % 16 or active is not None and len(active) * 8 != vl:
        raise ValueError("Invalid captured vector or governing predicate length")
    result = bytearray(raw)
    for lane in range(0, vl, width):
        index, bit = divmod(lane, 8)
        mask = 1 << bit
        if active is not None and not active[index] & mask:
            continue
        if is_predicate:
            if form == "flip-first":
                result[index] ^= mask
            elif form == "zero":
                result[index] &= ~mask
            else:
                result[index] |= mask
        elif form == "flip-first":
            result[lane] ^= 1
        else:
            result[lane : lane + width] = bytes([255 if form == "ones" else 0]) * width
        if form == "flip-first":
            break
    return bytes(result)


def reduction_value(raw, active, width, operation):
    """Compute the architectural scalar result from the captured active source lanes."""
    if active is None or len(active) * 8 != len(raw) or width not in (1, 2, 4, 8):
        raise ValueError("Invalid predicated reduction input width")
    signed = operation.startswith("s")
    lanes = [int.from_bytes(raw[i:i+width], "little", signed=signed) for i in range(0, len(raw), width)
             if active[i//8] & (1 << (i%8))]
    if not lanes or operation not in {"umaxv", "smaxv", "uminv", "sminv"}:
        raise ValueError("Expected a decoded integer reduction with active input lanes")
    value = (max if operation.endswith("maxv") else min)(lanes)
    return value.to_bytes(width, "little", signed=signed)


def patch_register(gdb, register, raw, result):
    from plan9_vector_activity import register_bytes

    def write(values):
        for i, (old, new) in enumerate(zip(register_bytes(gdb, register), values)):
            if old != new:
                field = f"${register}[{i}]" if register.startswith("p") else f"${register}.b.u[{i}]"
                gdb.execute(f"set {field} = {new}", to_string=True)
        if register_bytes(gdb, register) != bytes(values):
            raise ValueError("The debugger could not set the active vector data")

    if bytes(result) != raw:
        write(result)
    return write


def gdb_run(gdb):
    from plan9_vector_activity import active_lanes, frame_name, register_bytes

    req = json.loads(Path(os.environ.pop("PLAN9_VECTOR_EFFECT_REQUEST")).read_text())
    for cmd in (
        "unset environment PLAN9_VECTOR_EFFECT_REQUEST",
        "set confirm off",
        "set pagination off",
        "handle SIGURG nostop noprint pass",
    ):
        gdb.execute(cmd)
    gdb.execute("starti", to_string=True)
    inferior = gdb.selected_inferior()
    if digest(Path(f"/proc/{inferior.pid}/exe").read_bytes()) != req["binary_sha256"]:
        raise ValueError("Unexpected executable in vector effect control")
    fixture = Path(os.environ["PLAN9_ENTRY_INPUT"]).read_bytes()
    if digest(fixture) != req["input_sha256"]:
        raise ValueError("The controlled workload differs from its frozen input")
    site = req["site"]
    symbol = site["symbol"]
    public = req["public_linkage"]
    if any("'" in value or "\n" in value for value in (symbol, public)):
        raise ValueError("Invalid ELF symbol for vector effect control")
    addr = lambda name: int(gdb.parse_and_eval("&'" + name + "'"))
    base = addr(public)
    pc = addr(symbol) + site["offset"]
    if bytes(inferior.read_memory(pc, 4))[::-1].hex() != site["word"]:
        raise ValueError("The vector effect control is addressing another instruction")
    bp_entry = gdb.Breakpoint("*" + hex(base), internal=True)
    bp_site = gdb.Breakpoint("*" + hex(pc), internal=True)

    # bytes.Buffer.Write is a concrete io.Writer commit. Bind its real buffer to the externally observed checksum.
    def optional(name):
        try:
            address = addr(name)
            return address, gdb.Breakpoint("*" + hex(address), internal=True)
        except gdb.error:
            return None, None

    sink, sink_bp = optional("bytes.(*Buffer).Write")
    checksum, hash_bp = optional("crypto/sha256.Sum256")
    locations = {}
    before = {}
    call = None
    matched = []
    hit = None
    sinks = {}
    confirmed = {}
    phase = "entry"
    caller_stop = None
    caller_open = True
    sink_return = None
    occurrence = 0

    def abi_arg(n):
        if req["stack_abi"]:
            sp = int(gdb.parse_and_eval("$sp"))
            return int.from_bytes(bytes(inferior.read_memory(sp + 8 + 8 * n, 8)), "little")
        return int(gdb.parse_and_eval("$x" + str(n)))

    def buffer_value(receiver):
        # Use the Go DWARF type: field layout changes fail closed.
        buf = gdb.Value(receiver).cast(gdb.lookup_type("bytes.Buffer").pointer()).dereference()
        data = buf["buf"]
        off = int(buf["off"])
        size = int(data["len"]) - off
        if not 0 <= size <= MAX_BYTES:
            raise ValueError("Oversized public output buffer")
        start = int(data["array"]) + off
        return start, bytes(inferior.read_memory(start, size)) if size else b""

    while gdb.selected_thread():
        gdb.execute("continue", to_string=True)
        if not gdb.selected_thread():
            break
        here = int(gdb.parse_and_eval("$pc"))
        if here == checksum:
            if sinks and phase == "finished" and named_test(gdb, req["test"]):
                ptr, size = abi_arg(0), abi_arg(1)
                for receiver, key in sinks.items():
                    start, raw = buffer_value(receiver)
                    if size and (ptr, size) == (start, len(raw)):
                        commit = hit["after"].get(key)
                        if commit and len(raw) >= commit["size"]:
                            confirmed[key] = dict(
                                size=size, sha256=digest(raw), prefix_sha256=digest(raw[: commit["size"]])
                            )
            continue
        if caller_stop and here == caller_stop[0]:
            if named_test(gdb, req["test"]):
                caller_open = False
                caller_stop[1].delete()
                caller_stop = None
            continue
        if sink_return and here == sink_return[0]:
            _, point, receiver = sink_return
            if named_test(gdb, req["test"]) and call[0] in [name for name, _ in frame_chain(gdb)]:
                point.delete()
                sink_return = None
                key = sinks[receiver]
                hit["before"][key] = summaries({key: before[key]})[key]
                hit["after"][key] = summaries({key: buffer_value(receiver)[1]})[key]
            continue
        if here == sink:
            frames = [name for name, _ in frame_chain(gdb)]
            if (
                call
                and caller_open
                and call[0] in frames
                and named_test(gdb, req["test"])
                and (req["entry"] in frames or phase == "finished")
            ):
                receiver = abi_arg(0)
                if receiver not in sinks:
                    key = "bytes.Buffer.Write[" + str(len(sinks)) + "]"
                    sinks[receiver] = key
                    before[key] = buffer_value(receiver)[1]
                # A buffered public entry may defer its first observable commit until its
                # original caller flushes it. Retain the actual post-write bytes.
                if phase == "finished" and not sink_return:
                    back = int(gdb.newest_frame().older().pc())
                    sink_return = (back, gdb.Breakpoint("*" + hex(back), internal=True), receiver)
            continue
        if here == base:
            if named_test(gdb, req["test"]):
                frame = gdb.newest_frame()
                matched, locations, results = entry_state(gdb, frame, req, len(fixture))
                sinks.clear()
                before.clear()
                caller = frame.older()
                call = (frame_name(caller.name()), int(caller.pc()))
                if caller_stop:
                    caller_stop[1].delete()
                caller_open = True
                if caller.older():
                    back = int(caller.older().pc())
                    caller_stop = (back, gdb.Breakpoint("*" + hex(back), internal=True))
            continue
        if phase == "return" and here == call[1]:
            if frame_name(gdb.newest_frame().name()) != call[0] or not named_test(gdb, req["test"]):
                raise ValueError("The public invocation did not return to its scheduled test caller")
            stop.delete()
            phase = "finished"
            values = sampled_bytes(gdb, locations)
            # The goroutine can grow its stack. Resolve the ABI0 return slots relative
            # to the actual caller stack at the return PC, never a stale callee address.
            sp = int(gdb.newest_frame().read_register("sp"))
            values.update(
                sampled_bytes(gdb, {key: (sp + offset, size) for key, (offset, size) in results.items()})
            )
            values.update({key: buffer_value(receiver)[1] for receiver, key in sinks.items()})
            hit.update(before=summaries(before), at_return=summaries(values), after=summaries(values))
            continue
        if here != pc or phase != "entry":
            raise ValueError("Unexpected debugger stop in vector effect experiment")
        frames = [name for name, _ in frame_chain(gdb)]
        if not call or req["entry"] not in frames or not named_test(gdb, req["test"]):
            continue
        active = register_bytes(gdb, site["predicate"]) if "predicate" in site else None
        if active is not None and not active_lanes(active, site["lane_bytes"]):
            continue
        occurrence += 1
        if occurrence < req["occurrence"]:
            continue
        before.update(sampled_bytes(gdb, locations))
        bp_entry.delete()
        bp_site.delete()
        reg, after = edit_operand(site)
        thread = gdb.selected_thread().ptid
        gdb.execute("set scheduler-locking step")
        if after:
            gdb.execute("stepi", to_string=True)
        raw = register_bytes(gdb, reg)
        changed = raw
        if req["form"] != "control":
            changed = intervention(raw, active, site.get("lane_bytes", 1), reg, req["form"])
            write = patch_register(gdb, reg, raw, changed)
        if not after:
            gdb.execute("stepi", to_string=True)
            if req["form"] != "control":
                write(raw)
        result = None
        if reduction := site.get("reduction"):
            width = site["lane_bytes"]
            result = register_bytes(gdb, reduction["result"])[:width]
            if result != reduction_value(changed, active, width, reduction["operation"]):
                raise ValueError("Actual scalar reduction disagrees with the captured active vector lanes")
        if thread != gdb.selected_thread().ptid or int(gdb.parse_and_eval("$pc")) != pc + 4:
            raise ValueError("Vector effect intervention did not complete the scheduled instruction")
        gdb.execute("set scheduler-locking off")
        stop = gdb.Breakpoint("*" + hex(call[1]), internal=True)
        phase = "return"
        hit = dict(
            stack=frames,
            caller=call[0],
            word=site["word"],
            site_offset=site["offset"],
            occurrence=occurrence,
            register=reg,
            original_register=raw.hex(),
            intervened_register=changed.hex(),
            governing_predicate=active.hex() if active is not None else None,
        )
        if result is not None:
            hit["reduction_result"] = result.hex()
    if hit:
        hit["confirmed_sinks"] = confirmed
    if not hit or phase != "finished" or gdb.selected_thread():
        raise ValueError("No completed public result after the vector operation")
    code = int(gdb.parse_and_eval("$_exitcode"))
    if code not in (0, 1) or req["form"] == "control" and code:
        raise ValueError("The controlled entry did not complete normally")
    data = json.dumps(
        {
            **hit,
            "test": req["test"],
            "form": req["form"],
            "exit_code": code,
            "binary_sha256": req["binary_sha256"],
            "input_sha256": req["input_sha256"],
            "input_arguments": matched,
        },
        sort_keys=True,
    ).encode()
    Path(req["output"]).write_bytes(data)
    print(MARKER + digest(data), flush=True)


def public_arguments(sample):
    # Writer objects first created while the caller flushes or prints diagnostics
    # are discovered after the intervention. Only the chosen output's initial state matters.
    return {name: value for name, value in sample["before"].items() if not name.startswith("bytes.Buffer.")}


def check_pair(control, changed, entry, site, test, binary_sha, occurrence):
    for sample in (control, changed):
        if (
            sample.get("binary_sha256") != binary_sha
            or sample.get("test") != test
            or sample.get("word") != site["word"]
            or sample.get("site_offset") != site["offset"]
            or sample.get("register") != edit_operand(site)[0]
            or sample.get("occurrence") != occurrence
            or not sample.get("stack")
            or sample["stack"][0] != re.sub(r"\.abi(?:internal|[0-9]+)$", "", site["symbol"], flags=re.I)
            or entry not in sample["stack"]
            or "testing.tRunner" not in sample["stack"][sample["stack"].index(entry) + 1 :]
        ):
            raise ValueError("Vector intervention does not match its named entry and linked instruction")
    if (
        control["form"] != "control"
        or control["exit_code"]
        or changed["form"] not in FORMS
        or changed["exit_code"] != 1
        or public_arguments(control) != public_arguments(changed)
        or control.get("input_arguments") != changed.get("input_arguments")
        or control["stack"] != changed["stack"]
        or control["caller"] != changed["caller"]
        or control["original_register"] != control["intervened_register"]
        or control["original_register"] != changed["original_register"]
        or changed["original_register"] == changed["intervened_register"]
    ):
        raise ValueError("Vector effect control and intervention differ before the scheduled instruction")
    raw = bytes.fromhex(control["original_register"])
    active = bytes.fromhex(control["governing_predicate"]) if "predicate" in site else None
    if (
        changed["governing_predicate"] != control["governing_predicate"]
        or intervention(raw, active, site.get("lane_bytes", 1), control["register"], changed["form"]).hex()
        != changed["intervened_register"]
    ):
        raise ValueError("The intervention changed data outside the selected active lanes")
    if reduction := site.get("reduction"):
        for sample in (control, changed):
            result = reduction_value(bytes.fromhex(sample["intervened_register"]), active, site["lane_bytes"],
                                     reduction["operation"])
            if sample.get("reduction_result") != result.hex():
                raise ValueError("Invalid scalar reduction result for the captured active lanes")
        if control["reduction_result"] == changed["reduction_result"]:
            raise ValueError("The source intervention did not change the scalar reduction result")
    for key, base in control["after"].items():
        other = changed["after"].get(key, {})
        if (
            base.get("size", 0) > 0
            and other.get("size", -1) >= 0
            and base["sha256"] != other.get("sha256")
            and control["before"].get(key) == changed["before"].get(key)
            and (
                (
                    key.startswith("bytes.Buffer.")
                    and control.get("confirmed_sinks", {}).get(key, {}).get("prefix_sha256") == base["sha256"]
                )
                or (not key.startswith("bytes.Buffer.") and base != control["before"].get(key))
            )
            and all(re.fullmatch("[0-9a-f]{64}", value.get("sha256", "")) for value in (base, other))
        ):
            return key
    raise ValueError("The vector value did not change a public output or committed byte")


def read_sample(ws, reference, test):
    from plan9_workspace import verify_ref

    trace = verify_ref(ws, reference["trace"])
    log = verify_ref(ws, reference["log"]).read_text()
    if [line.strip()[len(MARKER) :] for line in log.splitlines() if line.strip().startswith(MARKER)] != [
        digest(trace.read_bytes())
    ] or re.search(r"(?m)^(panic:|fatal error:|SIG(?:SEGV|BUS|ILL|ABRT)|Program received signal)", log):
        raise ValueError("A vector effect requires a normal debugger witness without panic or signal")
    row = json.loads(trace.read_bytes())
    status = "PASS" if row["exit_code"] == 0 else "FAIL"
    if not re.search(r"(?m)^\s*--- " + status + ": " + re.escape(test) + r"(?: |$)", log):
        raise ValueError("The scheduled differential did not complete in the vector control")
    return row


def reproduce(repeated, control, changed, key, entry, site, test, binary_sha, occurrence):
    second = check_pair(repeated, changed, entry, site, test, binary_sha, occurrence)
    if (
        second != key
        or repeated["after"][key] != control["after"][key]
        or repeated.get("confirmed_sinks", {}).get(key) != control.get("confirmed_sinks", {}).get(key)
    ):
        raise ValueError("The unmodified entry did not reproduce the same confirmed public result")


def verify_effect(ws, effect, site, binary_sha, input_sha, test, entry, *, separate_input=False):
    control = read_sample(ws, effect["control"], test)
    other = read_sample(ws, effect["intervention"], test)
    repeated = read_sample(ws, effect["repeat"], test)
    if any(sample.get("input_sha256") != input_sha for sample in (control, other, repeated)):
        raise ValueError("Causal evidence belongs to a different frozen input")
    if separate_input and (
        not control["input_arguments"] or control["input_arguments"] != other["input_arguments"]
    ):
        raise ValueError("The alternate fixture was not observed in the selected public entry input")
    if effect["control"]["log"]["path"] == effect["repeat"]["log"]["path"]:
        raise ValueError("The control must be independently repeated")
    observed = check_pair(control, other, entry, site, test, binary_sha, effect["occurrence"])
    reproduce(repeated, control, other, observed, entry, site, test, binary_sha, effect["occurrence"])
    if effect["observable"] != observed:
        raise ValueError("Reported vector effect differs from the observed public result")


def measure_effect(ws, out, go, env, cwd, binary, entry, test, site, prefix, occurrence):
    from plan9_entry_bench import selection_pattern
    from plan9_gdb_edges import terminate_debug_session
    from plan9_vector_activity import frame_name
    from plan9_workspace import ref, sha256_file, write_json
    import shutil, subprocess

    nm = subprocess.check_output([go, "tool", "nm", binary], cwd=cwd, env=env, text=True, timeout=60)
    matches = [
        f[2]
        for line in nm.splitlines()
        if len(f := line.split(None, 2)) == 3 and f[1] == "T" and frame_name(f[2]) == entry
    ]
    if not matches:
        raise ValueError("No public ELF symbol available for vector effect control")
    # Prefer the real Go body when a compiler also emits an ABI wrapper.
    public = next((n for n in matches if not re.search(r"\.abi(?:0|internal)$", n, re.I)), matches[0])
    binary_sha = sha256_file(binary)
    version = subprocess.check_output([go, "version"], env=env, text=True)
    release = re.search(r"\bgo1\.(\d+)", version)
    if not release:
        raise ValueError("Unknown Go ABI for public output evidence")
    stack_abi = int(release[1]) <= 16

    def sample(form, suffix=None):
        sample_name = prefix + "-" + (suffix or form)
        trace = out / (sample_name + ".json")
        req = out / (sample_name + "-request.json")
        log = out / (sample_name + ".log")
        write_json(
            req,
            dict(
                site=site,
                occurrence=occurrence,
                entry=entry,
                public_linkage=public,
                stack_abi=stack_abi,
                test=test,
                binary_sha256=binary_sha,
                input_sha256=sha256_file(Path(env["PLAN9_ENTRY_INPUT"])),
                parameters=parameter_names(str(binary), public),
                form=form,
                output=str(trace),
            ),
        )
        args = [
            shutil.which("gdb"),
            "-nx",
            "-nh",
            "--batch",
            "-q",
            "-iex",
            "set auto-load off",
            "-x",
            str(Path(__file__).resolve()),
            "--args",
            binary,
            "-test.v",
            "-test.count=1",
            "-test.run=" + selection_pattern(test),
        ]
        with log.open("wb") as stream:
            proc = subprocess.Popen(
                args,
                cwd=cwd,
                env={**env, "PLAN9_VECTOR_EFFECT_REQUEST": str(req)},
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                code = proc.wait(timeout=90)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                terminate_debug_session(proc)
                raise ValueError("Interrupted vector effect control: " + str(log))
        if code or not trace.is_file():
            raise ValueError("No completed vector effect control: " + str(log))
        references = dict(log=ref(ws, log), trace=ref(ws, trace))
        return references, read_sample(ws, references, test)

    control, baseline = sample("control")
    errors = []
    for form in FORMS:
        try:
            ref_other, other = sample(form)
            observable = check_pair(baseline, other, entry, site, test, binary_sha, occurrence)
            repeat_ref, repeated = sample("control", "control-repeat")
            reproduce(repeated, baseline, other, observable, entry, site, test, binary_sha, occurrence)
            return dict(
                site=site,
                occurrence=occurrence,
                control=control,
                repeat=repeat_ref,
                intervention=ref_other,
                observable=observable,
            )
        except ValueError as error:
            errors.append(str(error))
    raise ValueError("SVE did not change the public result: " + " / ".join(errors))


def find_effect(ws, output, go, env, directory, binary, entry, test, sites, observed, prefix, region):
    # First try actual stores and predicate results. A naturally unequal first load
    # may produce the same result under intervention; later active comparisons can differ.
    choices = sorted(
        (site for site in sites if edit_operand(site)),
        key=lambda site: (
            not site["asm"].startswith("st"),
            not ("reduction" in site or edit_operand(site)[0].startswith("p")),
            site != observed,
        ),
    )
    errors = []
    unavailable = set()
    for occurrence in (1, 2, 8, 32):
        for number, site in enumerate(choices):
            if number in unavailable or ("register" in site and site != observed):
                continue
            try:
                return measure_effect(
                    ws,
                    output,
                    go,
                    env,
                    directory,
                    binary,
                    entry,
                    test,
                    site,
                    f"{prefix}-{number}-{occurrence}",
                    occurrence,
                )
            except ValueError as error:
                errors.append(str(error))
                if "No completed vector effect control:" in str(error):
                    unavailable.add(number)
    raise ValueError("No SVE value changed the public result in " + region + ". " + " / ".join(errors))


if __name__ == "__main__":
    import sys
    import gdb

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        gdb_run(gdb)
    except Exception as exc:
        import traceback

        traceback.print_exc(file=sys.stderr)
        gdb.execute("quit 1")
