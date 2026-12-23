"""从源端分析产物提取维护线索。只做归因和独立计数，不回写指令或事实。"""

from collections import Counter, defaultdict, deque
from hashlib import sha256
from io import StringIO
import json

from analysis_report import ROOT, SCHEMA_VERSION, assets_digest, engine_digest, file_digest
from plan9_query import _unique
from static_ir import uncertainty_graph


def _check_digest(path, hashes, actual):
    if not isinstance(hashes, dict) or not hashes.get(path.name):
        raise ValueError(f"{path}: 缺少分析证据摘要，请重新分析")
    if hashes[path.name] != actual:
        raise ValueError(f"{path}: 分析证据摘要不一致")


def read(path, *, hashes=None):
    if hashes is None:
        text = path.read_text(encoding="utf-8")
    else:
        data = path.read_bytes()
        _check_digest(path, hashes, sha256(data).hexdigest())
        text = data.decode("utf-8")
    return json.loads(text, object_pairs_hook=_unique)


def rows(path):
    with path.open(encoding="utf-8") as src:
        yield from map(json.loads, src)


def _checked_rows(path, hashes):
    """按完整行分批，核对与解析同一批原始字节。全部通过后才交给审计统计。"""
    digest, records, error = sha256(), [], None
    with path.open("rb") as stream:
        while lines := stream.readlines(262144):
            data = b"".join(lines)
            digest.update(data)
            if error is None:
                try:
                    records.extend(map(json.loads, StringIO(data.decode("utf-8"), newline=None)))
                except ValueError as exc:
                    # 摘要不匹配优先报告证据变化。后续批次只核对字节。
                    error = exc
    _check_digest(path, hashes, digest.hexdigest())
    if error is not None:
        raise error
    return records


def load_policy(path=ROOT / "maintenance/gaps.json"):
    """理由名只匹配完整代码。未知理由保留原值并单列，不按日志文字猜测。"""
    doc = read(path)
    names = doc["categories"]
    if (set(names) != {f"G{i}" for i in range(1, 8)}
            or not all(isinstance(v, str) and v for v in names.values())):
        raise ValueError(f"{path}: invalid policy or missing categories")
    rules, fallback = policy_entries(doc, path, names, sources={"gap", "diagnostic", "project", "relation"},
                                     layers={"L0", "L1", "L2", "L3", "query", "frontend", "review"})
    return names, rules, fallback


def policy_entries(doc, path, names, *, sources, layers):
    """校验归因规则的层级、默认项和理由代码，拒绝重复声明。"""
    fallback = doc["fallback"]
    if doc["schema_version"] != 1 or set(fallback) != sources:
        raise ValueError(f"{path}: invalid policy or missing defaults")
    lookup = {}
    for item in [*fallback.values(), *doc["rules"]]:
        if (item["category"] not in names or item.get("if_declared", item["category"]) not in names
                or item["layer"] not in layers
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
    return lookup, fallback


def gap_inputs(folder, item):
    """普通批量与审计都从已核对的操作和缺口判断是否需要追溯。"""
    hashes = item.get("evidence_sha256")
    ops = _checked_rows(folder / "semantics.jsonl", hashes)
    return ops, read(folder / "gaps.json", hashes=hashes)


def checked_origins(folder, item, ops):
    hashes = item.get("evidence_sha256")
    return _propagated_origins(ops, lambda: _checked_rows(folder / "dataflow.jsonl", hashes),
                               lambda: read(folder / "function.json", hashes=hashes).get("cfg"))


def propagated_origins(ops, edges, *, cfg=None):
    return _propagated_origins(ops, lambda: list(edges), lambda: cfg)


def _propagated_origins(ops, load_edges, load_cfg):
    """重建已导出字段可证的传播路径。每个状态至多接收两个不同起点，区分唯一、多源和未定位。"""
    targets = {oid for oid, op in ops.items() if op["gaps"] == ["depends-on-unknown-value"]}
    if not targets:
        return {}
    clean = {oid: dict(op, gaps=[]) if oid in targets else op for oid, op in ops.items()}
    # 复用引擎的定义使用关系。已撤回返回证明的调用是可见边界，不猜被调方内部来源。
    seeds, uses = uncertainty_graph(clean, load_edges(), load_cfg=load_cfg)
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

    checked_reasons = {"gap"}

    def __init__(self, graph, *, examples=False):
        self.categories, self.policy, self.fallback = load_policy()
        self.digest = self.source_digest = assets_digest()
        self.engine = engine_digest()
        self.nodes = {n["id"]: n for n in graph["nodes"]}
        self.examples = examples
        self.groups = {}
        self.levels = {k: Counter(operations=0, functions=0) for k in ("L1", "L2", "L3", "regions")}
        self.totals = Counter(functions=0, reachable=0, gaps=0, region_without_rule=0,
                              unproven_facts=0, inactive_diagnostics=0)
        self.seen_rules = set()
        self.origins = Counter(unique=0, multiple=0, unresolved=0)
        self.roots = Counter()
        self.missing = set()

    def _record(self, project, function, source, reason, *, asset="", example=None, count=1, sole=False):
        policy = self.policy.get((source, reason))
        if policy is None:
            policy = self.fallback[source]
            if source in self.checked_reasons:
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
            if doc["assets_sha256"] != self.source_digest:
                raise ValueError("资产摘要不一致，请使用对应版本的分析产物")
            if doc["schema_version"] != SCHEMA_VERSION or doc["engine_sha256"] != self.engine:
                raise ValueError("分析版本或脚本摘要不一致，请重新分析")
            for name in ("diagnostics", "host_diagnostics"):
                for issue in doc[name]:
                    self._record(project, None, "diagnostic", issue.get("kind") or "unknown")
            self.totals["inactive_diagnostics"] += len(doc.get("inactive_diagnostics", ()))

    def inspect(self, project, folder, item):
        return self.inspect_with_origins(project, folder, item)[:3]

    def inspect_with_origins(self, project, folder, item):
        """批处理复用本轮已核对的证据和传播来源，避免二次读取和求解。"""
        ops, gaps = gap_inputs(folder, item)
        hashes = item["evidence_sha256"]
        path = folder / "function.json"
        _check_digest(path, hashes, file_digest(path))
        facts = _checked_rows(folder / "facts.jsonl", hashes)
        origins = self.function(project, folder, item, ops, facts, gaps)
        return ops, facts, gaps, origins

    def function(self, project, folder, item, ops, facts, gaps):
        """检查事实、操作与覆盖之间的引用，避免跨函数合并相同的局部 ID。"""
        fn = item["function_id"]
        by_id = {op["id"]: op for op in ops}
        cov = item["coverage"]
        if (item["assets_sha256"] != self.source_digest or len(by_id) != len(ops)
                or len(by_id) != cov["reachable"] or len(gaps) != item["gaps"]
                or item != read(folder / "summary.json")):
            raise ValueError(f"{fn}: 摘要、资产或操作数不一致")
        valid = {oid for oid, op in by_id.items() if not op["gaps"]}
        if len(by_id) - len(valid) != cov["highest_level"]["unknown"]:
            raise ValueError(f"{fn}: 未知操作数不一致")
        at = dict(L1=valid, L2=set(), L3=set(), regions=set())
        for fact in facts:
            ids = set(fact["operations"])
            if (not ids or not ids <= by_id.keys() or fact["certainty"] not in ("unknown", "observed")
                    or fact["level"] not in ("L2", "L3")):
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
        third = at["L3"] | at["regions"]
        highest = dict(L1=len(valid - third - at["L2"]), L2=len(at["L2"] - third),
                       L3=len(third), unknown=len(by_id) - len(valid))
        if highest != cov["highest_level"]:
            raise ValueError(f"{fn}: 分层覆盖与事实不一致")
        for name, ids in at.items():
            self.levels[name].update(operations=len(ids), functions=int(bool(ids)))
        self.totals.update(functions=1, reachable=len(ops), gaps=len(gaps),
                           region_without_rule=int(bool(at["regions"]) and not at["L3"]))
        origins = self._gaps(project, item, folder, by_id, gaps) if gaps else {}
        if item["relation_unknown"]:
            self._relations(project, fn, folder, item)
        return origins

    def _gaps(self, project, item, folder, ops, gaps):
        fn = item["function_id"]
        origins = checked_origins(folder, item, ops)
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
        return origins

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
        return {"schema_version": 1, "assets_sha256": self.digest, "engine_sha256": self.engine,
                "categories": self.categories,
                "review_required": True,
                "totals": self.totals, "independent_coverage": self.levels,
                "propagation": dict(self.origins, unique_by_root=self.roots),
                "unobserved_rules": sorted(k for k in self.nodes if k.startswith("rule:") and k not in self.seen_rules),
                "unclassified": sorted(self.missing), "findings": groups}

