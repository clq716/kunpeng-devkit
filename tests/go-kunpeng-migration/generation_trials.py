"""Produce real sealed first-entry fixture inputs for offline generation tests."""

from pathlib import Path
import sys

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "tests")]

from plan9_tests import load_assets, render, select
from plan9_workspace import ref


def trial(ws, function, *, package, entry_file, entry, target):
    catalog, templates, sha = load_assets()
    facts = {"operation": "write-records", "element_bits": 8, "effects": "writes-state"}
    semantics = {"schema_version": 1, "function_id": function, "contract": {"semantic_facts": {
        key: {"value": value, "evidence": "The public entry writes caller-provided storage"}
        for key, value in facts.items()}}}
    selection = select(semantics, None, [], [32], None, catalog, sha)
    bindings = {"package": package, "package_dir": ".", "test_name": "TestEntry",
                "actual": "prepareActual", "reference": "prepareReference",
                "reference_evidence": "Compare the observable bytes of independent writable buffers",
                "writable_cases": [{"id": "positive", "scenario": "write", "length": 32, "seed": 1}]}
    fixture = render(selection, bindings, ws.root, ws.repo, catalog, templates, sha)
    manifest = ref(ws, fixture["manifest"])
    return {"entry": entry, "function_id": function, "package": package,
            "inputs": [manifest, *(row["source"] for row in fixture["overlays"])],
            "first_entry": {"file": entry_file, "symbol": entry, "implementation": {"file": target, "symbol": "candidate"},
                            "test": fixture["differential_tests"][0], "writable_fixture": manifest,
                            "overlays": fixture["overlays"]}}
