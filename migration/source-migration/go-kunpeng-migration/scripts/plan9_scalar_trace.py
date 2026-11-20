"""GDB backend for a native scalar initialization and public consumption experiment."""

import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan9_entry_trace import executable_mapping


def trace(gdb):
    reqpath = Path(os.environ["PLAN9_LIFECYCLE_REQUEST"])
    req = json.loads(reqpath.read_text())
    label = os.environ["PLAN9_LIFECYCLE_RUN"]
    folder = reqpath.parent
    events = {}
    started = False

    def register(n):
        return int(gdb.selected_frame().read_register(n))

    def data(addr, n):
        return int.from_bytes(gdb.selected_inferior().read_memory(addr, n).tobytes(), "little")

    def stop_at(key):
        nonlocal started
        site = req[key]
        pc = site["pc"]
        if not started or register("pc") != pc:
            gdb.Breakpoint(f"*{pc:#x}", internal=True, temporary=True)
            gdb.execute("continue" if started else "run", to_string=True)
            started = True
            if not gdb.selected_thread() or register("pc") != pc:
                raise ValueError("Execution did not reach " + key)
        inf = gdb.selected_inferior()
        with Path(f"/proc/{inf.pid}/exe").open("rb") as image:
            if hashlib.sha256(image.read()).hexdigest() != req["binary_sha256"]:
                raise ValueError("Executing image changed")
            mapping = executable_mapping(inf.pid, image, pc, site["file_offset"])
        word = data(pc, 4)
        if f"{word:08x}" != site["word"]:
            raise ValueError("Instruction bytes changed for " + key)
        fr = gdb.newest_frame()
        frames = []
        sal = fr.find_sal()
        while fr is not None:
            frames.append(fr.name() or "")
            fr = fr.older()
        event = {
            "pc": pc,
            "word": site["word"],
            "mapping": mapping,
            "frames": frames,
            "file": sal.symtab.filename if sal.symtab else "",
            "line": sal.line,
        }
        events[key] = event
        return event, word

    width = req["width"]
    mask = (1 << (8 * width)) - 1

    def location(word):
        base = word >> 5 & 31
        return register("sp" if base == 31 else f"x{base}") + (word >> 10 & 4095) * width

    def source(word):
        r = word & 31
        return (register(f"x{r}") if r != 31 else 0) & mask

    p, _ = stop_at("producer")
    p["sp"] = register("sp")
    returns = req["returns"]
    if register("pc") not in [pair["result"]["pc"] for pair in returns]:
        stops = [gdb.Breakpoint(f"*{pair['result']['pc']:#x}", internal=True) for pair in returns]
        gdb.execute("continue", to_string=True)
        for bp in stops:
            bp.delete()
    pair = next((r for r in returns if r["result"]["pc"] == register("pc")), None)
    if not pair:
        raise ValueError("No scalar return executed")
    req.update(pair)
    e, w = stop_at("result")
    slot = location(w)
    natural = source(w)
    e.update(address=slot, value=natural)
    if slot != p["sp"] + 8:
        raise ValueError("Unexpected scalar return slot")
    r, _ = stop_at("ret")
    r["natural"] = data(slot, width)
    if natural != r["natural"]:
        raise ValueError("Producer did not store its actual return value")
    if label == "intervention":
        gdb.selected_inferior().write_memory(slot, int(natural == 0).to_bytes(width, "little"))
    r["exposed"] = data(slot, width)
    s, w = stop_at("store")
    s.update(address=location(w), value=source(w))
    if s["address"] != req["cell"]:
        raise ValueError("Initializer wrote a different object")
    gdb.execute("stepi", to_string=True)
    if data(s["address"], width) != s["value"]:
        raise ValueError("Initializer did not commit the observed scalar")
    l, w = stop_at("load")
    l.update(address=location(w), value=data(location(w), width))
    if l["address"] != req["cell"]:
        raise ValueError("Consumer read a different object")
    # If the load is already in the public inline frame it witnesses both roles.
    if req["load"]["pc"] == req["use"]["pc"]:
        stop_at("use")
    gdb.execute("stepi", to_string=True)
    if (w & 31) == 31 or source(w) != l["value"]:
        raise ValueError("Public load discarded the scalar value")
    if "use" not in events:
        stop_at("use")
    exitcode = []

    def exited(evt):
        exitcode.append(getattr(evt, "exit_code", None))

    gdb.events.exited.connect(exited)
    gdb.execute("continue", to_string=True)
    if exitcode != [0]:
        raise ValueError("Ordinary process did not exit normally")
    path = folder / (label + ".json")
    path.write_text(
        json.dumps(
            {
                "run": label,
                "request": hashlib.sha256(reqpath.read_bytes()).hexdigest(),
                "exit_code": 0,
                "events": events,
            },
            indent=2,
        )
        + "\n"
    )
    print("PLAN9_SCALAR_LIFECYCLE " + hashlib.sha256(path.read_bytes()).hexdigest())


if __name__ == "__main__":
    import gdb

    try:
        gdb.execute("set confirm off")
        gdb.execute("set pagination off")
        trace(gdb)
    except Exception as exc:
        print("Lifecycle capture failed: " + str(exc))
        gdb.execute("quit 1")
