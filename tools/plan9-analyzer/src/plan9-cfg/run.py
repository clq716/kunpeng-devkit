#!/usr/bin/env python3
"""驱动 `plan9-cfg` 提取器从选定 Plan 9 汇编生成控制流图（CFG）与代码属性图（CPG）。

对输入文件做防软链与前后 SHA-256 一致性校验，并使用目录文件描述符与 `flock`
发布 `cfg.json`、`cfg.md` 与 `cpg.json`。按包分析由 analyze 复用同一提取流程并发布摘要。
"""

import argparse
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from uuid import uuid4

sys.dont_write_bytecode = True

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analyzer_common import amd64_target_state, ensure_import_paths, isolated_go_environment  # noqa: E402

ensure_import_paths()
from render import items, render, unresolved  # noqa: E402
from cpg import build_cpg, check_host_bindings  # noqa: E402


CFG_DIRECTORY = "asm_graph"
ARTIFACTS = {"cfg.json": CFG_DIRECTORY, "cfg.md": CFG_DIRECTORY, "cpg.json": "cpg"}
ARCHITECTURES = ("amd64", "arm64")
OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# 与 go_dual_build_diff.py 的基线标签保持一致；项目的其他负向标签由调用方显式传入。
DEFAULT_BASELINE_TAG = "noasmtest"


def reject_symlinks(path):
    """检查目标路径及其全部祖先分量，命中符号链接立即抛 ValueError 阻断。"""
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ValueError(f"symlink in path: {component}")


def absolute_directory(path, option, must_exist):
    """校验目录参数为无 `..` 与符号链接的绝对路径，必要时确认其已存在且为目录。"""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{option} requires a normalized absolute path")
    reject_symlinks(path)
    if (must_exist or path.exists()) and not path.is_dir():
        raise ValueError(f"{option} is not a directory: {path}")
    return path


def selected_files(project, args):
    """校验并收集 `--amd64`/`--arm64` 显式选中的 `.s` 输入文件，返回 `{(架构, 展示名): 路径}`。"""
    selected = {}
    for arch in ARCHITECTURES:
        for supplied in getattr(args, arch):
            if ".." in supplied.parts:
                raise ValueError(f"parent traversal in selected {arch} input: {supplied}")
            path = supplied if supplied.is_absolute() else project / supplied
            reject_symlinks(path)
            if path.suffix != ".s" or not path.is_file():
                raise ValueError(f"selected {arch} input is not a regular .s file: {path}")
            # 项目内文件保持相对名；仅显式传入的绝对外部依赖路径保留绝对名。
            name = str(path.relative_to(project)) if path.is_relative_to(project) else str(path)
            selected[(arch, name)] = path
    return selected


def digest_inputs(selected):
    """以 `O_NOFOLLOW` 方式打开全部选中普通文件并计算 SHA-256 摘要，防止提取期间内容漂移。"""
    checksums = {}
    for (_, name), path in sorted(selected.items()):
        if name in checksums:
            continue
        reject_symlinks(path)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError(f"selected input stopped being a regular file: {path}")
            hasher = sha256()
            for piece in iter(lambda: source.read(1024 * 1024), b""):
                hasher.update(piece)
            checksums[name] = hasher.hexdigest()
    return checksums


def verify_headers(project, graph):
    """核对提取期间实际使用的项目内头文件和汇编模板，拒绝越界或符号链接。"""
    names = graph.get("include_sha256", {})
    if not isinstance(names, dict):
        raise ValueError("invalid include_sha256")
    absent = graph.get("missing_include_paths", {})
    if not isinstance(absent, dict):
        raise ValueError("invalid missing_include_paths")
    paths = {}
    for name in sorted(names.keys() | absent.keys()):
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or path.suffix not in (".h", ".s") or str(path) != name:
            raise ValueError(f"invalid include path: {name}")
        if name in absent:
            reject_symlinks(project / path)
            if (project / path).exists():
                raise ValueError(f"include resolution changed for {name}; extract the CPG again")
        if name in names:
            paths[("include", name)] = project / path
    if digest_inputs(paths) != names:
        raise ValueError("include_sha256 changed; extract the CPG again")


def _tags(value):
    """按提取器的规则拆分构建标签：逗号或空格分隔，排序后比较，与书写顺序无关。"""
    return sorted(part for part in re.split(r"[, ]+", value or "") if part)


def _go_version(value):
    """与提取器一致地补全 `go` 前缀；空串表示沿用项目工具链版本。"""
    return value if not value or value.startswith("go") else "go" + value


def build_context(graph):
    """读取提取器回显的构建配置并规范化，供核对请求参数与重放时的构建条件。"""
    context = graph.get("build_context")
    if not isinstance(context, dict) or not isinstance(context.get("amd64_level"), int):
        raise ValueError("extractor output is missing a valid build_context")
    return {"tags": _tags(context.get("tags")), "go_version": _go_version(context.get("go_version")),
            "cgo": bool(context.get("cgo")), "amd64_level": context["amd64_level"],
            "baseline_tag": context.get("baseline_tag") or ""}


def requested_build(args):
    """规范化调用方请求的构建配置；未指定 Go 版本时留空，表示不比较版本。"""
    return {"tags": _tags(getattr(args, "tags", "")), "go_version": _go_version(getattr(args, "go_version", "")),
            "cgo": bool(getattr(args, "cgo", False)), "amd64_level": int(getattr(args, "amd64_level", 1)),
            "baseline_tag": getattr(args, "baseline_tag", DEFAULT_BASELINE_TAG) or "",
            "module": getattr(args, "module", None) or ""}


def build_differences(actual, requested):
    """列出两份规范化构建配置的差异，空列表表示一致。"""
    return [f"{key}: graph {actual[key]!r}, requested {requested[key]!r}"
            for key in ("tags", "go_version", "cgo", "amd64_level", "baseline_tag")
            if (key != "go_version" or requested[key]) and actual[key] != requested[key]]


def recorded_digests(package):
    """取出一个包记录里带内容摘要的 Go 文件，键为相对项目根的路径。"""
    name = package.get("directory")
    return {f"{name}/{source}": entry["sha256"] for source, entry in package["sources"].items()
            if isinstance(entry, dict) and entry.get("sha256")}


def _package_directory(project, package):
    """校验一条包记录并返回 (相对目录名, 目录路径, 已记录的文件表)。"""
    name = package.get("directory")
    recorded = package.get("sources")
    if (not isinstance(name, str) or not name or Path(name).is_absolute() or ".." in Path(name).parts
            or not isinstance(recorded, dict) or any(not isinstance(k, str) or "/" in k or k in ("", ".", "..") for k in recorded)):
        raise ValueError("invalid Go package source record; extract the CPG again")
    directory = project / name
    reject_symlinks(directory)
    if not directory.is_dir():
        raise ValueError(f"Go package directory disappeared: {name}; extract the CPG again")
    return name, directory, recorded


def verify_package_files(project, package):
    """核对一个含生效汇编的包目录当前的非测试 Go 文件集与提取时一致，只比较文件名。"""
    name, directory, recorded = _package_directory(project, package)
    with os.scandir(directory) as entries:
        current = sorted(e.name for e in entries if e.name.endswith(".go") and not e.name.endswith("_test.go")
                         and not e.is_dir(follow_symlinks=False))
    added = sorted(set(current) - set(recorded))
    removed = sorted(set(recorded) - set(current))
    if added or removed:
        raise ValueError(f"Go file set of package {name} changed (added {added}, removed {removed}); extract the CPG again")


def _verify_package_digests(project, package):
    """核对包记录里带摘要的 Go 文件内容未变；返回是否每个登记的文件都带摘要可供核对。

    提取时读取失败的文件没有摘要，重放无法核实其内容，返回 False 让调用方保持未核实状态。
    """
    name, _, recorded = _package_directory(project, package)
    digests = recorded_digests(package)
    complete = bool(recorded) and all(isinstance(entry, dict) and entry.get("sha256") for entry in recorded.values())
    if digest_inputs({("go", key): project / key for key in digests}) != digests:
        raise ValueError(f"Go source of package {name} changed; extract the CPG again")
    return complete


def verify_replay_build(cpg, requested):
    """带源码重放前核对构建配置：图提取时的标签、Go 版本、架构等级、cgo 与基线标签须与本次请求一致。"""
    differences = build_differences(build_context(cpg), requested)
    if "module_proof" in cpg and requested.get("module"):
        proof = cpg["module_proof"]
        if not isinstance(proof, dict) or requested["module"] != proof.get("path"):
            differences.append("module differs from go.mod")
    if differences:
        raise ValueError("CPG build context differs from the requested options ("
                         + "; ".join(differences) + "); extract the CPG again")


def package_assembly(project, parent):
    """枚举包内普通 .s 文件，含 _test.s。目录读取异常不能降级成没有输入。"""
    if parent.is_absolute() or ".." in parent.parts:
        raise ValueError(f"expected a project-relative package directory: {parent}")
    directory = project / parent
    reject_symlinks(directory)
    for path in sorted(directory.iterdir()):
        if path.suffix != ".s":
            continue
        reject_symlinks(path)
        if path.is_file():
            yield path.relative_to(project).as_posix()


def _package_selection(project, work, args, extractor, version):
    from prepare import classify_constraints

    package = args.package_dir
    names = list(package_assembly(project, package))
    outcome = classify_constraints(project, work, None, names, tags=args.tags, go_version=version,
                                   amd64_level=args.amd64_level, cgo=args.cgo, extractor=extractor)
    inputs = argparse.Namespace(**vars(args))
    inputs.amd64, inputs.arm64 = [], []
    before = outcome.get("source_sha256", {})
    for name in names:
        flags = outcome["active"].get(name, {})
        state = amd64_target_state({"amd64_active": flags.get("amd64"), "arm64_active": flags.get("arm64"),
                                    "constraint_verdict": outcome["verdicts"].get(name, "unknown")})
        if name in outcome["reasons"] or state == "unverified":
            detail = outcome["reasons"].get(name, "incomplete build evidence")
            raise ValueError(f"cannot classify {name}: {detail}")
        if not isinstance(before.get(name), str) or not re.fullmatch("[0-9a-f]{64}", before[name]):
            raise ValueError(f"missing classification digest for {name}; prepare the extractor again")
        if state == "target":
            inputs.amd64.append(Path(name))
        elif flags["arm64"]:
            if flags["amd64"]:
                raise ValueError(f"shared assembly {name} requires explicit source review")
            inputs.arm64.append(Path(name))
    if not inputs.amd64:
        raise ValueError(f"no active AMD64 migration source in {package}")
    return inputs, before


def _package_digests(project, parent):
    return digest_inputs({("asm", name): project / name for name in package_assembly(project, parent)})


def verify_asm_peers(project, work_dir, cpg, directories, *, scratch=None, build_go=None):
    """依赖同包目标唯一性时，按提取上下文复核图外 .s。无遗漏时不启动额外进程。"""
    from prepare import classify_constraints

    missing = []
    for parent in sorted(directories):
        missing.extend(rel for rel in package_assembly(project, parent) if rel not in cpg["source_sha256"])
    if not missing:
        return []
    context = build_context(cpg)
    selected = classify_constraints(
        project, work_dir, build_go, missing, tags=",".join(context["tags"]), go_version=context["go_version"],
        amd64_level=context["amd64_level"], cgo=context["cgo"], scratch=scratch,
    )
    for rel in missing:
        if (selected["verdicts"].get(rel) in (None, "unknown")
                or (selected["active"].get(rel) or {}).get("amd64") is not False):
            raise ValueError(f"missing or unverified assembly {rel}; extract all active AMD64 files in the package")
    return [rel for rel in missing if selected["active"][rel].get("arm64") is True]


def _layout_path(value, *, nested=False):
    if not isinstance(value, str) or not value:
        raise ValueError("invalid layout directory")
    path = Path(value)
    if (path.is_absolute() or path.as_posix() != value or {"..", "vendor"}.intersection(path.parts)
            or nested and (not path.parts or any(s.startswith(".") for s in path.parts))):
        raise ValueError(f"invalid layout directory {value}")
    return path


def _layout_digest(project, base):
    root = project / base
    mod = root / "go.mod"
    reject_symlinks(mod)
    if (not mod.is_file() or mod.stat().st_size > 1 << 20
            or any(os.path.lexists(project / p / "go.work") for p in (base, *base.parents))):
        raise ValueError("go.mod or workspace changed; extract the CPG again")
    data = mod.read_bytes()
    if base.parts:
        fields = (line.split(b"//", 1)[0].split() for line in data.splitlines())
        if base.name != "src" or [v for v in fields if v[:1] == [b"module"]] != [[b"module", b"std"]]:
            raise ValueError("unconfirmed nested standard library root; extract the CPG again")
    return sha256(data).hexdigest()


def _extract_graph(command, arch):
    environment = isolated_go_environment()
    environment.update(GOOS="linux", GOARCH=arch)
    process = subprocess.run(command, capture_output=True, check=False, timeout=600, env=environment)
    if process.returncode:
        detail = process.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"extractor exited with {process.returncode}" + (f": {detail}" if detail else ""))
    graph = json.loads(process.stdout)
    # 解码完成后立即释放提取器原字节的唯一引用；大输入建图期间不再同时持有 stdout/stderr。
    del process
    return graph


def _proof_hosts(graph, *, calls=None):
    """只投影需重提取核验的 AMD64 宿主。新图可同时保存 SDK 帧与直接转调的同包函数体。"""
    hosts = {}
    for host in graph.get("go_hosts", ()):
        frame = host.get("frame") or {}
        sdk = "stdlib" in frame
        call = "call_body" in host and (calls is None or host.get("id") in calls)
        if not sdk and not call:
            continue
        ident = host.get("id")
        if (not ident or ident in hosts or frame.get("complete") is not True
                or (sdk and (not frame.get("stdlib") or "module" in frame))
                or (call and not isinstance(host["call_body"], dict))
                or host.get("goarch") != "amd64" or host.get("role") != "declaration"
                or len(host.get("assembly", ())) != 1):
            raise ValueError("inconsistent SDK or CALL layout; extract the CPG again")
        hosts[ident] = {key: host.get(key) for key in (
            "name", "package", "file", "goarch", "line", "end_line", "signature", "role",
            "assembly", "imports", "file_directives", "gc_pointer_slots", "frame")}
        if call:
            hosts[ident]["call_body"] = host["call_body"]
    if hosts:
        from collections import Counter
        counts = Counter(target for host in graph["go_hosts"] for target in host.get("assembly", ()))
        if any(counts[host["assembly"][0]] != 1 for host in hosts.values()):
            raise ValueError("ambiguous SDK assembly binding or CALL binding; extract the CPG again")
    return hosts


def _selection_key(hosts):
    # 纯 SDK 图沿用原有字段。两类证据共存时只写一份清单、执行一次重提取。
    return "host_selection" if any("call_body" in host for host in hosts.values()) else "sdk_selection"


def _bindings(hosts):
    return {ident: host["assembly"][0] for ident, host in hosts.items()}


def _proof_inputs(project, graph, context, owners, extractor, package):
    """按原选取范围复核同包绑定。图外 AMD64 文件只用于检查重名，不增加报告的函数。"""
    from prepare import classify_constraints

    names = {name for name in graph.get("files", ()) if Path(name).parent in owners}
    checksums = {name: digest for name, digest in graph["source_sha256"].items() if Path(name).parent in owners}
    present = {name for owner in owners for name in package_assembly(project, owner)}
    if not names or names != checksums.keys() or not names <= present:
        raise ValueError("invalid assembly input for SDK or CALL layout proof")
    # 多架构图的 files 只保存路径。单架构图只需分类原选择范围外的汇编。
    probes = present if graph["goarch"] != "amd64" else present - names
    if probes:
        choice = classify_constraints(project, None, None, probes, tags=",".join(context["tags"]),
                                      go_version=context["go_version"], amd64_level=context["amd64_level"],
                                      cgo=context["cgo"], extractor=extractor)
        if choice["reasons"]:
            raise ValueError("cannot classify SDK or CALL assembly inputs; extract the CPG again")
        module_dirs = set(graph.get("module_proof", {}).get("packages", ()))
        for name, active in choice["active"].items():
            if name not in names and active["amd64"] and str(Path(name).parent) in module_dirs:
                raise ValueError(f"module assembly selection changed: {name}; extract the package again")
            if name not in names and package and (active["amd64"] or active["arm64"]):
                raise ValueError(f"assembly selection changed: {name}; extract the package again")
            if active["amd64"]:
                digest = choice["source_sha256"].get(name)
                if not digest or checksums.setdefault(name, digest) != digest:
                    raise ValueError(f"SDK or CALL assembly input changed: {name}")
            else:
                checksums.pop(name, None)
    if not checksums:
        raise ValueError("missing active AMD64 input for SDK or CALL layout proof")
    return checksums


def _extract_proof_graph(project, checksums, context, extractor):
    selected = {("amd64", name): project / name for name in checksums}
    command = [str(extractor), "-root", str(project), "-tags", ",".join(context["tags"]),
               "-go-version", context["go_version"], "-amd64-level", str(context["amd64_level"]),
               "-baseline-tag", context["baseline_tag"]]
    if context["cgo"]:
        command.append("-cgo")
    for _, name in sorted(selected):
        command.extend(("-amd64", name))
    fresh = _extract_graph(command, "amd64")
    validate_result(fresh, selected, checksums, context)
    return fresh


def _unverified_calls(graph, calls):
    """只因控制流未解而 partial 的文件仍能核验 TEXT，未解析的文件可能隐藏同名定义。"""
    from cpg import _raw_exclusions

    failed = {Path(item["file"]).parent for item in graph.get("diagnostics", ())}
    excluded = _raw_exclusions(graph["functions"], graph.get("data_symbol_references") or ())
    issues = {}
    for ident, host in calls.items():
        if Path(host["file"]).parent in failed:
            issues[ident] = "incomplete assembly input in the same package"
        elif host["assembly"][0] in excluded:
            issues[ident] = "possible interior entry"
    return issues


def _check_initial_calls(project, graph, selected, context, extractor, package):
    """生成时撤回无法证明的转调，保留其余分析。显式选择之外有活动同包文件时才补提取。"""
    facts = graph.get("go_host_facts") or {}
    calls = {h["id"]: h for h in facts.get("functions", ()) if "call_body" in h}
    if not calls:
        return
    issues = _unverified_calls(graph, calls)
    owners = {Path(h["file"]).parent for k, h in calls.items() if k not in issues}
    if owners and not package:
        try:
            checksums = _proof_inputs(project, graph, context, owners, extractor, package)
            peers = {Path(name).parent for name in checksums if ("amd64", name) not in selected}
            if peers:
                checksums = {k: v for k, v in checksums.items() if Path(k).parent in peers}
                fresh = _extract_proof_graph(project, checksums, context, extractor)
                subset = {k: h for k, h in calls.items() if Path(h["file"]).parent in peers}
                issues.update(_unverified_calls(fresh, subset))
                current = {h["id"]: h for h in fresh["go_host_facts"]["functions"] if "call_body" in h}
                for k, h in subset.items():
                    if (k not in current or h["assembly"] != current[k]["assembly"]
                            or h["call_body"] != current[k]["call_body"]):
                        issues.setdefault(k, "unconfirmed same-package CALL target")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            for k in calls:
                issues.setdefault(k, f"cannot verify assembly peers: {error}")
    # 同一包上千个声明可能受同一个缺失文件影响，每个原因只报告一条。
    groups = {}
    for ident, reason in issues.items():
        host = calls[ident]
        del host["call_body"]
        # 复数分量与结构体字段依赖同一次目标核验。仍保留不依赖转调的声明布局。
        frame = host.get("frame") or {}
        for group in ("params", "results"):
            for slot in frame.get(group, ()):
                slot.pop("complex_kind", None)
                slot.pop("fields", None)
        groups.setdefault((Path(host["file"]).parent, reason), []).append(host)
    for (_, reason), affected in groups.items():
        first = affected[0]
        facts["diagnostics"].append({"file": first["file"], "line": first["line"], "goarch": "amd64",
                                     "kind": "unverified-call-body",
                                     "message": f"{reason}; omitted {len(affected)} CALL bindings"})


def _call_assembly(fn):
    """只投影提取器的 AST，跳过 CPG 根据控制流和数据流补入的属性。"""
    fields = ("source_file", "id", "name", "file", "goarch", "line", "entry", "edges", "symbol",
              "text_flags", "frame", "args_size", "args_size_omitted", "has_stack_metadata", "stack_metadata",
              "complete_instruction_order", "block_alignment", "private_text_count", "macro_templates", "macro_calls", "macro_incomplete",
              "static_bytes")
    instruction = ("source_file", "line", "op", "args", "text", "id", "column", "operands", "macro_id",
                   "raw_prev_id", "encoding_evidence")
    result = {k: fn[k] for k in fields if k in fn}
    result["blocks"] = []
    for block in fn["blocks"]:
        row = {k: block[k] for k in ("id", "start_line", "end_line", "labels")}
        row["instructions"] = [{k: ins[k] for k in instruction if k in ins} for ins in block["instructions"]]
        result["blocks"].append(row)
    return json.dumps(result, sort_keys=True)


def _verify_call_assembly(graph, hosts, fresh):
    """单函数 CPG 仅核对仍在图中的调用者。索引只有摘要，宿主和完整输入清单另行核验。"""
    targets = {h["assembly"][0] for h in hosts.values() if "call_body" in h}
    # 图中保留的模块内 TEXT 也要逐项核对声明和调用点，不能仅凭相同 ID 复用旧绑定。
    owners = set(graph.get("module_proof", {}).get("packages", ()))
    targets.update(fn["id"] for fn in graph.get("functions", ()) if owners and fn["goarch"] == "amd64"
                   and fn.get("build_active") and str(Path(fn["file"]).parent) in owners)
    callers = [fn for fn in graph.get("functions", ()) if fn.get("id") in targets]
    if not callers:
        return
    # CPG 可能已拼接原始字节，沿用建图时的解码逻辑，并逐项比较拼接证据。
    if any("encoding_evidence" in ins for fn in callers for block in fn["blocks"] for ins in block["instructions"]):
        from cpg import _decode_raw_functions
        _decode_raw_functions(fresh["functions"], fresh.get("data_symbol_references") or ())
    actual = {fn["id"]: fn for fn in fresh["functions"] if fn["id"] in targets}
    for fn in callers:
        original = actual.pop(fn["id"], None)
        if not original or _call_assembly(fn) != _call_assembly(original):
            raise ValueError(f"CALL assembly changed: {fn['id']}; extract the CPG again")


def _module_candidates(graph):
    """原选择范围内有 Go 主构建输入的汇编目录。最终资格由 Go 提取器核验。"""
    selected = {Path(name).parent for name in graph.get("files", ())}
    return {Path(pkg["directory"]) for pkg in graph.get("go_host_packages") or ()
            if pkg["goarch"] == "amd64" and Path(pkg["directory"]) in selected
            and any(src.get("role") == "main" for src in pkg["sources"].values())}


def _verify_module_assembly(graph, fresh):
    """以同一 Go 提取器重新确定模块归属。单函数导出仍保留原选择范围，只比对未裁掉的入口。"""
    proof = graph["module_proof"]
    if proof != fresh.get("module_proof"):
        raise ValueError("module proof changed; extract the CPG again")
    excluded = set(fresh["go_host_facts"].get("inactive_assembly", ()))
    active = {fn["id"]: (fn["file"], fn["name"]) for fn in fresh["functions"] if fn["id"] not in excluded}
    owners = set(proof["packages"])
    for fn in graph["functions"]:
        if fn.get("goarch") != "amd64":
            continue
        current = active.get(fn["id"])
        if current is None and str(Path(fn["file"]).parent) not in owners:
            continue
        if ((current is not None) is not fn.get("build_active")
                or current and current != (fn["file"], fn["name"])):
            raise ValueError("module assembly binding changed; extract the CPG again")


def _verify_host_layouts(project, graph, hosts, scope, extractor, build_go, work_dir, scratch):
    """一次重提取 SDK 帧、直接转调或模块归属涉及的包。单函数 CPG 仍按完整输入文件列表校验。"""
    import prepare
    from tempfile import TemporaryDirectory

    context = build_context(graph)
    if (graph.get("goos") != "linux" or not context["go_version"]
            or (context["cgo"] and any("stdlib" in h["frame"] for h in hosts.values()))
            or "amd64" not in graph.get("goarch", "").split(",")):
        raise ValueError("inconsistent SDK or CALL layout build; extract the CPG again")
    owners = {Path(h["file"]).parent for h in hosts.values()}
    inputs = owners | _module_candidates(graph) if "module_proof" in graph else owners
    with ExitStack() as stack:
        if extractor is None:
            if work_dir is None:
                work_dir = Path(stack.enter_context(TemporaryDirectory(prefix="plan9-layout-")))
            extractor = Path(prepare.prepare(project, work_dir, build_go, scratch=scratch)["binary"])
        extractor = checked_extractor(project, extractor)
        checksums = _proof_inputs(project, graph, context, inputs, extractor, scope["package"])
        fresh = _extract_proof_graph(project, checksums, context, extractor)
    if "module_proof" in graph:
        _verify_module_assembly(graph, fresh)
    facts = fresh["go_host_facts"]
    calls = {ident: host for ident, host in hosts.items() if "call_body" in host}
    if calls and (issues := _unverified_calls(fresh, calls)):
        raise ValueError(f"CALL evidence changed: {next(iter(issues.values()))}; extract the CPG again")
    current = _proof_hosts({"go_hosts": facts["functions"]}, calls=calls)
    # 图外独立声明不属于本次选择。若与原声明或被调目标重名，提取器会撤销对应证据。
    peers = checksums.keys() - graph["source_sha256"].keys()
    if peers:
        extra = {fn["id"] for fn in fresh["functions"] if fn["file"] in peers}
        current = {k: host for k, host in current.items() if host["assembly"][0] not in extra}
    # JSON 比较区分整数与布尔值，防止把错误的槽偏移 false 当成 0。
    if json.dumps(current, sort_keys=True) != json.dumps(hosts, sort_keys=True):
        raise ValueError("SDK layout evidence changed or CALL target changed; extract the CPG again")
    if "module_proof" in graph:
        # 仅作布局输入的目录可能没有生效 TEXT，复提取时不作为必需的汇编宿主。
        owners.update(Path(name) for name in graph["module_proof"]["packages"])
        owners.update(Path(pkg["directory"]) for pkg in facts["packages"])
    if "host_selection" in graph or "module_proof" in graph:
        _verify_call_assembly(graph, hosts, fresh)
    packages = [p for p in graph.get("go_host_packages") or ()
                if p["goarch"] == "amd64" and Path(p["directory"]) in owners]
    recorded = {p["directory"]: p for p in packages}
    if (len(packages) != len(owners) or len(recorded) != len(owners) or len(facts["packages"]) != len(owners)
            or any(recorded.get(p["directory"]) != p for p in facts["packages"])
            or any(not digest or graph["go_source_sha256"].get(name) != digest
                   for name, digest in facts["source_sha256"].items())):
        raise ValueError("SDK or CALL layout source set changed or module inputs changed; extract the CPG again")


def _verify_layout_modules(project, graph, *, files_checked, proof_hosts):
    """跨包帧与生成头只依赖同一次提取的生效包。重放时还要核对决定导入路径的根及中途模块。"""
    from plan9_calls import frame_imports

    digests = {}
    if "module_proof" in graph:
        proof = graph["module_proof"]
        from cpg import module_packages
        deps = module_packages(proof)
        if not deps or graph.get("module", "") not in ("", proof["path"]):
            raise ValueError("inconsistent module proof; extract the CPG again")
        owners = _module_candidates(graph)
        if any(_layout_path(dep) not in owners for dep in deps.values()):
            raise ValueError("unknown module package; extract the CPG again")
        digests[Path(".")] = _layout_digest(project, Path("."))
        if proof.get("sha256") != digests[Path(".")]:
            raise ValueError("go.mod changed; extract the CPG again")
    proofs = []
    for host in graph.get("go_hosts", ()):
        frame = host.get("frame") or {}
        if not frame.get("complete"):
            continue
        if "stdlib" in frame and host.get("id") in proof_hosts:
            continue
        paths = set(frame_imports(host).values()) - {"unsafe"}
        if paths or frame.get("module") is not None:
            proofs.append((host["goarch"], str(Path(host["file"]).parent), frame.get("module"), paths, False))
    headers = graph.get("header_layouts", [])
    if not isinstance(headers, list):
        raise ValueError("invalid header layouts; extract the CPG again")
    seen_headers = set()
    for proof in headers:
        if not isinstance(proof, dict) or not isinstance(proof.get("owner"), str):
            raise ValueError("invalid header layout; extract the CPG again")
        paths = proof.get("imports")
        if not isinstance(paths, list) or not paths or not all(isinstance(s, str) for s in paths):
            raise ValueError("invalid header imports; extract the CPG again")
        owner = proof["owner"]
        header = (Path(owner) / "go_asm.h").as_posix()
        # 旧图只有 AMD64 偏移，不能用它补 ARM64。新图按架构核对实际生成的头。
        arch = proof.get("goarch", "amd64")
        key = f"{arch}:{header}"
        if arch not in ("amd64", "arm64") or key in seen_headers:
            raise ValueError("invalid or duplicate header architecture; extract the CPG again")
        seen_headers.add(key)
        digest = graph.get("generated_include_sha256", {}).get(key)
        if not digest or (("goarch" in proof or "header_sha256" in proof)
                          and ("goarch" not in proof or proof.get("header_sha256") != digest)):
            raise ValueError("missing generated header or inconsistent digest; extract the CPG again")
        proofs.append((arch, owner, proof, set(paths), True))
    if not proofs:
        return
    packages = {(p["goarch"], p["directory"]): p for p in graph.get("go_host_packages") or ()}
    checked = set()
    for arch, owner, proof, paths, header in proofs:
        if not isinstance(proof, dict):
            raise ValueError("missing go.mod layout proof; extract the CPG again")
        nested = "module_dir" in proof
        base = _layout_path(proof["module_dir"], nested=True) if nested else Path(".")
        if base not in digests:
            digests[base] = _layout_digest(project, base)
        if proof.get("sha256") != digests[base]:
            raise ValueError("go.mod changed; extract the CPG again")
        deps = proof.get("packages")
        if not isinstance(deps, list) or not deps or not all(isinstance(s, str) for s in deps):
            raise ValueError("missing layout dependencies; extract the CPG again")
        root = proof.get("path")
        std = header and root == "std"
        if nested:
            if not std or proof.get("goarch") != "amd64" or not proof.get("header_sha256"):
                raise ValueError("invalid nested module proof; extract the CPG again")
            owner = _layout_path(owner, nested=True).relative_to(base).as_posix()
            for dep in deps:
                parts = _layout_path(dep, nested=True).parts
                if ("." in parts[0] or dep in {"C", "unsafe"}
                        or any(p == "internal" and Path(*parts[:i]) not in (Path(owner), *Path(owner).parents)
                               for i, p in enumerate(parts))):
                    raise ValueError("invalid nested layout dependency; extract the CPG again")
        elif std and (project.name != "src" or graph.get("module") != "std"):
            raise ValueError("unconfirmed standard library root; extract the CPG again")
        expected = set(deps) if std else {root if dep == "." else f"{root}/{dep}" for dep in deps}
        if not root or not paths or owner in deps or not paths <= expected or (header and paths != expected):
            raise ValueError("missing layout import identity; extract the CPG again")
        for name in (owner, *deps):
            relative = _layout_path(name, nested=nested)
            key = arch, (base / relative).as_posix()
            if (base, key) in checked:
                continue
            pkg = packages.get(key)
            if not pkg or not pkg.get("sources") or not all(row.get("sha256") for row in pkg["sources"].values()):
                raise ValueError(f"incomplete layout package {name}; extract the CPG again")
            if not files_checked:
                verify_package_files(project, pkg)
            for parent in (relative, *relative.parents):
                current = project / base / parent
                if parent.parts and (os.path.lexists(current / "go.mod")
                                     or nested and os.path.lexists(current / "go.work")):
                    raise ValueError(f"nested go.mod or go.work under {base / parent}; extract the CPG again")
            checked.add((base, key))


def verify_replay_sources(project, cpg, *, extractor=None, build_go=None, work_dir=None, scratch=None):
    """带源码重放前核对源码输入，全部通过才允许读取源码片段；返回是否核对了全部包文件与摘要。

    依次核对含生效汇编的包目录当前的 Go 文件名集合、项目头文件、入口汇编、主构建与基线构建读取过的 Go 源码摘要，
    最后核对包内其余带摘要的文件。新增同名实现会改变哪些文件生效，只比对已记录的摘要发现不了，所以文件集本身也要一致；
    排除构建、禁用 cgo 或解析失败的文件同样改变候选与互补实现，提取时读取成功的都带摘要并在重放时逐个核对。
    旧图没有包文件集记录时无法完成这项核对，配置了基线标签就必须重新提取；包内有文件缺摘要时返回 False，
    调用方保持未核实状态，不得当作已核对。
    """
    if cpg.get("schema_version") == 1:
        check_host_bindings(cpg.get("functions", ()), cpg.get("go_hosts") or (),
                            cpg.get("package_function_value_uses"))
    # 先核对候选文件集的名字：新增或删除的文件在这里报出；内容摘要随后再比，报错文案与旧版一致。
    packages = cpg.get("go_host_packages")
    if packages is None:
        if build_context(cpg)["baseline_tag"]:
            raise ValueError("this CPG has no Go package file set (older extractor); extract the CPG again, "
                             "or replay without --project-root to display only its recorded evidence")
    else:
        for package in packages:
            verify_package_files(project, package)
    proof_hosts = _proof_hosts(cpg)
    # 单函数输出也保留整图绑定，避免丢失宿主后静默跳过独立复算。
    scope = {"package": False}
    keys = {"sdk_selection", "host_selection"}.intersection(cpg)
    if proof_hosts or keys:
        key = _selection_key(proof_hosts)
        scope = cpg.get(key)
        if (not proof_hosts or keys != {key} or not isinstance(scope, dict)
                or type(scope.get("package")) is not bool or scope.get("bindings") != _bindings(proof_hosts)):
            raise ValueError("missing or inconsistent SDK or CALL bindings; extract the CPG again")
    _verify_layout_modules(project, cpg, files_checked=True, proof_hosts=proof_hosts)
    verify_headers(project, cpg)
    for field in ("source_sha256", "go_source_sha256"):
        names = cpg[field]
        if any(Path(name).is_absolute() or ".." in Path(name).parts for name in names):
            raise ValueError(f"invalid path in {field}; extract the CPG again")
        try:
            changed = digest_inputs({("source", name): project / name for name in names}) != names
        except OSError as error:
            raise ValueError(f"{field} changed; a recorded source cannot be read ({error}); extract the CPG again") from error
        if changed:
            raise ValueError(f"{field} changed; extract the CPG again")
    verified = packages is not None
    for package in packages or []:
        verified = _verify_package_digests(project, package) and verified
    if proof_hosts or "module_proof" in cpg:
        _verify_host_layouts(project, cpg, proof_hosts, scope, extractor, build_go, work_dir, scratch)
    return verified


def validate_result(graph, selected, checksums, expected=None):
    """核对 Go 提取器输出与选中文件集合、哈希摘要、诊断项及完整度状态的一致性；传入 `expected` 时另核对构建配置回显。"""
    if expected is not None:
        differences = build_differences(build_context(graph), expected)
        if differences:
            raise ValueError("extractor output build context differs from the request: " + "; ".join(differences))
    status = graph.get("status")
    if status not in {"complete", "partial"}:
        raise ValueError("extractor output is missing a valid complete/partial status")
    archs = {arch for arch, _ in selected}
    if set((graph.get("goarch") or "").split(",")) != archs:
        raise ValueError("extractor output architectures differ from the selection")

    files = set(items(graph, "files"))
    digests = graph.get("source_sha256")
    if not isinstance(digests, dict) or not set(digests) <= files or files != set(checksums):
        raise ValueError("extractor output files or digest keys differ from its explicit selection")
    if any(checksums[name] != digest for name, digest in digests.items()):
        raise ValueError("extractor source digest does not match the selected bytes")

    diagnostics = items(graph, "diagnostics")
    diagnostic_files = {entry.get("file") for entry in diagnostics if entry.get("file")}
    if not diagnostic_files <= set(checksums):
        raise ValueError("extractor diagnostic refers to a file outside its selection")
    if not (set(checksums) - set(digests)) <= diagnostic_files:
        raise ValueError("extractor omitted a selected input without a diagnostic")
    for entry in items(graph, "inactive_diagnostics"):
        if (entry.get("goarch"), entry.get("file")) not in selected or entry.get("file") not in digests:
            raise ValueError("inactive diagnostic does not refer to a hashed selected input")
    inactive = set(items(graph.get("go_host_facts", {}), "inactive_assembly"))
    unresolved_count = 0
    for function in items(graph, "functions"):
        filename = function.get("file")
        if (function.get("goarch"), filename) not in selected or filename not in digests:
            raise ValueError("extracted function could not be traced to a selected source and architecture")
        if function.get("id") not in inactive:
            unresolved_count += sum(unresolved(edge) for edge in items(function, "edges"))
    if status == "complete" and (set(digests) != set(checksums) or diagnostics or unresolved_count):
        raise ValueError("complete output must account for all inputs and have no extraction gaps")
    if status == "partial" and not (diagnostics or unresolved_count):
        raise ValueError("partial extractor output must include a diagnostic or an unresolved transfer")
    return unresolved_count


def check_destinations(directories):
    """检查拟发布产物目标位置，拒绝覆盖符号链接或非普通文件。"""
    for name, directory in ARTIFACTS.items():
        directory_fd = directories[directory]
        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(current.st_mode):
            raise ValueError(f"refusing to replace a symlink or non-file output: {name}")


def _validate_tag(tag):
    """校验可选 `--tag` 子目录名，禁止特殊字符与 `.`/`..` 目录穿越。"""
    if tag is None:
        return None
    text = str(tag)
    if text in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", text):
        raise ValueError(f"--tag contains invalid characters: {tag!r}")
    return text


def publish(work, data, tag=None):
    """在目录锁保护下通过 `O_EXCL|O_NOFOLLOW` 临时文件原子发布 cfg.json / cfg.md / cpg.json。"""
    reject_symlinks(work)
    work.mkdir(parents=True, exist_ok=True)
    with ExitStack() as resources:
        work_fd = os.open(work, OPEN_DIRECTORY)
        resources.callback(os.close, work_fd)
        directories = {}
        for directory in dict.fromkeys(ARTIFACTS.values()):
            try:
                os.mkdir(directory, dir_fd=work_fd)
            except FileExistsError:
                pass
            directory_fd = os.open(directory, OPEN_DIRECTORY, dir_fd=work_fd)
            resources.callback(os.close, directory_fd)
            if tag:
                try:
                    os.mkdir(tag, dir_fd=directory_fd)
                except FileExistsError:
                    pass
                tag_fd = os.open(tag, OPEN_DIRECTORY, dir_fd=directory_fd)
                resources.callback(os.close, tag_fd)
                directories[directory] = tag_fd
            else:
                directories[directory] = directory_fd

        # 统一以 CFG 目录锁串联整套图产物的原子落盘。
        fcntl.flock(directories[CFG_DIRECTORY], fcntl.LOCK_EX)
        check_destinations(directories)
        staged = {}
        try:
            for name, content in data.items():
                directory_fd = directories[ARTIFACTS[name]]
                temporary = f".{name}.{uuid4().hex}"
                descriptor = os.open(
                    temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=directory_fd,
                )
                staged[name] = (directory_fd, temporary)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(content)
            for name, (directory_fd, temporary) in staged.items():
                os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        finally:
            for directory_fd, temporary in staged.values():
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass


def checked_extractor(project, path):
    """分类和提取必须使用同一份已核验的项目外可执行文件。"""
    if ".." in path.parts:
        raise ValueError(f"parent traversal in extractor path: {path}")
    extractor = path.absolute()
    reject_symlinks(extractor)
    if extractor.is_relative_to(project) or not extractor.is_file() or not os.access(extractor, os.X_OK):
        raise ValueError("extractor must be an existing executable outside the project")
    return extractor


def project_go_version(project, launcher):
    """显式指定项目 Go 时按项目的实际 GOVERSION 解析构建条件。"""
    version = subprocess.run([launcher or "go", "env", "GOVERSION"], cwd=project,
                             check=True, capture_output=True, text=True, timeout=60).stdout.strip()
    if not version:
        raise ValueError("project Go returned an empty GOVERSION")
    return version


def run(args, *, graph_only=False, syntax_nodes=True):
    """执行一次完整的 CFG 提取、校验、Mermaid 渲染、CPG 构建与原子发布，返回摘要字典。"""
    project = absolute_directory(args.project_root, "--project-root", must_exist=True)
    work = absolute_directory(args.work_dir, "--work-dir", must_exist=False)
    tag = _validate_tag(getattr(args, "tag", None))
    if work.is_relative_to(project):
        raise ValueError("work directory must be outside the project")
    for directory in set(ARTIFACTS.values()):
        output = work / directory
        if output.is_relative_to(project) or project.is_relative_to(output):
            raise ValueError(f"graph artifact directory must be disjoint from the project: {output}")
    destinations = {
        name: (work / directory / tag / name if tag else work / directory / name)
        for name, directory in ARTIFACTS.items()
    }
    for path in destinations.values():
        reject_symlinks(path)

    package_dir = getattr(args, "package_dir", None)
    if package_dir is not None and (args.amd64 or args.arm64):
        raise ValueError("--package-dir cannot be combined with explicit --amd64 or --arm64 files")
    if package_dir is None and not args.amd64 and not args.arm64:
        return {"status": "not_applicable", "reason": "no_files_selected", "selected_files": 0}

    extractor = checked_extractor(project, args.extractor)
    goversion = args.go_version or project_go_version(project, args.project_go)
    if package_dir is not None:
        args, before = _package_selection(project, work, args, extractor, goversion)
    selected = selected_files(project, args)
    # 分类器在判定构建条件时记录实际读取的字节。提取器分别核对入选文件，发布前复查整包。
    checksums = ({name: before[name] for _, name in selected} if package_dir is not None
                 else digest_inputs(selected))
    command = [str(extractor), "-root", str(project), "-tags", args.tags,
               "-amd64-level", str(args.amd64_level)]
    # 成对采集两端的 Go 声明。额外的只读布局目录仍使用单架构路径。
    paired = (graph_only and getattr(args, "paired_go_hosts", False)) or (
        package_dir is not None and not getattr(args, "layout_dir", None))
    if paired:
        command.append("-paired-go-hosts")
    for directory in sorted(set(getattr(args, "layout_dir", None) or ())):
        if not args.amd64 or paired:
            raise ValueError("--layout-dir requires AMD64 input without paired host comparison")
        if directory.is_absolute() or ".." in directory.parts or "vendor" in directory.parts:
            raise ValueError(f"--layout-dir requires a directory in the current module: {directory}")
        reject_symlinks(project / directory)
        if not (project / directory).is_dir():
            raise ValueError(f"--layout-dir not found: {directory}")
        command.extend(("-layout-dir", directory.as_posix()))
    if getattr(args, "auto_header_layout", False) and any("src" in Path(name).parts[:-1] for _, name in selected):
        command.append("-auto-header-layout")
    if getattr(args, "baseline_tag", DEFAULT_BASELINE_TAG):
        command.extend(("-baseline-tag", getattr(args, "baseline_tag", DEFAULT_BASELINE_TAG)))
    command.extend(("-go-version", goversion))
    if args.cgo:
        command.append("-cgo")
    for option in ("module", "revision"):
        value = getattr(args, option)
        if value is not None:
            command.extend(("-" + option, value))
    for arch, name in sorted(selected):
        command.extend(("-" + arch, name))

    graph = _extract_graph(command, "amd64" if args.amd64 else "arm64")
    expected = requested_build(args)
    expected["go_version"] = _go_version(goversion)
    unresolved_count = validate_result(graph, selected, checksums, expected)
    # 显式选择可能遗漏同目录的同名定义。与源码重放复用同一构建条件，
    # 未证实目录完整时仍分析所选文件，但撤销跨包直连依据。
    if "module_proof" in graph:
        try:
            owners = {Path(name) for name in graph["module_proof"]["packages"]}
            _proof_inputs(project, graph, expected, owners, extractor, False)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            del graph["module_proof"]
            graph["go_host_facts"]["diagnostics"].append({
                "kind": "unverified-module", "message": str(error), "file": "go.mod"})
    _check_initial_calls(project, graph, selected, expected, extractor, package_dir is not None)
    if not graph_only:
        markdown = render(graph)
        cfg = {key: value for key, value in graph.items() if key != "go_host_facts"}
        cfg_bytes = json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
    # cpg.py 只转发生效汇编的宿主记录并在建图时取走 go_host_facts；包内 Go 文件集另行带出，供带源码重放核对。
    packages = (graph.get("go_host_facts") or {}).get("packages") or []
    cpg = build_cpg(graph, syntax_nodes=not graph_only or syntax_nodes)
    cpg["source_root"] = str(project)
    cpg["go_host_packages"] = packages
    proof_hosts = _proof_hosts(cpg)
    if proof_hosts:
        cpg[_selection_key(proof_hosts)] = {"bindings": _bindings(proof_hosts), "package": package_dir is not None}
    _verify_layout_modules(project, cpg, files_checked=paired, proof_hosts=proof_hosts)
    verify_headers(project, cpg)
    host_paths = {("go", name): project / name for name in cpg["go_source_sha256"]}
    if digest_inputs(host_paths) != cpg["go_source_sha256"]:
        raise ValueError("a Go host source changed during extraction")
    for package in cpg["go_host_packages"]:
        if paired:
            verify_package_files(project, package)
        digests = recorded_digests(package)
        if digest_inputs({("go", key): project / key for key in digests}) != digests:
            raise ValueError("a Go host source changed during extraction")
    if package_dir is not None:
        if before != _package_digests(project, package_dir):
            raise ValueError(f"assembly inputs of {package_dir} changed during package selection")
    elif digest_inputs(selected) != checksums:
        raise ValueError("a selected source changed during extraction; graph artifacts were not published")
    if graph_only:
        return cpg
    summary = {
        "status": graph["status"],
        "goarch": graph["goarch"],
        "selected_files": len(checksums),
        "hashed_files": len(graph["source_sha256"]),
        "functions": len(items(graph, "functions")),
        "diagnostics": len(items(graph, "diagnostics")),
        "unresolved_transfers": unresolved_count,
        "cpg_status": cpg["cpg_status"],
    }

    publish(work, {
        "cfg.json": cfg_bytes,
        "cfg.md": markdown.encode("utf-8"),
        "cpg.json": json.dumps(cpg, ensure_ascii=False).encode("utf-8"),
    }, tag=tag)
    return dict(summary, json=str(destinations["cfg.json"]), markdown=str(destinations["cfg.md"]),
                cpg=str(destinations["cpg.json"]))


def main():
    """命令行入口：解析提取器与汇编输入参数并打印结构化 JSON 结果。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extractor", type=Path, required=True, help="prepared standalone extractor executable")
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--module")
    parser.add_argument("--revision")
    parser.add_argument("--package-dir", type=Path,
                        help="Select active AMD64 sources and ARM64 peers in this project-relative package")
    parser.add_argument("--amd64", type=Path, action="append", default=[])
    parser.add_argument("--arm64", type=Path, action="append", default=[])
    parser.add_argument("--layout-dir", type=Path, action="append", default=[],
                        help="Project-relative Go directory for AMD64 frames and selected architectures’ go_asm.h offsets "
                             "(repeatable, does not select other assembly)")
    parser.add_argument("--go-version", help="effective project Go version (default: project go env GOVERSION)")
    parser.add_argument("--project-go", default="go", help="project Go executable for version lookup")
    parser.add_argument("--tags", default="", help="effective project build tags, comma separated")
    parser.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="effective GOAMD64 level")
    parser.add_argument("--cgo", action="store_true", help="enable the project cgo build tag")
    parser.add_argument("--baseline-tag", default=DEFAULT_BASELINE_TAG,
                        help="negative build tag selecting the pure-Go baseline build; used to locate the Go "
                             "implementation of each assembly entry and of its callers (pass '' to disable)")
    parser.add_argument("--tag", help="Optional target slug to publish under cpg/<tag>/ and asm_graph/<tag>/ without contending on cpg.lock")
    args = parser.parse_args()
    try:
        result = run(args)
        print(json.dumps(result, ensure_ascii=False))
    except (AttributeError, KeyError, OSError, TypeError, ValueError,
            subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
