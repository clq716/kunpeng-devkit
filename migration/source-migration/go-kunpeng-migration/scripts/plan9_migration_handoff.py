"""Read or build the Stage 4 SVE worklist from automatic region analysis."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys


def occurrence(region):
    match = region["kernel_match"]
    record = {"region_id": match["region_id"], "pattern": region["pattern"], "blocks": match["blocks"],
              "proved_scope": region["proved_scope"], "host_status": region["host_status"],
              "facts": {name: fact["value"] for name, fact in region["semantic_facts"].items()},
              "evidence": region["evidence"], "host_blockers": region["host_blockers"]}
    for name in ("chunk", "loop_guard"):
        if region.get(name) is not None:
            record[name] = region[name]
    return record


def candidate_and_reasons(region, wrappers):
    """Reuse the matcher's outcome and report why the remainder needs review."""
    match = region["kernel_match"]
    candidates, reasons = [], []
    if region["unresolved"]:
        reasons.append({"code": "incomplete_proof", "details": region["unresolved"]})
    if match.get("missing"):
        reasons.append({"code": "missing_facts", "facts": match["missing"]})
    if not match["families"] and match["status"] == "unmatched":
        reasons.append({"code": "no_matching_template_family"})
    if match["status"] not in {"matched", "pending", "unmatched"}:
        reasons.append({"code": match["status"]})
    for family in match["families"]:
        identifier = family["family"]
        if family["missing"] or family["mismatches"]:
            reasons.append({"code": "family_contract", "family": identifier,
                            "missing": family["missing"], "mismatches": family["mismatches"]})
        sve = [variant for variant in family["variants"] if variant["isa"] == "sve"]
        if family["status"] == "matched" and not sve:
            reasons.append({"code": "no_sve_variant", "family": identifier})
        for variant in sve:
            template = variant["template_id"]
            if family["status"] == "matched" and variant["status"] == "candidate" and template in wrappers:
                candidates.append((identifier, template))
            else:
                prerequisites = list(variant["prerequisites"])
                if template not in wrappers:
                    prerequisites.append("standalone_generator_unavailable")
                reasons.append({"code": "sve_prerequisites", "family": identifier, "template_id": template,
                                "status": variant["status"], "prerequisites": prerequisites})
    return candidates, reasons


def proof_order(item):
    lines = [entry["line"] for entry in item["evidence"] if "line" in entry]
    return item["proved_scope"] != "loop", "loop_guard" not in item, min(lines, default=0), item["region_id"]


def execution_items(region, record, wrappers, features):
    """Carry detected SVE work past template and standalone-generator filters."""
    proof = record["proved_scope"] in {"chunk", "loop"} and record["evidence"]
    detection = region.get("vector_evidence")
    if not proof and not detection:
        return []
    variants = [(family, variant) for family in region["kernel_match"]["families"]
                for variant in family["variants"] if variant["isa"] == "sve"]
    if not variants:
        variants = [({"family": record["pattern"], "status": "unmatched"}, {})]
    items = []
    for family, variant in variants:
        template = variant.get("template_id")
        prerequisites = list(variant.get("prerequisites", []))
        if features is None and "target_features_unknown" not in prerequisites:
            prerequisites.append("target_features_unknown")
        elif features is not None and "sve" not in features and "missing_target_features" not in prerequisites:
            prerequisites.append("missing_target_features")
        incompatible = "project_go_version_too_old" in prerequisites or (
            features is not None and "sve" in features and "missing_target_features" in prerequisites)
        if not template or incompatible:
            route = "compose"
            action = "model_generate"
        elif family["status"] != "matched" or template not in wrappers:
            route = "compose"
            action = "review_host_and_generate"
        else:
            route = "candidate"
            action = "probe_and_generate"
        if features is None or "project_go_version_unknown" in prerequisites:
            action = "prepare_target_and_generate"
        if features is not None and "sve" not in features:
            action = "continue_other_routes"
        items.append({**record, "evidence": record["evidence"] or detection,
                      "isa": "sve", "family": family["family"], "template_id": None if incompatible else template,
                      "required_features": variant.get("features", ["sve"]),
                      "prerequisites": prerequisites, "generation_route": route, "next_action": action})
    return items


def function_queue(function, regions, cfg, wrappers, features):
    groups = defaultdict(list)
    execution = []
    review = []
    for region in regions:
        candidates, reasons = candidate_and_reasons(region, wrappers)
        record = occurrence(region)
        for key in candidates:
            groups[key].append(record)
        execution.extend(execution_items(region, record, wrappers, features))
        if reasons:
            review.append({**record, "reasons": reasons})
    queue = []
    for (family, template), occurrences in sorted(groups.items()):
        representative = min(occurrences, key=proof_order)
        queue.append({"family": family, "template_id": template, "representative_region_id": representative["region_id"],
                      "occurrences": occurrences})
    required = [{"function_id": function["id"], **item} for item in execution]
    missing = []
    if not regions:
        reason = "no_region_discovered" if function["goarch"] == "amd64" else "architecture_not_scanned"
        missing.append({"code": reason})
    elif not required and not review:
        missing.append({"code": "no_sve_candidate_from_analysis"})
    source = {"file": function["file"], "goarch": function["goarch"],
              "sha256": cfg.get("source_sha256", {}).get(function["file"])}
    return {"function_id": function["id"], "source": source,
            "status": "candidates" if required else "review_needed", "sve_candidates": queue,
            "sve_execution": required, "region_review": review, "missing": missing}


def summarize(functions, target):
    by_kernel = defaultdict(list)
    regions = set()
    for function in functions:
        for group in function["sve_candidates"]:
            key = group["family"], group["template_id"]
            by_kernel[key].extend((function["function_id"], item) for item in group["occurrences"])
            regions.update((function["function_id"], item["region_id"]) for item in group["occurrences"])
    representatives = []
    for (family, template), occurrences in sorted(by_kernel.items()):
        function_id, item = min(occurrences, key=lambda pair: (proof_order(pair[1]), pair[0]))
        representatives.append({"family": family, "template_id": template, "source_function": function_id,
                                "region_id": item["region_id"], "proved_scope": item["proved_scope"],
                                "function_count": len({identifier for identifier, _ in occurrences}),
                                "region_count": len(occurrences)})
    with_candidates = sum(bool(function["sve_candidates"]) for function in functions)
    summary = {"scanned_functions": len(functions), "functions_with_sve_candidates": with_candidates,
               "candidate_regions": len(regions), "candidate_kernels": len(representatives),
               "functions_without_sve_candidates": len(functions) - with_candidates}
    if all("sve_execution" in function for function in functions):
        summary["required_sve_paths"] = sum(len(function["sve_execution"]) for function in functions)
    return {"schema_version": 1, "status": "stage4_automatic_handoff", "functions": functions, "target": target,
            "kernel_representatives": representatives, "summary": summary}


def build_handoff(cfg, functions, regions, wrappers, *, features=None, version=None):
    by_function = defaultdict(list)
    for region in regions:
        by_function[region["kernel_match"]["function_id"]].append(region)
    features = set(features) if features is not None else None
    target = {"features": sorted(features) if features is not None else None, "go_version": version}
    queues = [function_queue(function, by_function[function["id"]], cfg, wrappers, features) for function in functions]
    return summarize(queues, target)


def select_handoff(analysis, function_ids=None):
    """Project a saved analysis to the selected functions without retracing CFGs."""
    handoff = analysis.get("stage4_handoff", {})
    if (not isinstance(handoff, dict) or handoff.get("schema_version") != 1
            or handoff.get("status") != "stage4_automatic_handoff"):
        raise ValueError("Run plan9_blocks.py analyze to obtain a Stage 4 handoff")
    if not function_ids:
        return handoff
    selected = set(function_ids)
    functions = [function for function in handoff["functions"] if function["function_id"] in selected]
    missing = selected - {function["function_id"] for function in functions}
    if missing:
        raise ValueError("Functions outside the saved analysis: " + ", ".join(sorted(missing)))
    return summarize(functions, handoff["target"])


def brief_handoff(handoff):
    """Show one proof reference per function and kernel, keeping all region IDs."""
    functions = []
    for function in handoff["functions"]:
        candidates = []
        for group in function["sve_candidates"]:
            representative = next(item for item in group["occurrences"]
                                  if item["region_id"] == group["representative_region_id"])
            widths = {item["facts"]["chunk_bytes"] for item in group["occurrences"] if "chunk_bytes" in item["facts"]}
            candidates.append({"family": group["family"], "template_id": group["template_id"],
                               "representative_region_id": representative["region_id"],
                               "representative_blocks": representative["blocks"], "proved_scope": representative["proved_scope"],
                               "host_status": representative["host_status"],
                               "host_blockers": [item["code"] for item in representative["host_blockers"]],
                               "chunk_widths": sorted(widths),
                               "region_ids": [item["region_id"] for item in group["occurrences"]]})
        review = [{"region_id": item["region_id"], "reasons": item["reasons"]} for item in function["region_review"]]
        functions.append({**function, "sve_candidates": candidates, "region_review": review})
    return {**handoff, "functions": functions, "detail_level": "brief"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis", type=Path, required=True, help="saved plan9_blocks.py analyze JSON")
    parser.add_argument("--function", action="append", help="exact CFG function ID, repeat for a selected scope")
    parser.add_argument("--brief", action="store_true", help="one proof reference per function and kernel")
    args = parser.parse_args()
    try:
        analysis = json.loads(args.analysis.read_text(encoding="utf-8"))
        if not isinstance(analysis, dict):
            raise ValueError("Expected an automatic analysis JSON object")
        handoff = select_handoff(analysis, args.function)
        if args.brief:
            handoff = brief_handoff(handoff)
        print(json.dumps(handoff, ensure_ascii=False, indent=2))
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(json.dumps({"status": "error", "message": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
