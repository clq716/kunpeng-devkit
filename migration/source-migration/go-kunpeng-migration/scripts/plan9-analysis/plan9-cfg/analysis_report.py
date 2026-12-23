"""按函数发布指令、值流、模式和源端语义缺口。"""

from collections import Counter, defaultdict
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

import lift
import prepare
import run
import static_ir
import plan9_loop_opt
import plan9_patterns
from analyzer_common import ANALYSIS_ASSETS_DIR, SRC_DIR
from plan9_frame import matches_arg_size, unknown_memory
from plan9_flow import ValueFlow
from plan9_isa import ABI0_ZERO_SIZE_EXEMPT_FLAG, MEMORY_ORDERING, VECTOR_SEGMENTS as SEGMENT_BITS, VECTOR_UNITS, operation_of
from plan9_feature_query import refine_counter_read, refine_register_read
from plan9_relations import vector_read_segments, vector_write_segments as _vector_write
from plan9_regions import (
    applicable_frame, data_tables, frame_extent, has_write_origin, proven_nonzero_source, symbol_returns,
)


ROOT = ANALYSIS_ASSETS_DIR
SCHEMA_VERSION = 2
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
    """用写出的同一份字节生成摘要，避免为证据再读一次数据流。"""
    digest = sha256()
    with path.open("wb") as out:
        encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode
        for item in records:
            data = (encode(item) + "\n").encode("utf-8")
            out.write(data)
            digest.update(data)
    return digest.hexdigest()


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
    """仅对源端规则取摘要，工具代码另行记录。"""
    digest = sha256()
    for path in sorted(ROOT.rglob("*.json")):
        digest.update(path.relative_to(ROOT.parent).as_posix().encode())
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def engine_digest():
    """独立工具以源码分发，每次发布或复用结果前核对实际分析代码。"""
    digest = sha256()
    for path in sorted(
        p for p in SRC_DIR.rglob("*.py")
        if "vendor" not in p.parts and "__pycache__" not in p.parts
    ):
        digest.update(path.relative_to(SRC_DIR).as_posix().encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest())
    prepare.digest_extractor(digest, Path(__file__).parent)
    return digest.hexdigest()


def file_digest(path):
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(262144), b""):
            digest.update(chunk)
    return digest.hexdigest()


def operation_levels(ops, facts):
    levels = {op["id"]: "unknown" if op["gaps"] else "L1" for op in ops}
    for fact in facts:
        if fact.get("certainty") == "unknown":
            continue
        for oid in fact["operations"]:
            if levels[oid] != "unknown":
                levels[oid] = max(levels[oid], fact["level"])
    return levels


def value_consumers(ops):
    uses = defaultdict(set)
    for op in ops:
        for choices in op["reads"].values():
            for value in choices:
                uses[value].add(op["id"])
    return uses


def boundary(items, ids, written, uses):
    """回边上的中间值也跨越替换边界，即使下一轮的使用者仍是同一操作。"""
    carried = {v for op in items for choices in op["reads"].values() for v in choices
               if (len(choices) > 1 or v in op["writes"].values()) and v in written}
    outputs = carried | {v for v in written if uses.get(v, set()).difference(ids)}
    return carried, sorted(outputs)


def _segment_bits(index):
    """位段下标对应的左闭右开位区间。"""
    return (SEGMENT_BITS[index - 1] if index else 0), SEGMENT_BITS[index]


def _vector_reads(op, exit_boundary=False):
    reads = vector_read_segments(op)
    boundary = VECTOR_UNITS.intersection(op["reads"]) if op["kind"] == "call" else set()
    if exit_boundary:
        boundary |= VECTOR_UNITS
    return reads, boundary


def vector_liveness(fn, by_id):
    """按（物理寄存器, 位段）计算每个写向量的操作之后仍被观察的位段及其读者。每个函数只算一次。

    从空集开始，逆序沿边传播各段最近的读者。先计入写后边界观察，再记录结果，
    删除确定覆盖的段，最后加入操作自身对旧值的读取。保留与未知段继续向前传播。
    对固定操作，每段要么透传，要么替换为固定集合。后继取并集，入口读者只增不减。
    入口变化时才重新排入前驱，空块也保留其控制流。无需另算一遍段活性。
    """
    outgoing = defaultdict(list)
    for edge in fn.get("edges", ()):
        outgoing[edge["from"]].append(edge)
    blocks, writes, last_op = defaultdict(list), {}, {}
    for op in by_id.values():
        last_op[op["block"]] = op["id"]
    boundary_ops = set()
    for block, tail in last_op.items():
        edges = outgoing[block]
        if (not edges
                or any(e.get("unresolved_reason")
                       or (not e.get("to") and e["kind"] not in ("return", "trap", "call"))
                       or (e["kind"] == "return" and by_id[tail].get("operands"))
                       for e in edges)):
            boundary_ops.add(tail)
    for op in by_id.values():
        block = blocks[op["block"]]
        effect = _vector_write(op)
        if effect:
            writes[op["id"]] = effect
        if (effect or op["kind"] in ("call", "return") or op["id"] in boundary_ops
                or not VECTOR_UNITS.isdisjoint(op["reads"])):
            block.append(op)
    if not writes:
        return {"writes": {}, "after": {}, "reads": {}, "widths": {}}
    reads, widths, boundaries = {}, {}, {}
    for ops in blocks.values():
        for op in ops:
            oid = op["id"]
            reads[oid], boundary = _vector_reads(op, oid in boundary_ops)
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


def external_uses(value, ids, uses, widths):
    """切片之外使用某个值的消费者及其读取的位宽；调用方观察记为 @caller，标量值没有位宽。"""
    unit = value.rpartition(":")[2]
    consumers = {}
    for consumer in sorted(uses.get(value, set()) - ids):
        count = widths.get(consumer, {}).get(unit)
        consumers[consumer] = SEGMENT_BITS[count - 1] if count else None
    return consumers


def vector_proof(items, liveness):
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
    row["observable"]["terminal_call"] = effect


def _prove_post_nt_store_fences(fn, row, by_id):
    """核验每条非暂存写是否在到达普通内存写或退出函数前，沿全部控制路径必经 store+store 屏障。"""
    if (fn.get("macro_incomplete") or fn.get("possible_interior_entry")
            or any(unknown_memory(op) or op["kind"] == "call" for op in by_id.values())):
        return
    store_fences = {
        op["id"] for op in by_id.values()
        if (mo := op.get("memory_ordering")) and "store" in mo["before"] and "store" in mo["after"]
    }
    if not store_fences:
        return
    block_ops = defaultdict(list)
    for op in by_id.values():
        block_ops[op["block"]].append(op)
    out_edges = defaultdict(list)
    for edge in fn.get("edges") or ():
        src = edge["from"]
        if src in block_ops:
            if edge.get("unresolved_reason") or edge["kind"] == "unresolved":
                return
            out_edges[src].append(edge)

    nt_ordering = []
    for bid, ops_in_block in block_ops.items():
        for idx, nt in enumerate(ops_in_block):
            if nt["kind"] != "store-non-temporal" or nt["gaps"] != ["non-temporal-store-requires-ordering"]:
                continue
            work, visited, fenced_by, safe = [(bid, idx + 1)], {(bid, idx + 1)}, set(), True
            while work and safe:
                cur_block, start = work.pop()
                hit_fence = False
                for cur in block_ops[cur_block][start:]:
                    if cur["id"] in store_fences:
                        fenced_by.add(cur["id"])
                        hit_fence = True
                        break
                    if any("write" in (a.get("access") or "") and not a.get("non_temporal")
                           for a in (cur.get("accesses") or ())):
                        safe = False
                        break
                if not safe or hit_fence:
                    continue
                edges = out_edges[cur_block]
                if not edges:
                    safe = False
                    break
                for edge in edges:
                    dst = edge.get("to")
                    if edge["kind"] in ("return", "trap") or not dst or dst not in block_ops:
                        safe = False
                        break
                    state = (dst, 0)
                    if state not in visited:
                        visited.add(state)
                        work.append(state)
            if safe and fenced_by:
                nt["source_gaps"], nt["gaps"] = list(nt["gaps"]), []
                nt["non_temporal_ordering"] = {"fenced_by": sorted(fenced_by), "before_exit": True}
                nt_ordering.append({"instruction": nt["id"], **nt["non_temporal_ordering"]})
    if nt_ordering:
        row["observable"]["non_temporal_ordering"] = nt_ordering


def _fence_ordering(fn, row, by_id):
    """仅说明实际执行该指令时的可见性次序。对全路径必经 store 屏障的非暂存写核销排序缺口。"""
    fences = [g for g in fn["regions"][0]["gaps"]
              if g.get("reason") == "memory-ordering-barrier" and "instruction" in g]
    # 未建模调用或指令可能包含其他可观察访存，不能仅用已知的访问类别说明其排序。
    if not fences or fn.get("macro_incomplete") or any(unknown_memory(op) for op in by_id.values()):
        return
    ordering = []
    for gap in fences:
        op = by_id.get(static_ir.short(gap["instruction"]))
        if (not op or not (accesses := MEMORY_ORDERING.get(op["kind"])) or operation_of(op["opcode"]) != op["kind"]
                or op["gaps"] != [gap["reason"]] or op["operands"] or op["roles"] or op["reads"] or op["writes"]
                or op.get("accesses") or op["width"] or op["write_width"] or "encoding_evidence" in op):
            continue
        op["source_gaps"], op["gaps"] = op["gaps"], []
        op["memory_ordering"] = {"scope": "if-executed", "relation": "global-visibility",
                                 "before": list(accesses), "after": list(accesses)}
        ordering.append({"instruction": op["id"], **op["memory_ordering"]})
    if ordering:
        row["observable"]["memory_ordering"] = ordering
    _prove_post_nt_store_fences(fn, row, by_id)


def _argument_size_gap(fn, frame):
    """只对照已有证据。旧图两项都缺失时，不能当作声明了零。"""
    if "args_size" not in fn and "args_size_omitted" not in fn:
        return
    actual = fn.get("args_size", 0)
    flags = fn.get("text_flags", [])
    if (not matches_arg_size(fn, actual) or actual < 0
            or not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags)):
        return {"reason": "inconsistent-text-argument-size"}
    if not actual and ABI0_ZERO_SIZE_EXEMPT_FLAG in flags:
        return
    expected = frame_extent(frame)
    if actual != expected:
        return {"reason": "abi-argument-size-mismatch", "expected": expected,
                "actual": actual, "omitted": fn.get("args_size_omitted", False)}


def _gaps(fn, host, row, ops):
    gaps = [{"operation": op["id"], "reason": reason} for op in ops for reason in op["gaps"]]
    for op in ops:
        if (read := op.get("runtime_read")) and not read.get("guard"):
            gaps.append({"operation": op["id"], "reason": "runtime-feature-unproven", "feature": read["requires"]})
        # 零栈增量在 IR 中不改变寄存器。Go 汇编器可能拒绝带立即数的 NOP。
        if op["kind"] == "nop" and operation_of(op["opcode"]) == "adjust-stack":
            gaps.append({"operation": op["id"], "reason": "assembler-form-unverified"})
    gaps.extend({"operation": op["id"], "reason": "possible-arithmetic-trap", "traps": op["traps"]}
                for op in ops if op.get("traps") and op["kind"] != "terminal-trap")
    gaps.extend({"operation": op["id"], "reason": "result-requires-nonzero-source"}
                for op in ops if op.get("result_requires_nonzero") and not op.get("zero_write")
                and not proven_nonzero_source(fn, ops, op))
    gaps.extend({"operation": op["id"], "reason": "dynamic-string-access-range"} for op in ops if op.get("repeat"))
    gaps.extend(gap for gap in fn["regions"][0]["gaps"] if "block" in gap)
    frame = applicable_frame(fn, host.get("frame"))
    if not frame or not frame.get("complete"):
        gaps.append({"reason": "missing-or-incomplete-go-frame"})
    elif conflict := _argument_size_gap(fn, frame):
        gaps.append(conflict)
    # 槽位证据来自 plan9_regions 的原有分析：越界读写按访存指令单列，出口缺失按出口列出未写全的槽。
    # 多次窄写累计覆盖同一槽不在此列，覆盖口径由 _exit_returns 的位图给出。
    for item in row["sinks"].get("slot_overflows") or ():
        evidence = dict(item)
        operation = evidence.pop("instruction")
        gaps.append({"operation": operation, "reason": "abi-slot-overflow", **evidence})
    for exit_ in (row.get("observable") or {}).get("exits") or ():
        if exit_["missing"]:
            gaps.append({"operation": exit_["instruction"], "reason": "incomplete-exit-result",
                         "missing": exit_["missing"]})
    for store in row["sinks"]["state_writes"]:
        if not has_write_origin(store):
            gaps.append({"operation": store["instruction"], "reason": "unknown-write-origin"})
        elif store["through_param"] is None and store["origin"]["kind"] == "global":
            # 已定位全局写，但参数写回契约不能证明整核替换也会更新这个符号。
            gaps.append({"operation": store["instruction"], "reason": "global-write-requires-contract"})
    return gaps


def _summarize_gaps(fn, row, gaps, by_id):
    """预览和循环只统计可定位的指令、控制边。整函数判定还包括无位置的宿主和模式诊断。"""
    local = [g for g in gaps if "operation" in g or "block" in g]
    if row.get("regions"):
        counts = Counter(by_id[g["operation"]]["block"] if "operation" in g else g["block"] for g in local)
        for region in row["regions"]:
            region["gaps"] = sum(counts[block] for block in region["blocks"])
    row["gaps"] = {"count": len(local), "items": [
        {"at": fn["id"] + "/" + g["operation"] if "operation" in g else g["block"], "reason": g["reason"]}
        for g in local[:6]
    ]}
    row["observable"].update(gap_count=len(local), analysis_gap_count=len(gaps))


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
        self.entries = []
        self.digest = assets_digest()
        self.engine = engine_digest()

    def drop_function(self, fn):
        """Discard pre-grouped CFG edges when a function is skipped before dataflow analysis."""
        if self.pending is not None:
            self.pending.pop(fn["id"], None)

    def take_flow(self, fn):
        """独占的摘要图按函数构造两套索引，保留长 ID 值流及短 ID 局部证据。"""
        local = {"functions": [fn], "edges": self.pending.pop(fn["id"])}
        self.edges = static_ir.edge_index(local)
        return ValueFlow(local)

    def match_sites(self, fn, row, flow):
        """从指令图提取完整的模式事实，供导出与独立重放使用。"""
        ops, edges = static_ir.lower(fn, flow, self.edges[fn["id"]])
        if self.pending is not None:
            self.edges = None
        trace = {}
        facts, diagnostics = plan9_patterns.match(self.program, ops, function=fn, trace=trace)
        row["pattern_kinds"] = sorted({f["kind"] for f in facts})
        by_id = {op["id"]: op for op in ops}
        return ops, edges, facts, diagnostics, trace, by_id

    def analyze(self, fn, host, row, flow):
        ops, edges, facts, diagnostics, trace, by_id = self.match_sites(fn, row, flow)
        _terminal_copy(fn, row, by_id)
        _fence_ordering(fn, row, by_id)
        refine_register_read(fn, host.get("frame"), ops)
        refine_counter_read(fn, host.get("frame"), ops)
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
        _summarize_gaps(fn, row, gaps, by_id)
        return ops, edges, facts, gaps, trace, by_id

    @staticmethod
    def _decision(row):
        """快速摘要和明细索引使用同一缺口计数。"""
        gaps = row["observable"]["analysis_gap_count"]
        return {
            "function_id": row["function_id"], "symbol": row["symbol"], "file": row["file"],
            "status": "partial" if gaps else "complete", "gaps": gaps,
        }

    def write(self, fn, host, row, detail, sinks):
        ops, edges, facts, gaps, trace, by_id = detail
        for site in row["operations"]:
            ids = list(dict.fromkeys([site["anchor"], *site["evidence"]]))
            facts.append({
                "id": site["site_id"], "kind": site["operation"], "level": "L3",
                "operations": ids, "source": "region-analysis",
                "certainty": "unknown" if any(by_id[i]["gaps"] for i in ids) else "observed",
                "attributes": {k: v for k, v in site.items() if k not in ("slice", "site_id", "evidence", "operation")},
            })
        counts = Counter(operation_levels(ops, facts).values())
        coverage = {"reachable": len(ops),
                    "highest_level": {k: counts[k] for k in ("L1", "L2", "L3", "unknown")}}
        output = self.path / sha256(fn["id"].encode()).hexdigest()[:20]
        output.mkdir()
        summary = {
            "schema_version": SCHEMA_VERSION, **self._decision(row), "directory": output.name,
            "source_sha256": self.graph["source_sha256"][fn["file"]], "assets_sha256": self.digest,
            "build_context": self.graph.get("build_context"), "coverage": coverage,
            "facts": dict(Counter(item["kind"] for item in facts)),
            "relation_work": trace["spent"],
            "relation_unknown": sum(r.get("unknown", 0) for r in trace["verdicts"].values()),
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
        function["semantics"] = {
            "operations": sorted({f["kind"] for f in facts if f["certainty"] != "unknown"}),
        }
        function["data_tables"] = data_tables(fn, sinks.get("data_reads"))
        # 行为视图只读取上面已算出的事实。识别、覆盖和缺口都在它之前定下，它不回写任何一项。
        regions = list(static_ir.regions(fn))
        function["optimization"] = row.get("optimization") or plan9_loop_opt.analyze_optimization(
            fn, ops, regions, host,
            callers=row.get("callers") or (), dispatches=row.get("dispatch") or (), sinks=sinks,
            facts=facts, call_status=row.get("call_status") or "",
            unknown_calls=row.get("unknown_calls") or (),
            function_value_uses=row.get("function_value_uses") or (),
        )
        view = lift.project(function, ops, edges, regions, gaps, facts)
        summary["lifted"] = {
            "file": "lifted.txt", "lines": len(view.lines), "bytes": len(view.text.encode("utf-8")),
            "flags_omitted": view.stats["dead_flags_omitted"],
            "defects": view.stats["errors"] + view.stats["unprojected"],
        }
        hashes = {name: _lines(output / name, records) for name, records in (
            ("semantics.jsonl", ops), ("dataflow.jsonl", edges), ("facts.jsonl", facts),
        )}
        for name, value in (
            ("function", function), ("regions", regions),
            ("relations", trace),
            ("coverage", coverage), ("gaps", gaps),
        ):
            write_json(output / (name + ".json"), value, stream=False)
        with (output / "lifted.txt").open("w", encoding="utf-8", newline="\n") as out:
            out.write(view.text)
        hashes.update({name: file_digest(output / name) for name in ("function.json", "gaps.json")})
        summary["evidence_sha256"] = hashes
        write_json(output / "summary.json", summary, stream=False)
        self.entries.append(summary)
        # 摘要的 static_analysis 带上行为视图的文件名，briefs.md 据此给出入口；旧导出的摘要没有这一项。
        row["static_analysis"] = {**{k: summary[k] for k in ("directory", "status", "gaps")},
                                  "lifted": summary["lifted"]["file"]}

    def _overview(self, entries):
        partial = (any(i["status"] != "complete" for i in entries)
                   or self.graph.get("diagnostics") or self.graph.get("host_diagnostics"))
        return {
            "schema_version": SCHEMA_VERSION, "engine_sha256": self.engine, "status": "partial" if partial else "complete",
            "function_count": len(entries), "functions": entries,
        }

    def summary_entry(self, row):
        return self._decision(row)

    def summary(self, entries, inactive_count, *, scope="all", out_of_scope=(), hw_probes=()):
        return {
            **self._overview(entries), "mode": "summary", "inactive_count": inactive_count,
            "scope": scope, "out_of_scope_count": len(out_of_scope), "hw_probe_count": len(hw_probes),
            "out_of_scope": list(out_of_scope), "hw_probes": list(hw_probes),
            "assets_sha256": self.digest, "build_context": self.graph.get("build_context"),
            **{k: self.graph.get(k, []) for k in ("diagnostics", "host_diagnostics", "inactive_diagnostics")},
        }

    def _layout_inputs(self):
        """跨包帧布局需保留原始输入与同图其他声明的绑定。"""
        hosts = [h for h in self.graph.get("go_hosts", ()) if (h.get("frame") or {}).get("complete")]
        fields = ("file", "goarch", "package", "imports", "frame")
        return {"go_hosts": [{k: host[k] for k in fields if k in host} for host in hosts]}

    def index(self, doc):
        return {
            **self._overview(self.entries), "inactive": doc["inactive"],
            "scope": doc.get("scope", "all"),
            "out_of_scope": doc.get("out_of_scope", []),
            "hw_probes": doc.get("hw_probes", []),
            "assets_sha256": self.digest, "source_sha256": self.graph["source_sha256"],
            "go_source_sha256": self.graph.get("go_source_sha256", {}),
            "cross_package_call_sha256": self.graph.get("cross_package_call_sha256", {}),
            "go_host_packages": self.graph.get("go_host_packages"),
            "header_layouts": self.graph.get("header_layouts", []),
            "module": self.graph.get("module"),
            **self._layout_inputs(),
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


def publish(staged, dest):
    """持有目标目录锁，明细发布成功后才更新索引。"""
    dest.mkdir(parents=True, exist_ok=True)
    lock = os.open(dest, run.OPEN_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for source in sorted(staged.iterdir(), key=lambda item: item.name == "index.json"):
            _publish_item(source, dest / source.name)
    finally:
        os.close(lock)


def export(graph, project, dest, builder, renderer=None, *, consume=False, save_cpg=False, scope=None):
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
        kwargs = {"report": report, "consume": consume}
        if scope is not None:
            kwargs["scope"] = scope
        doc = builder(graph, project, **kwargs)
        index = report.index(doc)
        write_json(stage / "briefs.json", doc)
        index["briefs_sha256"] = file_digest(stage / "briefs.json")
        if save_cpg:
            index["cpg_sha256"] = file_digest(stage / "cpg.json")
        if renderer:
            (stage / "briefs.md").write_text(renderer(doc), encoding="utf-8")
        write_json(stage / "index.json", index)
        publish(stage, dest)
    return doc, index
