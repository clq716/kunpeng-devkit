#!/usr/bin/env python3
"""Inventory local Git snapshots and scan ordinary Plan 9 resource matches."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache, partial
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import plan9_blocks as blocks
from plan9_corpus_inputs import CONTEXT, discover_projects, prepare_project, resolve_revision
from plan9_region_analysis import analyze_regions, check_sources
from plan9_region_scope import function_scope
from plan9_resources import catalog_identity, inspect_mappings
import plan9_templates as templates
from plan9_workspace import sha256_file
from query_plan9_mapping import MNEMONIC_INDEX_NAME, load_mnemonic_index


SCRIPTS = Path(__file__).resolve().parent
COUNT_FIELDS = (
    "scanned_functions", "discovered_functions", "discovered_regions", "matched_kernel_functions",
    "matched_kernel_regions", "pending_kernel_functions", "generatable_sve_kernel_functions",
    "signature_available_functions", "whole_template_lead_functions", "mapped_functions", "rule_instances",
    "source_instruction_lines", "corpus_hit_lines", "expanded_instructions", "corpus_hit_instructions",
)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(data, stream, separators=(",", ":"))
            stream.write("\n")
        except BaseException:
            temp.unlink()
            raise
    temp.replace(path)


def run(argv, *, env=None, data=None, timeout=120, cwd=None):
    result = subprocess.run(argv, input=data, text=True, encoding="utf-8", errors="replace",
                            capture_output=True, timeout=timeout, env=env, cwd=cwd)
    if result.returncode:
        raise ValueError(f"{Path(argv[0]).name}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def scanner_context(args, output):
    go = args.go.resolve(strict=True)
    env = {name: value for name, value in os.environ.items() if name not in {"GOROOT", "GOEXPERIMENT", "GOPATH"}}
    env.update(GOTOOLCHAIN="local", GOENV="off", GOFLAGS="", GO111MODULE="off", GOWORK="off",
               GOPROXY="off", GOSUMDB="off", GOOS="linux", GOARCH="amd64", GOAMD64="v1", CGO_ENABLED="0")
    go_version = run([go, "version"], env=env)
    match = re.match(r"go version go(\d+\.\d+(?:\.\d+)?(?:rc\d+|beta\d+)?) ", go_version)
    if not match:
        raise ValueError("Expected a released Go version or a numbered pre-release: " + go_version)
    source = SCRIPTS / "plan9_go_declarations.go"
    binary = output / "declarations"
    run([go, "build", "-o", binary, source], env=env, cwd=output)
    return binary, {
        "source_context": CONTEXT, "declarations_cgo": False, "mapping_positions": "cfg-instructions",
        "comparison_go": match[1], "go_binary_sha256": sha256_file(go),
        "target_features": sorted(set(args.feature)), "extractor_sha256": sha256_file(args.extractor),
        "declaration_source_sha256": sha256_file(source),
        "source_selection_sha256": sha256_file(SCRIPTS / "plan9_corpus_inputs.py"),
    }


def source_manifest(root, baseline):
    projects = discover_projects(root)
    if baseline is None:
        return [{"name": repo.name, "root": str(repo), "revision": resolve_revision(repo)} for repo in projects]
    if {str(repo) for repo in projects} != {item["root"] for item in baseline["manifest"]}:
        raise ValueError("Repository inventory differs from the baseline")
    return baseline["manifest"]


def declaration_lookup(binary, root, functions):
    dirs = sorted({Path(function["file"]).parent.as_posix() for function in functions})
    data = json.loads(run([binary], data=json.dumps({"Root": str(root), "Dirs": dirs})))
    declarations = defaultdict(list)
    for directory, items in data["declarations"].items():
        for item in items:
            declarations[(directory, item["name"])].append(item)
    return declarations, data["diagnostics"]


def mapping_scanner(block_catalog, corpus, mnemonics, profile):
    features, version = profile["target_features"], profile["comparison_go"]

    @lru_cache(maxsize=512)
    def scan(arch, instruction_text):
        # Reuse text analysis across copies. Different
        # package/ABI contexts still have their own declaration and proof rows.
        instructions = {str(index): text for index, text in enumerate(instruction_text, 1)}
        mappings, rules = inspect_mappings({"goarch": arch, "instructions": instructions},
                                          block_catalog, corpus, mnemonics, features, version)
        forms = {item["source_form"]: item["record_ids"] for lookup in mappings for item in lookup["forms"]}
        return forms, rules

    return scan


def mapping_summary(scope, scan):
    # Multiple expanded Plan 9 instructions can share one physical macro line.
    positions = [(block["id"], index, ins["line"], ins["text"]) for block in scope["blocks"]
                 for index, ins in enumerate(block["instructions"])]
    forms, instances = scan(scope["goarch"], tuple(text for _, _, _, text in positions))
    rules = []
    for match in instances:
        found = [positions[index - 1] for index in match["source_lines"]]
        if len({block for block, _, _, _ in found}) != 1:
            continue
        rules.append({**match, "source_lines": [line for _, _, line, _ in found],
                      "source_forms": [{"line": line, "text": text, "block": block, "ordinal": index}
                                       for block, index, line, text in found]})
    return {
        "source_instruction_lines": len({line for _, _, line, _ in positions}),
        "corpus_hit_lines": len({line for _, _, line, text in positions if forms.get(text)}),
        "expanded_instructions": len(positions),
        "corpus_hit_instructions": sum(bool(forms.get(text)) for _, _, _, text in positions),
        "corpus_ids": sorted({identifier for ids in forms.values() for identifier in ids}),
        "rules": rules,
    }


def scan_graph(graph, root, binary, block_catalog, whole_catalog, map_instructions, profile):
    check_sources(graph, graph["functions"], root)
    by_file = defaultdict(list)
    for item in graph.get("diagnostics", []):
        by_file[item.get("file")].append(item)
    scoped = [function_scope(fn, by_file[fn["file"]]) for fn in graph["functions"]]
    features, version = profile["target_features"], profile["comparison_go"]
    regions = analyze_regions(block_catalog, graph, {"functions": scoped}, features=features, version=version)
    by_function = defaultdict(list)
    for row in regions["regions"]:
        by_function[row["kernel_match"]["function_id"]].append(row)
    declarations, parse_diagnostics = declaration_lookup(binary, root, graph["functions"])
    rows = []
    for fn, scope in zip(graph["functions"], scoped):
        found = declarations[(Path(fn["file"]).parent.as_posix(), fn["name"])]
        hits = []
        if len(found) == 1:
            options = SimpleNamespace(query="", abi="ABI0", signature=found[0]["signature"],
                                      go_version=version, feature=features, kind="kernel")
            hits = [item["id"] for item in templates.search(whole_catalog, options)["candidates"]]
        rows.append({
            "id": fn["id"], "name": fn["name"], "file": fn["file"], "line": fn["line"], "goarch": fn["goarch"],
            "source_sha256": graph["source_sha256"][fn["file"]], "declarations": found,
            "whole_template_leads": hits, "regions": by_function[fn["id"]],
            "scope_gaps": len(scope["gaps"]), **mapping_summary(scope, map_instructions),
        })
    summary = {
        **regions["summary"], "signature_available_functions": sum(len(row["declarations"]) == 1 for row in rows),
        "whole_template_lead_functions": sum(bool(row["whole_template_leads"]) for row in rows),
        "mapped_functions": sum(bool(row["rules"]) for row in rows),
        "rule_instances": sum(len(row["rules"]) for row in rows),
        "source_instruction_lines": sum(row["source_instruction_lines"] for row in rows),
        "corpus_hit_lines": sum(row["corpus_hit_lines"] for row in rows),
        "expanded_instructions": sum(row["expanded_instructions"] for row in rows),
        "corpus_hit_instructions": sum(row["corpus_hit_instructions"] for row in rows),
    }
    return rows, summary, parse_diagnostics


def process_project(item, *, args, binary, block_catalog, whole_catalog, map_instructions, profile, output):
    row = {**item, "counts": dict.fromkeys(COUNT_FIELDS, 0)}
    try:
        prepared = prepare_project(Path(item["root"]), args.cache_dir / item["name"],
                                   args.extractor, revision=item["revision"])
        row.update(status=prepared["status"], inventory=prepared["inventory"], cfg=prepared.get("cfg"),
                   cfg_path=prepared.get("cfg_path"), tree=prepared["tree"], gitlinks=prepared["gitlinks"],
                   inventory_path=prepared["inventory_path"])
        if prepared.get("cfg_path"):
            graph = templates.read_json(prepared["cfg_path"])
            if graph.get("source_revision") != item["revision"]:
                raise ValueError("CFG source revision differs from the frozen project")
            functions, summary, diagnostics = scan_graph(graph, Path(prepared["project_root"]), binary,
                                                         block_catalog, whole_catalog, map_instructions, profile)
            row.update(functions=functions, counts=summary, declaration_diagnostics=diagnostics)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, templates.Plan9Error) as error:
        row.update(status="failed", diagnostic=str(error))
    path = output / "projects" / (item["name"] + ".json")
    write_json(path, row)
    functions = row.get("functions", [])
    unique = {(fn["source_sha256"], fn["goarch"], fn["name"]) for fn in functions}
    record = {key: row[key] for key in ("name", "revision", "status", "counts")}
    inventory = row.get("inventory", [])
    record.update(report=path.relative_to(output).as_posix(), assembly_files=len(inventory),
                  inventory_statuses=dict(Counter(item["status"] for item in inventory)),
                  selected_files=sum(item.get("selected", False) for item in inventory),
                  unexpanded_gitlinks=len(row.get("gitlinks", {})))
    return record, unique


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repos-root", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--extractor", type=Path, required=True)
    parser.add_argument("--go", type=Path, required=True)
    parser.add_argument("--feature", action="append", default=[])
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--compare", type=Path, help="baseline summary used to freeze the same source and target inputs")
    args = parser.parse_args()
    output = args.output.resolve()
    args.cache_dir = args.cache_dir.resolve()
    root = args.repos_root.resolve()
    if args.jobs < 1 or any(path == root or root in path.parents or path in root.parents
                           for path in (output, args.cache_dir)):
        parser.error("use positive --jobs and cache and output directories disjoint from the corpus")
    try:
        baseline = templates.read_json(args.compare) if args.compare else None
        manifest = source_manifest(root, baseline)
        output.mkdir(parents=True, exist_ok=True)
        binary, profile = scanner_context(args, output)
        if baseline and baseline["profile"] != profile:
            raise ValueError("Analysis profile differs from the baseline")
        block_catalog, corpus = blocks.load_catalog(blocks.DEFAULT_BLOCKS)
        mnemonics = load_mnemonic_index(blocks.DEFAULT_CSV.with_name(MNEMONIC_INDEX_NAME), corpus)
        whole_catalog = templates.load_index(templates.DEFAULT_ASSETS)
        map_instructions = mapping_scanner(block_catalog, corpus, mnemonics, profile)
        identity = catalog_identity()
        write_json(output / "inputs.json", {"manifest": manifest, "profile": profile, "catalog": identity})
        projects = []
        unique = set()
        scan = partial(process_project, args=args, binary=binary, block_catalog=block_catalog,
                       whole_catalog=whole_catalog, map_instructions=map_instructions, profile=profile, output=output)
        with ThreadPoolExecutor(max_workers=args.jobs) as jobs:
            for record, keys in jobs.map(scan, manifest):
                unique.update(keys)
                projects.append(record)
                print(f"{len(projects)}/{len(manifest)} {record['name']} {record['status']}", file=sys.stderr, flush=True)
        totals = {field: sum(row["counts"][field] for row in projects) for field in COUNT_FIELDS}
        totals.update(projects=len(projects), assembly_files=sum(row["assembly_files"] for row in projects),
                      selected_files=sum(row["selected_files"] for row in projects), unique_text_content=len(unique),
                      unexpanded_gitlinks=sum(row["unexpanded_gitlinks"] for row in projects))
        summary = {"schema_version": 1, "manifest": manifest, "profile": profile, "catalog": identity,
                   "projects": projects, "totals": totals, "statuses": dict(Counter(row["status"] for row in projects))}
        if baseline:
            summary["delta"] = {key: value - baseline["totals"][key] for key, value in totals.items()}
        write_json(output / "summary.json", summary)
        print(json.dumps({"summary": str(output / "summary.json"), **totals}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, templates.Plan9Error) as error:
        parser.exit(2, f"plan9_corpus: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
