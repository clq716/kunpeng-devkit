"""Persistent asset tests (kept for regression): recipe-embedded scripts and
the candidate-test factory (optimizations/tests/cases.json + 4 templates).

Both were never exercised before harness-P1 — these tests are their first
coverage and the standing regression.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from lib import common

SKILL = common.skill_root()
ASSETS = common.skill_assets()


# ---------- recipes' embedded executable scripts (4 integrate.py + gen_mirror.py) ----------

EMBEDDED = sorted((ASSETS / "optimizations" / "recipes").glob("*/integrate.py")) + \
    sorted((ASSETS / "optimizations" / "recipes").glob("*/gen_mirror.py"))


def test_recipe_embedded_scripts_exist():
    assert len(EMBEDDED) == 5, [p.name for p in EMBEDDED]


@pytest.mark.parametrize("script", EMBEDDED, ids=lambda p: p.parent.name + "/" + p.name)
def test_recipe_embedded_script_compiles(script):
    r = subprocess.run([sys.executable, "-B", "-m", "py_compile", str(script)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


GEN_MIRROR = [s for s in EMBEDDED if s.name == "gen_mirror.py"]


INTEGRATE = [s for s in EMBEDDED if s.name == "integrate.py"]
CRASH_ON_HELP = {"zstd-seqfused"}


@pytest.mark.parametrize("script", [s for s in INTEGRATE if s.parent.name not in CRASH_ON_HELP],
                         ids=lambda p: p.parent.name + "/" + p.name)
def test_recipe_embedded_script_help_or_usage(script):
    """--help when supported; otherwise argparse usage error also proves the
    CLI wiring is importable and alive (record which one)."""
    r = subprocess.run([sys.executable, "-B", str(script), "--help"],
                       capture_output=True, text=True, timeout=60)
    combined = (r.stdout + r.stderr).lower()
    # usage banner proves CLI liveness; rc 0 (argparse), 1 (print+exit), or
    # 2 (argparse error) are all acceptable presentations.
    assert "usage" in combined, f"no usage banner (rc={r.returncode})"


@pytest.mark.parametrize("script", [s for s in INTEGRATE if s.parent.name in CRASH_ON_HELP] + GEN_MIRROR,
                         ids=lambda p: p.parent.name + "/" + p.name)
@pytest.mark.xfail(reason="recorded problems: gen_mirror.py has no CLI parsing "
                          "(--help consumed as path); zstd-seqfused/integrate.py "
                          "crashes on --help (traceback inside main)",
                   strict=True)
def test_recipe_embedded_help_recorded_fails(script):
    r = subprocess.run([sys.executable, "-B", str(script), "--help"],
                       capture_output=True, text=True, timeout=60)
    combined = (r.stdout + r.stderr).lower()
    assert "usage" in combined and r.returncode in (0, 2)


# ---------- candidate-test factory: cases.json + render templates ----------

def _load_plan9_tests():
    sys.path.insert(0, str(SKILL / "scripts"))
    import plan9_tests
    return plan9_tests


def test_cases_catalog_loads():
    m = _load_plan9_tests()
    catalog, templates, asset_sha = m.load_assets()
    assert len(catalog["suites"]) == 28
    assert set(templates) == {"differential_test.go.tmpl", "benchmark_test.go.tmpl",
                              "writable_states.go.tmpl", "writable_calls.go.tmpl"}
    assert asset_sha


def test_select_matches_synthesized_u64_sum_semantics():
    """First-ever exercise of select(): a synthesized region semantics doc
    (the shape the match pipeline normally produces) must pick the u64-sum
    suite's boundary cases."""
    m = _load_plan9_tests()
    catalog, templates, asset_sha = m.load_assets()
    doc = {
        "schema_version": 1,
        "function_id": "harness-synth-u64sum",
        "regions": [{
            "id": "r0",
            "semantic_facts": {
                "operation": {"value": "sum", "evidence": "synthetic"},
                "element_bits": {"value": 64, "evidence": "synthetic"},
                "access": {"value": "contiguous", "evidence": "synthetic"},
                "dependency": {"value": "associative-reduction", "evidence": "synthetic"},
                "bounds": {"value": "bounded", "evidence": "synthetic"},
                "result": {"value": "sum-mod-2^64", "evidence": "synthetic"},
                "permits_empty": {"value": True, "evidence": "synthetic"},
            },
        }],
    }
    selection = m.select(doc, "r0", [], [], None, catalog, asset_sha)
    assert selection["family"] == "u64-sum", selection
    applicable = [c for c in selection.get("cases", []) if c.get("status") == "generate"]
    assert applicable, selection.get("cases")


def test_render_emits_differential_harness(tmp_path):
    """First-ever exercise of render(): the selection above must render the
    differential test + state adapters into a scratch project tree."""
    m = _load_plan9_tests()
    catalog, templates, asset_sha = m.load_assets()
    doc = {
        "schema_version": 1,
        "function_id": "harness-synth-u64sum",
        "regions": [{
            "id": "r0",
            "semantic_facts": {
                "operation": {"value": "sum", "evidence": "synthetic"},
                "element_bits": {"value": 64, "evidence": "synthetic"},
                "access": {"value": "contiguous", "evidence": "synthetic"},
                "dependency": {"value": "associative-reduction", "evidence": "synthetic"},
                "bounds": {"value": "bounded", "evidence": "synthetic"},
                "result": {"value": "sum-mod-2^64", "evidence": "synthetic"},
                "permits_empty": {"value": True, "evidence": "synthetic"},
            },
        }],
    }
    selection = m.select(doc, "r0", [], [], None, catalog, asset_sha)
    bindings = {
        "package_dir": "harnesssynth",
        "package": "harnesssynth",
        "test_name": "TestHarnessSynthU64Sum",
        "actual": "sumActual",
        "reference": "sumReference",
        "reference_evidence": "synthetic oracle for harness render smoke",
    }
    project = tmp_path / "proj"
    (project / "harnesssynth").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    manifest = m.render(selection, bindings, work, project,
                        catalog, templates, asset_sha)
    rendered = list((tmp_path / "work").rglob("*.go")) + \
        list(project.rglob("*_test.go"))
    assert manifest.get("differential_tests"), manifest
    assert rendered, "render produced no Go files"
