#!/usr/bin/env python3
"""Optional local Java start/stop helper when a systemd service is unnecessary."""
import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True

from runtime import (InstallError, absolute, exclusive_lock, inside, output, read_json, runtime_environment,
                     task_directory, task_work, write_json)


def identity(pid):
    # /proc can be mounted from an ancestor PID namespace. A Popen PID must not
    # accidentally identify an unrelated ancestor-namespace process with that number.
    namespace = pid_namespace()
    direct = Path("/proc/{}".format(pid))
    candidates = [direct]
    if os.readlink("/proc/self") != str(os.getpid()):
        candidates += [path for path in Path("/proc").iterdir() if path.name.isdigit() and path != direct]
    for path in candidates:
        try:
            if os.readlink(str(path / "ns" / "pid")) != namespace:
                continue
            status = (path / "status").read_text()
            ids = next((line.split()[1:] for line in status.splitlines() if line.startswith("NSpid:")), [])
            if ids and int(ids[-1]) != pid:
                continue
            if not ids and path.name != str(pid):
                continue
            text = (path / "stat").read_text()
            fields = text[text.rfind(")") + 2:].split()
            if fields[0] != "Z":
                return fields[19]  # Field 22: process start time since boot.
        except (OSError, IndexError, ValueError):
            continue
    return None


def pid_namespace():
    return os.readlink("/proc/self/ns/pid")


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def alive(record):
    current = identity(record["pid"])
    return current is not None and record.get("start_ticks") is not None and record.get("boot_id") == boot_id() and record.get("pid_namespace") == pid_namespace() and current == record["start_ticks"]


def start(jar, pid_file, log, cwd, java="java", java_args=None, app_args=None):
    work = task_work(cwd)
    jar = str(inside(jar, task_directory(work)))
    pid_file, log, cwd = inside(pid_file, work), inside(log, work), inside(cwd, work)
    if not Path(jar).is_file():
        raise InstallError("JAR_MISSING", jar)
    pid_file = Path(pid_file)
    argv = [java] + (java_args or []) + ["-jar", jar] + (app_args or [])
    with exclusive_lock(pid_file.parent / ("." + pid_file.name + ".lock")):
        if pid_file.exists():
            record = read_json(pid_file)
            if alive(record):
                if record.get("argv") != argv or record.get("cwd") != absolute(cwd):
                    raise InstallError("JAVA_ALREADY_RUNNING", "Stop the previous launch before changing arguments")
                return {"status": "ALREADY_RUNNING", "pid": record["pid"]}
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as handle:
            child = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                     stdout=handle, stderr=subprocess.STDOUT, start_new_session=True,
                                     env=dict(os.environ, **runtime_environment(cwd)))
        time.sleep(0.2)
        record = {"pid": child.pid, "start_ticks": identity(child.pid), "boot_id": boot_id(), "pid_namespace": pid_namespace(),
                  "argv": argv, "cwd": absolute(cwd)}
        code = child.poll()
        if code is not None or not record["start_ticks"]:
            if code is None:
                child.terminate()
                child.wait(timeout=5)
            raise InstallError("JAVA_START_FAILED", "Cannot retain live Java process identity; inspect " + str(log),
                               {"exit_code": code, "pid": child.pid, "start_ticks": record["start_ticks"]})
        write_json(pid_file, record)
        return {"status": "STARTED", "pid": child.pid, "log": str(log)}


def stop(pid_file):
    pid_file = inside(pid_file, task_work(pid_file))
    with exclusive_lock(pid_file.parent / ("." + pid_file.name + ".lock")):
        if not pid_file.exists():
            return {"status": "STOPPED"}
        record = read_json(pid_file)
        if alive(record):
            try:
                os.killpg(record["pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 5
            while alive(record) and time.monotonic() < deadline:
                time.sleep(0.05)
            if alive(record):
                try:
                    os.killpg(record["pid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass
        pid_file.unlink()
        return {"status": "STOPPED"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "status"))
    parser.add_argument("--pid-file", required=True)
    parser.add_argument("--jar")
    parser.add_argument("--log")
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--java", default="java")
    parser.add_argument("--java-arg", action="append", default=[])
    parser.add_argument("--app-arg", action="append", default=[])
    args = parser.parse_args()
    try:
        pid_file = inside(args.pid_file, task_work(args.pid_file))
        if args.action == "start":
            if not args.jar or not args.log:
                parser.error("start requires --jar and --log")
            result = start(args.jar, pid_file, args.log, args.cwd, args.java, args.java_arg, args.app_arg)
        elif args.action == "stop":
            result = stop(pid_file)
        else:
            running = pid_file.exists() and alive(read_json(pid_file))
            result = {"status": "RUNNING" if running else "STOPPED"}
            output(result)
            return 0 if running else 1
        output(result)
        return 0
    except (InstallError, OSError, ValueError) as exc:
        output({"status": "FAILED", "code": getattr(exc, "code", "JAVA_PROCESS_FAILED"), "message": str(exc),
                "details": getattr(exc, "details", {})})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
