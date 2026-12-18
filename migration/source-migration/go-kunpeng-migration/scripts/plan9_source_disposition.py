"""按当前源码核实混合文件内的 AMD64 平台查询及其 Go 分派。

复用 plan9-cfg 的包级图、ISA 隐式读写和 ABI0 帧信息。
完整登记要求见 source-migration-scan/references/plan9/plan9-source-disposition.md。
"""

import json
import os
import re
import shutil
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

if not __package__:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))
    _PLAN9_CFG_DIR = _SCRIPT_DIR / "plan9-cfg"
    if str(_PLAN9_CFG_DIR) not in sys.path:
        sys.path.insert(0, str(_PLAN9_CFG_DIR))

import plan9_isa  # noqa: E402
from run import run as cfg_run  # noqa: E402
from plan9_calls import frame_bytes  # noqa: E402
from plan9_gc_safety import offset, simple_address  # noqa: E402
from plan9_regions import applicable_frame  # noqa: E402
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


def _asm_leaf_evidence(fn, frame):
    """核对单块 ABI0 查询，指令次序限定为装入输入、查询、输出到结果槽、RET。"""
    blocks = fn.get("blocks") or []
    frame = applicable_frame(fn, frame) or {}
    params, results = (frame.get(key) or [] for key in ("params", "results"))
    evidence = {
        "file": fn["file"], "blocks": len(blocks), "reachable": fn.get("reachable_blocks"),
        "frame": fn.get("frame"), "args_size": fn.get("args_size"),
        "frame_complete": bool(frame.get("complete")), "text_flags": fn.get("text_flags") or [],
        "params": params, "results": results, "query": None, "instructions": [],
    }
    reasons = []
    if len(blocks) != 1:
        return evidence, [f"TEXT has {len(blocks)} basic blocks, exactly 1 required"]
    if evidence["reachable"] != [blocks[0]["id"]] or fn.get("macro_incomplete"):
        reasons.append("incomplete single-block TEXT")
    if not (frame.get("complete") and results and frame_bytes(fn) == 0
            and fn.get("args_size") == results[-1]["offset"] + results[-1]["size"]
            and all(s["type"] == "uint32" and s["size"] == 4 for s in params + results)):
        reasons.append("TEXT requires a zero local frame and the exact declared uint32 ABI0 layout")
    instructions = blocks[0].get("instructions") or []
    if not instructions or instructions[-1]["op"] != "RET":
        reasons.append("TEXT must end with RET")
    inputs, outputs = [], []
    for i, ins in enumerate(instructions):
        op, operation = ins["op"], ins["operation"]
        args, memory = ins.get("operands") or [], ins.get("memory") or []
        evidence["instructions"].append({k: ins.get(k) for k in (
            "line", "op", "operation", "operands", "reads", "writes", "width_bits", "gaps")})
        where = f"line {ins['line']}: "
        if "encoding_evidence" in ins:
            reasons.append(where + "encoded bytes are not eligible for CPU query exemption")
        query = plan9_isa.CPU_QUERIES.get(op)
        allowed_gap = (["unmodelled-instruction-formula:" + op]
                       if query and operation == plan9_isa.FORMULA_UNKNOWN else [])
        if (ins.get("gaps") or []) != allowed_gap or ins.get("undefined_flags"):
            reasons.append(where + f"unexpected gaps or undefined flags for {op}")
        if op == "RET":
            if (i != len(instructions) - 1 or operation != "return" or args or memory
                    or ins["reads"] or ins["writes"]):
                reasons.append(where + "expected a final bare RET")
        elif query:
            if (evidence["query"] or args or memory or ins["reads"] != sorted(query["reads"])
                    or ins["writes"] != sorted(query["writes"])):
                reasons.append(where + "expected one query with exact ISA inputs and outputs")
            evidence["query"] = {"op": op, "line": ins["line"], "reads": ins["reads"], "writes": ins["writes"]}
        elif (operation != "copy" or len(args) != 2 or ins.get("roles") != ["read", "write"]
              or ins.get("extension") or ins.get("width_bits") != 32 or ins.get("write_width_bits") != 32):
            reasons.append(where + f"{op} is not a typed copy of one 32-bit word")
        else:
            loading = evidence["query"] is None
            src, reg = args if loading else reversed(args)
            name = reg.get("register")
            if (reg.get("kind") != "register" or reg.get("register_class") != "general-purpose"
                    or ins["reads"] != ([] if loading else [name])
                    or ins["writes"] != ([name] if loading else [])):
                reasons.append(where + "expected a single query register")
                # 非 FP 寻址还可能额外读取基址寄存器，继续报告具体的地址错误。
            if loading and src.get("kind") == "immediate":
                if (memory or type(src.get("value")) is not int or not 0 <= src["value"] < 2**32
                        or src.get("symbol") or src.get("base") or src.get("index")):
                    reasons.append(where + "query input requires a known integer immediate")
                inputs.append((name, None))
                continue
            slots = params if loading else results
            symbol = src.get("symbol") or {}
            slot = next((s for s in slots if s["offset"] == offset(src) and s["name"] == symbol.get("name")), None)
            if (not slot or not simple_address(src) or symbol.get("pseudo") != "FP"
                    or len(memory) != 1 or memory[0]["access"] != ("read" if loading else "write")
                    or memory[0]["width_bits"] != 32):
                reasons.append(where + "access outside declared FP slots for this direction")
                continue
            (inputs if loading else outputs).append((name, slot["name"]))
    if not evidence["query"]:
        reasons.append("TEXT has no CPU capability query")
    else:
        spec = plan9_isa.CPU_QUERIES[evidence["query"]["op"]]
        if ([reg for reg, _ in inputs] != list(spec["reads"])
                or [slot for _, slot in inputs if slot is not None] != [s["name"] for s in params]):
            reasons.append("query inputs must load each parameter and each input register exactly once in order")
        if ([reg for reg, _ in outputs] != list(spec["writes"])
                or [slot for _, slot in outputs] != [s["name"] for s in results]):
            reasons.append("expected each result in its ABI slot once in order; clobbering the return value is forbidden")
    return evidence, reasons


def _linkname_conflicts(project_root, import_path, watched, sources_out):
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
                if len(conflicts) < 3 and (local in watched or target and
                        (target.startswith(import_path + ".") or target.rsplit(".", 1)[-1] in watched)):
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


def verify_dispositions(project_root, work_dir, asm_files, symbols, *, build_go=None,
                        project_go=None, go_version="", tags="", amd64_level=1, cgo=False,
                        baseline_tag="noasmtest", module=None, revision=None):
    """按当前源码生成源端处置证据。返回证据字典；判定失败写入 verdict=rejected。

    基础设施失败（提取器缺失、图不完整、构建上下文不一致）抛 VerificationError，
    由调用方显式失败，不得当作“无需处置”。
    """
    project_root = Path(project_root).resolve(strict=True)
    work_dir = Path(work_dir).resolve()
    if not symbols:
        raise VerificationError("no source symbols to verify")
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
        directory = str(resolved.parent)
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
    package_asm = sorted(
        (p for p in Path(package_dir).glob("*.s") if p.is_file() and not p.name.endswith("_test.s")),
        key=lambda p: p.name,
    )
    if not package_asm:
        raise VerificationError(f"package directory holds no assembly files: {package_dir}")
    package_rels = {_rel(p, project_root) for p in package_asm}
    # launcher 一次解析并全程复用：prepare 命中缓存时不回带 go_launcher，上下文必须稳定。
    launcher = build_go or project_go or shutil.which("go") or "go"
    built = prepare(project_root, work_dir, launcher)
    asm_classification = classify_constraints(
        project_root, work_dir, launcher, sorted(package_rels),
        tags=tags, go_version=go_version, amd64_level=int(amd64_level), cgo=bool(cgo),
    )
    extract_rels = []
    activity = {}
    for rel in sorted(package_rels):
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
    if not extract_rels:
        raise VerificationError("no package assembly file is active under the amd64 build context")
    for supplied in asm_files:
        path = (Path(supplied) if Path(supplied).is_absolute() else project_root / supplied).resolve()
        if _rel(path, project_root) not in extract_rels:
            raise VerificationError(f"asm input {supplied} is not active in the package's amd64 build")
    selected_rels = set(extract_rels)

    args = SimpleNamespace(
        extractor=Path(built["binary"]), project_root=project_root, work_dir=work_dir,
        module=module, revision=revision,
        amd64=[project_root / rel for rel in sorted(extract_rels)], arm64=[],
        go_version=go_version, project_go=project_go or launcher,
        tags=tags, amd64_level=int(amd64_level), cgo=bool(cgo),
        baseline_tag=baseline_tag or "", tag=None,
    )
    cpg = cfg_run(args, graph_only=True)
    if cpg.get("status") != "complete":
        raise VerificationError(
            f"extractor status is {cpg.get('status')!r}; a source disposition needs a complete graph: "
            + json.dumps(cpg.get("diagnostics") or [], ensure_ascii=False)[:600]
        )
    if cpg.get("host_diagnostics"):
        raise VerificationError("incomplete Go source evidence: " + str(cpg["host_diagnostics"][:3]))
    assembly, declarations, implementations, refs, initializers = (defaultdict(list) for _ in range(5))
    asm_uses = set(cpg.get("data_symbol_references") or [])
    for fn in cpg["functions"]:
        if fn.get("goarch") != "amd64" or fn.get("build_active") is False:
            continue
        assembly[fn["name"]].append(fn)
        for block in fn["blocks"]:
            for ins in block.get("instructions") or []:
                for arg in ins.get("operands") or []:
                    sym = arg.get("symbol") or {}
                    if sym.get("pseudo") == "SB":
                        asm_uses.add(sym["name"])
    for host in cpg["go_hosts"]:
        if host.get("receiver") or host["goarch"] != "amd64":
            continue
        index = declarations if host["role"] == "declaration" else implementations
        index[host["name"]].append(host)
    for ref in cpg.get("package_name_references") or []:
        refs[ref["name"]].append(ref)
    for init in cpg.get("package_var_init_calls") or []:
        initializers[init["function"]].append(init)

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
        if watched & asm_uses:
            reasons.append(f"assembly also references {sorted(watched & asm_uses)}")
        if not reasons:
            item["verdict"] = "qualified"

    # 同包重验按文件分组；记录所有参与分析的 Go 文件，活动性限制只应用到每条查询链。
    go_files = sorted(cpg["go_source_sha256"])
    classification = classify_constraints(
        project_root, work_dir, launcher, go_files,
        tags=tags, go_version=go_version, amd64_level=int(amd64_level), cgo=bool(cgo),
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
    watched = {str(s) for s in symbols}
    for item in verdicts.values():
        for caller in item.get("callers") or []:
            watched.add(str(caller.get("function") or ""))
            if caller.get("variable"):
                watched.add(str(caller["variable"]))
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
