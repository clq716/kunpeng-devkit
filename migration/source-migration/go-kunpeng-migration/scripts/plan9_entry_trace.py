"""Verify a rare first-entry call on the linked ARM64 instruction and its exact Go subtest."""

import hashlib
import json
import os
from pathlib import Path
import re
import struct

MARKER = "PLAN9_GDB_ENTRY "


def instruction(mapping, package, target):
    from plan9_resources import asm_symbol_name
    from plan9_workspace import WorkspaceError

    symbol = package + "." + asm_symbol_name(target["symbol"])
    sites = []
    for block in re.split(r"(?m)(?=^TEXT )", mapping):
        lines = block.splitlines()
        if not lines:
            continue
        header = re.fullmatch(r"TEXT (\S+)\(SB\) (.+)", lines[0])
        if not header or not re.fullmatch(re.escape(symbol) + r"(?:\.abi\d+)?", header[1]):
            continue
        if Path(header[2]).name != Path(target["file"]).name:
            continue
        row = re.match(r"\s*(\S+):(\d+)\s+(0x[\da-fA-F]+)\s+([\da-fA-F]{8})\b", lines[1] if len(lines) > 1 else "")
        if row and Path(row[1]).name == Path(target["file"]).name:
            sites.append(dict(symbol=header[1], file=target["file"], line=int(row[2]),
                              address=int(row[3], 16), word=row[4].lower()))
    if len(sites) != 1:
        raise WorkspaceError("Cannot identify one linked instruction at the candidate assembly entry")
    return sites[0]


def elf_instruction(binary, address):
    """Map the objdump virtual address through the ELF executable load segment, including PIE."""
    from plan9_workspace import WorkspaceError

    with binary.open("rb") as stream:
        header = stream.read(64)
        if len(header) == 64 and header[:6] == b"\x7fELF\x02\x01" and struct.unpack_from("<H", header, 18)[0] == 183:
            phoff, = struct.unpack_from("<Q", header, 32)
            size, count = struct.unpack_from("<HH", header, 54)
            for index in range(count):
                stream.seek(phoff + index * size)
                fields = stream.read(56)
                if size < 56 or len(fields) != 56:
                    break
                kind, flags, offset, vaddr, _, filesz, _, _ = struct.unpack("<IIQQQQQQ", fields)
                if kind == 1 and flags & 1 and vaddr <= address <= vaddr + filesz - 4:
                    file_offset = offset + address - vaddr
                    stream.seek(file_offset)
                    return file_offset, stream.read(4)[::-1].hex()
    raise WorkspaceError("The first-entry instruction is outside the ARM64 binary's executable segments")


def request(out, package, aspkg, entry):
    from plan9_workspace import WorkspaceError, sha256_file

    image = out / "candidate.test"
    site = instruction((out / "linked.log").read_text(), aspkg, entry["implementation"])
    site["file_offset"], word = elf_instruction(image, site["address"])
    if word != site["word"]:
        raise WorkspaceError("The linked assembly instruction disagrees with the executable bytes")
    return {"binary_sha256": sha256_file(image), "site": site, "entry": package + "." + entry["symbol"],
            "package": package, "test": entry["test"]}


def path_matches(frames, spec):
    from plan9_vector_activity import frame_name

    if not frames or frames[0] != frame_name(spec["site"]["symbol"]):
        return False
    try:
        caller = frames.index(spec["entry"], 0 if frames[0] == spec["entry"] else 1)
        runner = frames.index("testing.tRunner", caller + 1)
    except ValueError:
        return False
    # Anonymous subtest closures retain the actual package and test function in their linkage name.
    parent = re.compile(re.escape(spec["package"]) + r"(?:_test)?\." + re.escape(spec["test"].split("/")[0]) + r"(?:\.|$)")
    return any(parent.match(name) for name in frames[caller + 1:runner])


def mapping_matches(mapping, pc, offset):
    return (isinstance(mapping, dict) and type(pc) is int and
            all(type(mapping.get(key)) is int for key in ("start", "end", "offset")) and
            0 <= mapping["offset"] <= offset and 0 < mapping["start"] <= pc <= mapping["end"] - 4 and
            pc - mapping["start"] + mapping["offset"] == offset)


def executable_mapping(pid, image, pc, offset):
    """Translate the stopped PC using the kernel's executable file mapping, independent of GDB symbols."""
    st = os.fstat(image.fileno())
    for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
        bounds, flags, page_offset, device, inode, *_ = line.split()
        major, minor = (int(part, 16) for part in device.split(":"))
        if "x" not in flags or st.st_ino != int(inode) or st.st_dev != os.makedev(major, minor):
            continue
        start, end = (int(part, 16) for part in bounds.split("-"))
        mapping = dict(start=start, end=end, offset=int(page_offset, 16))
        if mapping_matches(mapping, pc, offset):
            return mapping
    raise ValueError("Stopped PC does not resolve to the linked instruction in the executing ELF")


def check(out, package, aspkg, entry):
    from plan9_workspace import WorkspaceError, read_json

    expected = request(out, package, aspkg, entry)
    if read_json(out / "activation-request.json") != expected:
        raise WorkspaceError("Debugger request differs from the scheduled entry, test or binary")
    hit = read_json(out / "activation-pc.json")
    digest = hashlib.sha256((out / "activation-pc.json").read_bytes()).hexdigest()
    markers = []
    for line in (out / "activation-debug.jsonl").read_text().splitlines():
        msg = json.loads(line)
        output = msg.get("Output", "").strip()
        if msg.get("Action") == "output" and output.startswith(MARKER):
            markers.append(output[len(MARKER):])
    if markers != [digest]:
        raise WorkspaceError("Require the debugger's matching PC witness from the executed differential")
    if (hit.get("test") != expected["test"] or hit.get("word") != expected["site"]["word"]
            or hit.get("symbol") != expected["site"]["symbol"]
            or hit.get("binary_sha256") != expected["binary_sha256"] or hit.get("exit_code") != 0
            or type(hit.get("pc")) != int or hit["pc"] <= 0 or hit["pc"] != hit.get("symbol_address")
            or not mapping_matches(hit.get("mapping"), hit["pc"], expected["site"]["file_offset"])
            or type(hit.get("next_pc")) != int or hit["next_pc"] <= 0 or hit["next_pc"] == hit["pc"]
            or not path_matches(hit.get("frames", []), expected)):
        raise WorkspaceError("Debugger did not execute the linked instruction through the scheduled Go entry and subtest")


def gdb_main(gdb):
    from plan9_vector_activity import frame_name

    request_path = Path(os.environ.pop("PLAN9_FIRST_ENTRY_REQUEST"))
    spec = json.loads(request_path.read_text())
    gdb.execute("unset environment PLAN9_FIRST_ENTRY_REQUEST")
    for cmd in ("set pagination off", "set confirm off", "handle SIGURG nostop noprint pass"):
        gdb.execute(cmd)
    gdb.execute("starti", to_string=True)
    inferior = gdb.selected_inferior()
    public = spec.get("public_program") is True
    if public:
        command = Path(f"/proc/{inferior.pid}/cmdline").read_bytes().rstrip(bytes([0])).split(bytes([0]))
        if (len(command) != 3 or Path(os.fsdecode(command[1])).resolve() != Path(spec["input_path"])
                or hashlib.sha256(Path(spec["input_path"]).read_bytes()).hexdigest() != spec["input_sha256"]
                or Path(os.fsdecode(command[2])).resolve() != request_path.parent / "selected.out"):
            raise ValueError("The external program did not receive its frozen public input and output paths")
    name = spec["site"]["symbol"]
    if "'" in name or "\n" in name:
        raise ValueError("Invalid linked assembly symbol")
    address = int(gdb.parse_and_eval("&'" + name + "'"))
    with open(f"/proc/{inferior.pid}/exe", "rb") as image:
        binary_sha = hashlib.sha256(image.read()).hexdigest()
        mapping = executable_mapping(inferior.pid, image, address, spec["site"]["file_offset"])
    if binary_sha != spec["binary_sha256"]:
        raise ValueError("Debugger is running a different executable")
    bp = gdb.Breakpoint("*" + hex(address), internal=True)
    hit = None
    while gdb.selected_thread():
        gdb.execute("continue", to_string=True)
        if not gdb.selected_thread():
            break
        if hit or int(gdb.parse_and_eval("$pc")) != address:
            raise ValueError("Unexpected debugger stop during the named differential")
        frames, current_test = [], None
        frame = gdb.newest_frame()
        while frame and len(frames) < 128:
            frames.append(frame_name(frame.name()))
            if public and frames[-1] == "main.main":
                break
            if not public and frames[-1] == "testing.tRunner":
                # A parent test can call the same implementation outside t.Run. Bind the live *testing.T.
                if path_matches(frames, spec):
                    test = frame.read_var("t").dereference()["common"]["name"]
                    n = int(test["len"])
                    if 0 < n <= 65536:
                        current_test = test["str"].string(length=n)
                break
            frame = frame.older()
        if public:
            from plan9_public_dispatch import public_stack
            if not public_stack(frames, spec):
                continue
        elif current_test != spec["test"]:
            continue
        raw = bytes(gdb.selected_inferior().read_memory(address, 4))[::-1].hex()
        if raw != spec["site"]["word"]:
            raise ValueError("Loaded instruction differs from the linked candidate")
        bp.delete()
        thread = gdb.selected_thread().ptid
        gdb.execute("set scheduler-locking step")
        gdb.execute("stepi", to_string=True)
        after = int(gdb.parse_and_eval("$pc"))
        if thread != gdb.selected_thread().ptid or after == address:
            raise ValueError("The candidate instruction did not execute")
        gdb.execute("set scheduler-locking off")
        hit = dict(test=current_test, frames=frames, symbol=name, pc=address, symbol_address=address,
                   next_pc=after, word=raw, binary_sha256=binary_sha, mapping=mapping)
        if public:
            hit["public_request_sha256"] = hashlib.sha256(request_path.read_bytes()).hexdigest()
    if not hit or int(gdb.parse_and_eval("$_exitcode")) != 0:
        raise ValueError("The complete differential did not pass through the required call path")
    data = json.dumps({**hit, "exit_code": 0}, sort_keys=True).encode()
    with (request_path.parent / "activation-pc.json").open("xb") as output:
        output.write(data)
    print(MARKER + hashlib.sha256(data).hexdigest(), flush=True)


if __name__ == "__main__":
    import sys
    import gdb
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        gdb_main(gdb)
    except Exception as error:
        print(str(error), file=sys.stderr, flush=True)
        gdb.execute("quit 1")
