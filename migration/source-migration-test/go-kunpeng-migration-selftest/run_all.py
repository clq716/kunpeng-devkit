#!/usr/bin/env python3
"""Harness orchestrator (v7.1): stage selection, report generation, read-only sentinel.

Stages:
  assets   — plan9_asset_selftest.py (integrity + links-and-refs) + pytest testcases/test_assets
  scripts  — pytest over testcases/test_scripts (19/19 script modules + functional gates)
  remote   — rsync to 920B (/home/clq716/antigravity/selftest) & run ARM64 remote-verify

Every run snapshots the skill tree SHA-256 digest before and after execution:
any change inside go-kunpeng-migration/ triggers a sentinel failure.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import common  # noqa: E402


def stage_assets(report, args):
    items = []
    st = HERE / "plan9_asset_selftest.py"
    for name, argv in (
        ("integrity", ["integrity"]),
        ("links-and-refs", ["links-and-refs"]),
    ):
        rc, out, err = common.py([str(st), *argv], timeout=600)
        try:
            doc = json.loads(out)
            ok = bool(doc.get("passed")) and rc == 0
            detail = json.dumps(doc.get("counts") or doc.get("failures") or doc, ensure_ascii=False)[:350]
        except ValueError:
            ok, detail = False, (err or out)[-300:]
        items.append({"id": f"assets:{name}", "file": "plan9_asset_selftest.py",
                      "status": "pass" if ok else "fail", "detail": detail})

    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
         str(HERE / "testcases" / "test_assets")],
        capture_output=True, text=True, timeout=600, cwd=str(HERE),
    )
    tail = (r.stdout or r.stderr).strip().splitlines()[-1:] or [""]
    items.append({"id": "assets:testcases-pytest", "file": "testcases/test_assets",
                  "status": "pass" if r.returncode == 0 else "fail",
                  "detail": f"rc={r.returncode} {tail[0][:200]}"})
    return items


def stage_scripts(report, args):
    tc = HERE / "testcases" / "test_scripts"
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider", str(tc)],
        capture_output=True, text=True, timeout=1200, cwd=str(HERE),
    )
    tail = (r.stdout or r.stderr).strip().splitlines()[-1:] or [""]
    detail = f"rc={r.returncode} {tail[0][:240]}"
    if r.returncode != 0 and r.stdout:
        detail = r.stdout[-400:]
    return [{"id": "scripts:pytest", "file": "testcases/test_scripts",
             "status": "pass" if r.returncode == 0 else "fail", "detail": detail}]


def stage_remote(report, args):
    from lib import remote
    rc, out, err = remote.ssh("echo ok", timeout=20)
    if rc != 0 or "ok" not in out:
        return [{"id": "remote:connectivity", "file": "lib/remote.py",
                 "status": "skip", "detail": (err or out)[:200]}]

    remote_root = remote.REMOTE_BASE.rstrip("/")
    rc, _, err = remote.ssh(f"mkdir -p {remote_root}", timeout=20)
    if rc != 0:
        return [{"id": "remote:mkdir", "file": "lib/remote.py",
                 "status": "fail", "detail": err[:200]}]

    skill = common.skill_root()
    for src, dst in (
        (str(skill), f"{remote_root}/go-kunpeng-migration"),
        (str(HERE), f"{remote_root}/go-kunpeng-migration-selftest"),
    ):
        rc_r, _, err_r = remote.rsync(src + "/", dst + "/", delete=True, timeout=300)
        if rc_r != 0:
            return [{"id": "remote:rsync", "file": "lib/remote.py",
                     "status": "fail", "detail": err_r[:200]}]

    rc_v, out_v, err_v = remote.ssh(
        f"python3 -B {remote_root}/go-kunpeng-migration-selftest/plan9_asset_selftest.py remote-verify "
        f"--skill {remote_root}/go-kunpeng-migration "
        f"--fixtures {remote_root}/go-kunpeng-migration-selftest/fixtures "
        f"--work-dir {remote_root}/work",
        timeout=600,
    )
    try:
        doc = json.loads(out_v)
        ok = bool(doc.get("passed")) and rc_v == 0
        detail = json.dumps(doc, ensure_ascii=False)[:400]
    except ValueError:
        ok = False
        detail = (err_v or out_v)[-400:]

    return [{"id": "remote:arm64-verify", "file": "plan9_asset_selftest.py",
             "status": "pass" if ok else "fail", "detail": detail}]


STAGES = {"assets": stage_assets, "scripts": stage_scripts, "remote": stage_remote}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", action="append", choices=(*STAGES, "all"), default=[])
    p.add_argument("--version", default=None, help="override TEST_VERSION")
    args = p.parse_args()
    stages = list(STAGES) if "all" in args.stage else (args.stage or ["assets", "scripts"])

    version = args.version or common.test_version()
    report = common.Report(version)
    go, _ = common.go_env()
    report.env_fingerprint({"go": bool(go)})
    skill = common.skill_root()

    before = common.tree_digest(skill)
    for name in stages:
        report.stage(name, STAGES[name](report, args))
    after = common.tree_digest(skill)

    if before != after:
        report.problem(
            "sentinel:skill-tree-drift",
            "skill tree digest changed during the run — record-only sentinel violated",
            kind="policy-violation",
        )
    report.stage("sentinel", [{
        "id": "skill-tree-unchanged",
        "file": str(skill),
        "status": "pass" if before == after else "fail",
        "detail": before[:16],
    }])

    out = report.write(HERE / "reports")
    failed = sum(1 for s in report.doc["stages"] for it in s["items"] if it["status"] == "fail")
    print(json.dumps({
        "report": str(out),
        "failed_items": failed,
        "stages": [s["name"] for s in report.doc["stages"]],
    }, ensure_ascii=False))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
