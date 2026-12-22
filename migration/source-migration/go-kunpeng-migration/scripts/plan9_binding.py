"""从源端操作、模式和活性信息推导目标站点、覆盖与未绑定区域。"""

from collections import Counter, defaultdict
import hashlib
from itertools import groupby
from pathlib import Path
from typing import Optional

from asset_registry import (
    _covered_operations, analysis_bindings, collect_magic_constants, declared_sites, default_assets_dir,
)
from plan9_api import (
    brief, evidence, symbol_returns,
    boundary, external_uses, operation_levels, value_consumers, vector_liveness, vector_proof,
)
import plan9_routes


ASSET_SUFFIXES = (".json", ".h", ".c", ".tmpl", ".csv")


def registry_digest(base: Optional[Path] = None) -> str:
    """对三库资产文件的内容取摘要；资产变化后旧计划与旧生成记录即失效。"""
    root = Path(base or default_assets_dir())
    hasher = hashlib.sha256()
    for suffix in ASSET_SUFFIXES:
        for path in sorted(root.rglob(f"*{suffix}")):
            hasher.update(path.relative_to(root).as_posix().encode("utf-8"))
            hasher.update(hashlib.sha256(path.read_bytes()).digest())
    return hasher.hexdigest()


def _pattern_site(fact, by_id):
    """显式元数据优先，禁止同名输出伪造站点标识、证据或确定性。"""
    # 直接附上参与指令的访存事件。位移缺失不补零，也不改变原模式的匹配条件。
    events = [event for oid in fact["operations"] for event in by_id[oid].get("events", ())]
    return {
        **fact["bindings"], "memory_events": events, "site_id": fact["id"], "operation": fact["kind"],
        "anchor": fact["operations"][0], "evidence": fact["operations"], "certainty": fact["certainty"],
        "patterns": [fact["kind"]], "pattern_ids": [fact["id"]],
    }


def _binding_facts(fn, facts, specs, by_id, uses, liveness=None):
    """只保留有原语契约的计算。摘要复算也需核对输入、结果和切片之外仍活跃的值。

    向量写入不再按全函数最大宽度拦截。位段活性每个函数只算一次，站点带位段证明，
    由注册表按同一契约核对后决定放行还是挂起。
    """
    kinds = {spec["pattern"] for spec in specs.values()}
    evidence = {}
    for fact in facts:
        if fact["kind"] not in kinds or fact["certainty"] != "observed":
            continue
        ids = fact["operations"]
        items = [by_id[i] for i in ids]
        # 修改机器栈指针的副作用不能作为普通整数结果交给局部原语。
        if any("SP" in op["writes"] or op.get("traps") or op.get("result_requires_nonzero") for op in items):
            continue
        written = {v for op in items for v in op["writes"].values()}
        carried, outputs = boundary(items, set(ids), written, uses)
        accesses = [op for op in items if op.get("accesses")]
        if any(op.get("memory") != "read" or not op.get("loaded") for op in accesses):
            continue
        if liveness is None:
            liveness = vector_liveness(fn, by_id)
        inputs = {choices[0] for op in items for choices in op["reads"].values() if len(choices) == 1}
        inputs.update(value for op in items for value in op.get("merged", ()))
        entry = {
            "kind": fact["kind"], "operations": ids, "bindings": fact["bindings"],
            "inputs": sorted(inputs - written), "writes": sorted(written), "live_out": outputs,
            "loads": {op["loaded"]: op["accesses"][0]["width_bits"] for op in accesses},
        }
        # 切片之外仍活跃的值列出消费者和跨界原因；回边携带的值即使下一轮仍由同一操作使用也列出。
        if outputs:
            entry["outputs"] = {
                value: {"consumers": external_uses(value, set(ids), uses, liveness["widths"]),
                        "carried": value in carried}
                for value in outputs}
        proof = vector_proof(items, liveness)
        if proof:
            entry["vector"] = proof
        evidence[fact["id"]] = entry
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
    levels = operation_levels(ops, facts)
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
        carried, outputs = boundary(items, ids, written, uses)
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


class Matcher:
    """同一份目标契约用于首次匹配与从原始图独立校验。"""

    def __init__(self, registry, program, project_root=None):
        self.registry = dict(registry, magic_constants=collect_magic_constants(registry))
        self.specs = analysis_bindings(program, registry)
        self.kinds = declared_sites(registry)
        self.source = plan9_routes.file_sources(project_root)

    def bind(self, fn, row, facts, by_id):
        patterns = [f for f in facts if f.get("source") != "region-analysis"]
        uses = value_consumers(by_id.values())
        row["pattern_sites"] = [_pattern_site(f, by_id) for f in patterns if f["kind"] in self.kinds]
        row["binding_facts"] = _binding_facts(fn, patterns, self.specs, by_id, uses)
        return uses

    def match(self, fn, row, ops, facts, gaps):
        by_id = {op["id"]: op for op in ops}
        if len(by_id) != len(ops):
            raise ValueError("duplicate operation id")
        uses = self.bind(fn, row, facts, by_id)
        plan9_routes.enrich(row, self.registry, self.source)
        matches, assignments = _matches(row, facts, self.registry, by_id, gaps)
        coverage, levels, bound = _coverage(ops, facts, assignments, row["binding_conflicts"])
        remaining = _residuals(ops, uses, levels, bound)
        row["static_analysis"]["residuals"] = len(remaining)
        result = {
            "coverage": coverage,
            "bound_assets": sorted({asset for oid in bound for asset in assignments[oid]}),
            "manual_candidates": row["manual_candidates"],
            "applicability": dict(Counter(m["applicability"] for m in matches)),
            "recognition": dict(Counter(m["recognition"] for m in matches if "recognition" in m)),
            "selected_kernel": row["matched_standard_kernel"] if not gaps else None,
            "residuals": len(remaining),
        }
        return result, matches, remaining


class MatchingReport(evidence.Report):
    """按函数消费源端 IR，避免批量重放额外落盘。"""

    def __init__(self, graph, registry, *, project=None, consume=False):
        super().__init__(None, graph, per_function=consume)
        self.matcher = Matcher(registry, self.program, project)

    def analyze(self, fn, host, row, flow):
        detail = super().analyze(fn, host, row, flow)
        self.matcher.bind(fn, row, detail[2], detail[5])
        plan9_routes.enrich(row, self.matcher.registry, self.matcher.source)
        return detail


def binding_mismatches(current, rows, registry, hosts=None, kernels=None):
    """从按当前指令语义重建的图核对绑定输入。"""
    pending = {fid for fid, row in rows.items() if row.get("binding_facts") or row.get("pattern_sites")
               or any(s.get("symbol_address") for s in (row.get("sinks") or {}).get("abi_returns", []))}
    pending.update(kernels or {})
    if current is not None:
        report = MatchingReport(current, registry, consume=True)
        matcher = report.matcher
        for fn in current["functions"]:
            if fn.get("goarch") != "amd64" or fn.get("build_active") is False:
                continue
            fid = fn["id"]
            if fid not in rows:
                yield fid, "missing function"
                continue
            if rows[fid].get("scope_status") in ("out-of-scope", "hw-probe"):
                report.drop_function(fn)
                pending.discard(fid)
                continue
            pending.discard(fid)
            fresh = {}
            flow = report.take_flow(fn)
            if kernels and fid in kernels:
                # 整核替换还需从当前图复核出口和全部效果，不能只信摘要列出的站点。
                fresh = brief.build_single_brief(fn, (hosts or {}).get(fid) or {}, None, flow, {}, {}, report)
                if (fresh["matched_standard_kernel"] != kernels[fid] or fresh["migration_route"] != "standard-kernel"
                        or fresh["operations"] != rows[fid].get("operations")
                        or any(fresh["sinks"][key] != (rows[fid].get("sinks") or {}).get(key)
                               for key in ("abi_returns", "state_writes"))):
                    yield fid, "whole kernel"
            else:
                _, _, facts, _, _, by_id = report.match_sites(fn, fresh, flow)
                matcher.bind(fn, fresh, facts, by_id)
            if hosts is not None:
                recorded = [s for s in (rows[fid].get("sinks") or {}).get("abi_returns", []) if s.get("symbol_address")]
                if recorded != symbol_returns(fn, flow, (hosts.get(fid) or {}).get("frame")):
                    yield fid, "symbol_address"
            for key, empty in (("pattern_sites", []), ("binding_facts", {})):
                if rows[fid].get(key, empty) != fresh[key]:
                    yield fid, key
    for fid in sorted(pending):
        yield fid, "missing or incomplete graph"
