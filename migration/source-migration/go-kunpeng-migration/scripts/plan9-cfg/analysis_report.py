"""将函数值流、声明式匹配与三库适用性关联，保留未能绑定的计算和证据。"""

from collections import Counter, defaultdict
import fcntl
from hashlib import sha256
from itertools import groupby
import json
import os
from pathlib import Path
import tempfile

import run
import static_ir
import plan9_patterns
from asset_registry import _covered_operations, default_assets_dir


ROOT = default_assets_dir().parent / "plan9-analysis"


def write_json(path, data):
    with path.open("w", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=2, sort_keys=True)
        out.write("\n")


def _lines(path, records):
    with path.open("w", encoding="utf-8") as out:
        for item in records:
            out.write(json.dumps(item, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n")


def assets_digest():
    """将分析知识及算子/原语声明纳入版本，避免仅以资产名判断两次分析等价。"""
    digest = sha256()
    for root in (ROOT, default_assets_dir()):
        for path in sorted(root.rglob("*.json")):
            digest.update(path.relative_to(ROOT.parent).as_posix().encode())
            digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _declared_sites(registry):
    """显式将模式声明为操作类别的资产可直接消费 JSON 事实，无需区域识别器。"""
    kinds = set()
    for op in registry["operators"].values():
        spec = op.get("applicability") or {}
        kinds.update(set(spec.get("requires_operations") or []) & set(spec.get("requires_patterns") or []))
    for header in registry["atoms"]["primitives"].values():
        for entry in header["functions"]:
            kind = (entry.get("analysis_binding") or {}).get("pattern")
            if kind and kind in (entry.get("operations") or []):
                kinds.add(kind)
    return kinds


def _pattern_site(fact):
    """显式元数据优先，禁止同名输出伪造站点标识、证据或确定性。"""
    return {
        **fact["bindings"], "site_id": fact["id"], "operation": fact["kind"],
        "anchor": fact["operations"][0], "evidence": fact["operations"], "certainty": fact["certainty"],
        "patterns": [fact["kind"]], "pattern_ids": [fact["id"]],
    }


def _matches(row, facts, registry, specs, by_id, gaps, uses):
    """匹配证据不等于替换范围。只有同一站点上有值绑定的原语才给出具体操作集合。"""
    sites = {site["site_id"]: site for site in [*row["operations"], *row["pattern_sites"]]}
    patterns = defaultdict(list)
    for fact in facts:
        patterns[fact["kind"], fact["operations"][0]].append(fact)
    matches, assignments = [], defaultdict(list)
    for item in row["candidates"]:
        key = item["id"]
        operator = registry["operators"].get(key, {})
        match = dict(item, optimization_ref=operator.get("optimization_ref") or item.get("header"))
        if item["kind"] == "primitive":
            matching = {site["site_id"] for site in item["sites"]}
        else:
            kinds = _covered_operations(operator)
            matching = {sid for sid, site in sites.items() if site["operation"] in kinds}
        match["evidence_sites"] = sorted(matching)
        required = (operator.get("applicability") or {}).get("requires_patterns")
        if required:
            ids = {fid for sid in matching if set(required) <= set(sites[sid]["patterns"])
                   for fid in sites[sid]["pattern_ids"]}
            match["pattern_sites"] = [fact["id"] for fact in facts if fact["id"] in ids and fact["kind"] in required]
        match["bindings"] = []
        if item["kind"] == "kernel" and item["applicability"] == "full" and not gaps:
            match["scope"] = "function"
            if key == row["matched_standard_kernel"]:
                match["implementation"] = row["selected_kernel"]
                for operation in by_id:
                    assignments[operation].append(key)
        elif item["kind"] == "primitive" and key in specs and not row["fast_path"]:
            spec = specs[key]
            for verdict in item["sites"]:
                if verdict["applicability"] != "partial":
                    continue
                site = sites[verdict["site_id"]]
                for fact in patterns[spec["pattern"], site["anchor"]]:
                    values = fact["bindings"]
                    ids = fact["operations"]
                    if not set(ids).issubset(site["evidence"]):
                        continue
                    # 只有声明的结果会从原语返回。额外活跃的中间值或条件码须保留原计算。
                    result = values[spec["result"]]
                    shared = sorted(v for oid in ids for v in by_id[oid]["writes"].values()
                                    if v != result and uses.get(v, set()).difference(ids))
                    if shared:
                        match.setdefault("pending_bindings", []).append({
                            "site_id": site["site_id"], "fact": fact["id"], "operations": ids,
                            "reason": "shared-output", "values": shared,
                        })
                        continue
                    match["bindings"].append({
                        "site_id": site["site_id"], "fact": fact["id"], "operations": ids,
                        "parameters": {p: values[p] for p in spec["parameters"]},
                        "result": result,
                    })
                    for operation in ids:
                        assignments[operation].append(key)
        matches.append(match)
    return matches, assignments


def _coverage(ops, facts, assignments):
    levels = {op["id"]: "unknown" if op["gaps"] else "L1" for op in ops}
    for fact in facts:
        if fact.get("certainty") == "unknown":
            continue
        for oid in fact["operations"]:
            if levels[oid] != "unknown":
                levels[oid] = max(levels[oid], fact["level"])
    for oid in assignments:
        levels[oid] = "L4"
    # 统计上取最高识别层级，多个重叠实现仍需下游裁定，不能减掉两次。
    conflicts = {k: v for k, v in assignments.items() if len(v) > 1}
    bound = {k for k in assignments if k not in conflicts}
    counts = Counter(levels.values())
    coverage = {
        "reachable": len(ops), "highest_level": {k: counts[k] for k in ("L1", "L2", "L3", "L4", "unknown")},
        "bound": len(bound), "residual": len(ops) - len(bound), "overlaps": conflicts,
    }
    return coverage, levels, bound


def _residuals(ops, uses, levels, bound):
    """在块边界与已绑定操作处断开。输入输出取切片跨界的值，副作用独立保留。"""
    remaining = []
    for (block, covered), group in groupby(ops, key=lambda op: (op["block"], op["id"] in bound)):
        if covered:
            continue
        items = list(group)
        ids = {op["id"] for op in items}
        written = {v for op in items for v in op["writes"].values()}
        inputs = {v for op in items for vals in op["reads"].values() for v in vals}
        remaining.append({
            "id": f"residual-{len(remaining) + 1}", "block": block,
            "operations": [op["id"] for op in items],
            "levels": sorted({levels[i] for i in ids}),
            "inputs": sorted(inputs - written),
            "outputs": sorted(v for v in written if uses[v] - ids),
            "accesses": [op["id"] for op in items if op.get("accesses")],
            "reason": "unknown-effects" if any(op["gaps"] for op in items) else "no-unique-binding",
        })
    return remaining


def _gaps(fn, host, row, ops):
    gaps = [{"operation": op["id"], "reason": reason} for op in ops for reason in op["gaps"]]
    gaps.extend(gap for gap in fn["regions"][0]["gaps"] if "block" in gap)
    if not (host.get("frame") or {}).get("complete"):
        gaps.append({"reason": "missing-or-incomplete-go-frame"})
    for store in row["sinks"]["state_writes"]:
        if store["through_param"] is None:
            gaps.append({"operation": store["instruction"], "reason": "unknown-write-origin"})
    return gaps


class Report:
    """每次提取只编译一次规则；每个函数独立输出，内存中仅保留索引。"""

    def __init__(self, path, graph):
        self.path = path
        self.graph = graph
        self.program = plan9_patterns.load_patterns(ROOT)
        self.edges = static_ir.edge_index(graph)
        self.specs = None
        self.entries = []
        self.digest = assets_digest()

    def analyze(self, fn, host, row, flow, registry):
        if self.specs is None:
            self.specs = plan9_patterns.analysis_bindings(self.program, registry)
            self.declared_sites = _declared_sites(registry)
        ops, edges = static_ir.lower(fn, flow, self.edges[fn["id"]])
        trace = {}
        facts, diagnostics = plan9_patterns.match(self.program, ops, function=fn, trace=trace)
        gaps = _gaps(fn, host, row, ops)
        gaps.extend(g for g in diagnostics if g["reason"] != "operation-gap" or g.get("invalid_fields"))
        row["pattern_kinds"] = sorted({f["kind"] for f in facts})
        row["pattern_sites"] = [_pattern_site(f) for f in facts if f["kind"] in self.declared_sites]
        uncertain = {op["id"] for op in ops if op["gaps"]}
        by_anchor = defaultdict(list)
        for fact in facts:
            for anchor in (fact["operations"][0], *fact.get("source_operations", ())):
                by_anchor[anchor].append(fact)
        for site in row["operations"]:
            # 同一计算可通向不同查表分支。必须能关联到本组访存，才可用作骨架的证据。
            accesses = {a["instruction"] for a in site.get("accesses", [])}
            evidence = set(site["evidence"])
            linked = [f for f in by_anchor[site["anchor"]]
                      if (set(f["operations"]) <= evidence if f["level"] == "L2"
                          else not accesses or accesses.intersection(f["operations"]))]
            site["patterns"] = sorted({f["kind"] for f in linked})
            site["pattern_ids"] = sorted({f["id"] for f in linked})
            if any(op_id in uncertain for op_id in evidence):
                site["certainty"] = "unknown"
        row["observable"]["analysis_gap_count"] = len(gaps)
        return ops, edges, facts, gaps, trace

    def write(self, fn, host, row, registry, detail, sinks):
        ops, edges, facts, gaps, trace = detail
        by_id = {op["id"]: op for op in ops}
        for site in row["operations"]:
            ids = list(dict.fromkeys([site["anchor"], *site["evidence"]]))
            facts.append({
                "id": site["site_id"], "kind": site["operation"], "level": "L3",
                "operations": ids, "source": "region-analysis",
                "certainty": "unknown" if any(by_id[i]["gaps"] for i in ids) else "observed",
                "attributes": {k: v for k, v in site.items() if k not in ("slice", "site_id", "evidence", "operation")},
            })
        uses = defaultdict(set)
        for op in ops:
            for choices in op["reads"].values():
                for value in choices:
                    uses[value].add(op["id"])
        matches, assignments = _matches(row, facts, registry, self.specs, by_id, gaps, uses)
        coverage, levels, bound = _coverage(ops, facts, assignments)
        remaining = _residuals(ops, uses, levels, bound)
        output = self.path / sha256(fn["id"].encode()).hexdigest()[:20]
        output.mkdir()
        summary = {
            "schema_version": 1, "function_id": fn["id"], "symbol": fn["name"], "file": fn["file"],
            "directory": output.name, "status": "partial" if gaps else "complete",
            "source_sha256": self.graph["source_sha256"][fn["file"]], "assets_sha256": self.digest,
            "build_context": self.graph.get("build_context"), "coverage": coverage,
            "facts": dict(Counter(item["kind"] for item in facts)),
            "bound_assets": sorted({asset for oid in bound for asset in assignments[oid]}),
            "applicability": dict(Counter(m["applicability"] for m in matches)),
            "recognition": dict(Counter(m["recognition"] for m in matches if "recognition" in m)),
            "relation_work": trace["spent"],
            "relation_unknown": sum(r.get("unknown", 0) for r in trace["verdicts"].values()),
            "residuals": len(remaining), "gaps": len(gaps),
            "selected_kernel": row["matched_standard_kernel"] if not gaps else None,
        }
        function = {k: row[k] for k in ("function_id", "symbol", "file", "line", "go_host", "fingerprints",
                                        "gc_pointer_writes", "sinks", "observable", "call_status")}
        function.update(frame=host.get("frame"), symbol_info=fn.get("symbol"), text_frame=fn.get("frame"),
                        data_reads=sinks.get("data_reads", []), stack_writes=sinks.get("stack_writes", []),
                        text_flags=fn.get("text_flags", []),
                        entry=fn["entry"], cfg=fn["edges"], reachable_blocks=fn["reachable_blocks"])
        chosen = registry["operators"].get(summary["selected_kernel"], {})
        function["semantics"] = {
            "contract": chosen.get("semantic_contract"), "domain": chosen.get("domain"),
            "operations": sorted({f["kind"] for f in facts if f["certainty"] != "unknown"}),
        }
        _lines(output / "semantics.jsonl", ops)
        _lines(output / "dataflow.jsonl", edges)
        _lines(output / "facts.jsonl", facts)
        for name, value in (
            ("function", function), ("regions", list(static_ir.regions(fn))), ("matches", matches),
            ("relations", trace),
            ("residuals", remaining), ("coverage", coverage), ("gaps", gaps), ("summary", summary),
        ):
            write_json(output / (name + ".json"), value)
        self.entries.append(summary)
        row["static_analysis"] = {k: summary[k] for k in ("directory", "status", "residuals", "gaps")}

    def index(self, doc):
        partial = (any(i["status"] != "complete" for i in self.entries)
                   or self.graph.get("diagnostics") or self.graph.get("host_diagnostics"))
        return {
            "schema_version": 1, "status": "partial" if partial else "complete",
            "function_count": len(self.entries), "functions": self.entries, "inactive": doc["inactive"],
            "assets_sha256": self.digest, "source_sha256": self.graph["source_sha256"],
            "go_source_sha256": self.graph.get("go_source_sha256", {}),
            "build_context": self.graph.get("build_context"), "parser": self.graph.get("parser"),
            "diagnostics": self.graph.get("diagnostics", []), "host_diagnostics": self.graph.get("host_diagnostics", []),
        }


def _publish(staged, dest):
    """逐文件原子替换，索引最后发布。重跑只更新本工具生成的文件。"""
    dest.mkdir(parents=True, exist_ok=True)
    lock = os.open(dest, run.OPEN_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for source in sorted(staged.rglob("*"), key=lambda item: item.name == "index.json"):
            target = dest / source.relative_to(staged)
            run.reject_symlinks(target)
            if source.is_dir():
                target.mkdir(exist_ok=True)
            else:
                os.replace(source, target)
    finally:
        os.close(lock)


def export(graph, project, dest, builder, renderer=None):
    """阶段 4 与独立入口共用一次摘要分析，并在全部明细生成后发布索引。"""
    dest = run.absolute_directory(dest.absolute(), "--analysis-dir", False)
    if project and (dest.is_relative_to(project) or project.is_relative_to(dest)):
        raise ValueError("analysis output must be outside the project")
    if not any(f["goarch"] == "amd64" and f.get("build_active") for f in graph["functions"]):
        raise ValueError("no active amd64 function; check tags and parser diagnostics")
    work = dest.parent
    work.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=work, prefix=".analysis-") as temp:
        stage = Path(temp)
        report = Report(stage, graph)
        doc = builder(graph, project, report=report)
        index = report.index(doc)
        write_json(stage / "index.json", index)
        if renderer:
            write_json(stage / "briefs.json", doc)
            (stage / "briefs.md").write_text(renderer(doc), encoding="utf-8")
        _publish(stage, dest)
    return doc, index
