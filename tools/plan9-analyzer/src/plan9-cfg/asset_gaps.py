"""从分析产物提取维护线索。只做归因和独立计数，不回写指令、事实、绑定或选择。"""

from collections import Counter, defaultdict, deque
import json

from analysis_report import ROOT, assets_digest
from plan9_query import _unique
from static_ir import uncertainty_graph


def read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)


def rows(path):
    with path.open(encoding="utf-8") as src:
        yield from map(json.loads, src)


def load_policy(path=ROOT / "maintenance/gaps.json"):
    """理由名只匹配完整代码。未知理由保留原值并单列，不按日志文字猜测。"""
    doc = read(path)
    names, fallback = doc["categories"], doc["fallback"]
    if (doc["schema_version"] != 1 or set(names) != {f"G{i}" for i in range(1, 8)}
            or not all(isinstance(v, str) and v for v in names.values())
            or set(fallback) != {"gap", "pending", "diagnostic", "project", "relation"}):
        raise ValueError(f"{path}: invalid policy or missing categories")
    lookup = {}
    for item in [*fallback.values(), *doc["rules"]]:
        if (item["category"] not in names or item.get("if_declared", item["category"]) not in names
                or item["layer"] not in {"L0", "L1", "L2", "L3", "L4", "query", "frontend", "review"}
                or item["priority"] not in ("P0", "P1", "P2", "P3")):
            raise ValueError(f"{path}: invalid disposition {item}")
    for item in doc["rules"]:
        if item["source"] not in fallback or not isinstance(item["reasons"], list) or not item["reasons"]:
            raise ValueError(f"{path}: invalid source or reasons")
        for reason in item["reasons"]:
            key = item["source"], reason
            if not isinstance(reason, str) or not reason or key in lookup:
                raise ValueError(f"{path}: duplicate or invalid policy key {key}")
            lookup[key] = item
    return names, lookup, fallback


def propagated_origins(ops, edges):
    """重建已导出字段可证的传播路径。每个状态至多接收两个不同起点，区分唯一、多源和未定位。"""
    targets = {oid for oid, op in ops.items() if op["gaps"] == ["depends-on-unknown-value"]}
    if not targets:
        return {}
    clean = {oid: dict(op, gaps=[]) if oid in targets else op for oid, op in ops.items()}
    # 复用引擎的定义使用关系。已撤回返回证明的调用是可见边界，不猜被调方内部来源。
    seeds, uses = uncertainty_graph(clean, list(edges))
    causes = defaultdict(set)
    pending = deque()
    for seed in seeds:
        oid = seed[0] if isinstance(seed, tuple) else seed
        causes[seed].add(oid)
        pending.append((seed, oid))
    while pending:
        src, origin = pending.popleft()
        for dst in uses.get(src, ()):
            if dst in seeds or len(causes[dst]) == 2 or origin in causes[dst]:
                continue
            causes[dst].add(origin)
            pending.append((dst, origin))
    return {oid: sorted(causes[oid]) if len(causes[oid]) == 1 else
            ("multiple" if causes[oid] else "unresolved") for oid in sorted(targets)}


class Audit:
    """按函数流式汇总，独立层允许交叠。项目诊断与代表函数缺口各自计数。"""

    def __init__(self, graph, *, examples=False, target_assets=None):
        self.categories, self.policy, self.fallback = load_policy()
        self.digest = assets_digest(target_assets)
        self.nodes = {n["id"]: n for n in graph["nodes"]}
        self.examples = examples
        self.groups = {}
        self.levels = {k: Counter(operations=0, functions=0) for k in ("L1", "L2", "L3", "regions", "L4")}
        self.totals = Counter(functions=0, reachable=0, gaps=0, region_without_rule=0,
                              unproven_facts=0, inactive_diagnostics=0)
        self.activity = Counter()
        self.seen_rules = set()
        self.origins = Counter(unique=0, multiple=0, unresolved=0)
        self.roots = Counter()
        self.missing = set()

    def _record(self, project, function, source, reason, *, asset="", example=None, count=1, sole=False):
        policy = self.policy.get((source, reason))
        if policy is None:
            policy = self.fallback[source]
            if source in ("gap", "pending"):
                self.missing.add((source, reason))
        declared = asset in self.nodes and self.nodes[asset].get("resolution") != "runtime"
        category = policy["if_declared"] if "if_declared" in policy and declared else policy["category"]
        level = self.nodes.get(asset, {}).get("level", policy["layer"]) if policy["layer"] == "query" else policy["layer"]
        key = (source, reason, asset)
        if key not in self.groups:
            self.groups[key] = dict(source=source, reason=reason, asset=asset or None, layer=level,
                                    category=category, priority=policy["priority"], count=0,
                                    declared=declared if asset else None,
                                    functions=set(), projects=set(), sole_reason_functions=set())
        group = self.groups[key]
        group["count"] += count
        group["projects"].add(project)
        if function is not None:
            group["functions"].add((project, function))
            if sole:
                group["sole_reason_functions"].add((project, function))
        if self.examples and example:
            group.setdefault("example", dict(project=project, function=function, **example))

    def project(self, project, status, doc=None):
        if status in ("unsupported", "error"):
            self._record(project, None, "project", status)
        if doc is not None:
            if doc["assets_sha256"] != self.digest:
                raise ValueError("资产摘要不一致，请使用对应版本的分析产物")
            for name in ("diagnostics", "host_diagnostics"):
                for issue in doc[name]:
                    self._record(project, None, "diagnostic", issue.get("kind") or "unknown")
            self.totals["inactive_diagnostics"] += len(doc.get("inactive_diagnostics", ()))

    def inspect(self, project, folder, item):
        ops = list(rows(folder / "semantics.jsonl"))
        facts = list(rows(folder / "facts.jsonl"))
        matches, gaps = read(folder / "matches.json"), read(folder / "gaps.json")
        self.function(project, folder, item, ops, facts, matches, gaps)
        return ops, facts, matches, gaps

    def function(self, project, folder, item, ops, facts, matches, gaps):
        """检查事实、操作与覆盖之间的引用，避免跨函数合并相同的局部 ID。"""
        fn = item["function_id"]
        by_id = {op["id"]: op for op in ops}
        cov = item["coverage"]
        if (item["assets_sha256"] != self.digest or len(by_id) != len(ops)
                or len(by_id) != cov["reachable"] or len(gaps) != item["gaps"]
                or item != read(folder / "summary.json")):
            raise ValueError(f"{fn}: 摘要、资产或操作数不一致")
        valid = {oid for oid, op in by_id.items() if not op["gaps"]}
        if len(by_id) - len(valid) != cov["highest_level"]["unknown"]:
            raise ValueError(f"{fn}: 未知操作数不一致")
        at = dict(L1=valid, L2=set(), L3=set(), regions=set(), L4=set())
        for fact in facts:
            ids = set(fact["operations"])
            if not ids or not ids <= by_id.keys() or fact["certainty"] not in ("unknown", "observed"):
                raise ValueError(f"{fn}: 无效事实证据")
            if fact["certainty"] == "unknown":
                self.totals["unproven_facts"] += 1
                continue
            if not ids <= valid:
                raise ValueError(f"{fn}: 事实引用未知操作")
            region = fact.get("source") == "region-analysis"
            level = "regions" if region else fact["level"]
            if not region:
                key = "rule:" + fact["rule"]
                if self.nodes.get(key, {}).get("level") != level:
                    raise ValueError(f"{fn}: 未声明的规则 {key}")
                self.seen_rules.add(key)
            at[level].update(ids)
        for match in matches:
            self.activity["/".join([match["kind"], match.get("recognition", "-"), match["applicability"]])] += 1
            for pending in match.get("pending_bindings", ()):
                self._record(project, fn, "pending", pending["reason"], asset="primitive:" + match["id"],
                             example={"site": pending["site_id"], "operations": pending["operations"]})
            for binding in match["bindings"]:
                ids = set(binding["operations"])
                if not ids or len(ids) != len(binding["operations"]) or at["L4"] & ids:
                    raise ValueError(f"{fn}: 重复或空绑定")
                at["L4"].update(ids)
        if item["selected_kernel"]:
            if gaps or at["L4"] or not any(m["id"] == item["selected_kernel"] and m["kind"] == "kernel"
                                           and m["applicability"] == "full" for m in matches):
                raise ValueError(f"{fn}: 完整内核缺少适用证据")
            at["L4"] = valid
        if len(at["L4"]) != cov["bound"] or not at["L4"] <= valid:
            raise ValueError(f"{fn}: 绑定覆盖不一致")
        for name, ids in at.items():
            self.levels[name].update(operations=len(ids), functions=int(bool(ids)))
        self.totals.update(functions=1, reachable=len(ops), gaps=len(gaps),
                           region_without_rule=int(bool(at["regions"]) and not at["L3"]))
        if gaps:
            self._gaps(project, fn, folder, by_id, gaps)
        if item["relation_unknown"]:
            self._relations(project, fn, folder, item)

    def _gaps(self, project, fn, folder, ops, gaps):
        origins = propagated_origins(ops, rows(folder / "dataflow.jsonl"))
        for target, sources in origins.items():
            if isinstance(sources, list):
                root = ops[sources[0]]
                code = root["opcode"] if root["gaps"] != ["depends-on-unknown-value"] else "undefined-flag"
                self.roots[code] += 1
                self.origins["unique"] += 1
            else:
                self.origins[sources] += 1
        reasons = {g["reason"].partition(":")[0] for g in gaps}
        for gap in gaps:
            reason = gap["reason"].partition(":")[0]
            oid = gap.get("operation")
            op = ops[oid] if oid else {}
            example = {"operation": oid, "opcode": op.get("opcode"), "origins": origins.get(oid)}
            asset = "opcode:" + op["opcode"] if reason == "unmodelled-instruction-effects" and op else ""
            if reason == "budget-exhausted" and "rule:" + gap["kind"] in self.nodes:
                asset = "rule:" + gap["kind"]
            self._record(project, fn, "gap", reason, asset=asset, example=example, sole=len(reasons) == 1)

    def _relations(self, project, fn, folder, item):
        trace = read(folder / "relations.json")
        recorded = Counter()
        for sample in trace["unknown"]:
            name = sample["relation"]
            recorded[name] += 1
            self._record(project, fn, "relation", name, asset="rule:" + sample["rule"], example=sample)
        # unknown 只保留有上限的示例。未保存规则 ID 的部分不能套用首个样例。
        if recorded.keys() - trace["verdicts"].keys():
            raise ValueError(f"{fn}: 谓词样例缺少对应求值记录")
        for name, stats in trace["verdicts"].items():
            left = stats.get("unknown", 0) - recorded[name]
            if left < 0:
                raise ValueError(f"{fn}: 谓词样例多于求值数")
            if left:
                self._record(project, fn, "relation", name, count=left)
                recorded[name] += left
        if sum(recorded.values()) != item["relation_unknown"]:
            raise ValueError(f"{fn}: 未决谓词数量不符")

    def result(self):
        groups = [{k: len(v) if isinstance(v, set) else v for k, v in group.items()}
                  for group in self.groups.values()]
        groups.sort(key=lambda g: (g["priority"], -g["projects"], -g["functions"], -g["count"],
                                   g["source"], g["reason"], g["asset"] or ""))
        return {"schema_version": 1, "assets_sha256": self.digest, "categories": self.categories,
                "review_required": True,
                "totals": self.totals, "independent_coverage": self.levels, "candidates": self.activity,
                "propagation": dict(self.origins, unique_by_root=self.roots),
                "unobserved_rules": sorted(k for k in self.nodes if k.startswith("rule:") and k not in self.seen_rules),
                "unclassified": sorted(self.missing), "findings": groups}

