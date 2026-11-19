#!/usr/bin/env python3
"""Collect ordinary AArch64 conditional branches for one pending coverage case in one GDB run."""

import argparse
import json
import os
import platform
import shlex
import signal
import struct
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True


def branch_target(pc, word):
    if word & 0xff000010 == 0x54000000 and word & 15 < 14:  # B.cond
        bits = 19
    elif word & 0x7e000000 == 0x34000000:  # CBZ, CBNZ
        bits = 19
    elif word & 0x7e000000 == 0x36000000:  # TBZ, TBNZ
        bits = 14
    else:
        raise ValueError("Expected an ordinary direct conditional branch at %#x" % pc)
    immediate = (word >> 5) & ((1 << bits) - 1)
    if immediate & (1 << (bits - 1)):
        immediate -= 1 << bits
    return pc + immediate * 4


def instructions(binary, rows, targets):
    """Resolve static vaddrs only inside executable PT_LOAD ranges in the exact test ELF."""
    probes = {}
    mapped = set()
    with binary.open("rb") as stream:
        header = stream.read(64)
        if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01" or
                struct.unpack_from("<HH", header, 16) != (2, 183)):
            raise ValueError("Collector requires a fixed-address little-endian AArch64 ELF")
        phoff = struct.unpack_from("<Q", header, 32)[0]
        phsize, count = struct.unpack_from("<HH", header, 54)
        if phsize < 56:
            raise ValueError("Invalid ELF program headers")
        executable = []
        for index in range(count):
            stream.seek(phoff + phsize * index)
            kind, flags, offset, vaddr, _, length, _, _ = struct.unpack("<IIQQQQQQ", stream.read(56))
            if kind == 1 and flags & 1:
                executable.append((vaddr, vaddr + length, offset))
        for row in rows:
            if row.get("kind") != "ordinary-direct":
                continue
            sides = {side: row[side] for side in ("taken", "fallthrough") if row.get(side) in targets}
            if not sides:
                continue
            pc, target = row["pc"], row["target_pc"]
            if type(pc) != int or pc < 0 or pc % 4 or type(target) != int:
                raise ValueError("Expected aligned integer branch PC and decoded target")
            if pc in probes or mapped.intersection(sides.values()) or len(set(sides.values())) != len(sides):
                raise ValueError("Repeated branch address or outcome ID")
            location = next((offset + pc - lo for lo, hi, offset in executable if lo <= pc <= hi - 4), None)
            if location is None:
                raise ValueError("Branch address outside executable ELF ranges: %#x" % pc)
            stream.seek(location)
            word, = struct.unpack("<I", stream.read(4))
            if branch_target(pc, word) != target:
                raise ValueError("Branch map differs from linked instruction at %#x" % pc)
            if target == pc + 4:
                continue  # PC alone cannot distinguish the two outcomes.
            probes[pc] = {"pc": pc, "target": target, "word": word, "sides": sides}
            mapped.update(sides.values())
    return list(probes.values())


def snapshot(gdb):
    thread = gdb.selected_thread()
    inferior = gdb.selected_inferior()
    if inferior.pid <= 0 or not thread or not any(thread.ptid[1:]):
        raise ValueError("Could not identify the current process and OS thread")
    return {"inferior": inferior.num, "pid": inferior.pid, "ptid": list(thread.ptid),
            "sp": int(gdb.parse_and_eval("$sp")), "pc": int(gdb.parse_and_eval("$pc"))}


def check_step(before, after, target, normal_step):
    if not normal_step or any(before[key] != after[key] for key in ("inferior", "pid", "ptid", "sp")):
        raise ValueError("Interrupted single step or different thread/frame")
    if after["pc"] == target and target != before["pc"] + 4:
        return "taken"
    if after["pc"] == before["pc"] + 4 and after["pc"] != target:
        return "fallthrough"
    raise ValueError("Single step did not select a distinct legal successor")


def collect(gdb, request, start):
    stops, exits = [], []
    probes = {row["pc"]: row for row in request["probes"]}
    hits, events, attempted, visits = set(), [], set(), {}
    result = {"format": "plan9-gdb-edges-v1", "case_key": request["case_key"],
              "trace_complete": False, "inferior_exit": None, "events": events, "hits": [], "attempted": []}
    points = {}
    on_stop, on_exit = stops.append, exits.append
    gdb.events.stop.connect(on_stop)
    gdb.events.exited.connect(on_exit)
    try:
        if gdb.parameter("non-stop"):
            raise ValueError("Use all-stop GDB for branch evidence")
        gdb.execute("set pagination off")
        for pc, probe in probes.items():
            points[pc] = gdb.Breakpoint("*%#x" % pc, internal=True)
            attempted.update(probe["sides"].values())
        command = start
        previous = None
        owner = None
        while True:
            if previous is None:
                stops.clear()
                gdb.execute(command, to_string=True)
                if exits:
                    if (len(exits) != 1 or stops or
                            owner is not None and exits[0].inferior.num != owner):
                        raise ValueError("Ambiguous inferior exit")
                    result["inferior_exit"] = getattr(exits[0], "exit_code", None)
                    result["trace_complete"] = result["inferior_exit"] == 0
                    break
                current = snapshot(gdb)
                pc = current["pc"]
                if (len(stops) != 1 or not isinstance(stops[0], gdb.BreakpointEvent) or
                        pc not in points or tuple(stops[0].breakpoints) != (points[pc],)):
                    raise ValueError("Unexpected stop before a scheduled breakpoint")
                if owner is not None and owner != current["inferior"]:
                    raise ValueError("Unexpected inferior switch")
                owner = current["inferior"]
                command = "continue"
            else:
                current = previous
                previous = None
                pc = current["pc"]
            probe = probes[pc]
            # Disable possible adjacent breakpoints during this one step. Handle a scheduled
            # successor directly afterwards, before GDB can transparently step over it.
            for nearby in {pc, pc + 4, probe["target"]}.intersection(points):
                points[nearby].enabled = False
            word = int.from_bytes(bytes(gdb.selected_inferior().read_memory(pc, 4)), "little")
            if word != probe["word"]:
                raise ValueError("Inferior instruction differs from finalized ELF")
            gdb.execute("set scheduler-locking step")
            stops.clear()
            gdb.execute("stepi", to_string=True)
            after = snapshot(gdb)
            normal_step = len(stops) == 1 and type(stops[0]) is gdb.StopEvent and not exits
            # Older GDB exposes only StopEvent types. Where MI stop details are available,
            # reject an unrelated solib, syscall or other generic event even at a legal PC.
            reason = getattr(stops[0], "details", {}).get("reason") if normal_step else None
            side = check_step(current, after, probe["target"], normal_step and reason in (None, "end-stepping-range"))
            outcome = probe["sides"].get(side)
            if outcome is not None and outcome not in hits:
                events.append({"outcome": outcome, "from_pc": pc, "observed_pc": after["pc"],
                               "target_pc": probe["target"], "fallthrough_pc": pc + 4,
                               "side": side, "verified_step": True, "step_stop": reason or "stepi",
                               "inferior": owner, "pid": current["pid"],
                               "ptid": current["ptid"], "sp": current["sp"]})
                hits.add(outcome)
            visits[pc] = visits.get(pc, 0) + 1
            if hits.issuperset(probe["sides"].values()) or visits[pc] >= request["hit_limit"]:
                points.pop(pc).delete()
            for nearby in {pc, pc + 4, probe["target"]}.intersection(points):
                points[nearby].enabled = True
            gdb.execute("set scheduler-locking off")
            if after["pc"] in points:
                previous = after
    except Exception as exc:
        result["error"] = str(exc)
    finally:
        gdb.events.stop.disconnect(on_stop)
        gdb.events.exited.disconnect(on_exit)
    result["hits"] = sorted(hits) if result["trace_complete"] else []
    result["attempted"] = sorted(attempted)
    return result


def gdb_main(gdb):
    request = json.loads(Path(os.environ["PLAN9_EDGE_REQUEST"]).read_text())
    if request["gdb_version"] != gdb.VERSION:
        raise gdb.GdbError("Coverage context was prepared for a different GDB version")
    gdb.execute("unset environment PLAN9_EDGE_REQUEST")
    command = "run " + " ".join(shlex.quote(arg) for arg in request["argv"])
    command += " > " + shlex.quote(request["stdout"]) + " 2>&1"
    result = collect(gdb, request, command)
    Path(request["trace"]).write_text(json.dumps(result, indent=2) + "\n")
    if not result["trace_complete"]:
        raise gdb.GdbError(result.get("error", "Inferior did not pass"))


def terminate_debug_session(proc):
    # GDB can give the inferior a separate process group in our private session.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        pid = int(process.name)
        try:
            if os.getsid(pid) == proc.pid:
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def main():
    from plan9_coverage import load_cases, missing_plan
    from plan9_workspace import read_json, sha256_file, write_json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--case", required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="Fresh raw evidence directory inside --store")
    parser.add_argument("--driver", type=Path, required=True, help="A hashed case input containing argv and branches")
    parser.add_argument("--gdb", default="gdb")
    parser.add_argument("--timeout", type=int, default=120, help="Total debug process time limit in seconds")
    parser.add_argument("--hit-limit", type=int, default=128, help="Stop tracing a hot branch after this many probes")
    args = parser.parse_args()
    try:
        if platform.system() != "Linux" or platform.machine().lower() not in ("aarch64", "arm64"):
            raise ValueError("Business coverage requires a native Linux/ARM64 host")
        manifest = args.manifest.resolve(strict=True)
        root = manifest.parent
        store, out = args.store.resolve(), args.out.resolve()
        out.relative_to(store)
        scope, cases = load_cases(manifest)
        pending = missing_plan(store, scope, cases)
        row = next((c for c in pending["cases"] if c["case"] == args.case), None)
        if row is None:
            raise ValueError("No pending outcomes for case " + args.case)
        spec = read_json(manifest)
        case = next(c for c in spec["cases"] if c["id"] == args.case)
        collector = Path(__file__).resolve()
        if cases[args.case]["trace_format"] != "plan9-gdb-edges-v1":
            raise ValueError("Use this collector with the native GDB edges trace format")
        driver = args.driver.resolve(strict=True)
        if driver not in [(root / name).resolve() for name in case["inputs"]]:
            raise ValueError("Include this driver in the case inputs")
        config = read_json(driver)
        cwd = (root / config.get("cwd", ".")).resolve(strict=True)
        context = read_json(root / spec["context"])
        if not isinstance(context.get("gdb_version"), str) or not context["gdb_version"].strip():
            raise ValueError("Record the actual gdb.VERSION in context.gdb_version")
        env = os.environ.copy()
        for name, value in context["environment"].items():
            if value is None:
                env.pop(name, None)
            elif isinstance(value, str):
                env[name] = value
            else:
                raise ValueError("Expected a string or null in context.environment")
        argv = config["argv"]
        if not isinstance(argv, list) or not all(isinstance(s, str) and not any(c in s for c in "\r\n\0") for s in argv):
            raise ValueError("Expected literal argv strings without line breaks")
        if args.hit_limit <= 0 or args.timeout <= 0 or any(c in str(out) for c in "\r\n"):
            raise ValueError("Invalid time/hit budget or output path")
        binary = (root / spec["binary"]).resolve(strict=True)
        binary_hash = sha256_file(binary)
        probes = instructions(binary, config["branches"], set(row["targets"]))
        if not probes:
            raise ValueError("No distinct ordinary direct branches pending for this driver")
        out.mkdir(parents=True, exist_ok=False)
        request_file = out / "request.json"
        trace = out / "trace.json"
        write_json(request_file, {"case_key": row["case_key"], "argv": argv, "hit_limit": args.hit_limit,
                                  "probes": probes, "gdb_version": context["gdb_version"], "stdout": str(out / "traced.stdout"), "trace": str(trace)})
        env["PLAN9_EDGE_REQUEST"] = str(request_file)
        with (out / "gdb.log").open("wb") as log:
            proc = subprocess.Popen([args.gdb, "-nx", "-q", "--batch", "-x", str(collector), "--args", str(binary)],
                                    env=env, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = proc.wait(timeout=args.timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                terminate_debug_session(proc)
                if trace.exists():
                    trace.unlink()
                raise ValueError("GDB timed out or was interrupted; retained diagnostic output")
        if code or not trace.is_file() or not read_json(trace).get("trace_complete"):
            raise ValueError("GDB evidence incomplete; see " + str(out / "gdb.log"))
        if binary_hash != sha256_file(binary) or load_cases(manifest)[1][args.case]["case_key"] != row["case_key"]:
            trace.unlink()
            raise ValueError("Coverage input changed during execution")
        print(trace)
    except (ValueError, KeyError, OSError, TypeError, struct.error) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    try:
        import gdb
    except ImportError:
        main()
    else:
        gdb_main(gdb)
