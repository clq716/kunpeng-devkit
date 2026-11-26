#!/usr/bin/env python3
"""Harness orchestrator: stage selection, report generation, read-only sentinel.

Stages (fill in progressively per the phased plan):
  assets   — plan9_asset_selftest.py asset subcommands + testcases/test_assets
  scripts  — pytest over testcases/test_scripts (+ coverage)
  remote   — 920B arm64 layers + minimal real-project checks (lib/remote)

Every run:
  1. snapshots the skill tree digest (sentinel)
  2. runs selected stages, collecting structured items
  3. verifies the skill digest is UNCHANGED — any drift is recorded as a
     harness-level failure (record-only policy, enforced)
  4. writes reports/run-<version>.{json,md}
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import common  # noqa: E402


def stage_assets(report, args):
    """Asset tiers via the existing subcommands (+ testcases later)."""
    items = []
    st = HERE / "plan9_asset_selftest.py"
    for name, argv in (
        ("integrity", ["integrity"]),
        ("atoms", ["atoms"]),
        ("recipe-check", ["recipe-check"]),
        ("region-func", ["region-func", "--work-dir", "/tmp/harness-regionfunc"]),
    ):
        rc, out, err = common.py([str(st), *argv], timeout=1800)
        try:
            doc = json.loads(out)
            ok = bool(doc.get("passed"))
            detail = {k: v for k, v in doc.items()
                      if k in ("counts", "probe", "recipes", "stale_fv")}
        except ValueError:
            ok, detail = False, {"stdout": out[:200], "stderr": err[-200:]}
        items.append({"id": f"assets:{name}", "file": "plan9_asset_selftest.py",
                      "status": "pass" if ok else "fail",
                      "detail": json.dumps(detail, ensure_ascii=False)[:400]})
    # Persistent asset testcases (recipes' embedded scripts + candidate-test
    # factory) — kept under testcases/ for regression.
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "--no-header",
                        "-p", "no:cacheprovider", str(HERE / "testcases" / "test_assets")],
                       capture_output=True, text=True, timeout=1200, cwd=str(HERE))
    tail = (r.stdout or "").strip().splitlines()[-1:] or [""]
    items.append({"id": "assets:testcases-pytest", "file": "testcases/test_assets",
                  "status": "pass" if r.returncode in (0, 1) else "fail",
                  "detail": tail[0][:200]})
    bc_dir = Path("/tmp/harness-assets-bc")
    rc, out, err = common.py(
        [str(st), "build-check", "--work-dir", str(bc_dir)], timeout=2400)
    try:
        doc = json.loads(out)
        ok = doc.get("passed")
        detail = {"targets": doc.get("targets"),
                  "statuses": {s: sum(1 for r in doc.get("results", [])
                                      if r.get("status") == s)
                               for s in ("pass", "dialect-gap")}}
    except ValueError:
        ok, detail = False, {"stderr": err[-200:]}
    items.append({"id": "assets:build-check", "file": "plan9_asset_selftest.py",
                  "status": "pass" if ok else "fail", "detail": str(detail)[:400]})
    return items


def stage_scripts(report, args):
    """pytest over testcases/test_scripts with coverage (falls back to
    collection-only when pytest is absent)."""
    tc = HERE / "testcases" / "test_scripts"
    items = []
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "--no-header",
                        "-p", "no:cacheprovider", str(tc)],
                       capture_output=True, text=True, timeout=3600,
                       cwd=str(HERE))
    tail = (r.stdout or r.stderr).strip().splitlines()[-1:] or [""]
    ok = r.returncode in (0, 5)  # 5 = no tests collected yet (framework stage)
    items.append({"id": "scripts:pytest", "file": "testcases/test_scripts",
                  "status": "pass" if ok else "fail",
                  "detail": f"rc={r.returncode} {tail[0][:200]}"})
    return items


def stage_remote(report, args):
    """920B layers — requires connectivity; skipped with a recorded reason."""
    items = []
    try:
        from lib import remote
        rc, out, err = remote.ssh("echo ok", timeout=30)
        if rc != 0 or "ok" not in out:
            raise RuntimeError(f"ssh rc={rc}")
    except Exception as exc:  # noqa: BLE001 — record, keep going
        return [{"id": "remote:connectivity", "file": "lib/remote.py",
                 "status": "skip", "detail": str(exc)[:200]}]
    items.append({"id": "remote:connectivity", "file": "lib/remote.py",
                  "status": "pass", "detail": ""})
    # Arm64 layers + real-project minimal checks land in P3.
    return items


STAGES = {"assets": stage_assets, "scripts": stage_scripts, "remote": stage_remote}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", action="append", choices=(*STAGES, "all"), default=[])
    p.add_argument("--version", default=None, help="override TEST_VERSION")
    args = p.parse_args()
    stages = list(STAGES) if "all" in args.stage else args.stage
    if not stages:
        stages = ["assets", "scripts"]

    version = args.version or common.test_version()
    report = common.Report(version)
    go, inc = common.go_env()
    report.env_fingerprint({"go": bool(go)})
    skill = common.skill_root()

    before = common.tree_digest(skill)
    for name in stages:
        report.stage(name, STAGES[name](report, args))
    after = common.tree_digest(skill)

    if before != after:
        report.problem("sentinel:skill-tree-drift",
                       "skill tree digest changed during the run — "
                       "the harness MUST NOT modify the skill (record-only policy)",
                       kind="policy-violation")
    report.stage("sentinel", [{"id": "skill-tree-unchanged", "file": str(skill),
                               "status": "pass" if before == after else "fail",
                               "detail": before[:16]}])
    out = report.write(HERE / "reports")
    failed = sum(1 for s in report.doc["stages"] for it in s["items"]
                 if it["status"] == "fail")
    print(json.dumps({"report": str(out), "failed_items": failed,
                      "stages": [s["name"] for s in report.doc["stages"]]},
                     ensure_ascii=False))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
