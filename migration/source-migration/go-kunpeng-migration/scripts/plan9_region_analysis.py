"""Link CFG-derived regional facts to reusable kernel contracts."""

from plan9_candidate import WRAPPERS
import plan9_last_byte_proof as last_byte
from plan9_lookup_proof import prove_lookup
from plan9_migration_handoff import build_handoff
from plan9_prefix_proof import prove_prefix
import plan9_printable_proof as printable
from plan9_region_discovery import discover_regions
from plan9_region_match import evaluate_region, match_families
import plan9_signed_max_proof as signed_max
from plan9_templates import go_version
from plan9_workspace import matches_cfg_source
import plan9_word_prefix_proof as word_prefix


PROOFS = {
    "bounded-first-difference": prove_prefix,
    "indexed-lookup-and-ordered-writer": prove_lookup,
    last_byte.PATTERN: last_byte.prove_last_byte,
    printable.PATTERN: printable.prove_printable,
    signed_max.PATTERN: signed_max.prove_signed_max,
    word_prefix.PATTERN: word_prefix.prove_word_prefix,
}


def check_sources(cfg, functions, project_root):
    root = project_root.resolve()
    for file in sorted({function["file"] for function in functions}):
        source = (root / file).resolve()
        if root not in source.parents or source.suffix != ".s":
            raise ValueError("Invalid CFG assembly source: " + file)
        if not matches_cfg_source(source.read_bytes(), cfg.get("source_sha256", {}).get(file)):
            raise ValueError("Source SHA-256 differs from CFG: " + file)


def analyze_regions(catalog, cfg, scope, *, features=None, version=None, discovery=None):
    if discovery is None:
        discovery = discover_regions(cfg, scope)
    families = match_families(catalog)
    functions = {function["id"]: function for function in scope["functions"]}
    target = set(features) if features is not None else None
    toolchain = go_version(version) if version is not None else None
    regions = []
    for proposal in discovery["proposals"]:
        function = functions[proposal["function_id"]]
        proof = PROOFS[proposal["pattern"]](function, proposal)
        proof_blocks = {item["block"] for item in proof["evidence"] if "block" in item}
        blocks = [block for block in function["reachable_blocks"] if block in proof_blocks]
        if not blocks:
            blocks = proposal["regions"][0]["blocks"]
        # Eligibility here describes only the isolated computation. These inputs
        # never enter managed generation as a reviewed host-region record.
        proved = proof["proved_scope"] in ("chunk", "loop") and not proof["unresolved"]
        kernel = evaluate_region({
            "id": proposal["id"], "blocks": blocks,
            "reuse": "eligible" if proved else "pending",
            "semantic_facts": proof["semantic_facts"],
        }, function, families, target, toolchain)
        kernel.pop("reuse")
        vector_evidence = {}
        if not proved and any(region["role"] in {"vector-compare-loop", "indexed-lookup"}
                              for region in proposal["regions"]):
            # Discovery required both the source vector operation and its control-flow use.
            vector_evidence["vector_evidence"] = proposal["evidence"]
        regions.append({"pattern": proposal["pattern"], "source": proposal["source"],
                        **proof, **vector_evidence, "kernel_match": kernel, "host_status": "pending"})
    matched = [item for item in regions if item["kernel_match"]["status"] == "matched"]
    pending = [item for item in regions if item["kernel_match"]["status"] == "pending"]
    generatable = [item for item in matched if any(
        variant["status"] == "candidate" and variant["template_id"] in WRAPPERS
        for family in item["kernel_match"]["families"] for variant in family["variants"]
    )]
    return {
        "schema_version": 1, "status": "automatic_region_analysis", "regions": regions,
        "stage4_handoff": build_handoff(cfg, functions.values(), regions, WRAPPERS, features=target, version=version),
        "summary": {
            "scanned_functions": len(functions),
            "discovered_regions": len(regions),
            "discovered_functions": len({item["function_id"] for item in discovery["proposals"]}),
            "matched_kernel_regions": len(matched),
            "matched_kernel_functions": len({item["kernel_match"]["function_id"] for item in matched}),
            "pending_kernel_regions": len(pending),
            "pending_kernel_functions": len({item["kernel_match"]["function_id"] for item in pending}),
            "generatable_sve_kernel_regions": len(generatable),
            "generatable_sve_kernel_functions": len({item["kernel_match"]["function_id"] for item in generatable}),
        },
    }
