#!/usr/bin/env python3
"""Limit Plan 9 validation jobs or observe available capacity without taking a job lock."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time

GIB = 1 << 30
POLICY = Path(__file__).resolve().with_name("resource-limits.json")


def host_volume():
    """Check the drive backing this distro, independently of free blocks in ext4."""
    if "microsoft" not in platform.release().lower() and not os.getenv("WSL_DISTRO_NAME"):
        return None
    script = r"""
$ErrorActionPreference = 'Stop'
$d = @(Get-ChildItem 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss' |
 Get-ItemProperty | Where-Object { $_.DistributionName -eq $env:WSL_DISTRO_NAME })
if ($d.Count -ne 1 -or $d[0].BasePath -notmatch '^(?:\\\\\?\\)?([A-Za-z]):\\') { exit 2 }
$Matches[1]
"""
    # PowerShell does not automatically inherit arbitrary WSL environment variables.
    env = dict(os.environ)
    env["WSLENV"] = ":".join(filter(None, [env.get("WSLENV"), "WSL_DISTRO_NAME/w"]))
    drive = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                    env=env, timeout=15, text=True).strip().lower()
    if len(drive) != 1 or drive not in "abcdefghijklmnopqrstuvwxyz":
        raise ValueError("cannot locate the Windows drive holding the WSL virtual disk")
    path = Path("/mnt") / drive
    if not os.path.ismount(path):
        raise ValueError(f"Windows drive not mounted at {path}")
    return path


def sample(paths):
    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in {"MemAvailable", "SwapFree", "SwapTotal"}:
            memory[key] = int(value.split()[0]) * 1024
    return {**memory, **{k: shutil.disk_usage(p).free for k, p in paths.items()}}


def bounded_limits(limits, proc=Path("/proc/self/cgroup"), root=Path("/sys/fs/cgroup")):
    """Budget a local job only when the kernel enforces both scope limits."""
    groups = [Path(row[3:]) for row in proc.read_text().splitlines() if row.startswith("0::")]
    if (len(groups) != 1 or not groups[0].is_absolute() or ".." in groups[0].parts
            or groups[0].suffix != ".scope"):
        raise ValueError("bounded jobs require a cgroup v2 scope")
    group = root / groups[0].relative_to("/")
    config = limits["bounded"]
    raw = (group / "memory.max").read_text().strip()
    if not raw.isdecimal() or not 0 < int(raw) <= config["max_mib"] * (1 << 20):
        raise ValueError("the scope needs an enforced MemoryMax within the local budget")
    if (group / "memory.swap.max").read_text().strip() != "0":
        raise ValueError("the scope needs MemorySwapMax=0")
    floor = limits["reserve_gib"]["memory"] + int(raw) / GIB + config["margin_mib"] / 1024
    return dict(limits, bounded_start_gib=floor, go_jobs=config["go_jobs"])


def check(now, limits, initial=None):
    reserve = limits["reserve_gib"]
    growth = limits["max_growth_gib"]
    for key in ("guest", "host"):
        if key not in now:
            continue
        minimum = reserve[key] + (growth if initial is None else 0)
        if now[key] < minimum * GIB:
            raise RuntimeError(f"{key} free space below {minimum} GiB")
        if initial is not None and initial[key] - now[key] >= growth * GIB:
            raise RuntimeError(f"{key} free space dropped by at least {growth} GiB during this run")
    threshold = reserve["memory"]
    if initial is None:
        threshold = limits.get("bounded_start_gib", limits["start_memory_gib"])
    if now["MemAvailable"] < threshold * GIB:
        raise RuntimeError(f"available memory below {threshold} GiB")
    if now["SwapTotal"] and now["SwapFree"] < reserve["swap"] * GIB and now["MemAvailable"] < limits["start_memory_gib"] * GIB:
        raise RuntimeError("low swap and memory headroom")
    if now["system_tmp"] < reserve["system_tmp"] * GIB:
        raise RuntimeError("system temporary filesystem has insufficient free space")


def stop_group(proc):
    """The group leader can exit while a child still holds files open."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            proc.poll()
            os.killpg(proc.pid, 0)
            time.sleep(0.1)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def observe(paths, limits, seconds):
    """Watch shared capacity across detached sessions. Never signal an unrelated process."""
    tmp_budget = limits.get("max_tmp_growth_gib")
    if paths["system_tmp"].stat().st_dev == paths["guest"].stat().st_dev:
        tmp_budget = None
    initial = previous = None
    while True:
        current = {"unix_time": time.time(), "bytes": sample(paths)}
        now = current["bytes"]
        before = initial["bytes"] if initial else None
        try:
            check(now, limits, before)
            if before and tmp_budget and before["system_tmp"] - now["system_tmp"] >= tmp_budget * GIB:
                raise RuntimeError(f"system temporary filesystem free space dropped by at least {tmp_budget} GiB")
        except RuntimeError as exc:
            # Only the last interval and the cumulative change are needed. Do not
            # walk directories, wait for another sample or delay the notification.
            print(json.dumps({"event": "capacity_alert", "reason": str(exc), "initial": initial,
                              "previous": previous, "current": current}), file=sys.stderr)
            raise
        if initial is None:
            initial = current
            deadline = time.monotonic() + seconds
        previous = current
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0
        time.sleep(min(remaining, limits["interval_seconds"]))


def run(args):
    limits = json.loads(POLICY.read_text(encoding="utf-8"))[args.profile]
    root = args.root.resolve(strict=True)
    work = args.work_dir.resolve(strict=True)
    if not work.is_dir() or not root.is_dir() or work.stat().st_dev != root.stat().st_dev:
        raise ValueError("work and coordination directories must be on the same local disk")
    if root.stat().st_dev != Path.home().stat().st_dev:
        raise ValueError("use a coordination directory on the home filesystem")
    paths = {"guest": work, "system_tmp": Path("/tmp")}
    host = host_volume()
    if host:
        if args.profile != "local":
            raise ValueError("a WSL job requires the local profile")
        paths["host"] = host
    if args.observe_seconds:
        return observe(paths, limits, args.observe_seconds)
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if not args.wait_lock:
                raise RuntimeError("another validation holds the shared lock") from exc
            # flock operates on the inherited open file description. This process
            # retains the lock through sampling, execution and scratch cleanup.
            result = subprocess.run(["flock", "-w", str(args.wait_lock), str(lock)], pass_fds=(lock,))
            if result.returncode == 1:
                raise RuntimeError("shared lock wait expired") from exc
            result.check_returncode()
        if args.bounded:
            limits = bounded_limits(limits)
            print("Verified local memory scope, start GiB", limits["bounded_start_gib"], file=sys.stderr)
        before = sample(paths)
        print("Plan 9 free GiB", args.profile, {k: round(v / GIB, 2) for k, v in before.items()},
              "host mount", host, file=sys.stderr)
        check(before, limits)
        if args.check:
            return 0
        with tempfile.TemporaryDirectory(prefix="plan9-job-", dir=root) as scratch:
            env = dict(os.environ, TMPDIR=scratch, TMP=scratch, TEMP=scratch, GOTMPDIR=scratch,
                       GOCACHE=str(Path(scratch) / "go-cache"), GOMAXPROCS=str(limits["go_jobs"]))
            env["PYTEST_ADDOPTS"] = (env.get("PYTEST_ADDOPTS", "") + " -o tmp_path_retention_policy=failed").strip()
            proc = subprocess.Popen(args.command, env=env, start_new_session=True)
            try:
                while True:
                    try:
                        code = proc.wait(timeout=limits["interval_seconds"])
                        if code == 0:
                            check(sample(paths), limits, before)
                        return code
                    except subprocess.TimeoutExpired:
                        check(sample(paths), limits, before)
            finally:
                stop_group(proc)
    finally:
        os.close(lock)


def interrupted(signum, frame):
    raise RuntimeError(f"received signal {signum}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bounded", action="store_true",
                        help="local job in a verified cgroup v2 scope with MemoryMax and MemorySwapMax=0")
    parser.add_argument("--profile", choices=("local", "kunpeng"), default="local")
    parser.add_argument("--root", required=True, type=Path, help="shared external coordination and scratch directory")
    parser.add_argument("--work-dir", required=True, type=Path, help="existing task output directory")
    parser.add_argument("--wait-lock", type=int, default=0, metavar="SECONDS",
                        help="wait only for a busy job lock, never retry a failed check or command (default: 0)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="check capacity without starting a job")
    mode.add_argument("--observe-seconds", type=int, metavar="N",
                      help="observe capacity for N seconds without a command or lock; exit 75 on pressure")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- command [args...]")
    args = parser.parse_args()
    if args.bounded and (args.profile != "local" or args.observe_seconds is not None):
        parser.error("--bounded only supports local jobs and checks")
    if args.wait_lock < 0:
        parser.error("--wait-lock must be nonnegative")
    if args.command[:1] == ["--"]:
        args.command.pop(0)
    if args.observe_seconds is not None and (args.observe_seconds <= 0 or args.wait_lock):
        parser.error("--observe-seconds must be positive and cannot wait for the job lock")
    if bool(args.command) == bool(args.check or args.observe_seconds):
        parser.error("provide exactly one of --check, --observe-seconds or a command after --")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        return run(args)
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"Plan 9 validation deferred: {exc}", file=sys.stderr)
        return 75


if __name__ == "__main__":
    sys.exit(main())
