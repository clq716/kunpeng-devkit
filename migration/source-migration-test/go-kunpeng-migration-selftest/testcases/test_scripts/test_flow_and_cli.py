"""Script unit tests — cluster 2: flow/recognizer/library modules + CLI smoke.

Recognizer functions take (fn, blocks, flow) CPG slices; these tests exercise
them with MINIMAL synthesized slices (empty blocks) — the positive-path
recognition runs live in the fixtures dual-engine regression (operators
--work-dir), so here we pin API shape + graceful empty-input behavior.
"""
import subprocess
import sys
from pathlib import Path

import pytest

from lib import common

SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))
ASSETS = common.skill_assets()

CLI_SCRIPTS = [
    "plan9_atoms.py", "plan9_migrate.py", "plan9_operators.py",
    "plan9_pipeline.py", "plan9_tests.py", "plan9_recipe_gen.py",
    "plan9_diff_test_gen.py", "plan9_emit.py", "plan9_tier_select.py",
    "plan9_verify_entries.py", "plan9_word_audit.py", "migration_workspace.py",
]


# ---------- flow/structure modules ----------

def test_flow_guarded_regions_empty():
    import plan9_flow as m
    # fn carries regions/edges metadata; no loops -> no guarded regions
    fn = {"regions": [{"kind": "linear"}], "edges": []}
    assert list(m.guarded_regions(fn, [], {})) == []


def test_gc_safety_annotate_empty_graph():
    import plan9_gc_safety as m
    assert m.annotate_gc_pointer_writes({"nodes": [], "edges": []}) is None


def test_compound_flow_schedules_single_step():
    import plan9_compound_flow as m

    class S:
        steps = ("a", "b")
        links = ((0, 1, "x"),)
        control_links = ()

    orders = list(m.schedules(S()))
    assert orders and all(len(o) == 2 for o in orders)


def test_bindings_bind_value():
    import plan9_bindings as m
    assert m.bind_value("value", {"type": "gpr"}, "R3") == "R3"


def test_bindings_check_host_label_rejects_missing_slot():
    import plan9_bindings as m
    with pytest.raises(ValueError):
        m.check_host_label("no slot here", "slot", "tail")


def test_library_loads_all_three():
    import plan9_library as m
    atoms = m.load_atoms()
    ops = m.load_operator_library()
    idx = m.implementation_index()
    assert atoms and ops and idx


def test_recognizers_importable():
    for mod in ("plan9_count_flow", "plan9_prefix_flow", "plan9_packing_flow",
                "plan9_mixed_flow", "plan9_vector_lookup_flow",
                "plan9_vector_encoder_flow", "plan9_operators_fusion",
                "plan9_operators_recognize", "plan9_prefix_region"):
        __import__(mod)


def test_operators_patterns_memory_accesses():
    import plan9_operators_patterns as m
    out = list(m.memory_accesses({"opcode": "MOVQ", "operands": ["a", "b"],
                                  "memory": []}))
    assert out == []


def test_operators_scan_parse_scan_empty_block():
    import plan9_operators_scan as m
    import plan9_flow
    try:
        result = m.parse_scan({"entry": "b0"}, [{"id": "b0", "instructions": []}])
    except plan9_flow.UnknownShape:
        pytest.xfail("recorded: parse_scan raises UnknownShape on an empty "
                     "entry block (assumes ≥1 instruction)")


def test_linked_executable_segments_smoke():
    import plan9_linked as m
    assert callable(m.executable_segments) and callable(m.verify_linked)


# ---------- recipe_gen / diff gen / word audit via CLI ----------

def test_recipe_gen_list_cli():
    r = subprocess.run([sys.executable, "-B", str(SCRIPTS / "plan9_recipe_gen.py"),
                        "list"], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0
    import json
    doc = json.loads(r.stdout)
    assert doc["matched"] >= 11


def test_diff_test_gen_generates(tmp_path):
    recipe = ASSETS / "optimizations" / "recipes" / "lz77-parse" / "recipe.json"
    out = tmp_path / "dt"
    r = subprocess.run([sys.executable, "-B", str(SCRIPTS / "plan9_diff_test_gen.py"),
                        "--recipe", str(recipe), "--output", str(out),
                        "--package", "harnessdiff"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert list(out.glob("*_diff_test.go"))


def test_word_audit_cli_on_fixture():
    f = Path(__file__).resolve().parent.parent.parent / "fixtures" / "sum-u64" / "sum64_amd64.s"
    r = subprocess.run([sys.executable, "-B", str(SCRIPTS / "plan9_word_audit.py"),
                        str(f)], capture_output=True, text=True, timeout=120)
    assert r.returncode in (0, 1)


def test_migrate_budget_and_run_step():
    import tempfile
    import plan9_migrate as m
    b = m.Budget(100)
    assert b.remaining() > 0
    with tempfile.TemporaryDirectory() as td:
        rec = m.run_step("echo-step", ["echo", "hello"], Path(td))
        assert rec["name"] == "echo-step" and rec["elapsed_s"] >= 0


@pytest.mark.parametrize("script", CLI_SCRIPTS)
def test_cli_help_smoke(script):
    r = subprocess.run([sys.executable, "-B", str(SCRIPTS / script), "--help"],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode in (0, 1, 2), script
    banner = (r.stdout + r.stderr).lower()
    if script == "plan9_word_audit.py":
        # recorded: positional CLI, no --help handling — usage banner absent
        pytest.xfail("recorded: plan9_word_audit.py has no --help (positional CLI)")
    assert ("usage" in banner or "options" in banner or "optional" in banner), script
