#!/usr/bin/env python3
"""Record the static Plan 9 handoff and validate migration task batches."""

import argparse
import hashlib
import json
from collections import defaultdict
from contextlib import contextmanager
import fcntl
from graphlib import CycleError, TopologicalSorter
import os
from pathlib import Path, PurePosixPath
import re
import tempfile

from plan9_indexed_reads import indexed_read_regions
from plan9_region_scope import (
    direct_symbol_index, function_scope, incomplete_namespaces, resolve_symbol, strongly_connected_components,
)
from plan9_loop_scopes import loop_candidates
from plan9_text_scope import ARCH_TAGS, build_proof, private_text_proof
from plan9_templates import hardware_features
from plan9_scan import load_routes, source_kind, validate_scan as validate_routed_scan
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json


ARCHITECTURES = {"amd64", "arm64"}
DEPENDENCIES = {"stable", "requires", "together", "unknown"}
CALL_EDGES = {"call", "tail_call"}
TEXT_EDGES = CALL_EDGES | {"jump", "taken", "dispatch", "callback"}
TASK_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
PLAN_PATH = Path("asm_graph/task-plan.json")
ACTIVE_PLAN_PATH = Path("asm_graph/task-plan-active.json")
PLAN_LOCK_PATH = Path("asm_graph/task-plan.lock")


def require_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError(f"Expected nonempty {label}")
    return value


def entries(value, label):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise WorkspaceError(f"Expected an array of {label} objects")
    return value


def index(value, label, key="id"):
    items = entries(value, label)
    result = {}
    for item in items:
        identifier = require_text(item.get(key), f"{label} {key}")
        if identifier in result:
            raise WorkspaceError(f"Duplicate {label} {key}: {identifier}")
        result[identifier] = item
    return result


def strings(value, label):
    if not isinstance(value, list):
        raise WorkspaceError(f"Expected an array of {label}")
    for text in value:
        require_text(text, label)
    if len(set(value)) != len(value):
        raise WorkspaceError(f"Duplicate {label}")
    return value


def relative_file(value):
    path = PurePosixPath(require_text(value, "relative file path"))
    if path.is_absolute() or str(path) != value or path == PurePosixPath(".") or ".." in path.parts:
        raise WorkspaceError(f"Expected a normalized project-relative file path: {value}")
    return value


def within(root, value):
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise WorkspaceError(f"Path is outside {root}: {value}")
    return path


def build_context(value, *, locked=False):
    if not isinstance(value, dict):
        raise WorkspaceError("Expected a build context object")
    require_text(value.get("goos"), "GOOS")
    arches = strings(value.get("goarches"), "GOARCH")
    if not arches or set(arches) - ARCHITECTURES:
        raise WorkspaceError("Build context needs supported GOARCH values")
    strings(value.get("tags"), "build tag")
    if "features" in value:
        value = {**value, "features": hardware_features(strings(value["features"], "confirmed target feature"))}
    if "unknown_features" in value:
        unknown = hardware_features(strings(value["unknown_features"], "unresolved target feature"))
        if set(unknown).intersection(value.get("features", [])):
            raise WorkspaceError("A target feature cannot be both confirmed and unresolved")
        value = {**value, "unknown_features": unknown}
    profiles = value.get("arm64_builds", {})
    if not isinstance(profiles, dict):
        raise WorkspaceError("Index arm64_builds by verification check ID")
    for name, profile in profiles.items():
        if (not TASK_ID.fullmatch(name) or not isinstance(profile, dict) or "args" not in profile
                or set(profile) - {"args", "cwd", "env"} or not isinstance(profile["args"], list)
                or not profile["args"] or any(not isinstance(arg, str) or not arg for arg in profile["args"])):
            raise WorkspaceError("Each ARM64 build needs its check ID and Go build args")
        if profile.get("cwd", ".") != ".":
            relative_file(profile["cwd"])
    for settings in [value.get("env", {}), *(profile.get("env", {}) for profile in profiles.values())]:
        if (not isinstance(settings, dict) or set(settings) - {"CGO_ENABLED", "GOARM64", "GOEXPERIMENT", "GOFLAGS"}
                or any(not isinstance(setting, str) or "\0" in setting for setting in settings.values())):
            raise WorkspaceError("Use string CGO_ENABLED, GOARM64, GOEXPERIMENT or GOFLAGS settings in build_context.env")
    require_text(value.get("evidence"), "build context evidence or static limitation")
    if locked and not Path(require_text(value.get("go"), "locked Go path")).is_absolute():
        raise WorkspaceError("Use the absolute path to the locked project Go")
    return value


def source_record(project, item, digests, *, expected=None):
    file = relative_file(item.get("file"))
    symbol = require_text(item.get("symbol"), "source symbol")
    arch = item.get("goarch")
    if arch not in ARCHITECTURES or PurePosixPath(file).suffix != ".s":
        raise WorkspaceError(f"Expected a selected ordinary Plan 9 .s file and architecture: {file}")
    if file not in digests:
        digests[file] = sha256_file(within(project, file))
    digest = digests[file]
    if expected is not None and digest != expected:
        raise WorkspaceError(f"CFG source digest is stale: {file}")
    return {"id": item["id"], "file": file, "symbol": symbol, "goarch": arch, "source_sha256": digest}


def cfg_hints(project, cfg, scopes=None):
    if cfg.get("status") not in {"complete", "partial"}:
        raise WorkspaceError("Expected a complete or partial Stage 2 CFG")
    all_functions = index(cfg.get("functions") or [], "CFG function")
    diagnostics = defaultdict(list)
    for item in entries(cfg.get("diagnostics") or [], "CFG diagnostic"):
        diagnostics[item.get("file")].append(item)
    symbols = direct_symbol_index(all_functions)
    incomplete = incomplete_namespaces(diagnostics)
    expected = cfg.get("source_sha256", {})
    functions, calls, digests = [], [], {}
    local = {key for key, item in all_functions.items() if not PurePosixPath(item["file"]).is_absolute()}
    for key, item in all_functions.items():
        if key not in local:
            continue
        if item["file"] not in expected:
            raise WorkspaceError(f"CFG has no source digest for {item['file']}")
        record = source_record(project, {**item, "symbol": item["name"]}, digests, expected=expected[item["file"]])
        scope = function_scope(item, diagnostics[item["file"]])
        if scopes is not None:
            scopes[key] = scope
        record["blocks"] = len(scope["blocks"])
        record["instructions"] = sum(len(block["instructions"]) for block in scope["blocks"])
        for field in ("loop_hints", "cycle_components"):
            if scope[field]:
                record[field] = scope[field]
        functions.append(record)
        for edge in scope["edges"]:
            if edge.get("target_kind") == "symbol":
                resolution = resolve_symbol(item, edge, symbols, incomplete)
            elif edge.get("unresolved_reason"):
                resolution = {"unresolved_reason": edge["unresolved_reason"]}
            else:
                continue
            target = resolution.get("to_function")
            reason = resolution.get("unresolved_reason")
            if target and target not in local:
                reason = "target-outside-main-project"
            index_number = len(calls) + 1
            calls.append({"id": f"cfg-{index_number}", "from": key, "to": target if target in local else None,
                          "kind": "unknown", "edge_kind": edge["kind"], "target": edge.get("target"),
                          "line": edge.get("line"), "reason": reason,
                          "evidence": f"{item['file']}:{edge.get('line', item['line'])} {edge['kind']}"})
    return functions, calls


def validate_dependency(item, functions):
    if item.get("from") not in functions or item.get("kind") not in DEPENDENCIES:
        raise WorkspaceError(f"Invalid dependency source or kind: {item['id']}")
    if item.get("to") not in functions and not (item.get("to") is None and item["kind"] in {"stable", "unknown"}):
        raise WorkspaceError(f"Unknown dependency target: {item['id']}")
    require_text(item.get("evidence"), f"dependency evidence for {item['id']}")


def call_metadata(functions, dependencies):
    """Report recursive contracts independently of task prerequisites."""
    outgoing = defaultdict(list)
    unresolved = []
    for key, edge in sorted(dependencies.items()):
        if edge.get("edge_kind") not in CALL_EDGES:
            continue
        caller, callee = edge["from"], edge["to"]
        if callee is None or functions[caller]["goarch"] != functions[callee]["goarch"]:
            if edge["kind"] == "unknown":
                unresolved.append(key)
            continue
        outgoing[caller].append((callee, key))
    groups = []
    arcs = ((caller, callee) for caller, calls in outgoing.items() for callee, _ in calls)
    for component in strongly_connected_components(sorted(functions), arcs):
        members = set(component)
        internal = sorted(key for caller in component for callee, key in outgoing[caller] if callee in members)
        if internal:
            groups.append({"functions": component, "dependencies": internal})
    return {"recursion_groups": groups, "unresolved_calls": unresolved}


def text_exclusions(rows, functions, dependencies, context, read_source, *, freeze=False, private=None):
    """Only negative evidence can remove a TEXT from the conservative migration inventory."""
    result, sources = {}, {}
    for name, item in index(rows, "unreachable TEXT", "function").items():
        if name not in functions or item.get("kind") not in {"build_constraint", "closed_dispatch", "package_private"}:
            raise WorkspaceError(f"Unknown function or reachability proof for {name}")
        reason = require_text(item.get("reason"), f"unreachable TEXT proof for {name}")
        locations = entries(item.get("sources"), "reachability proof source")
        if not locations:
            raise WorkspaceError(f"Identify the source lines proving {name} unreachable")
        proof = []
        for location in locations:
            file = relative_file(location.get("file"))
            if file not in sources:
                data = read_source(file).replace(b"\r\n", b"\n")
                lines = data.decode("utf-8")
                sources[file] = (hashlib.sha256(data).hexdigest(), len(lines.splitlines()), lines)
            digest, count, _ = sources[file]
            line = location.get("line")
            if type(line) is not int or not 1 <= line <= count:
                raise WorkspaceError(f"Unreachable TEXT proof has an invalid source line: {file}")
            if location.get("sha256", digest if freeze else None) != digest:
                raise WorkspaceError(f"Stale reachability proof for {name}: {file}")
            proof.append({"file": file, "line": line, "sha256": digest})
        target = functions[name]
        cited = {row["line"] for row in proof if row["file"] == target["file"]}
        if item["kind"] == "package_private":
            verified = (private or {}).get(name, {})
            lines = [{k: row[k] for k in ("file", "line")} for row in proof]
            if verified.get("sources") != lines or verified.get("reason") != reason:
                raise WorkspaceError(f"Rebuild the full module and test closure to exclude {name}")
            supported = cited
        elif cited:
            source = sources[target["file"]][2]
            supported = (build_proof(source, target, context) if item["kind"] == "build_constraint"
                         else private_text_proof(source, target))
        if not cited or not cited.intersection(supported):
            raise WorkspaceError(f"Source does not prove {item['kind']} for {name}; keep this TEXT scheduled")
        if functions[name].get("sve_regions"):
            raise WorkspaceError(f"Keep the function with detected SVE regions scheduled: {name}")
        result[name] = {"function": name, "reason": reason, "kind": item["kind"], "sources": proof}
    # Only source-executable edges constrain reachability. A shared state/layout
    # scheduling dependency alone does not call a function.
    for edge in dependencies:
        if (edge.get("from") not in result and edge.get("to") in result
                and edge.get("edge_kind") in TEXT_EDGES):
            raise WorkspaceError(f"Reachable TEXT edge {edge['id']} contradicts exclusion of {edge['to']}")
    return result


def declared_source_region(item, function_id, instruction_lines):
    if item.get("function_id") != function_id:
        raise WorkspaceError("SVE discovery must identify its source function")
    region = require_text(item.get("region_id"), "SVE region ID")
    evidence = require_text(item.get("evidence"), "source evidence for the SVE direction")
    lines = item.get("source_lines")
    if (not isinstance(lines, list) or not lines or any(type(line) is not int for line in lines)
            or not set(lines) <= instruction_lines):
        raise WorkspaceError(f"SVE region {region} needs instruction lines from its source function")
    return {"function_id": function_id, "region_id": region, "source_lines": sorted(set(lines)), "evidence": evidence}


def source_sve_regions(items, function, source_text):
    from plan9_resources import source_instructions

    lines = set(source_instructions(source_text, function["symbol"]))
    return [declared_source_region(item, function["id"], lines)
            for item in index(items, "SVE source region", "region_id").values()]


def host_contracts(items, read_source, *, freeze):
    result = []
    for loop_id, row in index(items, "reviewed loop", "loop_id").items():
        contract = {"loop_id": loop_id, "evidence": require_text(row.get("evidence"), "loop contract evidence")}
        for field in ("caller", "continuation"):
            location = row.get(field)
            if not isinstance(location, dict):
                raise WorkspaceError(f"Identify the Go {field} of {loop_id}")
            file, line = relative_file(location.get("file")), location.get("line")
            if not file.endswith(".go") or type(line) is not int:
                raise WorkspaceError(f"Identify the Go {field} source line of {loop_id}")
            data = read_source(file).replace(b"\r\n", b"\n")
            lines = data.decode().splitlines()
            if not 1 <= line <= len(lines) or not lines[line - 1].strip():
                raise WorkspaceError(f"Missing {field} source at {file}:{line}")
            signed = {"file": file, "line": line, "source": lines[line - 1].strip(),
                      "sha256": hashlib.sha256(data).hexdigest()}
            if (not freeze and location != signed) or (freeze and any(
                    key in location and location[key] != value for key, value in signed.items())):
                raise WorkspaceError(f"Stale {field} source at {file}:{line}")
            contract[field] = signed
        contract["effects"] = entries(row.get("effects"), "loop source effect")
        if not contract["effects"]:
            raise WorkspaceError(f"Identify the additional observable work of loop {loop_id}")
        children = index(row.get("children", []), "reviewed local candidate", "region_id")
        for child in children.values():
            lines = child.get("source_lines")
            if not isinstance(lines, list) or not lines or any(type(line) is not int for line in lines):
                raise WorkspaceError("Locate a reviewed local candidate by CFG source lines")
        contract["children"] = list(children.values())
        result.append(contract)
    return result


def measured_context(root, context, reference):
    """Resolve the evidence at its origin; a caller may not downgrade or invent ISA support."""
    from plan9_runtime import run_context

    reference, record = run_context(root, reference)
    measured = record["target"]
    bound = dict(context)
    for field in ("features", "unknown_features", "unsupported_features"):
        observed = hardware_features(measured[field])
        if field in context and hardware_features(context[field]) != observed:
            raise WorkspaceError(f"Build context {field} conflicts with the measured target runtime")
        bound[field] = observed
    return reference, bound


def check_cfg_coverage(root, cfg, functions, excluded, context, route_ref, read_source, *, original=None):
    """Account for source declarations as well as the rows left in an optional CFG view."""
    from plan9_corpus_inputs import remove_comments
    from plan9_resources import TEXT
    from plan9_workspace import matches_cfg_source

    required = set(functions) - set(excluded)
    graphs = {row["id"]: row for row in (cfg or {}).get("functions", [])}
    missing = {key for key in required if key not in graphs or not any(
        block["id"] == graphs[key].get("entry") and block.get("instructions") for block in graphs[key].get("blocks", []))}
    # The official extractor writes this file before semantic analysis. A
    # derived view may remove proven unreachable TEXTs but must retain exact
    # extracted bodies for every other selected local function.
    routes = load_routes(root, route_ref)[0] if route_ref else None
    original_path = within(root, "asm_graph/cfg.json")
    if original is None:
        original = read_json(original_path) if original_path.is_file() else cfg
    full = original or {}
    if full:
        for row in full.get("functions", []):
            name = row["file"]
            if PurePosixPath(name).is_absolute() or (routes is not None and source_kind(name, routes) != "plan9"):
                continue
            if row["id"] not in excluded and (row["id"] not in required or graphs.get(row["id"]) != row):
                missing.add(row["id"])
    local_digests = {name: value for name, value in full.get("source_sha256", {}).items()
                     if not PurePosixPath(name).is_absolute()}
    files = set(local_digests) | {f["file"] for f in functions.values()}
    if routes is not None:
        files.update(name for name, row in routes.items() if row["route"] == "plan9")
        files = {name for name in files if source_kind(name, routes) == "plan9"}
    covered = set(graphs) & required
    accounted = covered | set(excluded)
    file_arches = defaultdict(set)
    for key in accounted:
        file_arches[functions[key]["file"]].add(functions[key]["goarch"])
    for name in sorted(files):
        data = read_source(name)
        if name in local_digests and not matches_cfg_source(data, local_digests[name]):
            raise WorkspaceError(f"Restore the extractor output for the pinned source file: {name}")
        source = data.decode("utf-8")
        suffix = PurePosixPath(name).stem.removesuffix("_test").split("_")[-1]
        arches = ({suffix} & set(context["goarches"]) if suffix in ARCH_TAGS else
                  file_arches[name] or set(context["goarches"]))
        # Join continued preprocessor directives first: an unexpanded TEXT in
        # a macro definition is not a physical function declaration.
        declarations = re.sub(r"\\\r?\n", " ", remove_comments(source))
        names = {match[1] + "(SB)" for match in TEXT.finditer(declarations)}
        for arch in arches:
            if build_proof(source, {"file": name, "goarch": arch}, context):
                continue
            for symbol in names:
                identity = f"{arch}:{name}:{symbol}"
                if identity not in accounted:
                    missing.add(identity)
    if missing:
        raise WorkspaceError("Restore the extracted CFG for every reachable ordinary Plan 9 TEXT. "
                             "Use the original CFG and verified unreachable_texts; manual names or filtered views "
                             "cannot replace executable blocks. Missing or changed: " + ", ".join(sorted(missing)))


def create_handoff(work_dir, project_root, cfg_path, hints_path, output, *, require_runtime=False):
    root = Path(work_dir).resolve(strict=True)
    project = Path(project_root).resolve(strict=True)
    if project.is_relative_to(root) or root.is_relative_to(project):
        raise WorkspaceError("Stage 2 requires disjoint work and original project directories")
    hints = read_json(within(root, hints_path))
    context = build_context(hints.get("build_context"))
    runtime = hints.get("runtime_context")
    cfg_ref, cfg_status, cfg_diagnostics = None, "unavailable", []
    scopes = {}
    if cfg_path:
        path = within(root, cfg_path)
        checksum = sha256_file(path)
        cfg = read_json(path)
        functions, dependencies = cfg_hints(project, cfg, scopes)
        if sha256_file(path) != checksum:
            raise WorkspaceError("CFG changed while preparing the handoff")
        cfg_ref = {"path": path.relative_to(root).as_posix(), "sha256": checksum}
        cfg_status = cfg["status"]
        cfg_diagnostics = cfg.get("diagnostics") or []
    else:
        require_text(hints.get("cfg_gap"), "reason the CFG is unavailable")
        functions, dependencies = [], []
    digests = {item["file"]: item["source_sha256"] for item in functions}
    for item in entries(hints.get("manual_functions", []), "manual function"):
        require_text(item.get("evidence"), "manual function source evidence")
        functions.append({**source_record(project, item, digests), "evidence": item["evidence"]})
    known = index(functions, "handoff function")
    if runtime is not None or functions and (require_runtime or (root / "reports/plan9-runtime.json").exists()):
        runtime, context = measured_context(root, context, runtime)
    discoveries = defaultdict(list)
    for item in entries(hints.get("sve_regions", []), "detected SVE region"):
        name = require_text(item.get("function_id"), "SVE source function")
        if name not in known:
            raise WorkspaceError(f"Unknown SVE source function: {name}")
        discoveries[name].append(item)
    for name, items in discoveries.items():
        function = known[name]
        source = within(project, function["file"]).read_text(encoding="utf-8")
        function["sve_regions"] = source_sve_regions(items, function, source)
    nominations = defaultdict(list)
    for row in entries(hints.get("loop_contracts", []), "reviewed loop contract"):
        name = require_text(row.get("function_id"), "reviewed loop source function")
        if name not in scopes:
            raise WorkspaceError(f"Bind the nominated loop to a source CFG function: {name}")
        nominations[name].append(row)
    proposed = entries(hints.get("unreachable_texts", []), "unreachable TEXT")
    exclusions = [row for row in proposed if row.get("kind") != "package_private"]
    excluded_text = {row["function"] for row in exclusions}
    private, private_error = {}, None
    private_receipt = hints.get("package_private_proof")
    if private_receipt:
        from plan9_private_text import consume as consume_private
        available = [f for f in functions if f["id"] not in excluded_text and not nominations.get(f["id"])]
        try:
            private = consume_private(root, project, available, context, private_receipt)
        except (KeyError, TypeError, OSError, ValueError) as error:
            private_error = str(error)
        exclusions.extend(private.values())
        excluded_text.update(private)
    unverified = {row["function"] for row in proposed if row.get("kind") == "package_private"} - private.keys()
    if unverified and not private_error:
        private_error = "Retain private TEXTs without matching archived scope evidence: " + ", ".join(sorted(unverified))
    for name, scope in scopes.items():
        if name in private:
            continue  # Its source-only counterfactual was independently verified before nomination.
        source = known[name]
        if name not in excluded_text:
            directions = indexed_read_regions(scope, source.get("sve_regions", []))
            if directions:
                source["sve_regions"] = directions
        if nominations[name]:
            source["loop_contracts"] = host_contracts(
                nominations[name], lambda file: within(project, file).read_bytes(), freeze=True)
        candidates = loop_candidates(cfg, scope, source.get("sve_regions", []), source.get("loop_contracts", []))
        if candidates:
            known[name]["loop_candidates"] = candidates
    source_routes = hints.get("source_routes")
    if source_routes is not None:
        routes, _ = load_routes(root, source_routes)
        for function in functions:
            if source_kind(function["file"], routes) != "plan9":
                raise WorkspaceError(f"Stage 2 CFG function is not classified as ordinary Plan 9: {function['file']}")
    if {function["goarch"] for function in functions} - set(context["goarches"]):
        raise WorkspaceError("Stage 2 build context omits a selected source architecture")
    if len({(f["file"], f["goarch"], f["symbol"]) for f in functions}) != len(functions):
        raise WorkspaceError("Duplicate source function in the Stage 2 handoff")
    dependencies.extend(entries(hints.get("dependencies", []), "Go or shared-contract dependency"))
    dependency_index = index(dependencies, "handoff dependency")
    for item in dependency_index.values():
        validate_dependency(item, known)
    groups = index(hints.get("groups", []), "suggested group")
    for item in groups.values():
        members = strings(item.get("functions"), "suggested group member")
        if not members or set(members) - known.keys():
            raise WorkspaceError(f"Unknown or empty suggested group: {item['id']}")
        require_text(item.get("reason"), "reason for suggested grouping")
    result = {"schema_version": 1, "loop_candidate_version": 1, "indexed_read_version": 1, "cfg": cfg_ref, "cfg_status": cfg_status,
              "cfg_diagnostics": cfg_diagnostics,
              "cfg_gap": hints.get("cfg_gap"), "build_context": context, "functions": functions,
              "groups": list(groups.values()), "dependencies": dependencies,
              **call_metadata(known, dependency_index)}
    if private:
        result["package_private_proof"] = private_receipt
    if private_error:
        result["package_private_review"] = {"status": "retained", "reason": private_error}
    unreachable = text_exclusions(exclusions, known, dependencies, context,
                                  lambda file: within(project, file).read_bytes(), freeze=True, private=private)
    result["unreachable_texts"] = list(unreachable.values())
    if runtime is not None:
        if cfg_path and cfg_status == "complete":
            # A curated view and its complete extractor inventory must survive
            # as a pair. Rerunning extraction later must not change an old plan.
            original_path = within(root, "asm_graph/cfg.json")
            original = cfg
            if original_path.is_file() and original_path != within(root, cfg_path):
                raw = original_path.read_bytes()
                original = json.loads(raw)
                digest = hashlib.sha256(raw).hexdigest()
                if digest != cfg_ref["sha256"]:
                    snapshot = within(root, f"asm_graph/cfg-extractions/{digest}.json")
                    snapshot.parent.mkdir(parents=True, exist_ok=True)
                    if not snapshot.is_file():
                        with tempfile.NamedTemporaryFile(dir=snapshot.parent, delete=False) as tmp:
                            tmp.write(raw)
                        os.replace(tmp.name, snapshot)
                    if sha256_file(snapshot) != digest:
                        raise WorkspaceError("The archived complete CFG digest changed")
                    result["cfg_extraction"] = {"path": snapshot.relative_to(root).as_posix(), "sha256": digest}
            check_cfg_coverage(root, cfg, known, unreachable, context, source_routes,
                               lambda file: within(project, file).read_bytes(), original=original)
            result["cfg_coverage_version"] = 1
        from plan9_init_edges import analyze
        effects, _ = analyze(project, functions, context)
        result["initialization_evidence"] = {"version": 1, "functions": effects}
        result["runtime_context"] = runtime
    if source_routes is not None:
        result["source_routes"] = source_routes
    path = within(root, output)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, result)
    return {"status": "recorded", "handoff": {"path": path.relative_to(root).as_posix(), "sha256": sha256_file(path)}}


def load_functions(workspace, handoff, base):
    cfg_ref = handoff.get("cfg")
    if cfg_ref:
        check_artifact(workspace, cfg_ref)
    functions = index(handoff.get("functions"), "handoff function")
    region_files = {item["file"] for item in functions.values() if entries(item.get("sve_regions", []), "SVE region")}
    checked, files = {}, {}
    for key, item in functions.items():
        file = relative_file(item["file"])
        if file not in files:
            source = workspace.git_bytes("cat-file", "blob", f"{base}:{file}")
            # Git may store LF while the Stage 2 worktree used CRLF.
            normalized = source.replace(b"\r\n", b"\n")
            baseline = hashlib.sha256(source).hexdigest()
            variants = {hashlib.sha256(data).hexdigest() for data in (normalized, normalized.replace(b"\n", b"\r\n"))}
            files[file] = (baseline, variants | {baseline}, source.decode("utf-8") if file in region_files else None)
        baseline_digest, variants, source = files[file]
        if item.get("source_sha256") not in variants:
            raise WorkspaceError(f"Stage 2 source digest does not match the migration base: {file}")
        checked[key] = {**item, "base_sha256": baseline_digest}
        if item.get("sve_regions"):
            checked[key]["sve_regions"] = source_sve_regions(item["sve_regions"], item, source)
        if item.get("loop_contracts"):
            host_contracts(item["loop_contracts"], lambda name: workspace.git_bytes("cat-file", "blob", f"{base}:{name}"),
                           freeze=False)
    return checked


def check_artifact(workspace, reference):
    path = verify_ref(workspace, reference)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep task evidence outside the candidate repository")
    return path


def performance_target_features(scope, context):
    host = (scope or {}).get("host")
    if (not isinstance(host, dict) or str(host.get("machine")).lower() not in ("aarch64", "arm64")
            or "arm64" not in context["goarches"] or str(host.get("system", context["goos"])).lower() != context["goos"]
            or "isa" not in host):
        return None
    return hardware_features(strings(host["isa"], "target host ISA feature"))


def planned_features(workspace, plan):
    """Resolve the target ISA even for archived plans that omitted the Stage 2 field."""
    if "runtime_context" in plan:
        _, bound = measured_context(workspace.root, plan["build_context"], plan["runtime_context"])
        return bound["features"]
    selected = plan["build_context"].get("features")
    if plan.get("sve_execution_version") and selected is not None:
        return hardware_features(selected)
    handoff = read_json(check_artifact(workspace, plan["handoff"]))
    confirmed = handoff["build_context"].get("features")
    if selected is None and confirmed is None:
        scope = read_json(check_artifact(workspace, plan["performance_scope"])) if plan.get("performance_scope") else None
        return performance_target_features(scope, plan["build_context"])
    return hardware_features([*(confirmed or []), *(selected or [])])


def validate_legacy_scan(workspace, scan, base):
    if scan.get("base_commit") != base or type(scan.get("exit_code")) is not int or scan["exit_code"] != 0:
        raise WorkspaceError("Stage 4 needs a successful DevKit scan for this migration base")
    for field in ("log", "report"):
        if not check_artifact(workspace, scan[field]).stat().st_size:
            raise WorkspaceError(f"DevKit scan {field} is empty")
    if scan["log"]["path"] == scan["report"]["path"]:
        raise WorkspaceError("DevKit log and report must be distinct artifacts")


def task_batches(prerequisites, serial):
    schedule = TopologicalSorter(prerequisites)
    try:
        schedule.prepare()
    except CycleError as exc:
        arcs = ((task, prerequisite) for task, before in prerequisites.items() for prerequisite in before)
        components = strongly_connected_components(sorted(prerequisites), arcs)
        groups = [component for component in components
                  if len(component) > 1 or component[0] in prerequisites[component[0]]]
        detail = ", ".join("[" + ", ".join(group) + "]" for group in groups)
        raise WorkspaceError(f"Dependency cycle between tasks ({detail}). Group each component into one task and replan") from exc
    batches, ready = [], set()
    while schedule.is_active():
        ready.update(schedule.get_ready())
        batch = sorted(ready - serial) or [min(ready)]
        batches.append(batch)
        ready.difference_update(batch)
        schedule.done(*batch)
    return batches


def business_entry_reviews(workspace, tasks, functions, scope, managed, base, *, trial_context=None, new_trials=False):
    """Bind each planned Go entry to the source functions that can serve it."""
    targets, missing, checked_sources = {}, [], set()
    names = {row[key] for row in (scope or {}).get("workloads", []) for key in ("entry", "default_entry") if key in row}
    for task in tasks.values():
        members = set(task["functions"])
        covered = set()
        trial_names = {trial.get("entry") for trial in task.get("entry_trials", [])}
        for row in entries(task.get("business_entries", []), "business entry"):
            if set(row) - {"source_file"} != {"entry", "file", "symbol", "functions"}:
                raise WorkspaceError("Identify each business entry by entry, production Go file, symbol and functions")
            name = require_text(row["entry"], "business entry")
            file = relative_file(row["file"])
            symbol = require_text(row["symbol"], "business Go symbol")
            linked = set(strings(row["functions"], "source function served by the business entry"))
            alias_source = relative_file(row["source_file"]) if "source_file" in row else None
            public_method = ".".join(name.split(".")[-2:])
            alias_binding = (alias_source and "." in symbol and "." in public_method
                             and public_method.split(".")[-1] == symbol.split(".")[-1]
                             and (PurePosixPath(alias_source).parent != PurePosixPath(file).parent or public_method != symbol))
            if (not file.endswith(".go") or file.endswith("_test.go") or not linked or linked - members
                    or not all(part.isidentifier() for part in symbol.split("."))
                    or name != symbol and not name.endswith("." + symbol) and not alias_binding):
                raise WorkspaceError(f"Bind {name} to its production Go symbol and functions owned by {task['id']}")
            if targets.setdefault(name, (file, symbol)) != (file, symbol):
                raise WorkspaceError(f"Use a unique package-qualified identity for business entry {name}")
            explicit_public = alias_source is not None or names and name not in names
            if explicit_public or new_trials and name in trial_names:
                from plan9_entry_location import verify_location
                original = alias_source or file
                if (not original.endswith(".go") or original.endswith("_test.go")
                        or PurePosixPath(original).parent != PurePosixPath(file).parent and not alias_binding
                        or explicit_public and not symbol.split(".")[-1][0].isupper()):
                    raise WorkspaceError(f"Identify {name} through a frozen workload or its original public Go declaration")
                identity = (original, file, public_method, symbol)
                if identity not in checked_sources:
                    verify_location(workspace, base, row, original, public_method if alias_binding else None, trial_context)
                    checked_sources.add(identity)
            covered.update(linked)
        if "business_entries" in task and (covered != members or
                len({row["entry"] for row in task["business_entries"]}) != len(task["business_entries"])):
            raise WorkspaceError(f"Bind every source function of {task['id']} and list each entry once per task")
        if members and not covered:
            missing.append(task)
        reviews = task.get("function_semantics", {})
        if not isinstance(reviews, dict) or reviews.keys() - members:
            raise WorkspaceError("Bind each pre-generation semantic review to its owning task and function")
        if reviews:
            from plan9_resources import read_semantics
            for member, reference in reviews.items():
                check_artifact(workspace, reference)
                source = functions[member]
                read_semantics(workspace, reference, {**source, "live_sha256": source["base_sha256"]})
    if not managed or not missing:
        return []
    # Old input with a single workload can still generate from its frozen entry.
    # Until its exact Go location is supplied, it cannot complete Stage 4.
    if len(names) != 1 or len(missing) != 1 or targets:
        raise WorkspaceError("Plan the ordinary Plan 9 functions under tasks[].business_entries before generation")
    return [{"task_id": missing[0]["id"], "functions": missing[0]["functions"], "entry": next(iter(names)),
             "next_action": "bind_business_entry_file_and_symbol"}]


def build_plan(workspace, spec, *, allow_legacy=True, check_current_scan=False):
    schema = spec.get("schema_version")
    if schema != 2 and (schema != 1 or not allow_legacy):
        raise WorkspaceError("New task plans need schema_version=2 and routed DevKit evidence")
    if "full_assembly" in spec and (schema != 2 or type(spec["full_assembly"]) is not bool):
        raise WorkspaceError("full_assembly must be a boolean in a schema-version 2 task plan")
    if "first_entry_version" in spec and (type(spec["first_entry_version"]) is not int
                                          or spec["first_entry_version"] != 1):
        raise WorkspaceError("Expected first-entry version 1")
    if "loop_candidate_version" in spec and (schema != 2 or type(spec["loop_candidate_version"]) is not int
                                             or spec["loop_candidate_version"] != 1):
        raise WorkspaceError("Expected loop candidate version 1 for a routed task plan")
    if "regional_review_version" in spec and (schema != 2 or type(spec["regional_review_version"]) is not int
                                             or spec["regional_review_version"] != 1):
        raise WorkspaceError("Expected regional review version 1 for a routed task plan")
    if "sve_execution_version" in spec and (schema != 2 or type(spec["sve_execution_version"]) is not int
                                            or spec["sve_execution_version"] != 1):
        raise WorkspaceError("Expected SVE execution version 1 for a routed task plan")
    if "business_entry_version" in spec and (schema != 2 or type(spec["business_entry_version"]) is not int
                                             or spec["business_entry_version"] != 1):
        raise WorkspaceError("Expected business entry version 1 for a routed task plan")
    base = workspace.commit(spec["base_commit"])
    handoff = read_json(check_artifact(workspace, spec["handoff"]))
    if handoff.get("schema_version") != 1:
        raise WorkspaceError("Expected handoff schema_version=1")
    functions = load_functions(workspace, handoff, base)
    if schema == 1:
        validate_legacy_scan(workspace, spec["scan"], base)
        scan = None
    else:
        scan = validate_routed_scan(workspace, spec["scan"], base, current=check_current_scan)
        _, route_chain = load_routes(workspace.root, scan["source_routes"])
        if handoff.get("source_routes") not in route_chain:
            raise WorkspaceError("DevKit routes must reuse or extend the Stage 2 source routes")
    context = build_context(spec.get("build_context"), locked=True)
    runtime = handoff.get("runtime_context")
    if "runtime_context" in spec and spec["runtime_context"] != runtime:
        raise WorkspaceError("Stage 4 must use the runtime context captured by Stage 2")
    if runtime is not None:
        runtime, context = measured_context(workspace.root, context, runtime)
        measured_context(workspace.root, handoff["build_context"], runtime)
        if spec.get("parent_plan"):
            parent_runtime = read_json(check_artifact(workspace, spec["parent_plan"])).get("runtime_context")
            if parent_runtime is not None and parent_runtime != runtime:
                raise WorkspaceError("Start a new run after changing the target machine or selected model")
    performance_scope = None
    if "performance_scope" in spec:
        from plan9_performance_gate import validate_performance_scope

        if schema != 2:
            raise WorkspaceError("Use a routed task plan for the sealed performance scope")
        performance_scope = validate_performance_scope(workspace, spec["performance_scope"])
        if "baseline" not in spec:
            raise WorkspaceError("Record the post-scan baseline or its unavailable status before performance tasks")
    if "baseline" in spec:
        from plan9_baseline import validate_baseline

        if schema != 2:
            raise WorkspaceError("Use a routed task plan for the post-scan baseline")
        baseline = validate_baseline(workspace, spec["baseline"], base, spec["scan"], scope=performance_scope)
        if any(row["go"]["path"] != context["go"] for row in baseline["results"] if row["status"] == "measured"):
            raise WorkspaceError("Baseline must use the locked project Go")
    if handoff.get("cfg_status") != "complete":
        require_text(spec.get("scope_review"), "Stage 4 source review of the incomplete or missing CFG")
    static_context = build_context(handoff.get("build_context"))
    if spec.get("sve_execution_version"):
        inherited = static_context.get("features")
        if inherited is None and "features" not in context:
            inherited = performance_target_features(performance_scope, context)
        if spec.get("parent_plan"):
            parent = read_json(check_artifact(workspace, spec["parent_plan"]))
            previous_features = planned_features(workspace, parent)
            if previous_features is not None:
                inherited = sorted(set(inherited or []) | set(previous_features))
        if inherited is not None:
            if "features" in context and set(inherited) - set(context["features"]):
                raise WorkspaceError("Retain the confirmed target features from the handoff and active plan")
            context = {**context, "features": sorted(context.get("features", inherited))}
        if "unknown_features" not in context and static_context.get("unknown_features"):
            context = {**context, "unknown_features": sorted(set(static_context["unknown_features"])
                                                             - set(context.get("features", [])))}
        if set(context.get("features", [])).intersection(context.get("unknown_features", [])):
            raise WorkspaceError("Reconcile conflicting target ISA evidence before activating the plan")
    if (context["goos"] != static_context["goos"] or set(context["tags"]) != set(static_context["tags"])
            or set(static_context["goarches"]) - set(context["goarches"])):
        require_text(spec.get("scope_review"), "Stage 4 source review of the changed build context")
    tasks = index(spec.get("tasks"), "task")
    exclusions = index(spec.get("excluded", []), "excluded function", "function")
    automatic_scope = spec.get("text_scope_policy") == "all_reachable"
    if "text_scope_policy" in spec and (schema != 2 or not automatic_scope):
        raise WorkspaceError("Use the all_reachable TEXT scope for routed task plans")
    if automatic_scope:
        private = {}
        if any(row.get("kind") == "package_private" for row in handoff.get("unreachable_texts", [])):
            from plan9_private_text import verified as verified_private
            private = verified_private(workspace, base, functions, context, handoff)
        if handoff.get("cfg"):
            cfg = read_json(check_artifact(workspace, handoff["cfg"]))
            diagnostics = defaultdict(list)
            for row in cfg.get("diagnostics", []):
                diagnostics[row.get("file")].append(row)
            verify_loops = spec.get("loop_candidate_version") and (
                not allow_legacy or handoff.get("loop_candidate_version") != 1)
            exclude_indexed = {row["function"] for row in handoff.get("unreachable_texts", [])}
            for source in cfg["functions"]:
                if PurePosixPath(source["file"]).is_absolute():
                    continue  # External packages follow their dependency route.
                item = functions.get(source["id"])
                if not item or (item["file"], item["symbol"], item["goarch"]) != (
                        source["file"], source["name"], source["goarch"]):
                    raise WorkspaceError(f"Restore the Stage 2 CFG TEXT to the handoff: {source['id']}")
                verify_indexed = (source["id"] not in exclude_indexed and (
                    handoff.get("indexed_read_version") or (not allow_legacy and handoff.get("runtime_context"))))
                review_loop = verify_loops and source["id"] not in private
                if verify_indexed or review_loop:
                    scope = function_scope(source, diagnostics[source["file"]])
                if verify_indexed and indexed_read_regions(scope, item.get("sve_regions", [])) != item.get("sve_regions", []):
                    raise WorkspaceError("Regenerate Stage 2 handoff: missing reachable vector-indexed read in " + source["id"])
                if review_loop:
                    computed = loop_candidates(cfg, scope, item.get("sve_regions", []), item.get("loop_contracts", []))
                    if handoff.get("loop_candidate_version") == 1 and item.get("loop_candidates", []) != computed:
                        raise WorkspaceError(f"Restore the complete Stage 2 loop inventory for {source['id']}")
                    if computed:
                        item["loop_candidates"] = computed
        reachability = handoff.get("unreachable_texts", [])
        if reachability and (context["goos"] != static_context["goos"]
                             or set(context["goarches"]) != set(static_context["goarches"])
                             or set(context["tags"]) != set(static_context["tags"])
                             or set(context.get("features", [])) != set(static_context.get("features", []))):
            raise WorkspaceError("Refresh TEXT reachability evidence for the current build configuration")
        proven = text_exclusions(reachability, functions, handoff.get("dependencies", []), context,
                                 lambda file: workspace.git_bytes("cat-file", "blob", f"{base}:{file}"), private=private)
        for member, row in exclusions.items():
            if functions.get(member, {}).get("sve_regions"):
                raise WorkspaceError(f"Keep the function with detected SVE regions scheduled: {member}")
            if row != proven.get(member):
                raise WorkspaceError(f"Schedule all reachable TEXTs; no matching Stage 2 exclusion evidence for {member}")
        exclusions = proven
    if runtime and (not allow_legacy or handoff.get("cfg_coverage_version") == 1):
        graph = read_json(check_artifact(workspace, handoff["cfg"])) if handoff.get("cfg") else None
        extraction = handoff.get("cfg_extraction") or (handoff.get("cfg") if handoff.get("cfg_coverage_version") else None)
        original = read_json(check_artifact(workspace, extraction)) if extraction else None
        check_cfg_coverage(workspace.root, graph, functions, exclusions, context, handoff.get("source_routes"),
                           lambda name: workspace.git_bytes("cat-file", "blob", f"{base}:{name}"), original=original)
    owners, writes, prerequisites, serial = {}, {}, {}, set()
    for key, task in tasks.items():
        if not TASK_ID.fullmatch(key):
            raise WorkspaceError(f"Invalid task ID: {key}")
        members = strings(task.get("functions"), "task function")
        if spec.get("sve_execution_version"):
            if "word_scope" in task:
                require_text(task["word_scope"], f"WORD scope of task {key}")
            if "word_scopes" in task:
                bindings = task["word_scopes"]
                if not isinstance(bindings, dict) or bindings.keys() - set(members):
                    raise WorkspaceError(f"Bind WORD scopes only to source functions owned by task {key}")
                for member, scope in bindings.items():
                    require_text(scope, f"WORD scope of {member}")
        paths = strings(task.get("write_paths"), "task write path")
        prerequisites[key] = set(strings(task.get("depends_on", []), "task prerequisite"))
        if key in prerequisites[key] or prerequisites[key] - tasks.keys():
            raise WorkspaceError(f"Invalid prerequisites for task {key}")
        if task.get("serial_reason") is not None:
            require_text(task["serial_reason"], "reason to run task alone")
            serial.add(key)
        if not members and not paths:
            raise WorkspaceError(f"Task must own a function or a public change: {key}")
        for member in members:
            if member not in functions or member in owners or member in exclusions:
                raise WorkspaceError(f"Invalid, excluded, or multiply assigned function: {member}")
            owners[member] = key
        for path in paths:
            relative_file(path)
            if path in writes:
                raise WorkspaceError(f"Shared write path {path}; assign one owner or group the tasks")
            writes[path] = key
    for member, exclusion in exclusions.items():
        if member not in functions:
            raise WorkspaceError(f"Unknown excluded function: {member}")
        require_text(exclusion.get("reason"), "function exclusion reason")
        if not automatic_scope and spec.get("full_assembly") and functions[member]["goarch"] == "amd64":
            require_text(exclusion.get("decision_id"), f"Stage 3 scope decision for excluded AMD64 function {member}")
    missing = functions.keys() - owners.keys() - exclusions.keys()
    if missing:
        raise WorkspaceError(f"Functions require a task or exclusion: {', '.join(sorted(missing))}")
    if scan is not None:
        checked = set()
        for member in owners:
            function = functions[member]
            file = function["file"]
            if file in checked:
                continue
            scanned = scan["files"].get(file)
            if not scanned or scanned["route"] != "plan9":
                raise WorkspaceError(f"Task source was not scanned as ordinary Plan 9: {file}")
            digest = hashlib.sha256(workspace.git_bytes("cat-file", "blob", scanned["oid"])).hexdigest()
            if digest != function["base_sha256"]:
                raise WorkspaceError(f"Scanned Plan 9 source differs from the Stage 2 file; refresh the handoff: {file}")
            checked.add(file)

    previous = index(handoff.get("dependencies", []), "handoff dependency")
    reviews = index(spec.get("dependency_reviews", []), "dependency review")
    unknowns, reviewed_dependencies = [], {}
    for key in sorted(previous.keys() | reviews.keys()):
        old = previous.get(key, {})
        review = reviews.get(key, {})
        if any(field in old and field in review and old[field] is not None and old[field] != review[field]
               for field in ("from", "to")):
            raise WorkspaceError(f"Dependency review changed a known endpoint: {key}")
        if review:
            require_text(review.get("evidence"), f"review evidence for {key}")
        dependency = {**old, **review}
        validate_dependency(dependency, functions)
        reviewed_dependencies[key] = dependency
        if (automatic_scope and dependency["from"] in owners and dependency.get("to") in exclusions
                and dependency.get("edge_kind") in TEXT_EDGES):
            raise WorkspaceError(f"Reachable TEXT edge {key} contradicts exclusion of {dependency['to']}")
        consumer, producer = owners.get(dependency["from"]), owners.get(dependency.get("to"))
        if consumer is None or dependency["kind"] == "stable":
            continue
        if dependency["kind"] == "unknown":
            if producer != consumer and consumer not in serial:
                raise WorkspaceError(f"Review dependency {key} or record why task {consumer} must run alone")
            if producer and producer != consumer and producer not in serial:
                raise WorkspaceError(f"Review dependency {key} or record why task {producer} must run alone")
            unknowns.append(dependency)
        elif producer != consumer:
            if not producer:
                raise WorkspaceError(f"Dependency {key} requires a common task or an in-scope prerequisite")
            prerequisites[consumer].add(producer)
            if dependency["kind"] == "together":
                prerequisites[producer].add(consumer)

    entry_reviews = business_entry_reviews(workspace, tasks, functions, performance_scope,
                                          spec.get("business_entry_version"), base,
                                          trial_context=context if runtime is not None else None,
                                          new_trials=runtime is not None and not allow_legacy)
    lifecycle = handoff.get("initialization_evidence")
    if runtime is not None and (lifecycle is not None or not allow_legacy):
        from plan9_init_edges import verify_frozen
        if lifecycle is not None and (not isinstance(lifecycle, dict) or lifecycle.get("version") != 1
                                      or not isinstance(lifecycle.get("functions"), dict)):
            raise WorkspaceError("Expected source initialization evidence version 1")
        entry_reviews.extend(verify_frozen(workspace, base, functions, context, tasks,
                                           (lifecycle or {}).get("functions", {}), require_match=lifecycle is not None))
    if runtime is not None:
        from plan9_auto_plan import entry_trials

        for task in tasks.values():
            entry_trials(workspace, task)
    batches = task_batches(prerequisites, serial)
    inputs = {key: spec[key] for key in ("schema_version", "base_commit", "handoff", "scan", "build_context", "tasks")}
    if runtime is not None:
        inputs["runtime_context"] = runtime
    if "sve_specialist" in spec:
        from plan9_stage41 import specialist_contract
        if spec.get("sve_execution_version") != 1:
            raise WorkspaceError("Stage 4.1 requires the Stage 4 generation queue")
        specialist_contract(workspace, spec["sve_specialist"])
        inputs["sve_specialist"] = spec["sve_specialist"]
    inputs.update({key: spec[key] for key in ("revision", "parent_plan", "full_assembly",
                                             "regional_review_version", "sve_execution_version", "first_entry_version",
                                             "loop_candidate_version", "business_entry_version",
                                             "text_scope_policy", "performance_scope", "baseline") if key in spec})
    inputs.update({"excluded": list(exclusions.values()), "dependency_reviews": list(reviews.values()),
                   "scope_review": spec.get("scope_review")})
    if entry_reviews:
        inputs["business_entry_review"] = entry_reviews
    # Older immutable plans rebuild against handoffs predating call metadata.
    calls = call_metadata(functions, reviewed_dependencies) if "recursion_groups" in handoff else {}
    return {**inputs, "base_tree": workspace.commit_tree(base), "build_context": context, "cfg": handoff.get("cfg"),
            "functions": list(functions.values()), "prerequisites": {key: sorted(value) for key, value in prerequisites.items()},
            "batches": batches, "unresolved_dependencies": unknowns, **calls}


def validate_plan(workspace, plan_path):
    """Verify the archived plan and its references, returning the verified document."""
    path = workspace.path(plan_path)
    if path.is_relative_to(workspace.repo):
        raise WorkspaceError("Keep the task plan outside the candidate repository")
    saved = read_json(path)
    if saved != build_plan(workspace, saved):
        raise WorkspaceError("Task plan differs from its current evidence or calculated batches")
    return saved


def plan_lineage(workspace, reference, plan):
    """Return immutable references in the active plan's ancestry, including itself."""
    found = []
    base = plan["base_commit"]
    revision = plan.get("revision", 1)
    if type(revision) is not int or revision < 1:
        raise WorkspaceError("Task plan has an invalid revision")
    while True:
        found.append(reference)
        parent = plan.get("parent_plan")
        if revision == 1 and parent is None:
            return found
        if revision == 1 or not isinstance(parent, dict):
            raise WorkspaceError("Task plan must point to the previous immutable plan")
        previous = read_json(check_artifact(workspace, parent))
        check_full_assembly_revision(previous, plan)
        check_performance_revision(previous, plan)
        check_sve_revision(previous, plan)
        plan = previous
        revision -= 1
        if plan.get("revision", 1) != revision or plan["base_commit"] != base:
            raise WorkspaceError("Task plan ancestry changed baseline or skipped a revision")
        reference = parent


def check_full_assembly_revision(previous, current):
    if current.get("text_scope_policy") == "all_reachable":
        missing = {item["id"] for item in previous["functions"]} - {item["id"] for item in current["functions"]}
        if missing:
            raise WorkspaceError("Retain the TEXT inventory across revisions: " + ", ".join(sorted(missing)))
    if not previous.get("full_assembly"):
        return
    if not current.get("full_assembly"):
        raise WorkspaceError("Task plan revisions must retain the full assembly requirement")
    amd64 = {item["id"] for item in previous["functions"] if item["goarch"] == "amd64"}
    before = {member for task in previous["tasks"] for member in task["functions"]}
    after = {member for task in current["tasks"] for member in task["functions"]}
    evidenced = ({item["function"] for item in current["excluded"]}
                 if current.get("text_scope_policy") == "all_reachable" else set())
    if amd64 & (before - after - evidenced):
        raise WorkspaceError("Keep required AMD64 functions scheduled across task plan revisions")


def check_performance_revision(previous, current):
    if "performance_scope" in previous and current.get("performance_scope") != previous["performance_scope"]:
        raise WorkspaceError("Retain the confirmed performance scope across task plan revisions")
    if previous.get("business_entry_version") and not current.get("business_entry_version"):
        raise WorkspaceError("Retain business entry planning across task plan revisions")
    scheduled = {name for task in current["tasks"] for name in task["functions"]}
    def bindings(plan):
        return {(row["entry"], name) for task in plan["tasks"] for row in task.get("business_entries", [])
                for name in row["functions"] if name in scheduled}
    if bindings(previous) - bindings(current):
        raise WorkspaceError("Retain previously planned business entries for scheduled functions")


def check_sve_revision(previous, current, workspace=None):
    def scheduled(plan):
        return {name for task in plan["tasks"] for name in task["functions"]}

    def discoveries(plan, scope):
        return {(source["id"], region["region_id"], line) for source in plan["functions"] if source["id"] in scope
                for region in source.get("sve_regions", []) for line in (region["source_lines"] if workspace else [None])}

    before, after = scheduled(previous), scheduled(current)
    # All new activations account for Stage 2, even when a legacy plan excluded its source.
    # Historic lineage checks still accept the policy in force when that revision was written.
    previous_scope = {source["id"] for source in previous["functions"]} if workspace else before
    missing = discoveries(previous, previous_scope) - discoveries(current, after)
    if missing:
        names = ", ".join(sorted({item[0] for item in missing}))
        raise WorkspaceError(f"Retain detected SVE regions across task plan revisions. Keep the function scheduled: {names}")
    if previous.get("loop_candidate_version"):
        def loop_inventory(plan, selected):
            return {(source["id"], parent["region_id"], region["region_id"], line)
                    for source in plan["functions"] if source["id"] in selected
                    for parent in source.get("loop_candidates", []) for region in [parent, *parent["children"]]
                    for line in region["source_lines"]}

        if (not current.get("loop_candidate_version") or
                loop_inventory(previous, before) - loop_inventory(current, after)):
            raise WorkspaceError("Retain complete-loop and local candidates across task plan revisions")
    removed = previous_scope - after
    if workspace and removed:
        from plan9_resources import declared_sve_regions

        for source in previous["functions"]:
            if source["id"] in removed and declared_sve_regions(workspace, previous["base_commit"], source):
                raise WorkspaceError(f"Keep the function with detected SVE regions scheduled: {source['id']}")


@contextmanager
def task_plan_lock(workspace):
    """Serialize active-plan updates and delivery decisions within this workspace."""
    path = workspace.root / PLAN_LOCK_PATH
    if workspace.path(path) != path or path.is_relative_to(workspace.repo):
        raise WorkspaceError("Use the task plan lock outside the candidate repository")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def active_plan(workspace, *, required=False):
    path = workspace.root / ACTIVE_PLAN_PATH
    if workspace.path(path) != path:
        raise WorkspaceError("The active task plan reference cannot be redirected")
    if path.is_file():
        pointer = read_json(path)
        if set(pointer) != {"schema_version", "plan"} or pointer["schema_version"] != 1:
            raise WorkspaceError("Expected an active task plan reference")
        reference = pointer["plan"]
    elif workspace.path(PLAN_PATH).is_file():
        reference = ref(workspace, PLAN_PATH)
    elif required:
        raise WorkspaceError("A managed delivery requires its phase 4 task plan")
    else:
        return None, None
    plan = validate_plan(workspace, verify_ref(workspace, reference))
    plan_lineage(workspace, reference, plan)
    return reference, plan


def check_current_text_scope(plan):
    if plan and plan.get("excluded") and plan.get("text_scope_policy") != "all_reachable":
        raise WorkspaceError("Replan historical TEXT exclusions using verified reachability before new migration work")


def require_sve_execution_plan(plan):
    if not plan or plan.get("sve_execution_version") != 1:
        raise WorkspaceError("Activate an updated Stage 4 task plan with the current plan as parent_plan before "
                             "continuing a managed migration. Use check --plan for read-only historical validation.")
    if not plan.get("loop_candidate_version") and any(source.get("loop_hints") or source.get("cycle_components")
                                                     for source in plan.get("functions", [])):
        raise WorkspaceError("Activate a revision of the task plan to inventory complete loops and local alternatives")


def require_active_plan(workspace, reference):
    active, plan = active_plan(workspace, required=True)
    check_current_text_scope(plan)
    if reference != active:
        raise WorkspaceError("New generation must use the active task plan")
    if plan.get("sve_execution_version"):
        require_sve_execution_plan(plan)


def _seal_active_plan(workspace, spec, output=None, *, require_performance=False):
    with task_plan_lock(workspace):
        active, previous = active_plan(workspace)
        retry = (previous is not None and previous.get("sve_execution_version") == 1
                 and spec.get("parent_plan") == previous.get("parent_plan"))
        if spec.get("parent_plan") != active and not retry:
            raise WorkspaceError("Task plan parent differs from the active reference; review the latest plan")
        revision = previous.get("revision", 1) + 1 if previous else 1
        if previous and previous["base_commit"] != spec["base_commit"]:
            raise WorkspaceError("Task plan revisions must retain the migration baseline")
        if require_performance and previous is None and "performance_scope" not in spec:
            raise WorkspaceError("Seal the confirmed performance scope for a new managed task plan")
        full_assembly = (previous or {}).get("full_assembly", False)
        data = {"full_assembly": full_assembly, **spec, "revision": revision, "parent_plan": active,
                "regional_review_version": 1, "sve_execution_version": 1,
                "first_entry_version": 1, "loop_candidate_version": 1, "text_scope_policy": "all_reachable"}
        if ((previous or {}).get("business_entry_version") or require_performance and not retry
                or any("business_entries" in task for task in spec.get("tasks", []))):
            data["business_entry_version"] = 1
        # Reopening an existing plan must keep its original specialist contract, including
        # plans from before Stage 4.1. A new revision pins the installed child skill.
        if retry:
            if "sve_specialist" in previous:
                data["sve_specialist"] = previous["sve_specialist"]
            else:
                data.pop("sve_specialist", None)
            data.update(revision=previous["revision"], parent_plan=previous["parent_plan"])
            if ((output is None or workspace.relative(output) == active["path"])
                    and build_plan(workspace, data, allow_legacy=False) == previous):
                return active, previous
            raise WorkspaceError("Task plan parent differs from the active reference; review the latest plan")
        data.pop("sve_specialist", None)
        path = workspace.path(output or (PLAN_PATH if revision == 1 else f"asm_graph/task-plans/{revision}.json"))
        if path.is_relative_to(workspace.repo) or path == workspace.path(ACTIVE_PLAN_PATH):
            raise WorkspaceError("Keep the immutable task plan separate from the repository and its active reference")
        same_scan = bool(previous and previous["scan"] == spec["scan"])
        value = build_plan(workspace, data, allow_legacy=False, check_current_scan=not same_scan)
        from plan9_resources import declared_sve_regions
        from plan9_stage41 import freeze_specialist

        if value["functions"] and "sve" not in value["build_context"].get("unsupported_features", []):
            value["sve_specialist"] = freeze_specialist(workspace)
        excluded = {item["function"] for item in value["excluded"]}
        for source in value["functions"]:
            if source["id"] in excluded and declared_sve_regions(workspace, value["base_commit"], source):
                raise WorkspaceError(f"Keep the function with detected SVE regions scheduled: {source['id']}")
        if previous:
            check_full_assembly_revision(previous, value)
            check_performance_revision(previous, value)
            check_sve_revision(previous, value, workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        # A crash between writing the immutable plan and publishing its pointer is recoverable.
        if path.exists():
            if read_json(path) != value:
                raise WorkspaceError(f"Task plan output already exists with different contents: {path}")
        else:
            write_json(path, value)
        reference = ref(workspace, path)
        pointer = workspace.path(ACTIVE_PLAN_PATH)
        with tempfile.TemporaryDirectory(prefix=".active-task-plan-", dir=pointer.parent) as temp:
            draft = Path(temp) / pointer.name
            write_json(draft, {"schema_version": 1, "plan": reference})
            os.replace(draft, pointer)
    return reference, value


def activate_plan(workspace, spec, output=None, *, require_performance=False, execution=None, background=False):
    from plan9_generation_inventory import start

    reference, value = _seal_active_plan(workspace, spec, output, require_performance=require_performance)
    # Inspections persist new discoveries under the same lock. Start only after activation is durable.
    if background and value.get("runtime_context"):
        from plan9_generation_queue import background as start_queue
        result = start_queue(workspace, reference, value)
    else:
        result = start(workspace, reference, value)
    if execution is not None:
        execution.update(result)
    return reference, value


def task_contract(workspace, plan, task_id):
    """Capture the task's own sources, dependency closure and editable paths."""
    tasks = {task["id"]: task for task in plan["tasks"]}
    if task_id not in tasks:
        return None
    handoff = read_json(check_artifact(workspace, plan["handoff"]))
    dependencies = index(handoff.get("dependencies", []), "handoff dependency")
    for review in plan["dependency_reviews"]:
        dependencies[review["id"]] = {**dependencies.get(review["id"], {}), **review}
    functions = {item["id"]: item for item in plan["functions"]}
    pending, contracts = [task_id], {}
    while pending:
        key = pending.pop()
        if key in contracts:
            continue
        members = set(tasks[key]["functions"])
        required = sorted(plan["prerequisites"][key])
        links = {name: item for name, item in dependencies.items() if item["from"] in members}
        source_ids = members | {item["to"] for item in links.values() if item["to"] is not None}
        source_identity = ("file", "symbol", "goarch", "base_sha256")
        contracts[key] = {
            "functions": sorted(members),
            "sources": {name: {field: functions[name][field] for field in source_identity} for name in source_ids},
            "write_paths": sorted(tasks[key]["write_paths"]),
            "requires": required,
            "dependencies": links,
        }
        contracts[key].update({field: tasks[key][field] for field in (
            "word_scope", "word_scopes", "business_entries", "function_semantics", "entry_trials") if field in tasks[key]})
        if plan.get("loop_candidate_version"):
            loops = {name: functions[name]["loop_candidates"] for name in members if functions[name].get("loop_candidates")}
            if loops:
                contracts[key]["loop_candidates"] = loops
        pending.extend(required)
    build = {key: value for key, value in plan["build_context"].items() if key != "evidence"}
    effective_features = planned_features(workspace, plan)
    if effective_features is not None:
        build["features"] = sorted(effective_features)
    for key in ("goarches", "tags"):
        build[key] = sorted(build[key])
    contract = {"tasks": contracts, "build": build}
    if plan["schema_version"] == 2:
        scan = read_json(check_artifact(workspace, plan["scan"]))
        paths = {"go.mod", "go.sum", "go.work", "go.work.sum"}
        for item in contracts.values():
            paths.update(item["write_paths"])
            for source in item["sources"].values():
                file = PurePosixPath(source["file"])
                paths.add(file.as_posix())
                for parent in file.parents:
                    paths.update((parent / name).as_posix() for name in ("go.mod", "go.sum"))
        contract["scanned_sources"] = workspace.git_bytes(
            "ls-tree", "-rz", scan["source_tree"], "--", *sorted(paths))
    return contract


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    handoff = commands.add_parser("handoff", help="Freeze Stage 2 static task hints")
    handoff.add_argument("--project-root", required=True, type=Path)
    handoff.add_argument("--cfg", type=Path)
    handoff.add_argument("--hints", required=True, type=Path)
    handoff.add_argument("--output", required=True, type=Path)
    plan = commands.add_parser("plan", help="Validate and freeze the Stage 4 task plan")
    check = commands.add_parser("check", help="Resume SVE jobs and verify real-entry integration before leaving Stage 4")
    for command in (plan, check):
        command.add_argument("--repo", required=True, type=Path)
        command.add_argument("--foreground-generation", action="store_true", help="Run generation sequentially and wait")
    plan.add_argument("--spec", required=True, type=Path)
    plan.add_argument("--output", type=Path)
    options = check.add_mutually_exclusive_group()
    options.add_argument("--plan", type=Path, help="Read-only validation of an archived task plan")
    options.add_argument("--retry-failed", action="store_true", help="Retry failed generation and prepared complete-loop comparisons")
    args = parser.parse_args()
    try:
        exit_code = 0
        if args.command == "handoff":
            result = create_handoff(args.work_dir, args.project_root, args.cfg, args.hints,
                                    args.output, require_runtime=True)
        else:
            workspace = Workspace(args.work_dir, args.repo)
            execution = {}
            if args.command == "plan":
                spec = read_json(workspace.path(args.spec))
                handoff = read_json(check_artifact(workspace, spec["handoff"]))
                if handoff.get("functions") and not handoff.get("runtime_context"):
                    raise WorkspaceError("Capture the target runtime and regenerate the Stage 2 handoff before planning")
                reference, value = activate_plan(workspace, spec, args.output,
                                                 require_performance=True, execution=execution,
                                                 background=not args.foreground_generation)
            elif args.plan:
                value = validate_plan(workspace, args.plan)
                reference = ref(workspace, args.plan)
                plan_lineage(workspace, reference, value)
            else:
                reference, value = active_plan(workspace, required=True)
                from plan9_generation_inventory import start
                check_current_text_scope(value)
                require_sve_execution_plan(value)
                if value.get("runtime_context") and not args.foreground_generation:
                    from plan9_generation_queue import background
                    execution = background(workspace, reference, value, retry=args.retry_failed)
                else:
                    execution = start(workspace, reference, value, retry=args.retry_failed)
            result = {"status": "planned" if args.command == "plan" else "plan_valid",
                      "plan": reference, "batches": value["batches"]}
            if execution.get("queue") and (args.command == "plan" or not execution["jobs"]):
                result.update(status="pending", sve_execution=execution,
                              stage4_integration={"status": "pending", "next_action": "check_generation_queue"})
                exit_code = int(args.command == "check")
            elif execution:
                from plan9_regional import stage4_integration
                stage_four = stage4_integration(workspace, reference, value, execution,
                                                 run_comparisons=args.command == "check",
                                                 retry=getattr(args, "retry_failed", False))
                if execution.get("queue"):
                    stage_four["status"] = "pending"
                result["sve_execution"] = execution
                result["stage4_integration"] = stage_four
                if args.command == "check":
                    result["status"] = stage_four["status"]
                elif value.get("runtime_context") and execution["status"] == "awaiting_plan_or_review":
                    result["status"] = "awaiting_plan_or_review"
                    exit_code = 1
                elif execution["status"] == "generation_failed" and stage_four["status"] == "pending":
                    result["status"] = "generation_failed"
                if stage_four["status"] == "pending" and (
                        args.command == "check" or execution["status"] == "generation_failed"):
                    exit_code = 1
        print(json.dumps(result, ensure_ascii=False))
        if exit_code:
            parser.exit(exit_code)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
