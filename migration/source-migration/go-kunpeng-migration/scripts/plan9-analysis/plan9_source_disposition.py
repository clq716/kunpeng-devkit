"""按当前源码核实混合文件内的 AMD64 平台查询及其 Go 分派。

复用 plan9-cfg 的包级图、ISA 隐式读写和 ABI0 帧信息。
完整登记要求见 source-migration-scan/references/plan9/plan9-source-disposition.md。
"""

import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

if not __package__:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))
    from analyzer_common import ensure_import_paths  # noqa: E402

    ensure_import_paths()

from run import package_assembly, run as cfg_run  # noqa: E402
from plan9_feature_query import asm_leaf_evidence as _asm_leaf_evidence, cpu_probe_evidence, feature_query_evidence  # noqa: E402
from prepare import PreparationError, classify_constraints, prepare  # noqa: E402

SCHEMA_VERSION = 1
# 链接别名扫描预算：单文件与总量上限（字节），超出按未完整处理并拒绝处置。
LINKNAME_FILE_LIMIT = 8 << 20
LINKNAME_TOTAL_LIMIT = 256 << 20
LINKNAME_DIRECTIVE = re.compile(r"//go:linkname[ \t]+(\S+)(?:[ \t]+(\S+))?")


class VerificationError(ValueError):
    """证据提取或判定的基础设施失败；调用方按失败处理，不得当作未处置。"""


def _rel(path, project_root: Path) -> str:
    """项目内相对路径；越界路径由调用方先行拒绝。"""
    return str(Path(path).relative_to(project_root)).replace(os.sep, "/")


def _linkname_conflicts(project_root, import_path, watched, sources_out, *, blocked=None):
    """扫描项目和 vendor 下的链接别名，读取失败或超预算都不得视为没有引用。"""
    def unreadable(exc):
        raise VerificationError(f"linkname scan incomplete: {exc}") from exc

    scan = sources_out["linkname_scan"] = {"go_files": 0, "scanned_bytes": 0, "incomplete": False}
    conflicts = []
    for root, dirs, files in os.walk(project_root, onerror=unreadable):
        dirs[:] = sorted(name for name in dirs if name != ".git")
        for name in sorted(files):
            if not name.endswith(".go"):
                continue
            path = Path(root) / name
            rel = _rel(path, project_root)
            if path.is_symlink() or not path.is_file():
                raise VerificationError(f"linkname scan requires regular file: {rel}")
            budget = min(LINKNAME_FILE_LIMIT, LINKNAME_TOTAL_LIMIT - scan["scanned_bytes"])
            with path.open("rb") as stream:
                data = stream.read(budget + 1)
            if len(data) > budget:
                scan.update(incomplete=True, skipped=rel)
                return conflicts, True
            scan["go_files"] += 1
            scan["scanned_bytes"] += len(data)
            if b"//go:linkname" not in data:
                continue
            for match in LINKNAME_DIRECTIVE.finditer(data.decode("utf-8")):
                local, target = match.groups()
                names = watched.intersection((local, target.rsplit(".", 1)[-1] if target else ""))
                if target and target.startswith(import_path + "."):
                    names = watched
                if names:
                    if blocked is not None:
                        blocked.update(names)
                    if len(conflicts) < 3:
                        conflicts.append({"file": rel, "directive": match.group(0).strip()})
    return conflicts, False


def _project_import_path(project_root):
    """从 go.mod 读取模块路径；缺失时返回 None，由调用方拒绝。"""
    go_mod = project_root / "go.mod"
    if not go_mod.is_file():
        return None
    for line in go_mod.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "module":
            return parts[1]
    return None


def _reject_all(verdicts, reason):
    """给全部判定追加一条失败原因并置为 rejected。"""
    for item in verdicts.values():
        item.setdefault("reasons", []).append(reason)
        item["verdict"] = "rejected"


def _source_site(fn, item):
    """长路径保留文件名，为行号、操作码及失败原因留出空间。"""
    path = item.get("source_file") or fn.get("file") or "?"
    name = fn.get("name") or "?"
    opcode = item.get("opcode") or item.get("op") or item.get("kind") or "?"
    return f"{path[-80:]}:{name[:48]} line {item.get('line') or '?'} {opcode[:24]}"


def _source_replay_failure(graph):
    """仅完整重放返回 None。保留原图状态，在原有拒绝点报告首因。"""
    from cpg import graph_for_analysis
    from render import unresolved

    if graph.get("status") != "partial" or graph.get("diagnostics"):
        return "expected partial graph without extractor diagnostics"
    if graph.get("host_diagnostics"):
        return f"host_diagnostics: {graph['host_diagnostics'][0]}"
    if not any(n["kind"] == "encoding" for n in graph.get("nodes", [])):
        return "missing encoding evidence"
    replayed = graph_for_analysis(graph)
    if not replayed:
        return "graph_for_analysis could not rebuild the graph"
    for fn in replayed["functions"]:
        if fn.get("build_active") is False:
            continue
        if fn["goarch"] != "amd64" or fn.get("macro_incomplete"):
            reason = "macro_incomplete" if fn.get("macro_incomplete") else f"goarch={fn['goarch']}"
            return f"{_source_site(fn, fn)}: {reason}"
        if any(unresolved(edge) for edge in fn["edges"]):
            return "unresolved control transfer"  # 位置由原图的有界预览统一列出。
        for block in fn["blocks"]:
            for ins in block["instructions"]:
                if ins["gaps"]:
                    return f"{_source_site(fn, ins)}: {ins['gaps'][0]}"
    return None


def _unresolved_edges(cpg, limit=3):
    """按文件、函数和行选前几个位置，优先生效的 AMD64 函数，另计所有未解析边。"""
    from render import unresolved

    priority, others, total = {}, {}, 0
    for fn in cpg.get("functions") or []:
        bucket = priority if (fn.get("goarch") == "amd64"
                              and fn.get("build_active") is not False) else others
        for edge in fn.get("edges") or []:
            if not unresolved(edge):
                continue
            total += 1
            if len(bucket) < limit:
                key = (edge.get("source_file") or fn.get("file"), fn.get("name"), edge.get("line"))
                bucket.setdefault(key, (fn, edge))
    for key, pair in others.items():
        priority.setdefault(key, pair)
    return list(priority.values())[:limit], total


def _incomplete_graph_message(cpg, replay_failure):
    """不完整图的失败信息：保留原状态与诊断文本，追加有限的未解析转移定位行。"""
    diagnostics = ""
    for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(cpg.get("diagnostics") or []):
        diagnostics += chunk[:600 - len(diagnostics)]
        if len(diagnostics) == 600:
            break
    message = f"extractor status is {cpg.get('status')!r}; a source disposition needs a complete graph: {diagnostics}"
    if replay_failure:
        message += "\nsource replay failed: " + replay_failure[:300]
    picked, total = _unresolved_edges(cpg)
    if not picked:
        return message
    lines = [message,
             f"unresolved control transfers (showing {len(picked)} of {total}, active amd64 first):"]
    for fn, edge in picked:
        reason = edge.get("unresolved_reason") or edge.get("kind") or "unresolved"
        lines.append(f"  {_source_site(fn, edge)}: {reason[:80]}")
    return "\n".join(lines)[:2000]


def _partition_shape(pair, source_only):
    """校验两条切片路径的调用位置、绑定和尾循环映射，拒绝不完整证据。"""
    step, size, encoded = (pair.get(k) for k in ("tail_bytes", "prefix_bytes", "tail_map"))
    if (type(step) is not int or type(size) is not int or not 0 < step < size <= 64
            or size % step or size & (size - 1) or not isinstance(encoded, str)):
        raise VerificationError("inconsistent slice partition")
    tail = encoded.split(",")
    allowed = {"-", *map(str, range(step))}
    if len(tail) != step or not set(tail) <= allowed or set(tail) == {"-"}:
        raise VerificationError("invalid slice tail mapping")
    ids = ("amd64_host", "amd64_text") if source_only else ("amd64_host", "amd64_text", "arm64_host", "arm64_text")
    names = ("asm", "whole", "guard", "whole_guard")
    required = (*names, "file", *ids, *("whole_" + field for field in ids))
    if (not all(isinstance(pair.get(k), str) and pair[k] for k in required)
            or len({pair[k] for k in names}) != len(names)
            or not all(type(pair.get(k)) is int and pair[k] > 0 for k in
                       ("asm_line", "asm_column", "whole_line", "whole_column"))):
        raise VerificationError("incomplete slice dispatch bindings")
    whole = {"file": pair["file"], "asm": pair["whole"],
             "asm_line": pair["whole_line"], "asm_column": pair["whole_column"],
             **{field: pair["whole_" + field] for field in ids},
             **{k: pair.get(k) for k in ("baseline_file", "baseline_line", "baseline_tag")}}
    return whole, step, size, tail


def _partition_entries(pairs, graph, binding, *, source_only):
    """只有分段调用才需要核对两种计算入口与 Go 尾循环的逐字节结果。"""
    from plan9_flow import ValueFlow
    import plan9_regions

    flow = None
    for pair in pairs:
        if not any(k.startswith(("whole", "tail_", "prefix_bytes")) for k in pair):
            yield pair
            continue
        whole, step, size, tail = _partition_shape(pair, source_only)
        if flow is None:
            flow = ValueFlow(graph)
        # 整段入口须与尾循环写集一致。前缀可以写回未变的字节，但不得改变它们的值。
        prefix = ",".join(str(i if tail[i % step] == "-" else i - i % step + int(tail[i % step]))
                          for i in range(size))
        for entry, block, mapping, access in ((pair, size, prefix, size), (whole, step, pair["tail_map"], 1)):
            source = binding(entry["asm"])
            if not source:
                raise VerificationError(f"{entry['asm']}: missing unambiguous computation")
            fn, decl = source
            analysis = plan9_regions.analyze(fn, flow, decl.get("frame"))
            facts = analysis.get("facts") if isinstance(analysis, dict) else None
            if not isinstance(facts, list) or not all(isinstance(f, dict) for f in facts):
                raise VerificationError(f"{entry['asm']}: missing computation facts")
            sites = [f for f in facts if f.get("operation") == "in-place-byte-permutation"]
            if (len(sites) != 1 or sites[0].get("block_bytes") != block or sites[0].get("byte_map") != mapping
                    or sites[0].get("access_bytes") != access or sites[0].get("invalid_length") != "no-access"):
                raise VerificationError(f"{entry['asm']}: unproven slice partition or output mapping")
        yield pair
        yield whole


def _shared_dispatch(name, init, refs, paired, binding, baseline_tag, *, source_only):
    """逐处核对直接初始化的私有开关。计划只核对源端，交付必须同时核对目标和基线。"""
    variable = init["variable"]
    uses = refs[variable]
    # 调用方已按函数名确认包内只有一份初始化。声明和调用可跨行，sites 保留调用的物理行列。
    if (init.get("type") != "bool" or init.get("exported") or not uses
            or init.get("function") != name or init.get("queries") != []
            or len(refs[name]) != 1 or refs[name][0].get("kind") != "init"
            or refs[name][0]["file"] != init["file"]):
        raise VerificationError(f"{name}: expected one direct initializer of a private dispatch flag")
    key = "dispatch_candidates" if source_only else "dispatch_pairs"
    pairs = [pair for host in paired["go_hosts"] for pair in host.get(key, [])
             if pair["query"] == name and pair["guard"] == variable]

    def position(ref):
        return ref["file"], ref["line"], ref["column"]

    if (any(ref["kind"] != "value" for ref in uses)
            or sorted(map(position, pairs)) != sorted(map(position, uses))):
        raise VerificationError(f"{variable}: unproven reference outside the declared dispatch")
    hosts = {h["id"]: h for h in paired["go_hosts"]}
    targets = {}
    calls = list(_partition_entries(pairs, paired, binding, source_only=source_only))
    for pair in calls:
        target = pair["asm"]
        source = binding(target)
        if (not source or source[0]["id"] != pair["amd64_text"] or source[1]["id"] != pair["amd64_host"]
                or source[0]["file"] != binding(name)[0]["file"]):
            raise VerificationError(f"{target}: computation must belong to the same mixed assembly file")
        if source_only:
            targets[target] = None
            continue
        if (not pair.get("baseline_file") or not pair.get("baseline_line") or not baseline_tag
                or pair.get("baseline_tag") != baseline_tag):
            raise VerificationError(f"{target}: negative build must select the shared Go implementation")
        arm = hosts.get(pair.get("arm64_host"))
        if not arm:
            raise VerificationError(f"{target}: missing ARM64 computation declaration")
        files = [fn["file"] for fn in paired["functions"] if fn["goarch"] == "arm64"
                 and fn["name"] == target and fn.get("build_active") is not False]
        if (len(files) != 1 or pair["arm64_text"] != f"arm64:{files[0]}:·{target}(SB)"
                or arm.get("assembly") != [pair["arm64_text"]] or arm.get("name") != target
                or arm.get("frame") != source[1].get("frame") or arm.get("signature") != source[1].get("signature")):
            raise VerificationError(f"{target}: ambiguous or incompatible computation declaration")
        targets[target] = pair["arm64_text"]
    for target in targets:
        expected = sorted((p['file'], p['asm_line'], p['asm_column']) for p in calls if p['asm'] == target)
        if expected != sorted(map(position, refs[target])):
            raise VerificationError(f"{target}: references outside the verified dispatch")
    return {"function": name, "file": init["file"], "line": init["line"], "variable": variable,
            "var_references": uses, "sites": refs[name], key: pairs, "queries": [name],
            "compute_sources": sorted(targets), "target_entries": {} if source_only else targets}


def verify_query_sources(project_root, work_dir, cpg, package, queries, entries, *, scratch=None, build_go=None):
    """按当前源码确认计划列出的私有查询。此处没有目标端证据，不能登记或抵扣交付。

    传入 scratch 时，重取证的工具链产物只写入该已有目录，工作目录保持只读。"""
    from run import build_context, verify_replay_sources

    project_root = Path(project_root).resolve(strict=True)
    if not verify_replay_sources(project_root, cpg, build_go=build_go, work_dir=work_dir, scratch=scratch):
        raise VerificationError("incomplete source digests for planned queries")
    selected = {fn["id"]: fn for fn in cpg["functions"] if fn.get("goarch") == "amd64"
                and fn.get("build_active") is not False and Path(fn["file"]).parent.as_posix() == package}
    if not set(queries) <= selected.keys():
        raise VerificationError("planned queries must be active functions in the requested package")
    symbols = [selected[key]["name"] for key in queries]
    context = build_context(cpg)
    context["tags"] = ",".join(context["tags"])
    evidence = _verify_dispositions(project_root, work_dir, sorted({selected[k]["file"] for k in queries}),
                                    symbols, source_only=True, scratch=scratch, build_go=build_go, **context)
    for key, name in zip(queries, symbols):
        item = evidence["symbols"][name]
        filename = item["asm"].get("file")
        if (item["verdict"] != "source-only" or not item["asm"].get("feature")
                or key != f"amd64:{filename}:·{name}(SB)"):
            raise VerificationError(f"{key}: no source dispatch proof: {item['reasons']}")
        for target in item["compute_sources"]:
            expected = f"amd64:{filename}:·{target}(SB)"
            owners = [e["target"]["symbol"] for e in entries if expected in e.get("sources", [])]
            if expected not in selected or owners != [target]:
                raise VerificationError(f"{key}: {expected} must be claimed by the matching computation entry")


def verify_dispositions(project_root, work_dir, asm_files, symbols, **options):
    """登记和终验始终按当前双端源码核对，不能用计划阶段的证明代替。"""
    return _verify_dispositions(project_root, work_dir, asm_files, symbols, source_only=False, **options)


def _package_inputs(project_root, work_dir, asm_files, *, build_go=None, project_go=None,
                    go_version="", tags="", amd64_level=1, cgo=False, baseline_tag="",
                    module=None, revision=None, paired_go_hosts=False, scratch=None):
    """按包准备同一组构建约束和提取参数。整文件复核还需区分双方均未启用的文件。

    提供 scratch 时，prepare 与 classify_constraints 共用该已有目录，工具链产物不写入工作目录。"""
    package_dir = None
    for supplied in asm_files:
        path = Path(supplied)
        candidate = path if path.is_absolute() else project_root / path
        if ".." in candidate.parts:
            raise VerificationError(f"parent traversal in asm input: {supplied}")
        resolved = candidate.resolve(strict=True)
        if project_root not in resolved.parents:
            raise VerificationError(f"asm input escapes the project: {supplied}")
        if resolved.suffix != ".s":
            raise VerificationError(f"asm input is not a .s file: {supplied}")
        directory = resolved.parent
        if package_dir is None:
            package_dir = directory
        elif directory != package_dir:
            raise VerificationError(
                f"asm inputs span packages ({package_dir} vs {directory}); verify one package per run"
            )
    if package_dir is None:
        raise VerificationError("no asm input given")
    # 按包合并查证：先按真实 go/build 上下文分类包内全部 .s，只把 amd64 侧生效的文件交给
    # 提取器，避免对每个 TEXT 重编译，也让守卫分派能解析到本包任意 amd64 汇编 TEXT。
    try:
        package_rels = list(package_assembly(project_root, package_dir.relative_to(project_root)))
    except (OSError, ValueError) as exc:
        raise VerificationError(f"cannot enumerate package assembly in {package_dir}: {exc}") from exc
    if not package_rels:
        raise VerificationError(f"package directory holds no assembly files: {package_dir}")
    # launcher 一次解析并全程复用：prepare 命中缓存时不回带 go_launcher，上下文必须稳定。
    launcher = build_go or project_go or shutil.which("go") or "go"
    built = prepare(project_root, work_dir, launcher, scratch=scratch)
    asm_classification = classify_constraints(
        project_root, work_dir, launcher, package_rels,
        tags=tags, go_version=go_version, amd64_level=int(amd64_level), cgo=bool(cgo), scratch=scratch,
    )
    extract_rels = []
    activity = {}
    for rel in package_rels:
        verdict = asm_classification["verdicts"].get(rel)
        active = asm_classification["active"].get(rel)
        if verdict == "unknown" or active is None:
            raise VerificationError(
                f"package assembly {rel} could not be classified: "
                f"{asm_classification['reasons'].get(rel) or 'no verdict'}"
            )
        activity[rel] = {"verdict": verdict, "active": active,
                         "reason": asm_classification["reasons"].get(rel) or ""}
        if verdict in ("amd64", "shared") and active.get("amd64") is True:
            extract_rels.append(rel)
    if not extract_rels and not paired_go_hosts:
        raise VerificationError("no package assembly file is active under the amd64 build context")
    for supplied in asm_files:
        path = (Path(supplied) if Path(supplied).is_absolute() else project_root / supplied).resolve()
        if not paired_go_hosts and _rel(path, project_root) not in extract_rels:
            raise VerificationError(f"asm input {supplied} is not active in the package's amd64 build")

    args = SimpleNamespace(
        extractor=Path(built["binary"]), project_root=project_root, work_dir=work_dir,
        module=module, revision=revision,
        amd64=[project_root / rel for rel in sorted(extract_rels)], arm64=[],
        go_version=go_version, project_go=project_go or launcher,
        tags=tags, amd64_level=int(amd64_level), cgo=bool(cgo),
        baseline_tag=baseline_tag or "", tag=None, paired_go_hosts=paired_go_hosts,
    )
    return args, activity, asm_classification


def _paired_graph(args, cpg, files):
    """ARM64 入口可含不透明的生成指令。只验证引用、声明和输入一致性。"""
    other = cfg_run(SimpleNamespace(**{**vars(args), "arm64": files}), graph_only=True)
    if (other.get("diagnostics") or other.get("host_diagnostics")
            or any(not (cpg.get(key) or {}).items() <= (other.get(key) or {}).items()
                   for key in ("source_sha256", "go_source_sha256", "include_sha256"))):
        raise VerificationError("inconsistent sources for shared dispatch")
    return other


def _assembly_references(cpg):
    """检查直接转移、函数地址和数据表引用，防止把寄存器消费者遗漏在另一文件中。"""
    asm_uses = set(cpg.get("data_symbol_references") or [])
    for fn in cpg["functions"]:
        if fn.get("build_active") is False:
            continue
        for block in fn["blocks"]:
            for ins in block.get("instructions") or []:
                for arg in ins.get("operands") or []:
                    sym = arg.get("symbol") or {}
                    if sym.get("pseudo") == "SB":
                        asm_uses.add(sym["name"])
    return asm_uses


def _empty_probe_implementations(graph, path, symbols, references):
    """只接受展开后每个 TEXT 均为空探测、对端每个实现均为空函数的文件。"""
    if graph.get("diagnostics") or graph.get("host_diagnostics") or graph.get("missing_include_paths"):
        raise VerificationError("incomplete package or host evidence")
    data = graph.get("data_declaration_files")
    if not isinstance(data, list) or path in data:
        raise VerificationError("DATA/GLOBL present or declaration evidence missing")
    functions = [fn for fn in graph["functions"] if fn.get("build_active") is True]
    selected = [fn for fn in functions if fn["file"] == path and fn["goarch"] == "amd64"]
    names = ["·" + fn["name"] for fn in selected]
    if not names or sorted(names) != sorted(symbols) or len(names) != len(set(names)):
        raise VerificationError("expanded TEXT set is missing, duplicated or changed")
    result = set()
    for fn in selected:
        name = fn["name"]
        if (not fn["id"].endswith(":·" + name + "(SB)")
                or sum(other["name"] == name for other in functions) != 1):
            raise VerificationError(f"{name}: expected a unique package-local assembly entry")
        _, reasons = _asm_leaf_evidence(fn, {}, empty=True)
        if reasons:
            raise VerificationError(f"{name}: {reasons[0]}")
        if (any(n["kind"] == "go_value_use" and n["target"] == fn["id"] for n in graph["nodes"])
                or name in references
                or any(r["name"] == name and r["kind"] == "value" for r in graph["package_name_references"])):
            raise VerificationError(f"{name}: linkname, assembly reference or function value escapes")
        hosts = [h for h in graph["go_hosts"] if h["name"] == name and not h.get("receiver")]
        arm = [h for h in hosts if h["goarch"] == "arm64"]
        amd = [h for h in hosts if h["goarch"] == "amd64"]
        if (len(arm) != 1 or arm[0]["role"] != "implementation" or not arm[0].get("empty_body")
                or len(amd) > 1 or (amd and amd[0]["role"] != "declaration")
                or any(h["signature"] != "func()" or h["package"] != arm[0]["package"] for h in hosts)):
            raise VerificationError(f"{name}: need one active ARM64 empty func() and compatible AMD64 declaration")
        result.add(arm[0]["file"])
    return sorted(result)


def verify_file_probes(project_root, work_dir, candidates, context):
    """扫描、确认及终验各按当前输入重取证。返回文件到证明或失败原因的映射。"""
    groups = defaultdict(dict)
    for path, symbols in candidates.items():
        groups[Path(path).parent][path] = symbols
    results = {}
    watched = {sym.lstrip("·") for syms in candidates.values() for sym in syms if isinstance(sym, str)}

    @lru_cache(maxsize=1)
    def blocked_aliases(root):
        module = _project_import_path(root)
        blocked = set()
        if not module or _linkname_conflicts(root, module, watched, {}, blocked=blocked)[1]:
            raise VerificationError("missing go.mod or incomplete linkname scan")
        return blocked

    for group in groups.values():
        try:
            if (not project_root or not work_dir or context.get("classified") is not True
                    or not context.get("go_bin") or not context.get("go_version")
                    or type(context.get("cgo")) is not bool or not context.get("amd64_level")
                    or "tags" not in context):
                raise VerificationError("missing source or build context")
            root = Path(project_root).resolve(strict=True)
            args, active, _ = _package_inputs(
                root, Path(work_dir).resolve(), group, build_go=context["go_bin"],
                go_version=context["go_version"], tags=context["tags"],
                amd64_level=context["amd64_level"], cgo=context["cgo"], paired_go_hosts=True,
            )
            for path in group:
                status = active[path]["active"]
                if status.get("amd64") is False and status.get("arm64") is False:
                    results[path] = {"inactive": True, "implementations": []}
                elif status.get("amd64") is not True or status.get("arm64") is not False:
                    results[path] = {"error": "file not exclusive to the AMD64 build"}
            if all(path in results for path in group):
                continue
            graph = cfg_run(args, graph_only=True)
            if graph.get("status") != "complete" or graph.get("diagnostics") or graph.get("host_diagnostics"):
                raise VerificationError("incomplete AMD64 package graph")
            files = [root / rel for rel, row in active.items() if row["active"].get("arm64") is True]
            if files:
                graph = _paired_graph(args, graph, files)
            references = _assembly_references(graph) | blocked_aliases(root)
            for path, symbols in group.items():
                if path not in results:
                    try:
                        files = _empty_probe_implementations(graph, path, symbols, references)
                        results[path] = {"inactive": False, "implementations": files}
                    except VerificationError as exc:
                        results[path] = {"error": str(exc)}
        except (OSError, ValueError, TypeError, KeyError, PreparationError, subprocess.SubprocessError) as exc:
            for path in group:
                results.setdefault(path, {"error": str(exc)[:400] or type(exc).__name__})
    return results


def _arm64_functions(project_root, active):
    """ARM64 构建里本包定义或声明的函数名。"""
    return {name for rel, builds in active.items() if (builds or {}).get("arm64") is True
            for name in re.findall(r"^func\s+(\w+)\s*[(\[]", (project_root / rel).read_text(encoding="utf-8"), re.M)}


def _unused_probe(name, cpg, fn, decl, active, arm64_functions):
    """证明一个 CPU 探测函数在 ARM64 上没有用处，不必迁移。

    依据是结果的全部去向：它只赋给一个私有布尔变量，读这个变量的汇编函数和 Go 函数在 ARM64 上都另有实现。
    证明不要求整包的图完整，只要求引用列全：语法诊断和没有展开的宏会漏掉引用，原始字节不会引用符号。
    返回与其他处置相同形状的记录，`compute_sources` 是读取探测结果的汇编入口，它们须先有 ARM64 交付。
    """
    if (cpg.get("diagnostics") or cpg.get("host_diagnostics")
            or any(other.get("macro_incomplete") for other in cpg["functions"] if other.get("build_active") is not False)):
        raise VerificationError("source diagnostics may hide references to the probe")
    record, reasons = cpu_probe_evidence(fn, decl.get("frame"))
    if reasons:
        raise VerificationError(reasons[0])
    if name[:1].isupper():
        raise VerificationError(f"{name} is exported")
    flags = [flag for flag in cpg.get("package_probe_flags") or [] if flag["function"] == name]
    if len(flags) != 1 or flags[0]["type"] != "bool" or flags[0]["exported"]:
        raise VerificationError(f"the result of {name} must go to exactly one private bool, assigned where it is declared or at the top level of init")
    flag = flags[0]
    variable, uses = flag["variable"], flag["references"]
    readers, compute = [], set()
    for use in uses:
        place = f"{use['file']}:{use['line']}"
        if use["kind"] in ("query", "set"):
            continue
        if use["kind"] != "read":
            raise VerificationError(f"{use['name']} is {'written' if use['kind'] == 'write' else 'used'} again at {place}")
        owner = use.get("owner") or ""
        if not owner or owner == "init" or use.get("method") or owner not in arm64_functions:
            raise VerificationError(f"{variable} is read at {place} by {owner or 'a package initializer'}, which has no ARM64 counterpart")
        readers.append(use)
        compute.update(use.get("targets") or [])
    if {name, variable} & set(cpg.get("data_symbol_references") or []):
        raise VerificationError("a data table refers to the probe or its result")
    for other in cpg["functions"]:
        for ins in (ins for block in other["blocks"] for ins in block.get("instructions") or []):
            symbols = [arg.get("symbol") or {} for arg in ins.get("operands") or []]
            touched = {symbol.get("name") for symbol in symbols if symbol.get("pseudo") == "SB"} & {name, variable}
            if not touched or other.get("build_active") is False:
                continue
            access = [item.get("access") for item in ins.get("memory") or [] if ((item.get("address") or {}).get("symbol") or {}).get("name") == variable]
            if touched != {variable} or other["goarch"] != "amd64" or access != ["read"]:
                raise VerificationError(f"{_source_site(other, ins)}: assembly uses {sorted(touched)} in a way other than reading the result")
            compute.add(other["name"])
    files = {decl["file"], flag["file"], *(use["file"] for use in uses)}
    shared = sorted(rel for rel in files if (active.get(rel) or {}).get("amd64") is not True or active[rel].get("arm64") is not False)
    if shared:
        raise VerificationError(f"{', '.join(shared)} is part of the ARM64 build and uses the probe or its result")
    compute.discard(name)
    if not compute:
        raise VerificationError(f"no computation depends on {variable}")
    caller = {"function": name, "file": flag["file"], "line": flag["line"], "variable": variable, "var_references": readers,
              "sites": [use for use in uses if use["kind"] == "query"], "queries": [name], "compute_sources": sorted(compute)}
    return {"verdict": "qualified", "basis": "unused-on-arm64", "reasons": [], "asm": record, "callers": [caller], "compute_sources": sorted(compute),
            "declaration": {key: decl.get(key) for key in ("file", "line", "end_line", "signature", "baseline_state")}}, files | {fn["file"]}


def _verify_dispositions(project_root, work_dir, asm_files, symbols, *, source_only, build_go=None,
                        project_go=None, go_version="", tags="", amd64_level=1, cgo=False,
                        baseline_tag="noasmtest", module=None, revision=None, scratch=None):
    """按当前源码生成源端处置证据。返回证据字典；判定失败写入 verdict=rejected。

    基础设施失败（提取器缺失、图不完整、构建上下文不一致）抛 VerificationError，
    由调用方显式失败，不得当作“无需处置”。
    """
    project_root = Path(project_root).resolve(strict=True)
    work_dir = Path(work_dir).resolve()
    if not symbols:
        raise VerificationError("no source symbols to verify")
    args, activity, asm_classification = _package_inputs(
        project_root, work_dir, asm_files, build_go=build_go, project_go=project_go,
        go_version=go_version, tags=tags, amd64_level=amd64_level, cgo=cgo,
        baseline_tag=baseline_tag, module=module, revision=revision, scratch=scratch,
    )
    package_dir = args.amd64[0].parent
    package_rels = set(activity)
    selected_rels = {_rel(path, project_root) for path in args.amd64}
    cpg = cfg_run(args, graph_only=True)
    # 只对无参布尔查询按需检查目标声明。ARM64 生成物可能含 WORD，
    # 其语义和机器执行由生成记录与实测回执查证，不参与 AMD64 完整性判定。
    features = {h["name"] for h in cpg["go_hosts"]
                if h["name"] in symbols and h["role"] == "declaration" and h["goarch"] == "amd64"
                and any(slot.get("type") == "bool" for slot in (h.get("frame") or {}).get("results", []))}
    unused, unproven = {}, {}
    if not source_only:
        by_name = defaultdict(list)
        for fn in cpg["functions"]:
            if fn.get("goarch") == "amd64" and fn.get("build_active") is not False:
                by_name[fn["name"]].append(fn)
        go_active = classify_constraints(
            project_root, work_dir, build_go or args.project_go,
            sorted(_rel(path, project_root) for path in package_dir.glob("*.go") if not path.name.endswith("_test.go")),
            tags=tags, go_version=go_version, amd64_level=int(amd64_level), cgo=bool(cgo), scratch=scratch,
        )["active"] if features else {}
        arm64_functions = _arm64_functions(project_root, go_active)
        for name in sorted(features):
            hosts = [h for h in cpg["go_hosts"] if h["name"] == name and h["goarch"] == "amd64" and not h.get("receiver")]
            try:
                if len(by_name[name]) != 1 or len(hosts) != 1 or hosts[0].get("assembly") != [by_name[name][0]["id"]]:
                    raise VerificationError(f"expected one active TEXT and matching Go declaration for {name}")
                unused[name] = _unused_probe(name, cpg, by_name[name][0], hosts[0], go_active, arm64_functions)
            except VerificationError as exc:
                unproven[name] = f"not shown to be unused on ARM64: {exc}"
    if cpg.get("status") != "complete" and not set(symbols) <= unused.keys():
        failure = _source_replay_failure(cpg) if features else None
        if not features or failure is not None:
            raise VerificationError("\n".join([_incomplete_graph_message(cpg, failure), *(f"{name}: {text}" for name, text in unproven.items())]))
    if cpg.get("host_diagnostics"):
        raise VerificationError("incomplete Go source evidence: " + str(cpg["host_diagnostics"][:3]))
    assembly, declarations, implementations, refs, initializers = (defaultdict(list) for _ in range(5))
    asm_uses = _assembly_references(cpg)
    for fn in cpg["functions"]:
        if fn.get("goarch") != "amd64" or fn.get("build_active") is False:
            continue
        assembly[fn["name"]].append(fn)
    for host in cpg["go_hosts"]:
        if host.get("receiver") or host["goarch"] != "amd64":
            continue
        index = declarations if host["role"] == "declaration" else implementations
        index[host["name"]].append(host)
    for ref in cpg.get("package_name_references") or []:
        refs[ref["name"]].append(ref)
    for init in cpg.get("package_var_init_calls") or []:
        initializers[init["function"]].append(init)

    @lru_cache(maxsize=1)
    def paired_graph():
        files = [project_root / rel for rel, info in activity.items()
                 if info["active"].get("arm64") is True and rel in package_rels]
        if not files:
            raise VerificationError("missing active ARM64 computation")
        return _paired_graph(args, cpg, files)

    def binding(name):
        if len(assembly[name]) != 1 or len(declarations[name]) != 1:
            return None
        fn, decl = assembly[name][0], declarations[name][0]
        expected = f"amd64:{fn['file']}:·{name}(SB)"
        if fn["id"] != expected or decl.get("assembly") != [expected] or implementations[name]:
            return None
        return fn, decl

    @lru_cache(maxsize=None)
    def leaf(name):
        pair = binding(name)
        if not pair:
            return {}, [f"expected one active TEXT and matching Go declaration for {name}"]
        fn, decl = pair
        if name in features:
            record, reasons = feature_query_evidence(fn, decl.get("frame"))
            if re.search(r"\b_\s+bool\b", decl.get("signature") or ""):
                reasons.append("blank result name cannot establish a return slot")
        else:
            record, reasons = _asm_leaf_evidence(fn, decl.get("frame"))
        if name[:1].isupper():
            reasons.append(f"query {name} is exported")
        if "unsafe" in (decl.get("imports") or {}).values():
            reasons.append("query declaration imports unsafe and may carry a linkname")
        return record, reasons

    def trace_caller(caller, sites, chain):
        problems, branches, uses = [], set(), []
        if caller[:1].isupper():
            problems.append(f"caller {caller} is exported")
        if len(implementations[caller]) != 1 or len(initializers[caller]) != 1:
            return {}, problems + [f"{caller} needs one Go implementation and one package initializer"]
        host, init = implementations[caller][0], initializers[caller][0]
        variable = init["variable"]
        if (len(refs[caller]) != 1 or refs[caller][0]["kind"] != "init"
                or host["file"] != init["file"] or not init.get("queries")
                or any(site["file"] != host["file"] for site in sites)):
            problems.append(f"{caller} is referenced outside its one direct package initializer")
        if init.get("exported") or init.get("type") != "bool" or not refs[variable]:
            problems.append(f"{variable} must be a private bool used in a dispatch")
        chain.add(host["file"])
        for other in init.get("queries") or []:
            _, failures = leaf(other)
            if failures:
                problems.append(f"{caller} also depends on an unproven query {other}: {failures[0]}")
            else:
                chain.add(declarations[other][0]["file"])
        for use in refs[variable]:
            targets = use.get("targets") or []
            if (use["kind"] != "guard" or len(set(targets)) != 2
                    or len(implementations[use["owner"]]) != 1):
                problems.append(f"{variable} escapes direct assembly dispatch at {use['file']}:{use['line']}")
                continue
            chain.add(use["file"])
            uses.append(use)
            for target in targets:
                pair = binding(target)
                if not pair or pair[0]["file"] not in selected_rels or target in init["queries"]:
                    problems.append(f"unresolved compute branch {target}")
                else:
                    chain.add(pair[1]["file"])
                    branches.add(target)
        return {
            "function": caller, "file": host["file"], "line": host["line"], "end_line": host["end_line"],
            "sites": sites, "variable": variable, "var_references": uses,
            "queries": init.get("queries"), "compute_sources": sorted(branches),
        }, problems

    verdicts, chains = {}, {}
    for name in symbols:
        record, failures = leaf(name)
        reasons = list(failures)
        chain = chains[name] = set()
        item = verdicts[name] = {"verdict": "rejected", "reasons": reasons, "asm": record}
        if not record:
            continue
        decl = declarations[name][0]
        chain.add(decl["file"])
        item["declaration"] = {k: decl.get(k) for k in ("file", "line", "end_line", "signature", "baseline_state")}
        callers, sites = [], defaultdict(list)
        if name in features:
            if not reasons:
                if len(initializers[name]) != 1:
                    reasons.append(f"{name} requires exactly one direct package initializer")
                else:
                    try:
                        paired = cpg if source_only else paired_graph()
                        caller = _shared_dispatch(name, initializers[name][0], refs, paired, binding, baseline_tag,
                                                  source_only=source_only)
                        callers.append(caller)
                        chain.add(caller["file"])
                        for target in caller["compute_sources"]:
                            chain.add(declarations[target][0]["file"])
                            chain.add(assembly[target][0]["file"])
                    except VerificationError as error:
                        reasons.append(str(error))
        else:
            for ref in refs[name]:
                if ref["kind"] != "query" or not ref.get("owner"):
                    reasons.append(f"{name} escapes the local query at {ref['file']}:{ref['line']}")
                else:
                    sites[ref["owner"]].append(ref)
        for owner in sorted(sites):
            caller, problems = trace_caller(owner, sites[owner], chain)
            reasons.extend(problems)
            if caller:
                callers.append(caller)
        item["callers"] = callers
        item["compute_sources"] = sorted({target for c in callers for target in c["compute_sources"]})
        if not item["compute_sources"]:
            reasons.append("no proven dispatch from query to compute sources")
        watched = {name} | {c[k] for c in callers for k in ("function", "variable")}
        for caller in callers:
            for pair in caller.get("dispatch_candidates" if source_only else "dispatch_pairs", []):
                if pair.get("whole_guard"):
                    watched.add(pair["whole_guard"])
        if watched & asm_uses:
            reasons.append(f"assembly also references {sorted(watched & asm_uses)}")
        if not reasons:
            item["verdict"] = "source-only" if source_only else "qualified"
        elif name in unused:
            # 不满足逐处分派的形状时，结果的全部去向都在 AMD64 一侧同样足以说明不必迁移。
            verdicts[name], chains[name] = unused[name]
        elif name in unproven:
            reasons.append(unproven[name])

    # 同包重验按文件分组；记录所有参与分析的 Go 文件，活动性限制只应用到每条查询链。
    check_pairs = any(c.get("dispatch_pairs") for item in verdicts.values() for c in item.get("callers", []))
    go_files = sorted((paired_graph() if check_pairs else cpg)["go_source_sha256"])
    classification = classify_constraints(
        project_root, work_dir, build_go or args.project_go, go_files,
        tags=tags, go_version=go_version, amd64_level=int(amd64_level), cgo=bool(cgo), scratch=scratch,
    ) if go_files else asm_classification
    for rel in go_files:
        activity[rel] = {
            "verdict": classification["verdicts"].get(rel), "active": classification["active"].get(rel),
            "reason": classification["reasons"].get(rel) or "",
        }
    for name, item in verdicts.items():
        for rel in sorted(chains[name] | {item["asm"].get("file", "")}):
            info = activity.get(rel) or {}
            active = info.get("active") or {}
            if info.get("verdict") != "amd64" or active.get("amd64") is not True or active.get("arm64") is not False:
                item["reasons"].append(f"build context for {rel} is not amd64-only: {info}")
                item["verdict"] = "rejected"
    sources = {**cpg["source_sha256"], **cpg["go_source_sha256"], **(cpg.get("include_sha256") or {})}
    if check_pairs or source_only:
        paired = cpg if source_only else paired_graph()
        for key in ("source_sha256", "go_source_sha256", "include_sha256"):
            sources.update(paired.get(key) or {})
        for item in verdicts.values():
            for caller in item.get("callers", []):
                builds = {"file": "shared", "go_file": "shared"}
                if not source_only:
                    builds["constant_file"] = "arm64"
                for pair in caller.get("dispatch_candidates" if source_only else "dispatch_pairs", []):
                    for key, arch in builds.items():
                        if activity.get(pair[key], {}).get("verdict") != arch:
                            item["verdict"] = "rejected"
                            item["reasons"].append(f"expected {arch} build context for {pair[key]}")
    watched = {str(s) for s in symbols}
    for item in verdicts.values():
        for caller in item.get("callers") or []:
            watched.add(str(caller.get("function") or ""))
            if caller.get("variable"):
                watched.add(str(caller["variable"]))
            for pair in caller.get("dispatch_candidates") or caller.get("dispatch_pairs") or []:
                if pair.get("whole"):
                    watched.update((pair["whole_guard"], pair["whole"], pair["asm"]))
    import_path = _project_import_path(project_root)
    if import_path:
        conflicts, incomplete = _linkname_conflicts(project_root, import_path, watched, sources)
        if conflicts:
            _reject_all(verdicts, f"//go:linkname directives reference watched names: {conflicts}")
        if incomplete:
            _reject_all(verdicts, "linkname scan budget exceeded; result incomplete")
    else:
        sources["linkname_scan"] = {"error": "go.mod module path unavailable; linkname scan skipped"}
        _reject_all(verdicts, "go.mod module path unavailable; linkname scan skipped")
    context = dict(classification.get("context") or {})
    context["baseline_tag"] = baseline_tag or ""
    context["requested"] = {
        "go_version": go_version, "tags": tags, "amd64_level": int(amd64_level),
        "cgo": bool(cgo), "baseline_tag": baseline_tag or "",
    }
    evidence = {
        "schema_version": SCHEMA_VERSION,
        "tool": "plan9_source_disposition.py",
        "package_dir": _rel(package_dir, project_root),
        "context": context,
        "activity": activity,
        "sources": sources,
        "cpg_status": cpg.get("cpg_status"),
        "symbols": verdicts,
    }
    return evidence


def evidence_for_symbol(evidence, symbol):
    """按符号登记，保留每次查证共用的完整包上下文。"""
    return {**evidence, "symbols": {symbol: evidence["symbols"][symbol]}}


def compare_evidence(recorded, fresh, *, symbol=None):
    """逐项比较完整记录，包括键集合、值类型与所有判定依据。"""
    if not isinstance(recorded, dict) or not isinstance(fresh, dict):
        return ["evidence records are missing or malformed"]
    symbols = fresh.get("symbols")
    if not isinstance(symbols, dict) or not symbols or symbol is not None and symbol not in symbols:
        return ["no matching symbols in fresh evidence"]
    if symbol is not None:
        fresh = evidence_for_symbol(fresh, symbol)
    drifts = []
    for name, item in fresh["symbols"].items():
        if not isinstance(item, dict) or item.get("verdict") != "qualified":
            drifts.append(f"{name}: no longer qualified")
    for key in sorted(recorded.keys() | fresh.keys()):
        if (key not in recorded or key not in fresh or
                json.dumps(recorded[key], sort_keys=True) != json.dumps(fresh[key], sort_keys=True)):
            drifts.append(f"{key} changed since registration")
    return drifts
