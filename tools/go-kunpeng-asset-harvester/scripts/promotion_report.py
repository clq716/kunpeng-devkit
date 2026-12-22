#!/usr/bin/env python3
"""Corpus-driven promotion report for the three libraries: reuse, measured record and tier role per asset.

Reads finished analysis runs (`matching/p*/migration-briefs.json` plus each project's `analysis/index.json` for
source digests), the provenance ledger and the target Skill's registry, and prints one JSON report:

- `reuse_floor_projects`: the reuse floor calibrated from the corpus (the lower quartile of distinct repos hit by
  kernels that are already fast-path, never below two, because "multi-repo" means more than one repository);
- `assets`: for every implemented kernel and skeleton its tier role and the four promotion criteria:
  reuse across repositories, the on-line synthesis record (supplied with `--evidence`, otherwise unrecorded),
  a stable contract with machine-checkable applicability, and a clean measured record with a stable speed-up;
- `functions`: function targets that still need synthesis, ranked by the number of repositories that share them.
  Targets below the floor are long tail: do not write rigid whole-kernel templates or operator shells for them.

Python 3.9+ stdlib only. Read-only.

Usage:
  python3 -B promotion_report.py --target-skill <go-kunpeng-migration> --run <analysis run dir> [--run ...]
      [--evidence <online record json>] [--out <report.json>]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import provenance_report  # noqa: E402
import target_bridge  # noqa: E402

FAST_PATH, REFERENCE_ONLY = "fast-path", "reference-only"
SCHEMA_VERSION = 1
MIN_REPOS = 2
ONLINE_METRICS = ("rework_rate", "compile_fail_rate", "perf_volatility")


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _quantile(values: List[int], share: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))]


def _recalled(row: Dict[str, Any]) -> Dict[str, int]:
    """Assets a brief row recalls: the reference list on current rows, the candidate list on rows stored before it."""
    items = row.get("references")
    if items is None:
        items = [
            item for item in row.get("candidates") or [] if item.get("kind") in ("kernel", "skeleton")
        ]
    return {str(item["id"]): 1 for item in items if isinstance(item, dict) and not _weak(item)}


def _weak(item: Dict[str, Any]) -> bool:
    recall = item.get("recall") or []
    return bool(recall) and all(str(reason).split(":", 1)[0] in ("isa", "opcode", "signal", "atom") for reason in recall)


def collect_runs(runs: List[Path]) -> Dict[str, Any]:
    """Aggregate corpus reuse: selected kernels, recalled assets and function targets, each counted over distinct repositories."""
    kernel_projects: Dict[str, set] = {}
    recall_projects: Dict[str, set] = {}
    target_projects: Dict[Any, set] = {}
    target_rows: Dict[Any, Dict[str, Any]] = {}
    projects = 0
    for run in runs:
        for briefs in sorted(run.glob("matching/p*/migration-briefs.json")):
            project = briefs.parent.name
            index = briefs.parent.parent / "analysis" / project / "index.json"
            digests = (_read(index).get("source_sha256") if index.is_file() else None) or {}
            projects += 1
            for row in _read(briefs).get("briefs") or []:
                if row.get("variant_role") == "redundant-x86-tier" or row.get("scope_status") in ("out-of-scope", "hw-probe"):
                    continue
                kernel = row.get("matched_standard_kernel") if row.get("fast_path") else None
                if kernel:
                    kernel_projects.setdefault(kernel, set()).add(project)
                for asset in _recalled(row):
                    recall_projects.setdefault(asset, set()).add(project)
                key = (digests.get(row.get("file")), row.get("symbol"))
                target_projects.setdefault(key, set()).add(project)
                target_rows[key] = row
    return {
        "projects": projects,
        "kernel_projects": {kid: len(p) for kid, p in kernel_projects.items()},
        "recall_projects": {aid: len(p) for aid, p in recall_projects.items()},
        "targets": [
            {**{k: target_rows[key].get(k) for k in ("symbol", "file", "migration_route", "c_seed_route", "channel")},
             "needs_synthesis": not target_rows[key].get("fast_path")
             and target_rows[key].get("c_seed_route") == "c2plan9-isa-synthesize",
             "projects": len(target_projects[key])}
            for key in sorted(target_projects, key=lambda k: (-len(target_projects[k]), str(k[1])))
        ],
    }


def role_hint(operator: Dict[str, Any]) -> str:
    """Registry tier role; registries written before the field existed fall back to the same rule the Skill applies."""
    role = operator.get("tier_role")
    if role in (FAST_PATH, REFERENCE_ONLY):
        return role
    return FAST_PATH if operator.get("applicability") else REFERENCE_ONLY


def _measured(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Ledger 920B record: clean when every measured tier passed the differential and the guard page."""
    if not record:
        return {"record": "unrecorded", "stable_speedup": None, "met": False}
    tiers = [t for t in (record.get("tiers") or []) if not t.get("skipped")]
    clean = bool(record.get("verified")) and bool(tiers) and all(t.get("diff_ok") and t.get("guard_ok") and not t.get("error") for t in tiers)
    speeds = [min((t.get("speedup_vs_scalar") or {"0": 0}).values()) for t in tiers if t.get("speedup_vs_scalar")]
    return {"record": "clean" if clean else "defect", "stable_speedup": min(speeds) >= 1.0 if speeds else None, "met": clean}


def asset_report(registry: Dict[str, Any], ledger: Dict[str, Any], corpus: Dict[str, Any], evidence: Dict[str, Any],
                 floor: int) -> Dict[str, Dict[str, Any]]:
    """Evaluate the four promotion criteria per implemented kernel and skeleton and derive a review decision."""
    assets: Dict[str, Dict[str, Any]] = {}
    for oid, op in sorted(registry["operators"].items()):
        if op.get("optimization_status") != "implemented" or op.get("family") not in ("kernel", "skeleton"):
            continue
        kind = op["family"]
        # 自动直出的核按被选中计，参考层按被召回计；复用频次一律数不同的仓库。
        projects = corpus["recall_projects"].get(oid, 0) if role_hint(op) != FAST_PATH or kind == "skeleton" else corpus["kernel_projects"].get(oid, 0)
        online = {key: value for key, value in (evidence.get(oid) or {}).items() if key in ONLINE_METRICS}
        entry = (ledger.get("assets") or {}).get(f"{kind}:{oid}") or {}
        measured = _measured(entry.get("arm64_920b"))
        harvest = entry.get("tier_evidence") or {}
        routing = (
            {"positive": int(harvest.get("routing_positive", 0)), "negative": int(harvest.get("routing_negative", 0))}
            if harvest else None
        )
        criteria = {
            "reuse": {"projects": projects, "floor": floor, "met": projects >= floor if kind == "kernel" else None},
            # 线上合成历史由 --evidence 提供：返工率、编译失败率或性能波动偏高，说明固化成资产的收益明显。
            "online": online or "unrecorded",
            # 入库时证据不全的适用性草案留在 applicability_pending，补齐路由样例与实测后启用。
            "contract": {"applicability": bool(op.get("applicability")), "pending": bool(op.get("applicability_pending")),
                         "met": bool(op.get("applicability"))},
            "routing_samples": routing,
            "measured": measured,
        }
        role = role_hint(op)
        linked = any(pb.get("skeleton_ids") and oid in pb["skeleton_ids"] for pb in registry["optimizations"]["playbooks"].values())
        if role == FAST_PATH:
            decision = "keep-fast-path" if measured["record"] != "defect" else "review-measured-defect"
        elif projects >= floor:
            decision = "promotion-review"
        elif projects or linked:
            decision = "keep-reference"
        else:
            decision = "retire-candidate"
        missing = [
            name for name, met in (
                ("activate the pending applicability draft" if op.get("applicability_pending")
                 else "machine-checkable applicability", criteria["contract"]["met"]),
                ("positive and negative routing samples", None if routing is None else routing["positive"] > 0 and routing["negative"] > 0),
                ("clean 920B measurement", measured["met"]),
            ) if met is not True
        ] if decision == "promotion-review" else []
        assets[oid] = {"kind": kind, "tier_role": role, "criteria": criteria, "decision": decision, "missing": missing}
    return assets


def main() -> int:
    """命令行入口：聚合语料复用、账本实测记录与分层角色，输出晋升报告 JSON。"""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target-skill", required=True, type=Path, help="go-kunpeng-migration Skill root")
    parser.add_argument("--run", action="append", default=[], type=Path, help="analysis run dir (repeatable)")
    parser.add_argument("--evidence", type=Path, help="JSON {asset id: {rework_rate|compile_fail_rate|perf_volatility: number}}")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    args = parser.parse_args()
    try:
        registry = target_bridge.import_asset_registry(args.target_skill).load_registry(target_bridge.target_assets_dir(args.target_skill))
        ledger = _read(provenance_report.ledger_path(provenance_report.resolve_doc_dir(args.target_skill, None)))
        corpus = collect_runs([run.resolve(strict=True) for run in args.run])
        evidence = _read(args.evidence) if args.evidence else {}
        fast = [corpus["kernel_projects"].get(oid, 0) for oid, op in registry["operators"].items() if role_hint(op) == FAST_PATH]
        hits = [n for n in fast if n]
        floor = max(MIN_REPOS, _quantile(hits, 0.25)) if hits else MIN_REPOS
        report = {
            "schema_version": SCHEMA_VERSION,
            "projects": corpus["projects"],
            "reuse_floor_projects": floor,
            "assets": asset_report(registry, ledger, corpus, evidence, floor),
            "functions": {
                "needs_synthesis": [t for t in corpus["targets"] if t["needs_synthesis"]],
                "long_tail_projects_below_floor": sum(1 for t in corpus["targets"] if t["projects"] < floor),
            },
        }
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
            print(str(args.out))
        else:
            sys.stdout.write(text + "\n")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
