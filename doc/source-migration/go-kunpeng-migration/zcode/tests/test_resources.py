"""Small isolated tests. No Windows volume, remote system or real session is modified."""
import argparse
import os
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tarfile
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


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(guard, "host_volume", lambda: None)
    monkeypatch.setattr(guard, "sample", lambda paths: FREE)
    return argparse.Namespace(profile="local", root=tmp_path, work_dir=tmp_path, check=False,
                              command=[sys.executable, "-B", "-c", ""])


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


def dev(task, name):
    directory = task / name
    run = directory / "run-example"
    run.mkdir(parents=True)
    (directory / "result.json").write_text(json.dumps({"work_dir": str(run)}))
    (run / "scores.json").write_text('{"context":{"split":"dev","corpus_sha256":"a"}}')
    (run / "summary.json").write_text("{}")
    (run / "projects.csv").write_text("header")
    for sub in ("analysis", "build"):
        (run / sub).mkdir()
        (run / sub / "file").write_bytes(b"x" * 12000)
    time.sleep(0.02)
    return directory


@pytest.fixture
def pair(tmp_path):
    task = tmp_path / "case"
    old, new = dev(task, "dev-first"), dev(task, "dev-last")
    (task / "交接.md").write_text(new.name)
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
