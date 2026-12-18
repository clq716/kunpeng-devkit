#!/usr/bin/env python3
"""Archive the bulky trees of a superseded development run after handover."""
import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read_run(out):
    require(out.name.startswith(("dev-", "final-dev-")), f"not a development output: {out}")
    run = Path(json.loads((out / "result.json").read_text())["work_dir"])
    require(run.parent == out and run.name.startswith("run-") and run.resolve(strict=True) == run,
            f"unexpected run path: {run}")
    context = json.loads((run / "scores.json").read_text())["context"]
    require(context["split"] == "dev" and context["corpus_sha256"], "expected development scores")
    for name in ("summary.json", "projects.csv", "analysis", "build"):
        path = run / name
        require(path.resolve(strict=True) == path and path.stat().st_size > 0, f"missing or linked: {path}")
    return run, context["corpus_sha256"]


def inspect_trees(run, cutoff):
    size = 0
    device = run.stat().st_dev
    for name in ("analysis", "build"):
        tree = run / name
        require(tree.is_dir() and any(tree.iterdir()), f"empty or missing: {tree}")
        for base, dirs, files in os.walk(tree, onerror=raise_error):
            require(not Path(base).is_mount(), f"mounted directory: {base}")
            for item in [Path(base)] + [Path(base) / n for n in dirs + files]:
                info = item.lstat()
                require((stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                        and info.st_ctime_ns <= cutoff and info.st_dev == device,
                        f"linked, mounted, special or recently changed: {item}")
                if item == Path(base) or not stat.S_ISDIR(info.st_mode):
                    size += info.st_blocks * 512
    return size


def raise_error(error):
    raise error


def archive(old, current, apply):
    old, current = old.absolute(), current.absolute()
    require(all(p.resolve(strict=True) == p for p in (old, current)), "use unlinked absolute paths")
    task = old.parent
    require(current.parent == task and task.name not in {"00", "F1"}, "expected same non-baseline task")
    handoff = task / "交接.md"
    require(handoff.resolve(strict=True) == handoff and current.name in handoff.read_text(),
            "handover must name the retained run")
    run, corpus = read_run(old)
    kept, new_corpus = read_run(current)
    cutoff = handoff.stat().st_ctime_ns
    require(corpus == new_corpus and run.stat().st_ctime_ns < kept.stat().st_ctime_ns <= cutoff,
            "expected earlier run of the same corpus and an up-to-date handover")
    target = run / "details.tar.gz"
    require(not target.exists() and not target.is_symlink(), "archive already exists")
    size = inspect_trees(run, cutoff)
    result = dict(run=str(run), retained=str(kept), bytes_before=size, applied=apply)
    if not apply:
        return result
    require(shutil.rmtree.avoids_symlink_attacks, "safe tree removal unavailable")
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        pending = Path(tmp) / target.name
        subprocess.run(["tar", "-I", "gzip -1", "-cf", pending, "analysis", "build"], cwd=run, check=True)
        require(pending.stat().st_size < size, "archive would not save space")
        subprocess.run(["tar", "-dzf", pending], cwd=run, check=True)
        require(inspect_trees(run, cutoff) == size and handoff.stat().st_ctime_ns == cutoff, "run changed")
        with pending.open("rb") as fp:
            os.fsync(fp.fileno())
        os.link(pending, target)
        fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    for name in ("analysis", "build"):
        shutil.rmtree(run / name)
    return dict(result, archive=str(target), bytes_after=target.stat().st_blocks * 512)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path, help="superseded dev output containing result.json")
    parser.add_argument("--replaced-by", type=Path, required=True, help="retained dev output from the same task")
    parser.add_argument("--apply", action="store_true", help="verify archive against originals before retiring trees")
    args = parser.parse_args()
    try:
        print(json.dumps(archive(args.old, args.replaced_by, args.apply)))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Archive failed: {exc}")
