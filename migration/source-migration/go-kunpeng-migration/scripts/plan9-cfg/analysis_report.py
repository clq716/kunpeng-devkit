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
from asset_registry import OBSERVED_BY_CALLER, _covered_operations, default_assets_dir
from plan9_flow import ValueFlow
from plan9_isa import VECTOR_SEGMENTS as SEGMENT_BITS, VECTOR_UNITS, VECTOR_WIDTHS, unit
from plan9_regions import applicable_frame, has_write_origin, symbol_returns


ROOT = default_assets_dir().parent / "plan9-analysis"
# 调用、返回、转移和没有操作数的隐式读取没有逐位使用范围，按整个物理寄存器观察。
WHOLE_REGISTER = len(SEGMENT_BITS)


def write_json(path, data, *, stream=True):
    # 机器读取的明细保留排序，面向读者的 Markdown 和 lifted.txt 保持原格式。
    with path.open("w", encoding="utf-8") as out:
        if stream:
            _write_object(data, out, sort_keys=True)
        else:
            out.write(json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
        out.write("\n")


def _lines(path, records):
    with path.open("w", encoding="utf-8") as out:
        encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode
        for item in records:
            out.write(encode(item) + "\n")


def _write_graph(graph, out):
    """图按原顺序紧凑编码。节点与边分批，大小不一的函数逐个写出。"""
    _write_object(graph, out, sort_keys=False)


def _write_object(data, out, *, sort_keys):
    """按顶层列表逐项编码摘要与索引。规划图还须保留输入的键顺序。"""
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys).encode
    out.write("{")
    for pos, key in enumerate(sorted(data) if sort_keys else data):
        value = data[key]
        if pos:
            out.write(",")
        out.write(encode(key) + ":")
        if not isinstance(value, list):
            out.write(encode(value))
            continue
        out.write("[")
        step = 2048 if not sort_keys and key in ("nodes", "edges") else 1
        for start in range(0, len(value), step):
            if start:
                out.write(",")
            if step == 1:
                out.write(encode(value[start]))
            else:
                out.write(encode(value[start:start + step])[1:-1])
        out.write("]")
    out.write("}")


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


def _pattern_site(fact, by_id):
    """显式元数据优先，禁止同名输出伪造站点标识、证据或确定性。"""
    # 直接附上参与指令的访存事件。位移缺失不补零，也不改变原模式的匹配条件。
    events = [event for oid in fact["operations"] for event in by_id[oid].get("events", ())]
    return {
        **fact["bindings"], "memory_events": events, "site_id": fact["id"], "operation": fact["kind"],
        "anchor": fact["operations"][0], "evidence": fact["operations"], "certainty": fact["certainty"],
        "patterns": [fact["kind"]], "pattern_ids": [fact["id"]],
    }


def _boundary(items, ids, written, uses):
    """回边上的中间值也跨越替换边界，即使下一轮的使用者仍是同一操作。"""
    carried = {v for op in items for choices in op["reads"].values() for v in choices
               if (len(choices) > 1 or v in op["writes"].values()) and v in written}
    outputs = carried | {v for v in written if uses.get(v, set()).difference(ids)}
    return carried, sorted(outputs)


def _segment_bits(index):
    """位段下标对应的左闭右开位区间。"""
    return (SEGMENT_BITS[index - 1] if index else 0), SEGMENT_BITS[index]


# 名字到物理单元、实际读取段数的映射只取决于架构表。
_VECTOR_READS = {name: (unit(name), SEGMENT_BITS.index(bits) + 1) for name, bits in VECTOR_WIDTHS.items()}


def _vector_reads(op, returned, transfers):
    """返回操作数与隐式读取可能读到的位段 {单元: 位段数}，以及在调用、返回、转移处观察的单元。

    只按操作数角色、真实位宽和隐式读写计算。传统 SSE 写入目的寄存器时对旧值的依赖是保留，
    不是读取，不计入。没有对应操作数的隐式读取没有逐位使用范围，按整个物理寄存器读取。
    """
    reads = {}
    for operand, role in zip(op["operands"], op["roles"]):
        for key in ("register", "index"):
            name = operand.get(key)
            if name in _VECTOR_READS and (key == "index" and role != "ignore" or key == "register"
                                          and role in ("read", "read-write", "target", "unknown")):
                reg, count = _VECTOR_READS[name]
                reads[reg] = max(reads.get(reg, 0), count)
    for name in op["reads"]:
        if name in VECTOR_UNITS and name not in reads and name not in op["writes"]:
            reads[name] = WHOLE_REGISTER
    boundary = set(transfers.get(op["id"], ()))
    if op["kind"] == "call":
        boundary |= VECTOR_UNITS.intersection(op["reads"])
    elif op["kind"] == "return":
        boundary |= returned
    return reads, boundary


def _vector_write(op):
    """op 写入的每个向量单元的三个位段状态。written 的整段都是本操作的数据结果，preserve 保留旧值，
    zero 由 VEX/EVEX 编码或不足 128 位的写入清零，unknown 无法精确表示（掩码合并、部分写、结构或编码不明）。
    """
    units = VECTOR_UNITS.intersection(op["writes"])
    if not units:
        return {}
    lane = op.get("lane_effect") or {}
    if op["gaps"] or (lane.get("mask") or {}).get("inactive") == "merge":
        return dict.fromkeys(units, ("unknown",) * len(SEGMENT_BITS))
    # Plan 9 的 V 前缀助记符只有 VEX/EVEX 编码；通道效果里的编码字段是同一结论的另一种证据。
    encoded = op["opcode"].startswith("V") or bool(
        lane.get("encoding") or lane.get("zero_upper") or lane.get("above_xmm") == "zero")
    above = "zero" if encoded else "preserve"
    if op["write_width"] >= SEGMENT_BITS[0]:
        # 128 的整数倍写入覆盖整段，只有没写到的位段才谈清零或保留。
        full = sum(upper <= op["write_width"] for upper in SEGMENT_BITS)
        return dict.fromkeys(units, ("written",) * full + (above,) * (len(SEGMENT_BITS) - full))
    if lane.get("xmm_upper") == "preserve":
        low = "preserve"
    elif lane.get("xmm_upper") in ("zero", "copy") or lane.get("zero_upper"):
        low = "zero"
    else:
        low = "preserve" if not encoded else "unknown"
    return dict.fromkeys(units, (low, above, above))


def _vector_liveness(fn, by_id):
    """按（物理寄存器, 位段）计算每个写向量的操作之后仍被观察的位段及其读者。每个函数只算一次。

    从空集开始，逆序沿边传播各段最近的读者。先计入写后边界观察，再记录结果，
    删除确定覆盖的段，最后加入操作自身对旧值的读取。保留与未知段继续向前传播。
    对固定操作，每段要么透传，要么替换为固定集合。后继取并集，入口读者只增不减。
    入口变化时才重新排入前驱，空块也保留其控制流。无需另算一遍段活性。
    """
    returned = frozenset(VECTOR_UNITS.intersection(fn.get("caller_live_out", ())))
    transfers = fn.get("transfer_live_in", {})
    blocks, writes = defaultdict(list), {}
    for op in by_id.values():
        block = blocks[op["block"]]
        effect = _vector_write(op)
        if effect:
            writes[op["id"]] = effect
        if effect or op["kind"] in ("call", "return") or op["id"] in transfers or not VECTOR_UNITS.isdisjoint(op["reads"]):
            block.append(op)
    if not writes:
        return {"writes": {}, "after": {}, "reads": {}, "widths": {}}
    reads, widths, boundaries = {}, {}, {}
    for ops in blocks.values():
        for op in ops:
            oid = op["id"]
            reads[oid], boundary = _vector_reads(op, returned, transfers)
            if boundary:
                boundaries[oid] = boundary
                widths[oid] = {**reads[oid], **dict.fromkeys(boundary, WHOLE_REGISTER)}
            else:
                widths[oid] = reads[oid]
    succ, preds = defaultdict(set), defaultdict(set)
    for edge in fn.get("edges", ()):
        source, target = edge["from"], edge.get("to")
        if source in blocks and target in blocks:
            succ[source].add(target)
            preds[target].add(source)
    after, readers = {}, {block: {} for block in blocks}
    pending, queued = list(blocks), set(blocks)
    while pending:
        block = pending.pop()
        queued.discard(block)
        live = {}
        for target in succ[block]:
            source = readers[target]
            if not source:
                continue
            if live:
                for segment, who in source.items():
                    live[segment] = live.get(segment, frozenset()) | who
            else:
                live = dict(source)
        for op in reversed(blocks[block]):
            oid = op["id"]
            single = frozenset((oid,))
            for unit in boundaries.get(oid, ()):
                for i in range(WHOLE_REGISTER):
                    live[unit, i] = single
            if oid in writes:
                after[oid] = {
                    (name, i): {reader: SEGMENT_BITS[widths[reader][name] - 1] for reader in who}
                    for name in writes[oid] for i in range(WHOLE_REGISTER)
                    if (who := live.get((name, i))) is not None}
                for name, status in writes[oid].items():
                    for i, state in enumerate(status):
                        if state in ("written", "zero"):
                            live.pop((name, i), None)
            for unit, count in reads[oid].items():
                for i in range(count):
                    live[unit, i] = single
        if live != readers[block]:
            readers[block] = live
            for pred in preds[block] - queued:
                queued.add(pred)
                pending.append(pred)
    return {"writes": writes, "after": after, "reads": reads, "widths": widths}


def _external_uses(value, ids, uses, widths):
    """切片之外使用某个值的消费者及其读取的位宽；调用方观察记为 @caller，标量值没有位宽。"""
    unit = value.rpartition(":")[2]
    consumers = {}
    for consumer in sorted(uses.get(value, set()) - ids):
        count = widths.get(consumer, {}).get(unit)
        consumers[consumer] = SEGMENT_BITS[count - 1] if count else None
    return consumers


def _vector_proof(items, liveness):
    """站点内每个写向量单元的操作：确定写入的位宽、三个位段的状态、读宽和仍被观察的位段及读者。"""
    proof = []
    for op in items:
        for unit, status in sorted(liveness["writes"].get(op["id"], {}).items()):
            live = liveness["after"].get(op["id"], {})
            proof.append({
                "operation": op["id"], "unit": unit, "write_bits": op["write_width"], "segments": list(status),
                "reads": {u: SEGMENT_BITS[count - 1] for u, count in sorted(liveness["reads"][op["id"]].items())},
                "unobserved": [i for i, state in enumerate(status) if state != "written" and (unit, i) not in live],
                "observed": [{"segment": i, "bits": list(_segment_bits(i)), "consumers": live[unit, i]}
                             for i, state in enumerate(status) if state != "written" and (unit, i) in live],
            })
    return proof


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
        carried, outputs = _boundary(items, set(ids), written, uses)
        accesses = [op for op in items if op.get("accesses")]
        if any(op.get("memory") != "read" or not op.get("loaded") for op in accesses):
            continue
        if liveness is None:
            liveness = _vector_liveness(fn, by_id)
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
                value: {"consumers": _external_uses(value, set(ids), uses, liveness["widths"]),
                        "carried": value in carried}
                for value in outputs}
        proof = _vector_proof(items, liveness)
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


def _terminal_copy(fn, row, by_id):
    """只在整函数模板证明唯一尾调时补全局部效果。原图、通用模式与寄存器破坏信息保持原样。"""
    sites = [s for s in row["operations"] if s.get("terminal_call")]
    if len(sites) != 1 or row["observable"].get("gap_count") != 1:
        return
    site, = sites
    effect = site["terminal_call"]
    ident = effect["instruction"]
    op = by_id.get(ident)
    if (site.get("whole_shape") != site["operation"] or effect["operation"] != "abi0_memmove"
            or not op or op["kind"] != "call" or op["gaps"] != ["call-effects-require-summary"]
            or set(site["evidence"]) != set(by_id)
            or fn["regions"][0].get("gaps") != [{"instruction": fn["id"] + "/" + ident, "reason": op["gaps"][0]}]):
        return
    # CALL 的通用缺口和传参依据仍可复核，不能将它当作不读写内存的空操作。
    op["source_gaps"], op["gaps"] = op["gaps"], []
    op["terminal_call"] = effect
    row["observable"].update(terminal_call=effect, gap_count=0)


def _gaps(fn, host, row, ops):
    gaps = [{"operation": op["id"], "reason": reason} for op in ops for reason in op["gaps"]]
    gaps.extend({"operation": op["id"], "reason": "possible-arithmetic-trap", "traps": op["traps"]}
                for op in ops if op.get("traps"))
    gaps.extend({"operation": op["id"], "reason": "result-requires-nonzero-source"}
                for op in ops if op.get("result_requires_nonzero") and not op.get("zero_write"))
    gaps.extend({"operation": op["id"], "reason": "dynamic-string-access-range"} for op in ops if op.get("repeat"))
    gaps.extend(gap for gap in fn["regions"][0]["gaps"] if "block" in gap)
    if not (applicable_frame(fn, host.get("frame")) or {}).get("complete"):
        gaps.append({"reason": "missing-or-incomplete-go-frame"})
    # 槽位证据来自 plan9_regions 的原有分析：跨槽越界按写回指令单列，出口缺失按出口列出未写全的槽。
    # 多次窄写累计覆盖同一槽不在此列，覆盖口径由 _exit_returns 的位图给出。
    for item in row["sinks"].get("slot_overflows") or ():
        gaps.append({"operation": item["instruction"], "reason": "abi-slot-overflow", "slot": item["slot"],
                     "group": item["group"], "width_bits": item["width_bits"], "slot_bits": item["slot_bits"]})
    for exit_ in (row.get("observable") or {}).get("exits") or ():
        if exit_["missing"]:
            gaps.append({"operation": exit_["instruction"], "reason": "incomplete-exit-result",
                         "missing": exit_["missing"]})
    for store in row["sinks"]["state_writes"]:
        if not has_write_origin(store):
            gaps.append({"operation": store["instruction"], "reason": "unknown-write-origin"})
        elif store["through_param"] is None:
            # 已定位全局写，但参数写回契约不能证明整核替换也会更新这个符号。
            gaps.append({"operation": store["instruction"], "reason": "global-write-requires-contract"})
    return gaps


def binding_mismatches(current, rows, registry, hosts=None, kernels=None):
    """从按当前指令语义重建的图核对绑定输入。"""
    pending = {fid for fid, row in rows.items() if row.get("binding_facts") or row.get("pattern_sites")
               or any(s.get("symbol_address") for s in (row.get("sinks") or {}).get("abi_returns", []))}
    pending.update(kernels or {})
    if current is not None:
        report = Report(None, current, per_function=True)
        for fn in current["functions"]:
            if fn.get("goarch") != "amd64" or fn.get("build_active") is False:
                continue
            fid = fn["id"]
            if fid not in rows:
                yield fid, "missing function"
                continue
            pending.discard(fid)
            fresh = {}
            flow = report.take_flow(fn)
            if kernels and fid in kernels:
                # 整核替换还需从当前图复核出口和全部效果，不能只信摘要列出的站点。
                from brief import _build_single_brief
                fresh = _build_single_brief(fn, (hosts or {}).get(fid) or {}, {}, registry, None, None,
                                            flow, {}, {}, report)
                if (fresh["matched_standard_kernel"] != kernels[fid] or fresh["migration_route"] != "standard-kernel"
                        or fresh["operations"] != rows[fid].get("operations")
                        or any(fresh["sinks"][key] != (rows[fid].get("sinks") or {}).get(key)
                               for key in ("abi_returns", "state_writes"))):
                    yield fid, "whole kernel"
            else:
                report.match_sites(fn, fresh, flow, registry)
            if hosts is not None:
                recorded = [s for s in (rows[fid].get("sinks") or {}).get("abi_returns", []) if s.get("symbol_address")]
                if recorded != symbol_returns(fn, flow, (hosts.get(fid) or {}).get("frame")):
                    yield fid, "symbol_address"
            for key, empty in (("pattern_sites", []), ("binding_facts", {})):
                if rows[fid].get(key, empty) != fresh[key]:
                    yield fid, key
    for fid in sorted(pending):
        yield fid, "missing or incomplete graph"


def _group_edges(graph):
    """全包调用、GC 和诊断均已完成。仅分组原始边引用，跨函数边保留在两端。"""
    owner = {}
    groups = {}
    for fn in graph["functions"]:
        fid = fn["id"]
        if fid in groups:
            raise ValueError(f"duplicate function id: {fid}")
        groups[fid] = []
        owner[fid] = fid
        for block in fn["blocks"]:
            owner[fid + "/" + block["id"]] = fid
            for ins in block["instructions"]:
                owner[ins["id"]] = fid
    for edge in graph["edges"]:
        src, dst = owner.get(edge["from"]), owner.get(edge["to"])
        if src is not None:
            groups[src].append(edge)
        if dst is not None and dst != src:
            groups[dst].append(edge)
    return groups


class Report:
    """每次提取只编译一次规则；每个函数独立输出，内存中仅保留索引。"""

    def __init__(self, path, graph, *, per_function=False):
        self.path = path
        self.graph = graph
        self.program = plan9_patterns.load_patterns(ROOT)
        self.pending = _group_edges(graph) if per_function else None
        self.edges = None if per_function else static_ir.edge_index(graph)
        self.specs = None
        self.entries = []
        self.digest = assets_digest()

    def take_flow(self, fn):
        """独占的摘要图按函数构造两套索引，保留长 ID 值流及短 ID 局部证据。"""
        local = {"functions": [fn], "edges": self.pending.pop(fn["id"])}
        self.edges = static_ir.edge_index(local)
        return ValueFlow(local)

    def match_sites(self, fn, row, flow, registry):
        """从指令图生成站点和跨边界证据，导出与计划复算共用。"""
        if self.specs is None:
            self.specs = plan9_patterns.analysis_bindings(self.program, registry)
            self.declared_sites = _declared_sites(registry)
        ops, edges = static_ir.lower(fn, flow, self.edges[fn["id"]])
        if self.pending is not None:
            self.edges = None
        trace = {}
        facts, diagnostics = plan9_patterns.match(self.program, ops, function=fn, trace=trace)
        row["pattern_kinds"] = sorted({f["kind"] for f in facts})
        by_id = {op["id"]: op for op in ops}
        row["pattern_sites"] = [_pattern_site(f, by_id) for f in facts if f["kind"] in self.declared_sites]
        uses = defaultdict(set)
        for op in ops:
            for value in op.get("used_by_caller", ()):
                uses[value].add(OBSERVED_BY_CALLER)
            for choices in op["reads"].values():
                for value in choices:
                    uses[value].add(op["id"])
        row["binding_facts"] = _binding_facts(fn, facts, self.specs, by_id, uses)
        return ops, edges, facts, diagnostics, trace, by_id, uses

    def analyze(self, fn, host, row, flow, registry):
        ops, edges, facts, diagnostics, trace, by_id, uses = self.match_sites(fn, row, flow, registry)
        _terminal_copy(fn, row, by_id)
        gaps = _gaps(fn, host, row, ops)
        gaps.extend(g for g in diagnostics if g["reason"] != "operation-gap" or g.get("invalid_fields"))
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
        return ops, edges, facts, gaps, trace, by_id, uses

    @staticmethod
    def _decision(row):
        """快速摘要和明细索引使用同一缺口计数和整核选择。"""
        gaps = row["observable"]["analysis_gap_count"]
        return {
            "function_id": row["function_id"], "symbol": row["symbol"], "file": row["file"],
            "status": "partial" if gaps else "complete", "gaps": gaps,
            "selected_kernel": row["matched_standard_kernel"] if not gaps else None,
        }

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
            "schema_version": 1, **self._decision(row), "directory": output.name,
            "source_sha256": self.graph["source_sha256"][fn["file"]], "assets_sha256": self.digest,
            "build_context": self.graph.get("build_context"), "coverage": coverage,
            "facts": dict(Counter(item["kind"] for item in facts)),
            "bound_assets": sorted({asset for oid in bound for asset in assignments[oid]}),
            "manual_candidates": row["manual_candidates"],
            "applicability": dict(Counter(m["applicability"] for m in matches)),
            "recognition": dict(Counter(m["recognition"] for m in matches if "recognition" in m)),
            "relation_work": trace["spent"],
            "relation_unknown": sum(r.get("unknown", 0) for r in trace["verdicts"].values()),
            "residuals": len(remaining),
        }
        function = {k: row[k] for k in ("function_id", "symbol", "file", "line", "go_host", "fingerprints",
                                        "gc_pointer_writes", "sinks", "observable", "call_status")}
        if fn.get("source_file"):
            function["source_file"] = summary["source_file"] = fn["source_file"]
        function.update(frame=applicable_frame(fn, host.get("frame")), symbol_info=fn.get("symbol"), text_frame=fn.get("frame"),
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
            write_json(output / (name + ".json"), value, stream=False)
        with (output / "lifted.txt").open("w", encoding="utf-8", newline="\n") as out:
            out.write(view.text)
        self.entries.append(summary)
        # 摘要的 static_analysis 带上行为视图的文件名，briefs.md 据此给出入口；旧导出的摘要没有这一项。
        row["static_analysis"] = {**{k: summary[k] for k in ("directory", "status", "residuals", "gaps")},
                                  "lifted": summary["lifted"]["file"]}

    def _overview(self, entries):
        partial = (any(i["status"] != "complete" for i in entries)
                   or self.graph.get("diagnostics") or self.graph.get("host_diagnostics"))
        return {
            "schema_version": 1, "status": "partial" if partial else "complete",
            "function_count": len(entries), "functions": entries,
        }

    def summary_entry(self, row):
        """逐函数保留最终摘要字段。变体归组只影响迁移路线，不改变站点绑定或候选。"""
        primitives = {c["id"]: c for c in row["candidates"] if c["kind"] == "primitive"}
        return {
            **self._decision(row),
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

    def summary(self, entries, inactive_count):
        return {
            **self._overview(entries), "mode": "summary", "inactive_count": inactive_count,
            "assets_sha256": self.digest, "build_context": self.graph.get("build_context"),
            **{k: self.graph.get(k, []) for k in ("diagnostics", "host_diagnostics", "inactive_diagnostics")},
        }

    def index(self, doc):
        return {
            **self._overview(self.entries), "inactive": doc["inactive"],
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


def _publish_item(source, target):
    run.reject_symlinks(target)
    if source.is_dir() and target.exists():
        if not target.is_dir():
            raise NotADirectoryError(str(target))
        for child in source.iterdir():
            _publish_item(child, target / child.name)
    else:
        # 暂存目录由本次导出独占。首次发布整个函数目录，重跑按文件更新并保留其他内容。
        os.replace(source, target)


def _publish(staged, dest):
    """持有目标目录锁，明细发布成功后才更新索引。"""
    dest.mkdir(parents=True, exist_ok=True)
    lock = os.open(dest, run.OPEN_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for source in sorted(staged.iterdir(), key=lambda item: item.name == "index.json"):
            _publish_item(source, dest / source.name)
    finally:
        os.close(lock)


def export(graph, project, dest, builder, renderer=None, *, consume=False, save_cpg=False):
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
        if save_cpg:
            # 只保存已核验的提取结果。摘要分析按函数释放原图，须在消费第一条记录前暂存。
            if not graph.get("edges"):
                raise ValueError("no graph edges for plan replay")
            with (stage / "cpg.json").open("w", encoding="utf-8") as out:
                _write_graph(graph, out)
        report = Report(stage, graph, per_function=consume)
        doc = builder(graph, project, report=report, consume=consume)
        index = report.index(doc)
        write_json(stage / "index.json", index)
        if renderer:
            write_json(stage / "briefs.json", doc)
            (stage / "briefs.md").write_text(renderer(doc), encoding="utf-8")
        _publish(stage, dest)
    return doc, index
