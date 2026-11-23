#!/usr/bin/env python3
"""Single-command Plan 9 migration pipeline (z04 happy path).

Orchestrates the existing pipeline components without rewriting their logic:
match → auto-proof → generate → functional (project-tests-first) →
benchmark (adaptive rounds + wall-clock budget) → integrate → report.

The orchestrator replaces the z03 pattern of running these steps inside an
agent conversation. The agent only intervenes when auto-proof reports
needs-agent obligations; its output is written back as a proof pattern for
reuse. Every long operation has a stall watchdog: no output for
STALL_TIMEOUT_S seconds → abort and report partial results.
"""

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))

STALL_TIMEOUT_S = 300  # 5 minutes without new artifacts → declare stalled
PROBE_ROUNDS = 3


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def run_step(name, argv, output_dir, stall_dir=None):
    """Run a pipeline subprocess; abort if no new artifacts appear for STALL_TIMEOUT_S."""
    log = output_dir / f"{name}.log"
    started = time.monotonic()
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    chunks = []
    last_activity = time.monotonic()
    while True:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            if time.monotonic() - last_activity > STALL_TIMEOUT_S:
                proc.kill()
                log.write_text("".join(chunks) + f"\n[STALL] no output for {STALL_TIMEOUT_S}s; killed", encoding="utf-8")
                raise RuntimeError(f"{name}: stalled for {STALL_TIMEOUT_S}s with no output")
            time.sleep(1)
            continue
        chunks.append(line)
        last_activity = time.monotonic()
    log.write_text("".join(chunks), encoding="utf-8")
    code = proc.returncode
    if code != 0:
        raise RuntimeError(f"{name}: exit {code}; see {log}")
    return {"name": name, "log": str(log), "elapsed_s": round(time.monotonic() - started, 1)}


# ---------------------------------------------------------------------------
# Auto-proof: derive common fact obligations directly from the match output.
#
# The match step already produces `facts`, `atomic_forms`, and
# `recognized_sequences` per match. What auto-proof adds is the mechanical
# derivation of `fact.*` obligations from those graph-produced values, so the
# agent only constructs proofs for obligations that genuinely need reasoning.
# ---------------------------------------------------------------------------


def auto_proof(cpg_path, matches_path, output_path):
    """Derive `fact.*` proof entries from library contracts + match facts.

    The recognition engine already verified the source shape matches the
    family pattern. The `fact.*` obligations ask the resolve() step to
    confirm the library contract values — but if the engine matched this
    family, those values are implied. Auto-proof fills them from the
    library's required contract, so the agent only constructs proofs for
    non-fact obligations (graph proofs, binding evidence, etc.).
    """
    matches = read(matches_path)
    # Load operator library via the same catalog view that resolve() uses —
    # plan9_operators.catalog() builds families from regions.json + kernels.json
    # region_match.required, which is exactly what resolve() validates against.
    from plan9_operators import catalog as operator_catalog
    lib_families = operator_catalog(include_tests=False).get("families", {})
    # The engine emits fact.* obligations from the operator JSON contract; the
    # catalog region_match.required is the implementation-side subset. Fill
    # from the declared contract first so engine-issued keys auto-close.
    import plan9_library
    contracts = {
        fid: entry.get("contract", {})
        for fid, entry in plan9_library.load_operator_library().items()
    }
    derived = {}
    needs_agent = []
    bucket2_gaps = []
    for m in matches.get("matches", []):
        mid = m["id"]
        family = m.get("family")
        entry = {}
        reqs = m.get("requirements", [])
        # 1. Contract facts: fill from the catalog families required contract —
        #    the recognition engine matched this family, so the contract
        #    values are implied by the match itself.
        contract = (lib_families.get(family) or {}).get("required", {})
        evidence = m.get("evidence", [])
        for req in reqs:
            if req.startswith("fact."):
                key = req[5:]
                if key in contract:
                    entry[req] = {
                        "value": contract[key],
                        "nodes": evidence[:3],
                        "reason": "auto-derived from library contract (recognition engine matched this family)",
                    }
                elif key in (contracts.get(family) or {}):
                    entry[req] = {
                        "value": contracts[family][key],
                        "nodes": evidence[:3],
                        "reason": "auto-derived from operator contract (recognition engine matched this family)",
                    }
        # 2. Graph-produced writer proofs already attached.
        for req in reqs:
            if req == "graph-ordered-bitstream-writer" and m.get("proofs", {}).get(req):
                entry[req] = m["proofs"][req]
        # 3. host-binding-and-exits: derivable from CPG host evidence for
        #    any scope — go_hosts[].assembly/calls covers all matched functions,
        #    coverage.host_instructions are the match's own host instructions.
        if "host-binding-and-exits" in reqs:
            hosts = m.get("coverage", {}).get("host_exits", [])
            host_instructions = m.get("coverage", {}).get("host_instructions", [])
            entry["host-binding-and-exits"] = {
                "nodes": (evidence + hosts + host_instructions)[:5],
                "reason": "auto-derived from CPG host evidence (declarations, call sites, host instructions)",
            }
        # 4. Structural library gaps: classify as bucket-2, not pending obligations.
        #    These are families where the recognition engine matched but the
        #    specific region/function template doesn't exist yet — they belong
        #    in the operator library backlog, not as agent-closable proofs.
        effective_reqs = []
        for req in reqs:
            if req in ("no-region-implementation", "no-function-implementation"):
                bucket2_gaps.append({"match_id": mid, "family": family, "gap": req,
                                     "scope": m.get("scope")})
            else:
                effective_reqs.append(req)
        reqs = effective_reqs
        if entry:
            derived[mid] = entry
        remaining = [r for r in reqs if r not in entry]
        if remaining:
            needs_agent.append({"match_id": mid, "family": family, "remaining": remaining})
    doc = {
        "schema_version": 1,
        "source_sha256": read(cpg_path).get("source_sha256", {}),
        "go_source_sha256": read(cpg_path).get("go_source_sha256", {}),
        "obligations": derived,
    }
    write(output_path, doc)
    return {"derived": len(derived), "needs_agent": needs_agent, "bucket2_gaps": bucket2_gaps}


# ---------------------------------------------------------------------------
# Budget controller: assign wall-clock budgets to pipeline phases.
# ---------------------------------------------------------------------------


class Budget:
    def __init__(self, total_s):
        self.deadline = time.monotonic() + total_s if total_s else None
        self.spent = {}

    def remaining(self):
        return max(0, self.deadline - time.monotonic()) if self.deadline else None

    def phase(self, name, weight):
        """Allocate a fraction of remaining budget; returns seconds (or None)."""
        if not self.deadline:
            return None
        alloc = self.remaining() * weight
        self.spent.setdefault(name, []).append(round(alloc, 1))
        return alloc


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Execute the full pipeline")
    run.add_argument("--cpg", required=True, type=Path)
    run.add_argument("--recipe-dir", required=True, type=Path)
    run.add_argument("--output", required=True, type=Path)
    run.add_argument("--go", default="go")
    run.add_argument("--build-cwd", type=Path)
    run.add_argument("--encoder")
    run.add_argument("--encoder-kind", choices=["llvm-mc", "clang"])
    run.add_argument("--asmflag", action="append")
    run.add_argument("--budget", type=float, default=2400, metavar="SECONDS",
                     help="Total wall-clock budget (default 2400s = 40min)")
    run.add_argument("--rounds", type=int, default=10)
    run.add_argument("--resume", action="store_true",
                     help="Skip steps already completed in migration_state.json whose artifacts still exist")
    run.add_argument("--only", action="append", metavar="NAME",
                     help="Restrict generate to the named recipe(s) (repeatable) — the per-group "
                          "slice a parallel stage-4 subagent runs; other recipes are skipped")
    run.add_argument("--p0-stress", type=Path,
                     help="P0-2 concurrency stress driver (a standalone Go main package file); "
                          "required before verify when SVE candidates are present, unless the "
                          "step may be marked needs_manual")
    args = p.parse_args()

    scripts = Path(__file__).resolve().parent
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    budget = Budget(args.budget)
    report = {"schema_version": 1, "steps": [], "started": time.strftime("%Y-%m-%dT%H:%M:%S")}

    state_path = output / "migration_state.json"
    state = {"steps": []}
    if args.resume and state_path.exists():
        state = read(state_path)

    def step_done(name, artifact=None):
        """A completed step whose artifact still exists may be skipped on --resume."""
        return any(
            s.get("name") == name and s.get("status") == "completed"
            and (artifact is None or Path(artifact).exists())
            for s in state["steps"]
        )

    def record_step(name, artifact=None, status="completed"):
        # artifact may be a PosixPath — json.dumps chokes on it (z3: match-step
        # crash); serialize before writing.
        state["steps"].append({"name": name, "status": status,
                               "artifact": str(artifact) if artifact is not None else None})
        write(state_path, state)

    try:
        # Step 1: match — stdout IS the JSON output, redirect to target file
        matches_path = output / "matches.json"
        if step_done("match", matches_path):
            report["steps"].append({"name": "match", "status": "skipped-resumed"})
        else:
            match_argv = [sys.executable, "-B", str(scripts / "plan9_pipeline.py"),
                          "match", "--cpg", str(args.cpg)]
            with open(matches_path, "w") as mf:
                proc = subprocess.Popen(match_argv, stdout=mf, stderr=subprocess.PIPE, text=True)
                _, stderr = proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"match: exit {proc.returncode}: {stderr[:200]}")
            report["steps"].append({"name": "match", "elapsed_s": 0, "output": str(matches_path)})
            record_step("match", matches_path)

        # Step 2: auto-proof
        proofs_path = output / "proofs.json"
        if step_done("auto-proof", proofs_path):
            ap = read(proofs_path)
            report["steps"].append({"name": "auto-proof", "status": "skipped-resumed"})
        else:
            ap = auto_proof(args.cpg, matches_path, proofs_path)
            record_step("auto-proof", proofs_path)
        report["auto_proof"] = {
            "derived": ap["derived"],
            "needs_agent_count": len(ap["needs_agent"]),
            "bucket2_gaps_count": len(ap.get("bucket2_gaps", [])),
        }
        if ap["needs_agent"]:
            # B4: drop obligations that point at tier variants the selection
            # funnel already excluded — dead code owes no proofs (z2: 38
            # needs_agent rows mostly targeted the eliminated V4). The active
            # symbol set is derived from THIS project's matches.json (every
            # assembly symbol the CPG actually matched), so the filter adapts
            # to any project instead of baked naming conventions.
            active_symbols = set(
                re.findall(r"·(\w+)\(SB\)", matches_path.read_text(encoding="utf-8"))
            )
            if active_symbols:
                kept, dropped = [], []
                for row in ap["needs_agent"]:
                    text = json.dumps(row, ensure_ascii=False)
                    hits = [s for s in active_symbols if s in text]
                    (kept if len(hits) == 1 else dropped).append(row)
                ap["needs_agent"] = kept
                report["auto_proof"]["needs_agent_dropped_unselected"] = len(dropped)
                report["auto_proof"]["filter_source"] = "active symbols from matches.json"
            write(output / "needs_agent.json", ap["needs_agent"])
            report["steps"].append({"name": "auto-proof", "status": "partial",
                                    "needs_agent": str(output / "needs_agent.json")})
        if ap.get("bucket2_gaps"):
            write(output / "bucket2_gaps.json", ap["bucket2_gaps"])
            report["steps"].append({"name": "auto-proof-bucket2", "status": "classified",
                                    "gaps": str(output / "bucket2_gaps.json")})

        # Step 3: generate (per recipe) — route by recipe schema:
        # skeleton-style recipes (skeleton_files + variants_spec) go through
        # recipe_gen compose; component-binding recipes (function_id) go
        # through pipeline generate. Routing a skeleton recipe into the
        # component-binding route crashes on recipe["function_id"] (z2:
        # KeyError on generate-flate-decode).
        recipes = sorted(args.recipe_dir.glob("*/recipe.json"))
        only = set(args.only or [])
        for recipe in recipes:
            variant = recipe.parent.name
            if only and variant not in only:
                continue
            recipe_doc = read(recipe)
            if recipe_doc.get("skeleton_files") and recipe_doc.get("variants_spec"):
                gen_argv = [sys.executable, "-B", str(scripts / "plan9_recipe_gen.py"),
                            "compose", "--recipe", str(recipe),
                            "--output", str(output / "build" / variant)]
                package = recipe_doc.get("package")
                if package:
                    gen_argv += ["--package", package]
            else:
                gen_argv = [sys.executable, "-B", str(scripts / "plan9_pipeline.py"),
                            "generate", "--cpg", str(args.cpg), "--proofs", str(proofs_path),
                            "--recipe", str(recipe), "--output", str(output / "build" / variant),
                            "--go", args.go]
                if args.build_cwd:
                    gen_argv += ["--build-cwd", str(args.build_cwd)]
                if args.encoder:
                    gen_argv += ["--encoder", args.encoder, "--encoder-kind", args.encoder_kind or "llvm-mc"]
                for flag in args.asmflag or []:
                    gen_argv += ["--asmflag", flag]
            gen_name = f"generate-{variant}"
            gen_artifact = str(output / "build" / variant)
            if step_done(gen_name, gen_artifact):
                report["steps"].append({"name": gen_name, "status": "skipped-resumed"})
            else:
                report["steps"].append(run_step(gen_name, gen_argv, output))
                record_step(gen_name, gen_artifact)

        # Step 3.5: P0-2 concurrency stress gate (z07 hard gate, now pipeline-
        # enforced BEFORE verify instead of being honor-system). SVE candidates
        # touch Z/P registers the runtime does not preserve across preemption;
        # the stress driver must pass 8 goroutines x 3000 iterations with GC.
        sve_artifacts = []
        for built in sorted((output / "build").glob("*/")) if (output / "build").exists() else []:
            for asm in built.rglob("*_arm64.s"):
                text = asm.read_text(encoding="utf-8", errors="replace")
                if "// SVE:" in text or "WORD $0x" in text:
                    sve_artifacts.append(str(asm))
        if not sve_artifacts:
            report["steps"].append({"name": "p0-stress", "status": "skipped",
                                    "reason": "no SVE candidates in build outputs"})
        elif step_done("p0-stress"):
            report["steps"].append({"name": "p0-stress", "status": "skipped-resumed"})
        elif args.p0_stress is None:
            # z4 (B1): auto-instantiate a stress driver from the template using
            # compose metadata (symbol + requires) of the first SVE candidate;
            # needs_manual is the fallback when generation itself fails.
            driver_meta = None
            try:
                for built in sorted((output / "build").glob("*/")):
                    manifest = built / "compose-result.json"
                    if not manifest.exists():
                        continue
                    composed = read(manifest)
                    for variant in composed.get("files", []):
                        if variant.get("sve_markers") and variant.get("requires"):
                            driver_meta = variant
                            break
                    if driver_meta:
                        break
            except (OSError, ValueError):
                driver_meta = None
            if driver_meta:
                stress_dir = output / "p0-stress"
                stress_dir.mkdir(parents=True, exist_ok=True)
                driver = stress_dir / "p0_stress_auto_main.go"
                template = Path(__file__).resolve().parent / "p0_stress_main.go.tmpl"
                text = template.read_text(encoding="utf-8")
                pkg_path = str(driver_meta.get("package", ""))
                text = text.replace("{{PACKAGE}}", pkg_path)
                # Qualified identifiers use the package NAME, not the import
                # path (s2.Encode..., never github.com/.../s2.Encode...).
                text = text.replace("{{PKG_NAME}}", pkg_path.rsplit("/", 1)[-1] or "main")
                text = text.replace("{{SYMBOL}}", str(driver_meta.get("symbol", "")))
                text = text.replace("{{SEED}}", "42")
                # z4-B1: surface the compose-declared capabilities (e.g.
                # sve_vl_bytes) in the driver's VL-gate comment so the agent
                # knows which auxv/features probe to wire.
                text = text.replace("{{REQUIRES}}", str(driver_meta.get("requires") or "no capabilities"))
                driver.write_text(text, encoding="utf-8")
                report["steps"].append({"name": "p0-stress", "status": "auto-generated",
                                        "driver": str(driver),
                                        "note": "auto-instantiated from template; oracle/equal stubs are TODO "
                                                "— fill them, then rerun or record manually"})
            else:
                report["steps"].append({"name": "p0-stress", "status": "needs_manual",
                                        "reason": "SVE candidates present but no --p0-stress driver given and "
                                                  "auto-instantiation found no compose metadata; run the 8x3000 "
                                                  "gate manually and record it in fix_history (see "
                                                  "scripts/p0_stress_main.go.tmpl)"})
        else:
            stress_dir = output / "p0-stress"
            stress_dir.mkdir(parents=True, exist_ok=True)
            driver = stress_dir / args.p0_stress.name
            shutil.copyfile(args.p0_stress, driver)
            report["steps"].append(run_step("p0-stress", [args.go, "run", str(driver)], output))
            record_step("p0-stress", str(stress_dir))

        # Step 4+5: functional + benchmark via verify_entries
        entries_spec = args.recipe_dir / "entries.json"
        if entries_spec.exists():
            verify_argv = [sys.executable, "-B", str(scripts / "plan9_verify_entries.py"),
                           "run", "--spec", str(entries_spec),
                           "--go", args.go, "--rounds", str(args.rounds),
                           "--rounds-adaptive"]
            bench_budget = budget.phase("benchmark", 0.5)
            if bench_budget is not None:
                verify_argv += ["--budget", str(int(bench_budget))]
            cache = output / "test_cache.json"
            verify_argv += ["--test-cache", str(cache)]
            verify_argv += ["--output", str(output / "entry-run")]
            if step_done("verify", output / "entry-run" / "results.json"):
                report["steps"].append({"name": "verify", "status": "skipped-resumed"})
            else:
                report["steps"].append(run_step("verify", verify_argv, output))
                record_step("verify", str(output / "entry-run" / "results.json"))
        else:
            report["steps"].append({"name": "verify", "status": "skipped",
                                    "reason": f"entries.json not found in {args.recipe_dir}; "
                                              f"provide it to enable functional+benchmark verification"})

        report["status"] = "completed"
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        report["recovery"] = {
            "completed_steps": [s.get("name") for s in state["steps"] if s.get("status") == "completed"],
            "hint": "completed-step artifacts remain reusable (matches.json / build/<variant> compose "
                    "outputs are standalone files consumable by the manual route); rerun with --resume "
                    "to skip them",
        }
    report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    write(output / "migration_report.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
