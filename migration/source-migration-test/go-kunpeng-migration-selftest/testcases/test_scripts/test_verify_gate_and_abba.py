"""Unit tests for v7.2 go_verify_gate (orthogonal pkg/repo gates, timeout cleanup, render-guard) and plan9_verify_entries."""

import json
import subprocess
import sys
import time

import pytest

from lib import common

SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))

import go_verify_gate  # noqa: E402
import plan9_verify_entries  # noqa: E402


def test_pkg_gate_forbids_wildcard_and_enforces_orthogonal_matrix(tmp_path):
    proj = tmp_path / "proj"
    (proj / "subpkg").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    pf = work / "preflight.json"
    pf.write_text(json.dumps({
        "project": {"build_tags": {"detected_negative_tags": ["noasm", "nounsafe"]}},
    }), encoding="utf-8")

    # Wildcard ./... must be rejected on pkg gate
    r_bad = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "pkg",
         "--project-root", str(proj), "--work-dir", str(work), "--pkg", "./...", "--dry-run"],
        capture_output=True, text=True, timeout=30,
    )
    assert r_bad.returncode == 2
    assert "forbids ./..." in r_bad.stderr

    r_ok = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "pkg",
         "--project-root", str(proj), "--work-dir", str(work), "--pkg", "subpkg",
         "--preflight", str(pf), "--dry-run"],
        capture_output=True, text=True, timeout=30,
    )
    assert r_ok.returncode == 0
    doc = json.loads(r_ok.stdout)
    steps = {s["name"]: s for s in doc["planned_steps"]}
    # pkg-only, never ./...
    for s in steps.values():
        assert "./..." not in s["cmd"]
        assert "./subpkg" in s["cmd"]
    # -race MUST pair with -short, and MUST NEVER run on negative tags
    assert "-short" in steps["arm64_test_short_race"]["cmd"]
    assert "-race" in steps["arm64_test_short_race"]["cmd"]
    assert "-race" not in steps["arm64_test"]["cmd"]
    for tag in ("noasm", "nounsafe"):
        test_step = steps[f"neg_{tag}_test_short"]
        assert "-short" in test_step["cmd"]
        assert "-race" not in test_step["cmd"]


def test_repo_gate_dry_run_safe_parallel_and_compat_go(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    pf = work / "preflight.json"
    pf.write_text(json.dumps({
        "project": {"build_tags": {"detected_negative_tags": ["noasmtest"]}},
    }), encoding="utf-8")

    assert 1 <= go_verify_gate.compute_safe_parallel() <= 4
    r = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "repo",
         "--project-root", str(proj), "--work-dir", str(work),
         "--preflight", str(pf), "--compat-go", "/opt/go1.16/bin/go", "--dry-run"],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0
    doc = json.loads(r.stdout)
    steps = {s["name"]: s for s in doc["planned_steps"]}
    assert "-race" not in steps["arm64_test_full_norace"]["cmd"]
    assert "-short" in steps["arm64_test_short_race"]["cmd"]
    assert "-race" in steps["arm64_test_short_race"]["cmd"]
    assert "-race" not in steps["neg_noasmtest_test_short_all"]["cmd"]
    assert steps["compat_go_build_all"]["strip_goroot"] is True


def test_run_step_timeout_kills_process_group(tmp_path):
    t0 = time.monotonic()
    res = go_verify_gate.run_step(
        "sleep_kill",
        [sys.executable, "-c", "import time; time.sleep(30)"],
        tmp_path,
        {"GOOS": "linux", "GOARCH": "arm64"},
        timeout_sec=1,
    )
    assert res["timed_out"] is True
    assert res["passed"] is False
    assert (time.monotonic() - t0) < 5.0


def test_operator_report_renders_v7_c2plan9_and_merges_specs(tmp_path):
    spec1 = tmp_path / "run1_results.json"
    spec2 = tmp_path / "run2_results.json"
    spec1.write_text(json.dumps({
        "schema_version": 1,
        "entries": [{
            "entry": "decodeSync",
            "package_dir": "zstd",
            "logs": "/tmp/run1",
            "baseline": "go-baseline",
            "selected": "arm64-neon",
            "variants": {
                "go-baseline": {"migration": "baseline", "functional": "passed", "performance": "已测未采用"},
                "arm64-neon": {
                    "migration": "c2plan9",
                    "functional": "passed",
                    "performance": "已采用",
                    "encoding": "c2plan9-batch",
                    "features": ["neon"],
                    "measurements": {
                        "BenchmarkDecode/16KB": {
                            "median_baseline_ns": 1000.0,
                            "median_candidate_ns": 650.0,
                            "paired_median_ratio": 0.65,
                            "p": 0.002,
                            "effect": "faster",
                        }
                    },
                },
            },
        }],
    }), encoding="utf-8")
    spec2.write_text(json.dumps({
        "schema_version": 1,
        "entries": [{
            "entry": "Sum64",
            "package_dir": "zstd/internal/xxhash",
            "logs": "/tmp/run2",
            "baseline": "go-baseline",
            "selected": "arm64-scalar",
            "variants": {
                "go-baseline": {"migration": "baseline", "functional": "passed", "performance": "已测未采用"},
                "arm64-scalar": {
                    "migration": "standard-kernel",
                    "functional": "passed",
                    "performance": "已采用",
                    "measurements": {
                        "BenchmarkSum/4KB": {
                            "median_baseline_ns": 500.0,
                            "median_candidate_ns": 400.0,
                            "paired_median_ratio": 0.80,
                            "p": 0.002,
                            "effect": "faster",
                        }
                    },
                },
            },
        }],
    }), encoding="utf-8")

    out_md = tmp_path / "operator_report.md"
    r = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "plan9_verify_entries.py"), "report",
         "--spec", str(spec1), "--spec", str(spec2), "--operator-report", str(out_md)],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0
    md = out_md.read_text(encoding="utf-8")
    assert "未发现已接入的算子候选" not in md
    assert "暂无同入口性能实测" not in md
    assert "zstd/decodeSync" in md
    assert "zstd/internal/xxhash/Sum64" in md
    assert "+35.00%" in md and "+20.00%" in md


def test_adaptive_early_stop_and_mode_defaults():
    assert plan9_verify_entries.MODE_DEFAULTS["screen"]["rounds"] == 3
    assert plan9_verify_entries.MODE_DEFAULTS["final"]["rounds"] == 6
    # Decisive win by geomean even when tiny workload is 0.98
    win_data = {
        "base": [{"16B": 10.0, "4KB": 100.0, "64KB": 1000.0} for _ in range(3)],
        "cand": [{"16B": 9.8, "4KB": 75.0, "64KB": 700.0} for _ in range(3)],
    }
    assert plan9_verify_entries._evaluate_adaptive_stop(win_data, "base", ["cand"]) == "decisive_win"
    # Decisive regression when geomean >= 1.05
    reg_data = {
        "base": [{"16B": 10.0, "4KB": 100.0} for _ in range(3)],
        "cand": [{"16B": 11.0, "4KB": 108.0} for _ in range(3)],
    }
    assert plan9_verify_entries._evaluate_adaptive_stop(reg_data, "base", ["cand"]) == "decisive_regression"
