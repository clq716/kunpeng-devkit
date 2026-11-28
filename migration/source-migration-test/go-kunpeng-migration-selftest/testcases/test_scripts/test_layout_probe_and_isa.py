"""Unit tests for isa_lookup, go_layout_probe, plan9_flow, plan9_gc_safety, plan9_linked, plan9_verify_entries."""

import json
import subprocess
import sys

import pytest

from lib import common

SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))

import go_layout_probe  # noqa: E402
import isa_lookup  # noqa: E402
import plan9_flow  # noqa: E402
import plan9_gc_safety  # noqa: E402
import plan9_linked  # noqa: E402
import plan9_verify_entries  # noqa: E402


def test_isa_lookup_bom_free_and_cli():
    rows = isa_lookup.load_rows(isa_lookup.DEFAULT_CSV)
    assert len(rows) == 393
    assert "id" in rows[0] and rows[0]["id"] == "S01"

    r = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "isa_lookup.py"), "--op", "TZCNT", "--json"],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0
    doc = json.loads(r.stdout)
    assert doc["count"] >= 1


def test_go_layout_probe_format_header_and_plan9():
    doc = {
        "schema_version": 1,
        "package": "zstd",
        "pkg_name": "zstd",
        "structs": {
            "bitReader": {
                "name": "bitReader",
                "size": 48,
                "align": 8,
                "fields": [
                    {"name": "in", "offset": 0, "size": 24, "type": "[]uint8", "has_pointers": True},
                    {"name": "value", "offset": 24, "size": 8, "type": "uint64", "has_pointers": False},
                ],
            }
        },
    }
    hdr = go_layout_probe.format_defines(doc, "header")
    assert "#define BITREADER_SIZE 48" in hdr
    assert "#define BITREADER_IN_OFF 0 /* []uint8 (24B) [GC_PTR] */" in hdr
    p9 = go_layout_probe.format_defines(doc, "plan9")
    assert "#define BITREADER_VALUE_OFF 24 // uint64 (8B)" in p9


def test_flow_gc_safety_and_verify_entries_helpers():
    fn = {"regions": [{"kind": "linear"}], "edges": []}
    assert list(plan9_flow.guarded_regions(fn, [], {})) == []
    assert plan9_gc_safety.annotate_gc_pointer_writes({"nodes": [], "edges": []}) is None
    assert callable(plan9_linked.executable_segments) and callable(plan9_verify_entries.verify)


@pytest.mark.parametrize("script", [
    "c2plan9.py", "go_layout_probe.py", "go_verify_gate.py", "isa_lookup.py",
    "migration_workspace.py", "plan9_verify_entries.py", "preflight_scan.py", "state_manager.py",
])
def test_active_cli_help_smoke(script):
    r = subprocess.run([sys.executable, "-B", str(SCRIPTS / script), "--help"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    assert "usage:" in (r.stdout + r.stderr).lower()
