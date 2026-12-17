"""将函数值流、声明式匹配与三库适用性关联，保留未能绑定的计算和证据。"""

from collections import Counter, defaultdict
import fcntl
from hashlib import sha256
from itertools import groupby
import json
import os
from pathlib import Path
import tempfile

import lift
import run
import static_ir
import plan9_patterns
from asset_registry import _covered_operations, default_assets_dir
from cpg import live_sets
from plan9_isa import VECTOR_LAYOUTS, VECTOR_UNITS, VECTOR_WIDTHS
from plan9_regions import has_write_origin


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


def _boundary(items, ids, written, uses):
    """回边上的中间值也跨越替换边界，即使下一轮的使用者仍是同一操作。"""
    carried = {v for op in items for choices in op["reads"].values() for v in choices
               if (len(choices) > 1 or v in op["writes"].values()) and v in written}
    outputs = carried | {v for v in written if uses.get(v, set()).difference(ids)}
    return carried, sorted(outputs)


def _cross_call_vectors(fn, by_id):
    """追踪调用两侧可能观察的高位。窄写即使覆盖了低位的到达定义，也可能保留旧高位。"""
    returned = VECTOR_UNITS.intersection(fn.get("caller_live_out", ()))
    transfers = fn.get("transfer_live_in", {})
    if not returned and not transfers and not any(op["kind"] == "call" for op in by_id.values()):
        return set()
    blocks, succ = defaultdict(list), defaultdict(set)
    uses, defs = defaultdict(set), defaultdict(set)
    for op in by_id.values():
        block = op["block"]
        reads = returned if op["kind"] == "return" else set()
        if op["kind"] == "call":
            reads = VECTOR_UNITS.intersection(op["reads"])
        if op["id"] in transfers:
            reads = reads.union(transfers[op["id"]])
        writes = VECTOR_UNITS.intersection(op["writes"])
        # 动态布局表只接受 VEX/EVEX 指令。其他窄写缺少上部覆盖证据时继续追溯。
        full = (writes and not op["gaps"] and op["opcode"] in VECTOR_LAYOUTS
                and op["write_width"] >= 128 and not op.get("lane_effect", {}).get("mask"))
        uses[block].update(reads - defs[block])
        if full:
            defs[block].update(writes)
        blocks[block].append((op["id"], reads, writes, full))
    for edge in fn.get("edges", ()):
        if edge.get("to") in blocks:
            succ[edge["from"]].add(edge["to"])
    _, outgoing = live_sets(list(blocks), succ, uses, defs)
    protected = set()
    for block, items in blocks.items():
        live = outgoing[block]
        for oid, reads, writes, full in reversed(items):
            if writes & live or oid in transfers and writes & reads:
                protected.add(oid)
            if full:
                live.difference_update(writes)
            live.update(reads)
    return protected


def _binding_facts(fn, facts, specs, by_id, uses):
    """只保留有原语契约的计算。摘要复算也需核对输入、结果和切片之外仍活跃的值。"""
    kinds = {spec["pattern"] for spec in specs.values()}
    widest = max((VECTOR_WIDTHS.get(a.get("register"), 0)
                  for op in by_id.values() for a in op["operands"]), default=0)
    protected = _cross_call_vectors(fn, by_id) if widest else set()
    evidence = {}
    for fact in facts:
        if fact["kind"] not in kinds or fact["certainty"] != "observed":
            continue
        ids = fact["operations"]
        # SSE 保留高位，VEX 会清零。混用时须另证高位活性，暂只报告行为。
        if protected.intersection(ids) or any(
                ("lhs" in by_id[i] or "lane_bits" in by_id[i]) and by_id[i]["write_width"] < widest for i in ids):
            continue
        items = [by_id[i] for i in ids]
        # 修改机器栈指针的副作用不能作为普通整数结果交给局部原语。
        if any("SP" in op["writes"] or op.get("traps") or op.get("result_requires_nonzero") for op in items):
            continue
        written = {v for op in items for v in op["writes"].values()}
        _, outputs = _boundary(items, set(ids), written, uses)
        accesses = [op for op in items if op.get("accesses")]
        if any(op.get("memory") != "read" or not op.get("loaded") for op in accesses):
            continue
        inputs = {choices[0] for op in items for choices in op["reads"].values() if len(choices) == 1}
        inputs.update(value for op in items for value in op.get("merged", ()))
        evidence[fact["id"]] = {
            "kind": fact["kind"], "operations": ids, "bindings": fact["bindings"],
            "inputs": sorted(inputs - written), "writes": sorted(written), "live_out": outputs,
            "loads": {op["loaded"]: op["accesses"][0]["width_bits"] for op in accesses},
        }
    return evidence


def _matches(row, facts, registry, by_id, gaps):
    """路线、明细与覆盖复用同一批已核对的站点绑定。"""
    sites = {site["site_id"]: site for site in [*row["operations"], *row["pattern_sites"]]}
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
        match.setdefault("bindings", [])
        if item["kind"] == "kernel" and item["applicability"] == "full" and not gaps:
            match["scope"] = "function"
            if key == row["matched_standard_kernel"]:
                match["implementation"] = row["selected_kernel"]
                for operation in by_id:
                    assignments[operation].append(key)
        elif item["kind"] == "primitive":
            # 可选站点随候选写入 matches.json 供查阅，不占用操作；覆盖只来自受管绑定。
            match.setdefault("advisory_sites", [])
            for binding in match["bindings"]:
                for oid in binding["operations"]:
                    assignments[oid].append(key)
        matches.append(match)
    return matches, assignments


def _coverage(ops, facts, assignments, conflicts):
    levels = {op["id"]: "unknown" if op["gaps"] else "L1" for op in ops}
    for fact in facts:
        if fact.get("certainty") == "unknown":
            continue
        for oid in fact["operations"]:
            if levels[oid] != "unknown":
                levels[oid] = max(levels[oid], fact["level"])
    for oid in assignments:
        levels[oid] = "L4"
    # 候选如有争议，整条绑定都已在选路前撤回。
    bound = set(assignments)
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
        carried, outputs = _boundary(items, ids, written, uses)
        remaining.append({
            "id": f"residual-{len(remaining) + 1}", "block": block,
            "operations": [op["id"] for op in items],
            "levels": sorted({levels[i] for i in ids}),
            "inputs": sorted((inputs - written) | carried),
            "outputs": outputs,
            "accesses": [op["id"] for op in items if op.get("accesses")],
            "reason": "unknown-effects" if any(op["gaps"] for op in items) else "no-unique-binding",
        })
    return remaining


def _gaps(fn, host, row, ops):
    gaps = [{"operation": op["id"], "reason": reason} for op in ops for reason in op["gaps"]]
    gaps.extend({"operation": op["id"], "reason": "possible-arithmetic-trap", "traps": op["traps"]}
                for op in ops if op.get("traps"))
    gaps.extend({"operation": op["id"], "reason": "result-requires-nonzero-source"}
                for op in ops if op.get("result_requires_nonzero"))
    gaps.extend({"operation": op["id"], "reason": "dynamic-string-access-range"} for op in ops if op.get("repeat"))
    gaps.extend(gap for gap in fn["regions"][0]["gaps"] if "block" in gap)
    if not (host.get("frame") or {}).get("complete"):
        gaps.append({"reason": "missing-or-incomplete-go-frame"})
    for store in row["sinks"]["state_writes"]:
        if not has_write_origin(store):
            gaps.append({"operation": store["instruction"], "reason": "unknown-write-origin"})
        elif store["through_param"] is None:
            # 已定位全局写，但参数写回契约不能证明整核替换也会更新这个符号。
            gaps.append({"operation": store["instruction"], "reason": "global-write-requires-contract"})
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
            if site["anchor"] in uncertain or any(op_id in uncertain for op_id in evidence):
                site["certainty"] = "unknown"
        row["observable"]["analysis_gap_count"] = len(gaps)
        by_id = {op["id"]: op for op in ops}
        uses = defaultdict(set)
        for op in ops:
            for value in op.get("used_by_caller", ()):
                uses[value].add("@caller")
            for choices in op["reads"].values():
                for value in choices:
                    uses[value].add(op["id"])
        row["binding_facts"] = _binding_facts(fn, facts, self.specs, by_id, uses)
        return ops, edges, facts, gaps, trace, by_id, uses

    def write(self, fn, host, row, registry, detail, sinks):
        ops, edges, facts, gaps, trace, by_id, uses = detail
        for site in row["operations"]:
            ids = list(dict.fromkeys([site["anchor"], *site["evidence"]]))
            facts.append({
                "id": site["site_id"], "kind": site["operation"], "level": "L3",
                "operations": ids, "source": "region-analysis",
                "certainty": "unknown" if any(by_id[i]["gaps"] for i in ids) else "observed",
                "attributes": {k: v for k, v in site.items() if k not in ("slice", "site_id", "evidence", "operation")},
            })
        matches, assignments = _matches(row, facts, registry, by_id, gaps)
        coverage, levels, bound = _coverage(ops, facts, assignments, row["binding_conflicts"])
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
            "manual_candidates": row["manual_candidates"],
            "applicability": dict(Counter(m["applicability"] for m in matches)),
            "recognition": dict(Counter(m["recognition"] for m in matches if "recognition" in m)),
            "relation_work": trace["spent"],
            "relation_unknown": sum(r.get("unknown", 0) for r in trace["verdicts"].values()),
            "residuals": len(remaining), "gaps": len(gaps),
            "selected_kernel": row["matched_standard_kernel"] if not gaps else None,
        }
        function = {k: row[k] for k in ("function_id", "symbol", "file", "line", "go_host", "fingerprints",
                                        "gc_pointer_writes", "sinks", "observable", "call_status")}
        if fn.get("source_file"):
            function["source_file"] = summary["source_file"] = fn["source_file"]
        function.update(frame=host.get("frame"), symbol_info=fn.get("symbol"), text_frame=fn.get("frame"),
                        data_reads=sinks.get("data_reads", []), stack_writes=sinks.get("stack_writes", []),
                        text_flags=fn.get("text_flags", []),
                        entry=fn["entry"], cfg=fn["edges"], reachable_blocks=fn["reachable_blocks"])
        for key in ("macro_templates", "macro_calls", "macro_incomplete"):
            if key in fn:
                function[key] = fn[key]
        chosen = registry["operators"].get(summary["selected_kernel"], {})
        function["semantics"] = {
            "contract": chosen.get("semantic_contract"), "domain": chosen.get("domain"),
            "operations": sorted({f["kind"] for f in facts if f["certainty"] != "unknown"}),
        }
        # 行为视图只读取上面已算出的事实。选择、覆盖、缺口和绑定都在它之前定下，它不回写任何一项。
        regions = list(static_ir.regions(fn))
        view = lift.project(function, ops, edges, regions, gaps, facts, assignments)
        summary["lifted"] = {
            "file": "lifted.txt", "lines": len(view.lines), "bytes": len(view.text.encode("utf-8")),
            "flags_omitted": view.stats["dead_flags_omitted"],
            "defects": view.stats["errors"] + view.stats["unprojected"],
        }
        _lines(output / "semantics.jsonl", ops)
        _lines(output / "dataflow.jsonl", edges)
        _lines(output / "facts.jsonl", facts)
        for name, value in (
            ("function", function), ("regions", regions), ("matches", matches),
            ("relations", trace),
            ("residuals", remaining), ("coverage", coverage), ("gaps", gaps), ("summary", summary),
        ):
            write_json(output / (name + ".json"), value)
        with (output / "lifted.txt").open("w", encoding="utf-8", newline="\n") as out:
            out.write(view.text)
        self.entries.append(summary)
        # 摘要的 static_analysis 带上行为视图的文件名，briefs.md 据此给出入口；旧导出的摘要没有这一项。
        row["static_analysis"] = {**{k: summary[k] for k in ("directory", "status", "residuals", "gaps")},
                                  "lifted": summary["lifted"]["file"]}

    def index(self, doc):
        partial = (any(i["status"] != "complete" for i in self.entries)
                   or self.graph.get("diagnostics") or self.graph.get("host_diagnostics"))
        return {
            "schema_version": 1, "status": "partial" if partial else "complete",
            "function_count": len(self.entries), "functions": self.entries, "inactive": doc["inactive"],
            "assets_sha256": self.digest, "source_sha256": self.graph["source_sha256"],
            "go_source_sha256": self.graph.get("go_source_sha256", {}),
            "include_sha256": self.graph.get("include_sha256", {}),
            "builtin_include_sha256": self.graph.get("builtin_include_sha256", {}),
            "generated_include_sha256": self.graph.get("generated_include_sha256", {}),
            "missing_include_paths": self.graph.get("missing_include_paths", {}),
            "build_context": self.graph.get("build_context"), "parser": self.graph.get("parser"),
            "diagnostics": self.graph.get("diagnostics", []), "host_diagnostics": self.graph.get("host_diagnostics", []),
            "inactive_diagnostics": self.graph.get("inactive_diagnostics", []),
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
