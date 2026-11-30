"""Unit tests for v7.2 go_verify_gate (orthogonal pkg/repo gates, timeout cleanup, render-guard) and plan9_verify_entries."""

import json
import os
from pathlib import Path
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


def test_pkg_gate_stage_fast_and_auto_compat_go(tmp_path):
    proj = tmp_path / "proj"
    (proj / "subpkg").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    fake_go_16 = tmp_path / "go1.16"
    fake_go_16.write_text("#!/bin/sh\necho go version go1.16.15 linux/arm64\n", encoding="utf-8")
    fake_go_16.chmod(0o755)
    pf = work / "preflight.json"
    pf.write_text(json.dumps({
        "host": {"tools": {"compat_go": str(fake_go_16), "go_installations": [{"path": str(fake_go_16), "version": "go version go1.16.15 linux/arm64"}]}},
        "project": {"build_system": {"go_mod": {"go_version": "1.16"}}, "build_tags": {"detected_negative_tags": ["noasm"]}},
    }), encoding="utf-8")

    # stage fast skips -race and negative tags
    r_fast = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "pkg",
         "--stage", "fast", "--test-run", "TestDiff", "--project-root", str(proj),
         "--work-dir", str(work), "--pkg", "subpkg", "--preflight", str(pf), "--dry-run"],
        capture_output=True, text=True, timeout=30,
    )
    assert r_fast.returncode == 0
    fast_doc = json.loads(r_fast.stdout)
    assert fast_doc["stage"] == "fast"
    fast_steps = {s["name"]: s for s in fast_doc["planned_steps"]}
    assert "arm64_test_fast" in fast_steps and "arm64_test_short_race" not in fast_steps
    assert "neg_noasm_test_short" not in fast_steps
    assert "TestDiff" in fast_steps["arm64_test_fast"]["cmd"]

    # repo auto-enables compat_go from preflight when go.mod <= compat_go
    r_repo = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "repo",
         "--project-root", str(proj), "--work-dir", str(work), "--preflight", str(pf), "--dry-run"],
        capture_output=True, text=True, timeout=30,
    )
    assert r_repo.returncode == 0
    repo_doc = json.loads(r_repo.stdout)
    assert repo_doc["compat_go"] == str(fake_go_16)
    assert any(s["name"] == "compat_go_build_all" for s in repo_doc["planned_steps"])

    # If go.mod requires newer Go (1.22), auto-compat_go skips 1.16 automatically!
    pf.write_text(json.dumps({
        "host": {"tools": {"compat_go": str(fake_go_16), "go_installations": [{"path": str(fake_go_16), "version": "go version go1.16.15 linux/arm64"}]}},
        "project": {"build_system": {"go_mod": {"go_version": "1.22"}}, "build_tags": {"detected_negative_tags": ["noasm"]}},
    }), encoding="utf-8")
    r_repo2 = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "repo",
         "--project-root", str(proj), "--work-dir", str(work), "--preflight", str(pf), "--dry-run"],
        capture_output=True, text=True, timeout=30,
    )
    repo_doc2 = json.loads(r_repo2.stdout)
    assert repo_doc2["compat_go"] is None


def test_profile_surface_selection_and_parsers():
    targets = [
        {"path": "codec/encode_amd64.s", "text_symbols": ["·encodeBlockAsm"]},
        {"path": "codec/decode_amd64.s", "text_symbols": ["·decodeStreamAsm"]},
    ]
    benches = ["BenchmarkRandomEncodeBlock1MB", "BenchmarkStreamDecode1MB", "BenchmarkMisc"]
    selected, per_t = go_verify_gate.select_covering_benchmarks(targets, benches)
    assert "BenchmarkRandomEncodeBlock1MB" in selected
    assert "BenchmarkStreamDecode1MB" in selected
    assert "BenchmarkStreamDecode1MB" in per_t["codec/decode_amd64.s"]

    cov = go_verify_gate.parse_coverprofile(
        "mode: set\nexample.com/codec/dec_other.go:10.1,20.2 5 3\nexample.com/codec/unused.go:1.1,2.1 2 0\n"
    )
    assert cov["example.com/codec/dec_other.go"] == (5, 5)
    assert cov["example.com/codec/unused.go"] == (0, 2)

    pp = go_verify_gate.parse_pprof_top(
        "Showing top 2 nodes\n      1.20s 40.00% 40.00%      1.50s 50.00%  example.com/codec.decodeGo\n"
    )
    assert len(pp) == 1 and pp[0]["cum_pct"] == 50.0 and pp[0]["func"].endswith("decodeGo")


def test_compute_repo_parallelism_and_oom_detection(monkeypatch):
    orig_read_text = Path.read_text
    meminfo_kb = {"val": 7480868}

    def fake_read_text(self, *args, **kwargs):
        if self == Path("/proc/meminfo"):
            return f"MemTotal:       15020832 kB\nMemAvailable:    {meminfo_kb['val']} kB\n"
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)

    meminfo_kb["val"] = 5242880
    assert go_verify_gate.compute_repo_parallelism() == (1, 1)
    meminfo_kb["val"] = 7480868
    assert go_verify_gate.compute_repo_parallelism() == (1, 2)
    meminfo_kb["val"] = 16777216
    assert go_verify_gate.compute_repo_parallelism() == (2, 4)
    assert go_verify_gate.compute_repo_parallelism(override=3) == (3, 3)

    plan_steps = {
        s["name"]: s
        for s in go_verify_gate.build_repo_plan("go", ["noasm"], parallel=2, timeout_sec=900, full_parallel=1)
    }
    assert "900s" in plan_steps["arm64_test_short_race"]["cmd"]
    assert plan_steps["arm64_test_short_race"]["timeout"] == 930

    assert go_verify_gate.detect_oom_killed_packages(
        "ok  \texample.com/ok\t0.1s\nsignal: killed\nFAIL\texample.com/zip\t27.430s\n"
    ) == ["example.com/zip"]
    assert go_verify_gate.detect_oom_killed_packages(
        "--- FAIL: TestX (0.01s)\nsignal: killed\nFAIL\texample.com/zip\t1.0s\n"
    ) == []
    assert go_verify_gate.detect_oom_killed_packages(
        "signal: killed\nFAIL\texample.com/zip [build failed]\n"
    ) == []
    assert go_verify_gate.detect_oom_killed_packages(
        "FAIL\texample.com/zip\t1.0s\n"
    ) == []


def test_repo_gate_oom_auto_recovery(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    work = tmp_path / "work"
    work.mkdir()

    fake_go = tmp_path / "fake-go"
    fake_go.write_text(
        "#!/bin/sh\n"
        "args=\"$*\"\n"
        "case \"$args\" in\n"
        "  *\"test -count=1 -p 2\"*\"./...\"*)\n"
        "    printf 'ok  \\texample.com/ok\\t0.100s\\n'\n"
        "    if [ \"${FAKE_REAL_FAIL:-0}\" = \"1\" ]; then\n"
        "      printf -- '--- FAIL: TestRealBug (0.01s)\\n'\n"
        "    fi\n"
        "    printf 'signal: killed\\nFAIL\\texample.com/heavy\\t12.300s\\n'\n"
        "    exit 1\n"
        "    ;;\n"
        "  *\"test -count=1 -p 1\"*\"example.com/heavy\"*)\n"
        "    printf 'ok  \\texample.com/heavy\\t0.200s\\n'\n"
        "    exit 0\n"
        "    ;;\n"
        "  *)\n"
        "    printf 'ok\\n'\n"
        "    exit 0\n"
        "    ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_go.chmod(0o755)

    r_ok = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "repo",
         "--project-root", str(proj), "--work-dir", str(work),
         "--go", str(fake_go), "--parallel", "2", "--no-compat-go"],
        capture_output=True, text=True, timeout=30,
    )
    assert r_ok.returncode == 0
    doc_ok = json.loads(r_ok.stdout)
    assert doc_ok["passed"] is True
    assert doc_ok["oom_recovered"] is True
    step_names = [s["name"] for s in doc_ok["steps"]]
    assert "oom_retry_arm64_test_full_norace" in step_names
    assert "arm64_test_short_race" in step_names
    retry_step = next(s for s in doc_ok["steps"] if s["name"] == "oom_retry_arm64_test_full_norace")
    assert retry_step["passed"] is True

    # Real --- FAIL: must never be retried as OOM
    env_fail = dict(os.environ)
    env_fail["FAKE_REAL_FAIL"] = "1"
    r_fail = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "repo",
         "--project-root", str(proj), "--work-dir", str(work),
         "--go", str(fake_go), "--parallel", "2", "--no-compat-go"],
        capture_output=True, text=True, timeout=30, env=env_fail,
    )
    assert r_fail.returncode == 1
    doc_fail = json.loads(r_fail.stdout)
    assert doc_fail["passed"] is False
    assert doc_fail["oom_recovered"] is False
    assert not any(s["name"].startswith("oom_retry_") for s in doc_fail["steps"])


def test_abba_noise_band_and_evaluate_candidate():
    left = [
        {"sub3pct": 1000.0, "sub2ns": 5.0, "real_slow": 1000.0, "fast": 100.0}
        for _ in range(6)
    ]
    right = [
        {"sub3pct": 1018.5, "sub2ns": 5.8, "real_slow": 1080.0, "fast": 70.0}
        for _ in range(6)
    ]
    cmp_res = plan9_verify_entries.compare(left, right)
    assert cmp_res["sub3pct"]["effect"] == "unclear" and cmp_res["sub3pct"]["within_noise"] is True
    assert cmp_res["sub2ns"]["effect"] == "unclear" and cmp_res["sub2ns"]["within_noise"] is True
    assert cmp_res["real_slow"]["effect"] == "slower"
    assert cmp_res["fast"]["effect"] == "faster"

    # 1. Strict win (with sub-noise neutral items)
    ok_strict, reason_strict, _, micro_strict = plan9_verify_entries.evaluate_candidate({
        "a": {"effect": "faster", "median_baseline_ns": 500.0, "paired_median_ratio": 0.70, "abs_delta_ns": -150.0},
        "b": {"effect": "unclear", "median_baseline_ns": 200.0, "paired_median_ratio": 1.015, "abs_delta_ns": 3.0},
    })
    assert ok_strict and reason_strict == "strict_win" and micro_strict == []

    # 2. Decisive geomean win with single isolated bottom-quartile micro-outlier (n >= 4)
    suite_micro = {
        f"w{i}": {"effect": "faster", "median_baseline_ns": 10000.0, "paired_median_ratio": 0.60, "abs_delta_ns": -4000.0}
        for i in range(9)
    }
    suite_micro["tiny_wrapper"] = {
        "effect": "slower", "median_baseline_ns": 100.0, "paired_median_ratio": 1.20, "abs_delta_ns": 20.0,
    }
    ok_micro, reason_micro, gm_micro, micro_list = plan9_verify_entries.evaluate_candidate(suite_micro)
    assert ok_micro and reason_micro == "geomean_win_with_micro_outlier" and gm_micro < 0.90
    assert micro_list == ["tiny_wrapper"]

    # 3. Large workload regression must still be strictly rejected
    suite_large_reg = dict(suite_micro)
    del suite_large_reg["tiny_wrapper"]
    suite_large_reg["large_reg"] = {
        "effect": "slower", "median_baseline_ns": 20000.0, "paired_median_ratio": 1.15, "abs_delta_ns": 3000.0,
    }
    ok_large, reason_large, _, _ = plan9_verify_entries.evaluate_candidate(suite_large_reg)
    assert not ok_large and reason_large == "rejected"

    # 4. Small suite (<4 workloads) with material regression must be rejected
    ok_small, reason_small, _, _ = plan9_verify_entries.evaluate_candidate({
        "a": {"effect": "faster", "median_baseline_ns": 10000.0, "paired_median_ratio": 0.50, "abs_delta_ns": -5000.0},
        "b": {"effect": "faster", "median_baseline_ns": 10000.0, "paired_median_ratio": 0.50, "abs_delta_ns": -5000.0},
        "c": {"effect": "slower", "median_baseline_ns": 100.0, "paired_median_ratio": 1.20, "abs_delta_ns": 20.0},
    })
    assert not ok_small and reason_small == "rejected"


def test_operator_report_scan_dir_deduplicates_screen_and_final(tmp_path):
    vdir = tmp_path / "verify"
    (vdir / "kern_screen").mkdir(parents=True)
    (vdir / "kern_final").mkdir(parents=True)
    (vdir / "kern_fail_screen").mkdir(parents=True)

    screen_doc = {
        "schema_version": 1,
        "entries": [{
            "entry": "Sum64",
            "package_dir": "hashpkg",
            "logs": str(vdir / "kern_screen"),
            "baseline": "go-base",
            "selected": "go-base",
            "variants": {
                "go-base": {"migration": "baseline", "functional": "passed", "performance": "已采用"},
                "arm64-scalar": {
                    "migration": "standard-kernel", "functional": "passed", "performance": "已测未采用",
                    "measurements": {
                        "BenchmarkSum/Old": {
                            "median_baseline_ns": 200.0, "median_candidate_ns": 160.0,
                            "paired_median_ratio": 0.80, "p": 0.03, "effect": "faster",
                        },
                    },
                },
            },
        }],
    }
    final_doc = {
        "schema_version": 1,
        "entries": [{
            "entry": "Sum64",
            "package_dir": "hashpkg",
            "logs": str(vdir / "kern_final"),
            "baseline": "go-base",
            "selected": "arm64-scalar",
            "variants": {
                "go-base": {"migration": "baseline", "functional": "passed", "performance": "已测未采用"},
                "arm64-scalar": {
                    "migration": "standard-kernel", "functional": "passed", "performance": "已采用",
                    "geomean_ratio": 0.72, "selection_reason": "strict_win",
                    "measurements": {
                        "BenchmarkSum/FinalA": {
                            "median_baseline_ns": 1000.0, "median_candidate_ns": 720.0,
                            "paired_median_ratio": 0.72, "p": 0.002, "effect": "faster",
                        },
                    },
                },
            },
        }],
    }
    fail_doc = {
        "schema_version": 1,
        "entries": [{
            "entry": "FailedOp",
            "package_dir": "other",
            "logs": str(vdir / "kern_fail_screen"),
            "baseline": "go-base",
            "selected": None,
            "variants": {
                "go-base": {"migration": "baseline", "functional": "failed", "performance": "待验证"},
            },
        }],
    }
    (vdir / "kern_screen" / "results.json").write_text(json.dumps(screen_doc), encoding="utf-8")
    (vdir / "kern_final" / "results.json").write_text(json.dumps(final_doc), encoding="utf-8")
    (vdir / "kern_fail_screen" / "results.json").write_text(json.dumps(fail_doc), encoding="utf-8")

    out_md = tmp_path / "op_report.md"
    r = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "plan9_verify_entries.py"), "report",
         "--scan-dir", str(vdir), "--operator-report", str(out_md)],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0
    md = out_md.read_text(encoding="utf-8")
    assert "几何均值" in md
    assert "BenchmarkSum/FinalA" in md
    assert "BenchmarkSum/Old" not in md
    assert "0.720 (+28.0%)" in md
    assert "other/FailedOp" not in md


def test_load_variant_accepts_avo_route(tmp_path):
    (tmp_path / "pkg").mkdir()
    entry = {"entry": "Decode", "package_dir": "pkg"}
    v = plan9_verify_entries.load_variant(
        tmp_path,
        entry,
        {"id": "arm64-avo", "tree": ".", "migration": "avo"},
        baseline=False,
    )
    assert v["migration"] == "avo"
    assert v["perf_opt_in"] is True


def test_pkg_gate_repeatable_asm_file_and_state_aligned_operator_report(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / "subpkg").mkdir(parents=True)
    work = tmp_path / "work"
    (work / "build").mkdir(parents=True)
    asm_a = proj / "subpkg" / "a_arm64.s"
    asm_b = proj / "subpkg" / "b_arm64.s"
    asm_a.write_text(
        "// Code generated by c2plan9.py; DO NOT EDIT.\n//go:build arm64 && !noasm\n// +build arm64,!noasm\nTEXT ·fnA(SB), $0-8\n\tRET\n",
        encoding="utf-8",
    )
    asm_b.write_text(
        "//go:build arm64 && !noasm\n// +build arm64,!noasm\nTEXT ·fnB(SB), $0-8\n\tRET\n",
        encoding="utf-8",
    )

    # CLI pkg --dry-run accepts repeatable --asm-file
    r_dry = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "go_verify_gate.py"), "pkg",
         "--project-root", str(proj), "--work-dir", str(work), "--pkg", "subpkg",
         "--asm-file", "subpkg/a_arm64.s", "--asm-file", "subpkg/b_arm64.s", "--dry-run"],
        capture_output=True, text=True, timeout=30,
    )
    assert r_dry.returncode == 0
    dry_doc = json.loads(r_dry.stdout)
    assert dry_doc["asm_files"] == ["subpkg/a_arm64.s", "subpkg/b_arm64.s"]

    # verify_asm_and_nm inspects multiple files in one go test -c + nm pass
    compile_calls = []

    def fake_run_step(name, cmd, cwd, env, timeout):
        if name == "nm_compile_testbin":
            compile_calls.append(cmd)
            out_bin = Path(cmd[cmd.index("-o") + 1])
            out_bin.write_bytes(b"ELF")
        return {"name": name, "cmd": cmd, "rc": 0, "elapsed_s": 0.01, "passed": True, "timed_out": False, "output_tail": ""}

    nm_stdout = ["00001000 T example.com/proj/subpkg.fnA.abi0\n00002000 T example.com/proj/subpkg.fnB.abi0\n"]

    class _FakeSub:
        def __init__(self, stdout):
            self.stdout = stdout

    monkeypatch.setattr(go_verify_gate, "run_step", fake_run_step)
    monkeypatch.setattr(go_verify_gate.subprocess, "run", lambda *a, **kw: _FakeSub(nm_stdout[0]))

    res = go_verify_gate.verify_asm_and_nm(
        "go", proj, work, "./subpkg", [Path("subpkg/a_arm64.s"), Path("subpkg/b_arm64.s")], [], 30,
    )
    assert len(compile_calls) == 1
    assert res["abi0_verified"] is True
    assert res["dual_tags_ok"] is True
    assert res["c2plan9_generated"] is False
    assert res["asm_results"]["subpkg/a_arm64.s"]["c2plan9_generated"] is True
    assert res["asm_results"]["subpkg/a_arm64.s"]["abi0_verified"] is True
    assert res["asm_results"]["subpkg/b_arm64.s"]["c2plan9_generated"] is False
    assert res["asm_results"]["subpkg/b_arm64.s"]["abi0_verified"] is True

    # Missing symbol in one file flips only that file's abi0_verified and overall abi0_verified
    nm_stdout[0] = "00001000 T example.com/proj/subpkg.fnA.abi0\n"
    res_miss = go_verify_gate.verify_asm_and_nm(
        "go", proj, work, "./subpkg", [Path("subpkg/a_arm64.s"), Path("subpkg/b_arm64.s")], [], 30,
    )
    assert res_miss["abi0_verified"] is False
    assert res_miss["asm_results"]["subpkg/a_arm64.s"]["abi0_verified"] is True
    assert res_miss["asm_results"]["subpkg/b_arm64.s"]["abi0_verified"] is False
    assert res_miss["asm_results"]["subpkg/b_arm64.s"]["missing_symbols"] == ["fnB"]

    # State-aligned operator_report marks mandatory-asm kept target properly while leaving rejected sibling untouched
    results_doc = {
        "schema_version": 1,
        "entries": [
            {
                "entry": "OpSingle",
                "package_dir": "subpkg",
                "logs": str(tmp_path / "l1"),
                "baseline": "go-base",
                "selected": "go-base",
                "variants": {
                    "go-base": {"migration": "baseline", "functional": "passed", "performance": "已采用"},
                    "arm64-neon": {
                        "migration": "c2plan9",
                        "functional": "passed",
                        "performance": "已测未采用",
                        "features": ["neon"],
                        "measurements": {
                            "BenchmarkOp/64B": {
                                "median_baseline_ns": 100.0,
                                "median_candidate_ns": 103.0,
                                "paired_median_ratio": 1.03,
                                "p": 0.01,
                                "effect": "slower",
                            }
                        },
                    },
                },
            },
            {
                "entry": "OpTwoCands",
                "package_dir": "subpkg",
                "logs": str(tmp_path / "l2"),
                "baseline": "go-base",
                "selected": "arm64-scalar",
                "variants": {
                    "go-base": {"migration": "baseline", "functional": "passed", "performance": "待验证"},
                    "arm64-scalar": {
                        "migration": "c2plan9",
                        "functional": "passed",
                        "performance": "已采用",
                        "measurements": {
                            "BenchmarkTwo/64B": {
                                "median_baseline_ns": 100.0,
                                "median_candidate_ns": 80.0,
                                "paired_median_ratio": 0.80,
                                "p": 0.002,
                                "effect": "faster",
                            }
                        },
                    },
                    "arm64-sve": {
                        "migration": "c2plan9",
                        "functional": "passed",
                        "performance": "已测未采用",
                        "measurements": {
                            "BenchmarkTwo/64B": {
                                "median_baseline_ns": 100.0,
                                "median_candidate_ns": 115.0,
                                "paired_median_ratio": 1.15,
                                "p": 0.002,
                                "effect": "slower",
                            }
                        },
                    },
                },
            },
        ],
    }
    state_doc = {"required_targets": [{"package": "subpkg", "status": "migrated", "selected_isa": "neon"}]}
    md_with_state = plan9_verify_entries.operator_report(results_doc, "ev", state_doc=state_doc)
    assert "| subpkg/OpSingle | arm64-neon |" in md_with_state
    assert "已接入（强制汇编约束） · rejected" in md_with_state
    # Sibling rejected when arm64-scalar won MUST stay 已测未采用
    sve_line = next(line for line in md_with_state.splitlines() if "| subpkg/OpTwoCands | arm64-sve |" in line)
    assert "已测未采用 · rejected" in sve_line
    # Without state_doc, standalone report preserves original 已测未采用
    md_no_state = plan9_verify_entries.operator_report(results_doc, "ev")
    single_line = next(line for line in md_no_state.splitlines() if "| subpkg/OpSingle | arm64-neon |" in line)
    assert "已测未采用 · rejected" in single_line

