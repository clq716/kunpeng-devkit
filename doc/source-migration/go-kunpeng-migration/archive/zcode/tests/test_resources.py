"""Small isolated tests. No Windows volume, remote system or real session is modified."""
import argparse
import os
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import archive_dev
import resource_guard as guard

LIMITS = json.loads(guard.POLICY.read_text())
FREE = dict(guest=100, system_tmp=10, SwapTotal=8, SwapFree=4, MemAvailable=12)
FREE = {k: v * guard.GIB for k, v in FREE.items()}


@pytest.mark.parametrize("profile", ["local", "kunpeng"])
def test_thresholds(profile):
    limits = LIMITS[profile]
    start = dict(FREE)
    if profile == "local":
        start["host"] = 40 * guard.GIB
    guard.check(start, limits)
    for key in ("guest", "system_tmp", "MemAvailable") + (("host",) if "host" in start else ()):
        low = dict(start, **{key: 0})
        for initial in (None, start):
            with pytest.raises(RuntimeError):
                guard.check(low, limits, initial)
    reduced = dict(start, MemAvailable=(limits["start_memory_gib"] - 1) * guard.GIB)
    with pytest.raises(RuntimeError):
        guard.check(reduced, limits)
    guard.check(reduced, limits, start)
    with pytest.raises(RuntimeError, match="swap"):
        guard.check(dict(reduced, SwapFree=0), limits, start)
    guard.check(dict(reduced, SwapTotal=0, SwapFree=0), limits, start)
    with pytest.raises(RuntimeError, match="dropped"):
        guard.check(dict(start, guest=start["guest"] - limits["max_growth_gib"] * guard.GIB), limits, start)


@pytest.mark.parametrize("cap,swap", [("max", "0"), ("0", "0"), (str(2 * guard.GIB), "0"),
                                        (str(guard.GIB), "max"), (str(guard.GIB), "1")])
def test_bounded_requires_both_enforced_limits(tmp_path, cap, swap):
    scope = tmp_path / "job.scope"
    scope.mkdir()
    proc = tmp_path / "cgroup"
    proc.write_text("0::/job.scope\n")
    (scope / "memory.max").write_text(cap)
    (scope / "memory.swap.max").write_text(swap)
    with pytest.raises(ValueError, match="Memory"):
        guard.bounded_limits(LIMITS["local"], proc, tmp_path)


def test_bounded_preserves_global_reserves_and_unbounded_floor(tmp_path):
    proc = tmp_path / "cgroup"
    proc.write_text("0::/job.scope\n")
    scope = tmp_path / "job.scope"
    scope.mkdir()
    with pytest.raises(OSError):
        guard.bounded_limits(LIMITS["local"], proc, tmp_path)
    (scope / "memory.max").write_text(str(guard.GIB * 3 // 4))
    (scope / "memory.swap.max").write_text("0")
    limits = guard.bounded_limits(LIMITS["local"], proc, tmp_path)
    assert limits["go_jobs"] == 1 and limits["bounded_start_gib"] == 3.25
    start = dict(FREE, MemAvailable=guard.GIB * 13 // 4)
    guard.check(start, limits)
    with pytest.raises(RuntimeError, match="memory"):
        guard.check(start, LIMITS["local"])
    for key in ("SwapFree", "guest", "system_tmp", "host"):
        with pytest.raises(RuntimeError):
            guard.check(dict(start, **{key: 0}), limits)
    with pytest.raises(RuntimeError, match="memory"):
        guard.check(dict(start, MemAvailable=start["MemAvailable"] - 1), limits)
    with pytest.raises(RuntimeError, match="memory"):
        guard.check(dict(start, MemAvailable=2 * guard.GIB - 1), limits, start)
    proc.write_text("0::/other.service\n")
    with pytest.raises(ValueError, match="scope"):
        guard.bounded_limits(LIMITS["local"], proc, tmp_path)


@pytest.mark.parametrize("extra", [["--profile", "kunpeng", "--check"], ["--observe-seconds", "1"]])
def test_bounded_rejects_observer_and_remote(tmp_path, extra):
    cmd = [sys.executable, "-B", str(guard.__file__), "--root", str(tmp_path),
           "--work-dir", str(tmp_path), "--bounded", *extra]
    result = subprocess.run(cmd, text=True, capture_output=True)
    assert result.returncode == 2 and "--bounded only" in result.stderr


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(guard, "host_volume", lambda: None)
    monkeypatch.setattr(guard, "sample", lambda paths: FREE)
    return argparse.Namespace(profile="local", root=tmp_path, work_dir=tmp_path, check=False, wait_lock=0,
                              observe_seconds=None, bounded=False,
                              command=[sys.executable, "-B", "-c", ""])


def test_observe_does_not_block_or_start_jobs(job, monkeypatch, capsys):
    job.observe_seconds = 1
    job.command = []
    handle = os.open(job.root, os.O_RDONLY | os.O_DIRECTORY)
    clock = iter([0, 0, 1])
    monkeypatch.setattr(guard.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(guard.time, "sleep", lambda seconds: None)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert guard.run(job) == 0
        assert not list(job.root.iterdir())
        assert not capsys.readouterr().err
    finally:
        os.close(handle)


@pytest.mark.parametrize("key,remaining", [("system_tmp", 1.9), ("guest", 94), ("MemAvailable", 1)])
def test_observe_alerts_while_space_remains(job, monkeypatch, key, remaining):
    job.observe_seconds = 2
    job.command = []
    readings = iter([FREE, dict(FREE, **{key: int(remaining * guard.GIB)})])
    monkeypatch.setattr(guard, "sample", lambda paths: next(readings))
    monkeypatch.setattr(guard.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError):
        guard.run(job)


@pytest.mark.parametrize("profile,key", [("local", "guest"), ("local", "host"), ("kunpeng", "guest")])
def test_capacity_alert_keeps_baseline_and_last_interval(job, monkeypatch, capsys, profile, key):
    job.profile = profile
    job.command, job.observe_seconds = [], 60
    start = dict(FREE, host=50 * guard.GIB) if profile == "local" else FREE
    drop = LIMITS[profile]["max_growth_gib"] * guard.GIB
    middle = dict(start, **{key: start[key] - drop + 1})
    last = dict(start, **{key: start[key] - drop})
    samples = iter([start, middle, last])
    monkeypatch.setattr(guard, "sample", lambda paths: next(samples))
    monkeypatch.setattr(guard.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="dropped"):
        guard.run(job)
    event = json.loads(capsys.readouterr().err)
    assert event["event"] == "capacity_alert" and key in event["reason"]
    assert [event[k]["bytes"] for k in ("initial", "previous", "current")] == [start, middle, last]
    assert all(event[k]["unix_time"] > 0 for k in ("initial", "previous", "current"))
    assert not list(job.root.iterdir())


def test_capacity_alert_before_first_healthy_sample(job, monkeypatch, capsys):
    job.command, job.observe_seconds = [], 1
    low = dict(FREE, MemAvailable=0)
    monkeypatch.setattr(guard, "sample", lambda paths: low)
    with pytest.raises(RuntimeError, match="memory"):
        guard.run(job)
    event = json.loads(capsys.readouterr().err)
    assert event["initial"] is None and event["previous"] is None
    assert event["current"]["bytes"] == low


def test_separate_tmp_growth_alarm(monkeypatch, capsys):
    from types import SimpleNamespace
    paths = {k: SimpleNamespace(stat=lambda d=d: SimpleNamespace(st_dev=d))
             for k, d in (("guest", 1), ("system_tmp", 2))}
    readings = iter([FREE, dict(FREE, system_tmp=FREE["system_tmp"] - guard.GIB)])
    monkeypatch.setattr(guard, "sample", lambda paths: next(readings))
    monkeypatch.setattr(guard.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="temporary filesystem free space dropped"):
        guard.observe(paths, LIMITS["local"], 2)
    alert = json.loads(capsys.readouterr().err)
    assert alert["initial"] == alert["previous"]
    assert alert["current"]["bytes"]["system_tmp"] == FREE["system_tmp"] - guard.GIB


@pytest.mark.parametrize("extra", [["0"], ["-1"], ["1", "--wait-lock", "1"], ["1", "--check"],
                                    ["1", "--", "false"]])
def test_observe_rejects_other_modes(tmp_path, extra):
    result = subprocess.run([sys.executable, "-B", guard.__file__, "--root", str(tmp_path),
                             "--work-dir", str(tmp_path), "--observe-seconds", *extra],
                            capture_output=True)
    assert result.returncode == 2


def test_scratch_lock_exit(job):
    job.command[-1] = """import os, sys
assert os.environ['GOMAXPROCS']=='2'
assert os.environ['TMPDIR']==os.environ['GOTMPDIR']==os.path.dirname(os.environ['GOCACHE'])
assert os.path.isdir(os.environ['TMPDIR'])
sys.exit(6)"""
    handle = os.open(job.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="lock"):
            guard.run(job)
    finally:
        os.close(handle)
    assert guard.run(job) == 6
    assert not list(job.root.iterdir())


def test_runtime_pressure_cleans_scratch(job, monkeypatch):
    settings = job.root / "limits.json"
    settings.write_text(json.dumps({"local": dict(LIMITS["local"], interval_seconds=0.1)}))
    monkeypatch.setattr(guard, "POLICY", settings)
    samples = iter([FREE, dict(FREE, MemAvailable=0)])
    monkeypatch.setattr(guard, "sample", lambda paths: next(samples))
    job.command[-1] = "import time; time.sleep(20)"
    with pytest.raises(RuntimeError, match="memory"):
        guard.run(job)
    assert list(job.root.iterdir()) == [settings]


def test_lock_wait_keeps_lock_until_job_exits(job, monkeypatch):
    job.wait_lock = 5
    with_lock = os.open(job.root, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(with_lock, fcntl.LOCK_EX)
    samples = []

    def check_exclusion(paths):
        probe = os.open(job.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        samples.append(True)
        return FREE

    monkeypatch.setattr(guard, "sample", check_exclusion)
    release = threading.Timer(0.1, os.close, args=(with_lock,))
    release.start()
    try:
        assert guard.run(job) == 0
    finally:
        release.join()
    assert len(samples) >= 2


def test_lock_wait_never_retries_resource_failure(job, monkeypatch):
    job.wait_lock = 5
    samples = iter([dict(FREE, MemAvailable=0)])
    monkeypatch.setattr(guard, "sample", lambda paths: next(samples))
    job.command[-1] = "raise AssertionError('must not start')"
    with pytest.raises(RuntimeError, match="memory"):
        guard.run(job)
    assert not list(job.root.iterdir())


def test_busy_timeout_does_not_start_command(job, monkeypatch):
    job.wait_lock = 1
    monkeypatch.setattr(guard, "sample", lambda paths: pytest.fail("sampled before acquiring lock"))
    handle = os.open(job.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="lock wait expired"):
            guard.run(job)
    finally:
        os.close(handle)
    assert not list(job.root.iterdir())


def dev(task, name):
    directory = task / name
    run = directory / "run-example"
    run.mkdir(parents=True)
    (directory / "result.json").write_text(json.dumps({"work_dir": str(run)}))
    (run / "scores.json").write_text('{"context":{"split":"dev","corpus_sha256":"a"},"projects":{"p":"complete"}}')
    (run / "summary.json").write_text("{}")
    index = run / "analysis/p/index.json"
    (run / "projects.csv").write_text(f"status,index\ncomplete,{index}\n")
    for sub in ("analysis", "build"):
        (run / sub).mkdir()
        (run / sub / "file").write_bytes(b"x" * 12000)
    index.parent.mkdir()
    index.write_text("{}")
    time.sleep(0.02)
    return directory


@pytest.fixture
def pair(tmp_path):
    task = tmp_path / "case"
    old, new = dev(task, "dev-first"), dev(task, "dev-last")
    (task / "交接.md").write_text(f"{old} -> {new}\n")
    return old, new, old / "run-example"


def test_reversible_archive(pair):
    old, new, run = pair
    assert not archive_dev.archive(old, new, False)["applied"]
    assert (run / "analysis/file").exists()
    result = archive_dev.archive(old, new, True)
    with tarfile.open(result["archive"]) as tar:
        for sub in ("build", "analysis"):
            assert tar.extractfile(sub + "/file").read() == b"x" * 12000
            assert not (run / sub).exists()
            assert (new / "run-example" / sub / "file").is_file()
    for name in ("scores.json", "summary.json", "projects.csv"):
        assert (run / name).is_file()


@pytest.mark.parametrize("reason", ["symlink", "validation", "same", "changed", "verify", "baseline"])
def test_preserve_on_failure(pair, monkeypatch, reason):
    old, new, run = pair
    if reason == "symlink":
        (run / "build/link").symlink_to(new, target_is_directory=True)
    elif reason == "validation":
        (run / "scores.json").write_text('{"context":{"split":"validation","corpus_sha256":"a"}}')
    elif reason == "same":
        old = new
    elif reason == "changed":
        time.sleep(0.02)
        (run / "analysis/file").write_text("new")
    elif reason == "baseline":
        old.parent.rename(old.parent.parent / "00")
        old = old.parent.parent / "00" / old.name
        new = old.parent / new.name
        run = old / run.name
    else:
        real = subprocess.run
        def fail_compare(cmd, **kw):
            if "-dzf" in cmd:
                raise subprocess.CalledProcessError(1, cmd)
            return real(cmd, **kw)
        monkeypatch.setattr(subprocess, "run", fail_compare)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        archive_dev.archive(old, new, True)
    assert (run / "analysis/file").exists() and (run / "build/file").exists()
    assert not (run / "details.tar.gz").exists()


@pytest.mark.parametrize("failure", ["substring", "empty_tree", "missing_index", "during_archive"])
def test_retained_details_are_required(pair, monkeypatch, failure):
    old, new, run = pair
    handoff = old.parent / "交接.md"
    kept = new / "run-example"
    index = kept / "analysis/p/index.json"
    if failure == "substring":
        handoff.write_text(f"{old} -> {new}-retired")
    elif failure == "empty_tree":
        (kept / "build/file").unlink()
        handoff.touch()
    elif failure == "missing_index":
        index.unlink()
        handoff.touch()
    else:
        real = subprocess.run
        def changed(cmd, **kw):
            result = real(cmd, **kw)
            if "-dzf" in cmd:
                index.unlink()
            return result
        monkeypatch.setattr(subprocess, "run", changed)
    with pytest.raises(ValueError):
        archive_dev.archive(old, new, True)
    assert (run / "analysis/file").exists() and (run / "build/file").exists()
    assert not (run / "details.tar.gz").exists()


@pytest.fixture
def integrations(tmp_path):
    old = dev(tmp_path / "reports/I2", "dev-old")
    kept = dev(tmp_path / "external/I3", "dev-new")
    previous = {}
    for output in (old, kept):
        run = output / "run-example"
        context = dict(split="dev", corpus_sha256="a", toolchain="go", scoring="v1",
                       build_context={"cgo": False}, engine_sha256=output.name)
        (run / "scores.json").write_text(json.dumps(dict(context=context, projects={"p": "complete"})))
        (output / "assets.json").write_text(json.dumps(dict(context=context, audit={"totals": {}})))
        (output / "result.json").write_text(json.dumps(dict(
            work_dir=str(run), context=context, projects=1, statuses={"complete": 1},
            baseline=str(old / "run-example/scores.json"),
            comparison=dict(baseline_context=previous, paired=1, lost=0, newly_unsupported=0, changed_origin=0))))
        (run / "summary.json").write_text((output / "result.json").read_text())
        previous = context
    handoff = tmp_path / "reports/I3/交接.md"
    handoff.parent.mkdir()
    handoff.write_text(f"{old} -> {kept}\n")
    return old, kept, handoff


def test_cross_integration_requires_explicit_handover(integrations):
    old, kept, handoff = integrations
    with pytest.raises(ValueError):
        archive_dev.archive(old, kept, False)
    result = archive_dev.archive(old, kept, False, handoff)
    assert not result["applied"] and (old / "run-example/analysis").is_dir()
    result = archive_dev.archive(old, kept, True, handoff)
    with tarfile.open(result["archive"]) as saved:
        assert saved.extractfile("analysis/file").read() == b"x" * 12000
    assert (kept / "run-example/analysis/file").is_file()
    assert (old / "run-example/scores.json").is_file()


@pytest.mark.parametrize("reason", [
    "wrong_pair", "wrong_baseline", "wrong_score", "wrong_context", "missing_audit",
    "incomplete", "changed", "wrong_handover", "symlink", "wrong_split", "stale", "lost", "moved",
])
def test_cross_integration_preserves_inputs(integrations, reason):
    old, kept, handoff = integrations
    path = kept / "result.json"
    result = json.loads(path.read_text())
    if reason == "wrong_pair":
        handoff.write_text(f"{old} -> {kept}-other")
    elif reason == "wrong_baseline":
        result["baseline"] = str(old / "other/scores.json")
    elif reason == "wrong_score":
        result["comparison"]["baseline_context"]["engine_sha256"] = "other"
    elif reason == "wrong_context":
        for name in ("assets.json", "run-example/scores.json"):
            data = json.loads((kept / name).read_text())
            data["context"]["build_context"]["cgo"] = True
            (kept / name).write_text(json.dumps(data))
        result["context"]["build_context"]["cgo"] = True
    elif reason == "missing_audit":
        (kept / "assets.json").write_text("{}")
    elif reason == "incomplete":
        result["statuses"] = {"error": 1}
    elif reason == "changed":
        time.sleep(0.02)
        (old / "run-example/analysis/file").write_bytes(b"x")
    elif reason == "wrong_handover":
        handoff = handoff.rename(handoff.with_name("draft.md"))
    elif reason == "symlink":
        link = kept / "assets.json"
        link.rename(kept / "linked")
        link.symlink_to(kept / "linked")
    elif reason == "wrong_split":
        (kept / "run-example/scores.json").write_text('{"context":{"split":"validation"}}')
    elif reason == "lost":
        result["comparison"]["lost"] = 1
    elif reason == "moved":
        result["comparison"]["changed_origin"] = 1
    elif reason == "stale":
        time.sleep(0.02)
        path.touch()
    if reason not in {"changed", "stale"}:
        path.write_text(json.dumps(result))
        (kept / "run-example/summary.json").write_text(path.read_text())
        handoff.touch()
    with pytest.raises(ValueError):
        archive_dev.archive(old, kept, True, handoff)
    for output in (old, kept):
        assert (output / "run-example/analysis/file").exists()
        assert (output / "run-example/build/file").exists()
        assert not (output / "run-example/details.tar.gz").exists()
