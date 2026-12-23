#!/usr/bin/env python3
"""读取已发布的 L0–L3 源端事实，按当前 Skill 三库生成可复核的迁移摘要。"""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Dict, Optional

sys.dont_write_bytecode = True
from script_common import ensure_plan9_analyzer

ensure_plan9_analyzer()
from plan9_api import brief, evidence, graph_for_analysis, plan9_patterns, run
import plan9_adopt
import plan9_routes
import plan9_views
from asset_registry import GRADES, MISMATCH, load_registry
from plan9_binding import Matcher, MatchingReport, registry_digest


class _Replay(MatchingReport):
    def summary_entry(self, row):
        """逐函数保留最终摘要字段。变体归组只影响迁移路线，不改变站点绑定或候选。"""
        primitives = {c["id"]: c for c in row["candidates"] if c["kind"] == "primitive"}
        return {
            **super().summary_entry(row),
            "selected_kernel": row["matched_standard_kernel"] if not row["observable"]["analysis_gap_count"] else None,
            "bindable": [
                {"id": name, "bindings": [
                    {"site_id": b["site_id"], "operations": b["operations"]}
                    for b in primitives[name]["bindings"]]}
                for name in row["bindable"]
            ],
            "matched_skeletons": [
                {"id": c["id"], "applicability": c["applicability"]}
                for c in row["candidates"] if c["kind"] == "skeleton"
            ],
        }


def load_oracle_probes(path: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """读取探针定级记录：以 `function_id` 为键，每条的 `grade` 是四档一致性分级之一。

    记录由差分探针写出；人工补录时同样按 `function_id` 对齐，缺键的入口沿用静态默认分级。
    """
    if path is None:
        return {}
    run.reject_symlinks(path)
    probes = _read(path)
    if not isinstance(probes, dict):
        raise ValueError("oracle probes must be a JSON object keyed by function_id")
    for key, record in probes.items():
        if not isinstance(record, dict) or record.get("grade") not in GRADES + (MISMATCH,):
            raise ValueError(f"invalid oracle probe for {key}: grade must be one of {', '.join(GRADES + (MISMATCH,))}")
    return probes


def build_briefs(
    cpg, project_root, *, consume=False, summary_only=False, scope="all", oracle_probes=None,
):
    """直接重放已有 CPG，统一复用文件匹配的证据判定与路线选择。"""
    graph = graph_for_analysis(cpg, consume=consume, syntax_nodes=False)
    if graph is None:
        raise ValueError("complete CPG required for target matching")
    registry = load_registry()
    report = _Replay(graph, registry, project=project_root, consume=consume)
    doc = brief.build_briefs(graph, project_root, report=report, consume=consume, summary_only=summary_only, scope=scope)
    if not summary_only:
        references = doc.get("references")
        declared = plan9_routes.declared_asm(doc)
        for row in doc["briefs"]:
            plan9_routes.refine_strategy(row)
            plan9_routes.refine_routes(row, references, project_root, (oracle_probes or {}).get(row["function_id"]),
                                       declared.get(Path(str(row.get("file") or "")).parent.as_posix(), frozenset()))
            if row.get("scope_status") in ("out-of-scope", "hw-probe"):
                plan9_routes.mark_skipped(row, registry)
        plan9_routes.finish(doc)
    doc.update(analysis_assets_sha256=report.digest, assets_sha256=registry_digest(),
               engine_sha256=report.engine)
    return doc


def _read(path, expected=None, *, lines=False):
    run.reject_symlinks(path)
    if expected is not None and evidence.file_digest(path) != expected:
        raise ValueError(f"analysis input changed: {path}")
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream] if lines else json.load(stream)


def _map_function(matcher, directory, dest, item, row, digest):
    fid = row["function_id"]
    key = sha256(fid.encode()).hexdigest()[:20]
    if (item["directory"] != key or item["function_id"] != fid
            or item["file"] != row["file"] or row["static_analysis"]["directory"] != key):
        raise ValueError(f"inconsistent analysis identity: {fid}")
    source = directory / key
    hashes = item["evidence_sha256"]

    def read(name):
        if not hashes.get(name):
            raise ValueError(f"missing analysis digest: {name}")
        return _read(source / name, hashes[name], lines=name.endswith(".jsonl"))

    fn = read("function.json")
    if fn["function_id"] != fid or fn["file"] != item["file"]:
        raise ValueError(f"function does not match index: {fid}")
    fn["edges"] = fn["cfg"]
    ops = read("semantics.jsonl")
    facts = read("facts.jsonl")
    gaps = read("gaps.json")
    if (len(ops) != item["coverage"]["reachable"] or len(gaps) != item["gaps"]
            or Counter(f["kind"] for f in facts) != item["facts"]):
        raise ValueError(f"inconsistent analysis totals: {fid}")
    result, matches, remaining = matcher.match(fn, row, ops, facts, gaps)
    summary = dict(item, **result, assets_sha256=digest, analysis_assets_sha256=item["assets_sha256"])
    output = dest / key
    output.mkdir()
    for name, value in (("matches", matches), ("residuals", remaining),
                        ("bindings", row["binding_facts"]), ("coverage", summary["coverage"]),
                        ("summary", summary)):
        evidence.write_json(output / (name + ".json"), value, stream=False)
    return summary


def _check_source(directory, index, project):
    if (index.get("schema_version") != evidence.SCHEMA_VERSION
            or index.get("engine_sha256") != evidence.engine_digest()
            or index.get("assets_sha256") != evidence.assets_digest()
            or not index.get("briefs_sha256")):
        raise ValueError("missing or outdated source evidence; rerun analyze")
    doc = _read(directory / "briefs.json", index["briefs_sha256"])
    briefs = doc.get("briefs") or []
    in_scope = [r for r in briefs if r.get("scope_status", "in-scope") == "in-scope"]
    skipped = [r for r in briefs if r.get("scope_status") in ("out-of-scope", "hw-probe")]
    expected_skipped = len(index.get("out_of_scope") or []) + len(index.get("hw_probes") or [])
    if (doc.get("schema_version") != 7 or doc["analysis"]["build_context"] != (index["build_context"] or {})
            or not briefs or len(in_scope) != index["function_count"]
            or len(index["functions"]) != index["function_count"]
            or (expected_skipped and len(skipped) != expected_skipped)
            or len({r["function_id"] for r in briefs}) != len(briefs)):
        raise ValueError("incompatible analysis report or function list")
    if index.get("cpg_sha256") and evidence.file_digest(directory / "cpg.json") != index["cpg_sha256"]:
        raise ValueError("CPG has changed; regenerate the analysis")
    if project is not None and not run.verify_replay_sources(project, index):
        raise ValueError("unverified source inputs; regenerate the analysis")
    return doc


def match(work_dir, analysis_dir, project_root=None, oracle_probes=None):
    work = run.absolute_directory(work_dir.absolute(), "--work-dir", True)
    source = run.absolute_directory((work / analysis_dir).absolute(), "--analysis-dir", True)
    rel = source.relative_to(work / "analysis")
    if len(rel.parts) > 1:
        raise ValueError("expected analysis/<tag> under --work-dir")
    dest = work / "matching" / rel
    run.reject_symlinks(dest)
    project = run.absolute_directory(project_root.absolute(), "--project-root", True) if project_root else None
    if project and (work.is_relative_to(project) or project.is_relative_to(dest) or project.is_relative_to(source)):
        raise ValueError("analysis and matching directories must be disjoint from project")
    index_path = source / "index.json"
    original = evidence.file_digest(index_path)
    index = _read(index_path, original)
    doc = _check_source(source, index, project)
    digest = registry_digest()
    registry = load_registry()
    matcher = Matcher(registry, plan9_patterns.load_patterns(evidence.ROOT), project)
    probes, references = oracle_probes or {}, doc.get("references")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".matching-") as temp:
        stage = Path(temp)
        item_by_id = {item["function_id"]: item for item in index["functions"]}
        declared = plan9_routes.declared_asm(doc)
        functions = []
        for row in doc["briefs"]:
            if row.get("scope_status") in ("out-of-scope", "hw-probe"):
                plan9_routes.mark_skipped(row, registry)
                continue
            item = item_by_id.get(row["function_id"])
            if (item is None
                    or item["source_sha256"] != index["source_sha256"][item["file"]]
                    or item["assets_sha256"] != index["assets_sha256"]
                    or item["build_context"] != index["build_context"]):
                raise ValueError(f"inconsistent source fingerprint: {row['function_id']}")
            functions.append(_map_function(matcher, source, stage, item, row, digest))
            plan9_routes.refine_strategy(row)
            # 参考源码取自已发布的分析文档；带项目目录时改读完整函数体，避免只核对截断的片段。
            plan9_routes.refine_routes(row, references, project, probes.get(row["function_id"]),
                                       declared.get(Path(str(row.get("file") or "")).parent.as_posix(), frozenset()))
        plan9_routes.finish(doc)
        kernels, views = plan9_adopt.kernel_catalogue(registry), plan9_views.load_views()
        for row in doc["briefs"]:
            row["trial"] = plan9_adopt.trial_summary(row, kernels, views)
        info = dict(analysis_dir=str(source), analysis_index_sha256=original,
                    analysis_assets_sha256=index["assets_sha256"], assets_sha256=digest,
                    engine_sha256=index["engine_sha256"], cpg_sha256=index.get("cpg_sha256"))
        doc.update(info)
        evidence.write_json(stage / "migration-briefs.json", doc)
        (stage / "migration-briefs.md").write_text(plan9_routes.render_markdown(doc), encoding="utf-8")
        result = dict(index, **info, functions=functions,
                      briefs_sha256=evidence.file_digest(stage / "migration-briefs.json"))
        evidence.write_json(stage / "index.json", result)
        if (registry_digest() != digest or evidence.file_digest(index_path) != original
                or evidence.engine_digest() != info["engine_sha256"]
                or evidence.assets_digest() != info["analysis_assets_sha256"]):
            raise ValueError("inputs changed during matching")
        evidence.publish(stage, dest)
    return {"status": result["status"], "function_count": len(functions), "index": str(dest / "index.json"),
            "briefs": str(dest / "migration-briefs.json"), "markdown": str(dest / "migration-briefs.md")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--analysis-dir", type=Path, required=True, help="analysis/<tag> relative to work-dir")
    parser.add_argument("--project-root", type=Path, help="Verify current sources and find upstream C")
    parser.add_argument("--oracle-probes", type=Path,
                        help="JSON of probe grades keyed by function_id; overrides the static default comparison mode")
    args = parser.parse_args()
    try:
        probes = load_oracle_probes(args.oracle_probes)
        result = match(args.work_dir, args.analysis_dir, args.project_root, probes)
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, AttributeError) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
