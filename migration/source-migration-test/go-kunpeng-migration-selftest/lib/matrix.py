"""Asset/script inventory and coverage matrix driver (v7.1)."""

import json
from pathlib import Path

from . import common


def inventory():
    """Every testable file in the skill tree (assets + non-vendor scripts)."""
    skill = common.skill_root()
    files = []
    for p in sorted((skill / "assets" / "plan9-arm64").rglob("*")):
        if p.is_file():
            files.append(("asset", p.relative_to(skill / "assets" / "plan9-arm64")))
    for p in sorted((skill / "scripts").rglob("*")):
        if p.is_file() and not any(
            part in p.parts for part in ("__pycache__", ".ruff_cache", "vendor")
        ):
            if p.suffix in (".py", ".tmpl", ".sh", ".go", ".mod", ".sum", ".json"):
                files.append(("script", p.relative_to(skill / "scripts")))
    return files


def coverage_rules():
    """file-group -> covering stage ids (v7.1)."""
    return {
        "go-plan9-amd64-arm64-mapping.csv": "assets:integrity",
        "contracts/": "assets:integrity",
        "standard-kernels/": "remote:standard-kernels",
        "building-blocks/": "remote:large-state-machine",
        "playbooks/": "assets:integrity",
        "abi-examples/": "assets:integrity",
        "tests/": "assets:testcases",
        "plan9-cfg/": "scripts:unit-tests",
        ".tmpl": "scripts:unit-tests",
    }


def classify(rel):
    rules = coverage_rules()
    s = str(rel)
    if s in rules:
        return rules[s]
    for prefix, stage in rules.items():
        if prefix.endswith("/") and s.startswith(prefix):
            return stage
    if s.endswith(".tmpl"):
        return rules[".tmpl"]
    return "scripts:unit-tests"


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
    doc = {"schema_version": 2, "files": rows, "by_stage": counts, "total": len(rows)}
    Path(out_path).write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return doc


if __name__ == "__main__":
    doc = write_matrix(common.HERE / "reports" / "coverage-matrix.json")
    print(json.dumps({"total": doc["total"], "by_stage": doc["by_stage"]}, ensure_ascii=False))
