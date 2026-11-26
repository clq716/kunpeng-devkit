#!/usr/bin/env python3
"""Propose the migration source tier for multi-tier amd64 entries.

Reads the stage 4 CPG and match results, groups assembly functions into tier
variants by symbol suffix (ArchV<n>/V<n>), drops variants the Go host never
dispatches, and scores each surviving variant on the corpus coverage of its
matched rules. The output is a proposal: confirm the grouping, verify the
entry contract, then only deep-read the regions of the recommended tier.
"""

import argparse
import json
import re
from pathlib import Path

TIER_PATTERN = r"(?:ARCH)?V([1-4])$"

EXECUTABLE = "has-executable-forms"
IMPLEMENTATION_GAP = "implementation-gap"
CORPUS_GAP = "corpus-gap"
METADATA = "host-metadata"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def coverage_rows(path):
    """Rule id -> status from 'plan9_pipeline.py coverage' output (or raw atoms rows)."""
    if path is None:
        return {}
    doc = read(path)
    rows = doc.get("atoms", []) if isinstance(doc, dict) else doc
    require(isinstance(rows, list), "coverage atoms rows must be a list")
    return {row["id"]: row["status"] for row in rows if isinstance(row, dict) and "id" in row}


def function_name(fn):
    # The extractor models fn["symbol"] as an asmSymbol object {name, ...};
    # read the structured field first and keep name/id as true fallbacks.
    symbol = fn.get("symbol")
    return (symbol.get("name") if isinstance(symbol, dict) else symbol) or fn.get("name") or fn["id"]


def split_tier(name, tier_re):
    """Return (base_name, tier_digit or None) using the last pattern match."""
    hits = list(tier_re.finditer(name))
    if not hits:
        return name, None
    hit = hits[-1]
    return name[: hit.start()], int(hit.group(1))


def host_references(host, by_id, by_name):
    """Function ids a Go host declares or calls directly, with evidence levels.

    Returns (refs, evidence): refs is the union set used for reachability;
    evidence maps function id -> {"declarations": n, "calls": n} counting the
    two edge classes separately. A stub file declares every variant, so
    declaration-only wiring is weak evidence and must not by itself mark a
    variant as dispatched."""
    refs, evidence = set(), {}
    for target in host.get("assembly", []):
        if target in by_id:
            refs.add(target)
            row = evidence.setdefault(target, {"declarations": 0, "calls": 0})
            row["declarations"] += 1
    for call in host.get("calls", []):
        target = call.get("target")
        resolved = target if target in by_id else by_name.get(target)
        if resolved is not None:
            refs.add(resolved)
            row = evidence.setdefault(resolved, {"declarations": 0, "calls": 0})
            row["calls"] += 1
    return refs, evidence


def asm_call_edges(functions, valid_ids):
    """Assembly-internal direct calls: instruction callee edges."""
    edges = {}
    for fn in functions:
        targets = {
            ins["callee"]
            for block in fn.get("blocks", [])
            for ins in block.get("instructions", [])
            if ins.get("callee") in valid_ids
        }
        if targets:
            edges[fn["id"]] = targets
    return edges


def host_guards(host):
    """Deduplicated dispatch guards of one Go host, ordered by line."""
    seen, guards = set(), []
    for call in host.get("calls", []):
        for guard in call.get("lexical_guards", []):
            key = (guard.get("condition"), guard.get("line"))
            if key not in seen:
                seen.add(key)
                guards.append(
                    {
                        "condition": guard.get("condition"),
                        "branch": guard.get("branch"),
                        "line": guard.get("line"),
                    }
                )
    guards.sort(key=lambda g: (g["line"], g["condition"] or ""))
    return guards


def reachability(cpg, by_id, by_name):
    """Map every reachable function id to its wiring evidence.

    Returns (wired, call_wired): wired carries all reachable ids (any evidence
    level, used for candidate recall); call_wired carries only ids with at
    least one real call edge (dispatch-level evidence, used for verdicts).
    """
    edges = asm_call_edges(cpg.get("functions", []), set(by_id))
    wired, call_wired = {}, {}
    for host in cpg.get("go_hosts", []):
        refs, evidence = host_references(host, by_id, by_name)
        frontier = list(refs)
        seen = set(frontier)
        while frontier:
            current = frontier.pop()
            wired.setdefault(current, []).append(host["id"])
            row = evidence.get(current)
            if row and row["calls"]:
                call_wired.setdefault(current, []).append(host["id"])
            for nxt in edges.get(current, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    frontier.append(nxt)
    return wired, call_wired


def match_evidence(matches_doc, function_id):
    """Corpus ids, ISA targets and match records attributed to one function."""
    corpus, isa, records, matched = set(), set(), [], False
    for m in matches_doc.get("matches", []):
        if m.get("function_id") != function_id:
            continue
        matched = matched or m.get("status") == "matched"
        for template in m.get("templates", []):
            corpus.update(template.get("corpus_ids", []))
            if template.get("isa"):
                isa.add(template["isa"])
        records.append(
            {
                "match_id": m["id"],
                "scope": m.get("scope"),
                "status": m.get("status"),
                "coverage_kind": (m.get("coverage") or {}).get("kind"),
                "blocks": m.get("blocks", []),
            }
        )
    for row in matches_doc.get("atoms", []):
        if row.get("function_id") != function_id:
            continue
        for form in row.get("forms", []):
            corpus.update(form.get("corpus_ids", []))
    return corpus, isa, records, matched


def corpus_score(corpus, coverage_map):
    executable = implementation = corpus_gap = metadata = unmapped = 0
    for rule in corpus:
        status = coverage_map.get(rule)
        if status == EXECUTABLE:
            executable += 1
        elif status == IMPLEMENTATION_GAP:
            implementation += 1
        elif status == CORPUS_GAP:
            corpus_gap += 1
        elif status == METADATA:
            metadata += 1
        else:
            unmapped += 1
    decided = executable + implementation + corpus_gap
    ratio = round(executable / decided, 4) if decided else None
    return {
        "total": len(corpus),
        "executable": executable,
        "implementation_gap": implementation,
        "corpus_gap": corpus_gap,
        "host_metadata": metadata,
        "unmapped": unmapped,
        "e_ratio": ratio,
    }


def sort_key(variant):
    ratio = variant["corpus"]["e_ratio"]
    return (
        0 if variant["wired"] else 1,
        0 if variant["matched"] else 1,
        -(ratio if ratio is not None else -1),
        -variant["tier"],
    )


def build_variant(fn, tier, wired_hosts, call_hosts, matches_doc, coverage_map):
    corpus, isa, records, matched = match_evidence(matches_doc, fn["id"])
    wired = bool(wired_hosts)
    called = bool(call_hosts)
    # Evidence levels: "call" (a real call edge exists) outranks
    # "declaration" (stub /go:noescape lines only). dispatch_kind names what
    # the host uses to reach this function.
    if called:
        level, dispatch = "call", "direct"
    elif wired:
        level, dispatch = "declaration", "unresolved"
    else:
        level, dispatch = "unwired", "none"
    return {
        "function_id": fn["id"],
        "symbol": function_name(fn),
        "tier": tier,
        "wired": wired,
        "wired_from_hosts": sorted(set(wired_hosts)),
        "wiring": {
            "level": level,
            "declarations_from_hosts": wired and not called,
            "call_edges_from_hosts": sorted(set(call_hosts)) if called else [],
        },
        "dispatch_kind": dispatch,
        "matched": matched,
        "isa_targets": sorted(isa),
        "corpus": corpus_score(corpus, coverage_map),
        "regions_to_read": records,
        "recommendation": ("candidate" if called else "stub-orphan" if wired else "unwired"),
    }


def select(args):
    cpg = read(args.cpg)
    require(cpg.get("schema_version") == 1, "Unsupported CPG schema")
    matches_doc = read(args.matches)
    coverage_map = coverage_rows(args.coverage)
    try:
        tier_re = re.compile(args.tier_pattern)
    except re.error as exc:
        raise ValueError(f"bad --tier-pattern: {exc}") from exc
    require(tier_re.groups >= 1, "--tier-pattern needs group 1 for the tier digit")

    from plan9_library import validate_cpg_shape

    validate_cpg_shape(cpg)
    functions = cpg.get("functions", [])
    by_id = {fn["id"]: fn for fn in functions}
    by_name = {}
    for fn in functions:
        by_name.setdefault(function_name(fn), fn["id"])
    wired, call_wired = reachability(cpg, by_id, by_name)

    groups, tiered = {}, 0
    for fn in functions:
        base, tier = split_tier(function_name(fn), tier_re)
        if tier is None:
            continue
        tiered += 1
        groups.setdefault(base, []).append((fn, tier))

    entries, orphans, stub_orphans, singles = [], [], [], 0
    for base, members in sorted(groups.items()):
        tiers = {tier for _, tier in members}
        if len(members) < 2 or len(tiers) < 2:
            singles += 1
            continue
        reaching_hosts = sorted({host for fn, _ in members for host in wired.get(fn["id"], [])})
        call_hosts = sorted({host for fn, _ in members for host in call_wired.get(fn["id"], [])})
        if not reaching_hosts:
            orphans.append({"base": base, "members": [function_name(fn) for fn, _ in members]})
            continue
        # Stub-orphan group: reachable only through stub declarations, no real
        # call edge anywhere in the group. Excluded from tier proposals by
        # default and listed for confirmation instead of silently dropped.
        if not call_hosts:
            stub_orphans.append(
                {
                    "base": base,
                    "members": [function_name(fn) for fn, _ in members],
                    "declaration_only_hosts": reaching_hosts,
                    "action": "default-excluded; confirm dead variants or find indirect dispatch",
                }
            )
            continue
        for host in cpg.get("go_hosts", []):
            if host["id"] not in call_hosts or (args.entry and args.entry not in host.get("name", "")):
                continue
            variants = [
                build_variant(
                    fn, tier, wired.get(fn["id"], []), call_wired.get(fn["id"], []), matches_doc, coverage_map
                )
                for fn, tier in sorted(members, key=lambda item: function_name(item[0]))
            ]
            variants.sort(key=sort_key)
            recommended = next((v for v in variants if v["wiring"]["level"] == "call"), None)
            if recommended is not None:
                recommended["recommendation"] = "recommended"
            entries.append(
                {
                    "entry": host.get("name"),
                    "host_id": host["id"],
                    "package": host.get("package"),
                    "signature": host.get("signature"),
                    "dispatch_guards": host_guards(host),
                    "build": {"amd64_level": (cpg.get("build_context") or {}).get("amd64_level")},
                    "decision": "multi-tier",
                    "variants": variants,
                    "recommended_function": recommended["symbol"] if recommended else None,
                    "recommended_tier": recommended["tier"] if recommended else None,
                }
            )

    notes = []
    if coverage_map:
        notes.append("Corpus coverage joined from rule-coverage rows; host-metadata rules are excluded from e_ratio.")
    else:
        notes.append(
            "No --coverage input: ranked by wiring and match status only. Re-run 'plan9_pipeline.py coverage' for e_ratio."
        )
    if singles:
        notes.append(f"{singles} tier-suffixed function(s) had no sibling variant and were skipped as single-tier.")
    if orphans:
        notes.append("unwired_groups lists tier groups no Go host reaches: dead variants or indirect dispatch; confirm before discarding.")
    if stub_orphans:
        notes.append(
            "stub_orphans lists tier groups reachable only through stub declarations (no real call edge): "
            "excluded from proposals by default; confirm dead variants or trace indirect dispatch."
        )

    return {
        "schema_version": 1,
        "cpg_sha256": matches_doc.get("cpg_sha256"),
        "source_sha256": cpg.get("source_sha256"),
        "go_source_sha256": cpg.get("go_source_sha256"),
        "tier_pattern": args.tier_pattern,
        "coverage_joined": bool(coverage_map),
        "tiered_functions": tiered,
        "entries": entries,
        "stub_orphans": stub_orphans,
        "unwired_groups": orphans,
        "notes": notes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpg", type=Path, required=True, help="cpg.json from the stage 4 extractor")
    parser.add_argument("--matches", type=Path, required=True, help="matches.json from 'plan9_pipeline.py match'")
    parser.add_argument("--coverage", type=Path, help="rule-coverage.json from 'plan9_pipeline.py coverage'")
    parser.add_argument("--entry", help="only entries whose Go host name contains this substring")
    parser.add_argument(
        "--tier-pattern",
        default=TIER_PATTERN,
        help="regex with group 1 = tier digit, matched against assembly symbol names",
    )
    args = parser.parse_args()
    try:
        result = select(args)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"plan9 tier select: {exc}\n")


if __name__ == "__main__":
    main()
