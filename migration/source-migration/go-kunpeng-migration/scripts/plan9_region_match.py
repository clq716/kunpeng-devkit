"""Match reviewed Plan 9 region facts to the existing block catalog."""

from collections import Counter
import re

from plan9_templates import go_version


IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]*")
ISA_FEATURE = {"scalar": None, "neon": "asimd", "sve": "sve"}


def semantic_value(value):
    return type(value) in (bool, int) or isinstance(value, str) and bool(value.strip())


def match_families(catalog):
    families = {}
    for entry in catalog["templates"]:
        if "region_match" not in entry:
            continue
        metadata = entry["region_match"]
        if entry["kind"] != "block" or not isinstance(metadata, dict):
            raise ValueError("region_match must describe a block: " + entry["id"])
        family = metadata.get("family")
        isa = metadata.get("isa")
        required = metadata.get("required")
        if not isinstance(family, str) or not IDENTIFIER.fullmatch(family) or not isinstance(isa, str) or isa not in ISA_FEATURE:
            raise ValueError("Invalid region family or ISA: " + entry["id"])
        if not isinstance(required, dict) or not isinstance(required.get("operation"), str) or not all(
            IDENTIFIER.fullmatch(key) and semantic_value(value) for key, value in required.items()
        ):
            raise ValueError("Invalid required semantic facts: " + entry["id"])
        feature = ISA_FEATURE[isa]
        if feature and feature not in entry["features"]:
            raise ValueError("Region variant is missing its ISA feature: " + entry["id"])
        variants = families.setdefault(family, [])
        if variants and variants[0]["region_match"]["required"] != required:
            raise ValueError("Region variants must share a semantic contract: " + family)
        variants.append(entry)
    return families


def variant_result(entry, features, version, region_pending):
    pending = []
    inapplicable = []
    required_features = set(entry["features"])
    if required_features and features is None:
        pending.append("target_features_unknown")
    elif required_features and not required_features.issubset(features):
        inapplicable.append("missing_target_features")
    minimum = go_version(entry["min_go"])
    if version is None:
        pending.append("project_go_version_unknown")
    elif version < minimum:
        inapplicable.append("project_go_version_too_old")
    if region_pending:
        pending.append("region_contract_unverified")
    status = "inapplicable" if inapplicable else "pending" if pending else "candidate"
    return {
        "template_id": entry["id"],
        "isa": entry["region_match"]["isa"],
        "features": entry["features"],
        "min_go": entry["min_go"],
        "status": status,
        "prerequisites": inapplicable + pending,
    }


def region_facts(region):
    region_id = region["id"]
    facts = region.get("semantic_facts", {})
    if not isinstance(facts, dict):
        raise ValueError("semantic_facts must be an object: " + region_id)
    values = {}
    for name, fact in facts.items():
        if not IDENTIFIER.fullmatch(name) or not isinstance(fact, dict) or not semantic_value(fact.get("value")):
            raise ValueError(f"Invalid semantic fact {name}: {region_id}")
        evidence = fact.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError(f"Missing evidence for semantic fact {name}: {region_id}")
        values[name] = fact["value"]
    return values


def evaluate_region(region, function, families, features, version):
    region_id = region["id"]
    blocks = region.get("blocks")
    if not isinstance(blocks, list) or not blocks or any(not isinstance(block, str) for block in blocks):
        raise ValueError("Expected nonempty CFG block IDs for region: " + region_id)
    reuse = region.get("reuse", "pending")
    if reuse not in ("eligible", "ineligible", "pending"):
        raise ValueError("Invalid reuse state for region: " + region_id)
    result = {"function_id": function["id"], "region_id": region_id, "blocks": blocks, "reuse": reuse, "families": []}
    outside = sorted(set(blocks) - set(function["reachable_blocks"]))
    if outside:
        return {**result, "status": "out_of_scope", "outside_blocks": outside}
    if reuse == "ineligible":
        return {**result, "status": "ineligible"}

    facts = region_facts(region)
    if "operation" not in facts:
        return {**result, "status": "pending", "missing": ["operation"]}
    for family, entries in families.items():
        required = entries[0]["region_match"]["required"]
        if facts["operation"] != required["operation"]:
            continue
        missing = sorted(required.keys() - facts.keys())
        mismatches = {
            key: {"expected": value, "actual": facts[key]}
            for key, value in required.items()
            if key in facts and (type(value) is not type(facts[key]) or value != facts[key])
        }
        status = "unmatched" if mismatches else "pending" if missing or reuse == "pending" else "matched"
        variants = [] if mismatches else [
            variant_result(entry, features, version, status == "pending") for entry in entries
        ]
        result["families"].append({
            "family": family, "status": status, "missing": missing, "mismatches": mismatches, "variants": variants,
        })
    statuses = {family["status"] for family in result["families"]}
    if "matched" in statuses:
        result["status"] = "matched"
    elif "pending" in statuses or reuse == "pending":
        result["status"] = "pending"
    else:
        result["status"] = "unmatched"
    return result


def match_regions(catalog, cfg, scope, records, *, features=None, version=None, previous=None):
    families = match_families(catalog)
    functions = {function["id"]: function for function in scope["functions"]}
    source_digests = cfg.get("source_sha256")
    if not isinstance(source_digests, dict):
        raise ValueError("CFG requires a source_sha256 object for region matching")
    features = set(features) if features is not None else None
    version = go_version(version) if version is not None else None
    seen = set()
    recorded = set()
    results = []
    for record in records:
        if not isinstance(record, dict) or record.get("schema_version") != 1:
            raise ValueError("Expected a schema_version=1 Plan 9 semantics record")
        function_id = record.get("function_id")
        if not isinstance(function_id, str) or not function_id:
            raise ValueError("Semantics record requires a function_id")
        if function_id not in functions:
            raise ValueError("Semantics record is outside the selected CFG scope: " + function_id)
        function = functions[function_id]
        source = record.get("source")
        file = function["file"]
        expected_digest = source_digests.get(file)
        if (
            not isinstance(source, dict) or source.get("file") != file or source.get("goarch") != function["goarch"]
            or not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
            or source.get("sha256") != expected_digest
        ):
            raise ValueError("Semantics source identity differs from CFG: " + function_id)
        regions = record.get("regions")
        if not isinstance(regions, list):
            raise ValueError("Expected a regions array: " + function_id)
        if regions:
            recorded.add(function_id)
        for region in regions:
            if not isinstance(region, dict) or not isinstance(region.get("id"), str) or not region["id"].strip():
                raise ValueError("Each region requires an ID: " + function_id)
            key = (function_id, region["id"])
            if key in seen:
                raise ValueError(f"Duplicate region {key[1]} in {key[0]}")
            seen.add(key)
            cached = (previous or {}).get(key)
            if cached and cached[0] == region:
                results.append(cached[1])
            else:
                results.append(evaluate_region(region, function, families, features, version))
    reusable = sum(region["reuse"] == "eligible" and region["status"] != "out_of_scope" for region in results)
    counts = Counter(region["status"] for region in results)
    matched = counts["matched"]
    return {
        "status": "region_matches",
        "regions": results,
        "summary": {
            "recorded_regions": len(results),
            "reusable_regions": reusable,
            "matched_regions": matched,
            "pending_regions": counts["pending"],
            "unmatched_regions": counts["unmatched"],
            "ineligible_regions": counts["ineligible"],
            "out_of_scope_regions": counts["out_of_scope"],
            "match_rate": matched / reusable if reusable else None,
            "functions_without_regions": [function_id for function_id in functions if function_id not in recorded],
        },
    }
