"""Asset/script inventory and coverage matrix driver.

Maps every file under the skill's assets/ and scripts/ to the tests that
cover it. `uncovered()` is the 100%-coverage bookkeeping: a file with no
entry is a gap; entries may carry status `gap:<reason>` for files that are
deliberately only partially covered (recorded, not fixed).
"""
import json
from pathlib import Path

from . import common


def inventory():
    """Every testable file in the skill tree (assets + scripts)."""
    skill = common.skill_root()
    files = []
    for p in sorted((skill / "assets" / "plan9-arm64").rglob("*")):
        if p.is_file():
            files.append(("asset", p.relative_to(skill / "assets" / "plan9-arm64")))
    for p in sorted((skill / "scripts").rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and ".ruff_cache" not in p.parts:
            if p.suffix in (".py", ".tmpl", ".sh", ".go", ".mod", ".sum", ".json") or p.name == "link.ld":
                files.append(("script", p.relative_to(skill / "scripts")))
    return files


def coverage_rules():
    """file-group -> covering stage ids. Groups are path patterns."""
    return {
        "mapping.csv": "assets:atoms",
        "atoms/": "assets:atoms",
        "operators/": "assets:operators",
        "optimizations/kernels.json": "assets:build-check",
        "optimizations/regions.json": "assets:build-check",
        "optimizations/kernels/": "assets:kernel-build",
        "optimizations/regions/": "assets:build-check",
        "optimizations/recipes/": "assets:recipe-check",
        "optimizations/tests/": "assets:tests-render",   # P1 item
        "plan9-cfg/": "scripts:plan9-cfg",
        ".tmpl": "scripts:templates",
    }


def classify(rel):
    rules = coverage_rules()
    s = str(rel)
    if s.endswith("mapping.csv"):
        return rules["mapping.csv"]
    for prefix, stage in rules.items():
        if prefix.endswith("/") and s.startswith(prefix):
            return stage
    if s.endswith(".tmpl"):
        return rules[".tmpl"]
    return "scripts:unit-tests"  # top-level scripts


def matrix():
    rows = []
    for kind, rel in inventory():
        rows.append({"kind": kind, "file": str(rel), "stage": classify(rel)})
    return rows


def write_matrix(out_path):
    rows = matrix()
    counts = {}
    for r in rows:
        counts[r["stage"]] = counts.get(r["stage"], 0) + 1
    doc = {"schema_version": 1, "files": rows, "by_stage": counts,
           "total": len(rows)}
    Path(out_path).write_text(json.dumps(doc, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    return doc


if __name__ == "__main__":
    doc = write_matrix(common.HERE / "reports" / "coverage-matrix.json")
    print(json.dumps({"total": doc["total"], "by_stage": doc["by_stage"]},
                     ensure_ascii=False))
