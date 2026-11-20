"""Execute discovered SVE generation jobs outside the candidate checkout."""

import fcntl
from contextlib import nullcontext
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from plan9_regional import checked_inspection, opportunities
from plan9_runtime import (ModelServiceError, model_runtime_input, model_selector, model_service, opencode_binary, provider_failure,
                           run_context, session_model, source_session, verify_worker)
from plan9_resources import (asm_symbol_name, catalog_identity, declared_sve_regions, region_search_terms,
                             symbol_text, workspace_word_constraint)
from plan9_stage41 import specialist_contract
from plan9_templates import Plan9Error
from plan9_workspace import WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json

SCRIPTS = Path(__file__).with_name("plan9_blocks.py").resolve().parent
PROGRESS_INTERVAL_SECONDS = 300
SVE_IDIOMS = "references/plan9-sve-idioms.md"


def selected_guidance(ws, observed, region):
    """Retrieve conditional advice using only this region, its children and their pinned instructions."""
    lines = set(region.get("source_lines", []))
    children = region.get("children", [])
    child_ids = {item["region_id"] for item in children}
    region_ids = child_ids | {region["region_id"]}
    records = [region, *children]
    if child_ids:
        records.extend(item for item in opportunities(observed) if item["region_id"] in child_ids)
    records.extend(item for item in (observed.get("discovery") or {}).get("proposals", [])
                   if item["id"] in region_ids)
    if observed.get("semantics"):
        reviewed = read_json(verify_ref(ws, observed["semantics"]))
        records.extend(item for item in reviewed.get("regions", []) if item["id"] in region_ids)
    evidence = " ".join(term for record in records for term in region_search_terms(record)).lower()
    selectors = {
        "first-mismatch": r"prefix|first[- _](?:mismatch|diff)|公共前缀|首差",
        "find-any-two": r"(?:find|last|scan)[- _]any[- _]?2|(?:first|last)[- _]of[- _]two|两个字节中任一",
        "overlapping-backreference": r"back[- _]?(?:ref|reference)|overlapping[- _]copy|回引",
        "widening-product": r"pmuludq|mul-even-u32|widening[- _](?:product|mul)|无符号宽乘",
        "grouped-permutation": r"v?perm(?:ps|pd)|pshufb|permutation|shuffle|table[- _]lookup|排列|查表",
        "ordered-float-reduction": r"dot[- _](?:f32|product)|(?:float|fp|f32|f64)[- _].{0,12}reduc|浮点归约|浮点点积",
    }
    wanted = {"vector-bounds-tail"} | {key for key, pattern in selectors.items() if re.search(pattern, evidence)}
    opcode_guidance = {"PMULUDQ": "widening-product", "VPMULUDQ": "widening-product",
                       "PSHUFB": "grouped-permutation", "VPSHUFB": "grouped-permutation",
                       "VPERMPS": "grouped-permutation", "VPERMPD": "grouped-permutation"}
    for line, code in observed["instructions"].items():
        if int(line) in lines:
            for statement in code.partition("//")[0].split(";"):
                words = statement.split(maxsplit=1)
                if words and words[0].upper() in opcode_guidance:
                    wanted.add(opcode_guidance[words[0].upper()])
    if wanted & {"first-mismatch", "find-any-two", "overlapping-backreference"}:
        wanted.add("predicate-branch-progress")
    catalog = (SCRIPTS.parent / SVE_IDIOMS).read_text(encoding="utf-8")
    items = []
    for key, paragraph in re.findall(r"(?m)^<!-- sve-guidance: ([\w-]+) -->\n([^\n]+(?:\n(?!\n)[^\n]+)*)", catalog):
        if key in wanted:
            items.append({"id": key, "sha256": hashlib.sha256(paragraph.encode()).hexdigest(), "text": paragraph})
    if len(items) != len(wanted) or {item["id"] for item in items} != wanted:
        raise WorkspaceError("Missing or duplicated SVE guidance in " + SVE_IDIOMS)
    return {"source": SVE_IDIOMS, "role": "reference_only", "items": items}


def guidance_receipt(guidance):
    items = []
    for item in guidance["items"]:
        if hashlib.sha256(item["text"].encode()).hexdigest() != item["sha256"]:
            raise WorkspaceError("SVE request guidance differs from its recorded text digest")
        items.append({"id": item["id"], "sha256": item["sha256"]})
    return {"source": guidance["source"], "role": guidance["role"], "items": items}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@lru_cache(maxsize=8)
def standalone_option(binary, modified):
    """Use a private OpenCode server when this installed CLI advertises it."""
    try:
        help_text = subprocess.run([binary, "--help"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return ["--standalone"] if help_text.returncode == 0 and re.search(
        rb"(?m)^\s*--standalone(?:\s|$)", help_text.stdout) else []


def root_directory(ws, active):
    root = ws.root / "asm_graph" / "sve-execution" / active["sha256"]
    if ws.path(root) != root or root.is_relative_to(ws.repo):
        raise WorkspaceError("Keep SVE jobs in the migration workspace, outside the checkout")
    return root


def command(ws, directory, name, argv, steps, *, env=None, stdin=None, cwd=None):
    stdout, stderr = directory / (name + ".stdout"), directory / (name + ".stderr")
    with stdout.open("xb") as out, stderr.open("xb") as err:
        try:
            started = time.monotonic()
            with subprocess.Popen(argv, cwd=cwd or directory, env=env or ws.env,
                                  stdin=subprocess.PIPE if stdin is not None else None,
                                  stdout=out, stderr=err) as process:
                pending_input = stdin
                while True:
                    try:
                        process.communicate(input=pending_input, timeout=PROGRESS_INTERVAL_SECONDS)
                        code = process.returncode
                        break
                    except subprocess.TimeoutExpired:
                        # communicate() resumes any pending write on the next call.
                        pending_input = None
                        elapsed = time.monotonic() - started
                        print(f"[stage4] {name} still running after {elapsed:.0f}s (pid={process.pid}). "
                              f"Continuing to wait. Logs {stdout}, {stderr}", file=sys.stderr, flush=True)
        except OSError as exc:
            err.write((str(exc) + "\n").encode())
            code = -1
    steps.append({"name": name, "argv": list(map(str, argv)), "exit_code": code,
                  "stdout": ref(ws, stdout), "stderr": ref(ws, stderr)})
    if name == "model":
        shared_error = provider_failure(stdout)
        if shared_error:
            raise ModelServiceError(shared_error)
    if code:
        raise WorkspaceError(f"{name} exited {code}: {stderr.read_text(errors='replace')[-2000:]}")
    return stdout


def loop_model_context(ws, observed, region, parent_tree, source, go):
    start, body = symbol_text(source.decode(), observed["symbol"])
    cfg = observed["scope"]["functions"][0]
    # Supply the actual Go declarations/callers, including the original dispatch
    # conditions and guard/continuation logic in their enclosing functions.
    pkg = Path(observed["file"]).parent
    name = observed["symbol"].removesuffix("(SB)").lstrip("·")
    token = re.compile(r"\b" + re.escape(name) + r"\b")
    host = {}
    files = {}
    listing = parent_tree if pkg == Path(".") else f"{parent_tree}:{pkg}"
    for filename in ws.git("ls-tree", "--name-only", listing).splitlines():
        if filename.endswith(".go") and not filename.endswith("_test.go"):
            path = str(pkg / filename)
            code = ws.git_bytes("cat-file", "blob", f"{parent_tree}:{path}").decode()
            files[filename] = code
            if token.search(code):
                host[path] = code
    host_locations = {}
    for role in ("caller", "continuation"):
        location = region.get("host_contract", {}).get(role)
        if location:
            path = location["file"]
            if path not in host:
                host[path] = ws.git_bytes("cat-file", "blob", f"{parent_tree}:{path}").decode()
            live = host[path].replace("\r\n", "\n")
            current = hashlib.sha256(live.encode()).hexdigest()
            host_locations[role] = {"stage2": location, "current": {"tree": parent_tree, "file": path,
                                    "sha256": current}, "unchanged": current == location["sha256"]}
    build = observed["context"].get("build_context", {})
    request = {"Symbol": name, "Files": files, "Goos": build.get("goos", "linux"),
               "Goarch": observed.get("goarch", "amd64"), "Tags": build.get("tags", [])}
    host_env = {k: v for k, v in ws.env.items() if k not in {"GOOS", "GOARCH", "GOROOT", "GOEXPERIMENT"}}
    host_env.update(GO111MODULE="off", GOFLAGS="", GOENV="off", GOWORK="off", GOTOOLCHAIN="local", CGO_ENABLED="0")
    parser = subprocess.run([go, "run", str(SCRIPTS / "plan9_go_declarations.go"), "--abi-dependencies"],
                            env=host_env, input=json.dumps(request), text=True, capture_output=True, timeout=120)
    if parser.returncode:
        raise WorkspaceError("Could not read source ABI types with the locked Go SDK: " + parser.stderr.strip())
    return {"source_function": {"first_line": start, "lines": body}, "caller_sources": host,
            "package_abi_declarations": json.loads(parser.stdout) or [],
            "host_locations": host_locations,
            "cfg": {"entry": cfg["entry"], "edges": cfg["edges"], "gaps": cfg["gaps"],
                    "blocks": {block["id"]: [item["line"] for item in block["instructions"]]
                               for block in cfg["blocks"]}},
            "target_features": observed["context"]["features"], "go_version": observed["context"]["go_version"]}


def scoped_semantics(review, region):
    """A read-only child review cannot remove writes from its enclosing source CFG."""
    if region.get("scope") != "complete_loop":
        return review
    writes = [row for row in region.get("effects", []) if row["kind"] == "write"]
    contract = review.get("contract", {})
    facts = contract.get("semantic_facts", {})
    if not writes or facts.get("effects", {}).get("value") != "read-only":
        return review
    evidence = {"value": "writes-memory", "evidence": "Source CFG destination-memory writes inside this loop",
                "source_lines": sorted({row["line"] for row in writes})}
    return {**review, "contract": {**contract, "semantic_facts": {**facts, "effects": evidence}},
            "scope_conflict": {"superseded_effect_claim": facts["effects"],
                               "scope": region["region_id"], "resolved_by": "source CFG"}}


def invoke_model(ws, directory, record, prompt_path):
    """Run the sealed model and attest the assistant messages that returned source."""
    runtime = record.get("runtime_context")
    parent = run_context(ws.root, runtime)[1]["parent"] if runtime else None
    with model_service(ws.root, runtime, directory / "model.stdout") if runtime else nullcontext():
        binary = opencode_binary() if parent else os.environ.get("PLAN9_SVE_OPENCODE") or shutil.which("opencode")
        if not binary:
            installed = Path.home() / ".opencode/bin/opencode"
            binary = str(installed) if installed.is_file() else "opencode"
        # Inline config takes precedence over project settings. This source-only
        # child needs no tools, write access or terminal interaction.
        config = json.loads(ws.env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        config["permission"] = {"*": "deny"}
        env = {**ws.env, "OPENCODE_CONFIG_CONTENT": json.dumps(config), "PLAN9_SVE_MODEL_CHILD": "1"}
        # The selected DeepSeek/provider configuration may be per checkout. Source-only
        # generation still runs in the separate job directory.
        if not env.get("OPENCODE_CONFIG"):
            for filename in ("opencode.json", "opencode.jsonc"):
                settings = ws.repo / filename
                if settings.is_file():
                    env["OPENCODE_CONFIG"] = str(settings)
                    break
        executable = shutil.which(binary)
        options = (standalone_option(executable, Path(executable).stat().st_mtime_ns)
                   if executable and Path(executable).name == "opencode" else [])
        argv = [binary, *options, "run", "--format", "json"]
        model = model_selector(parent["model"]) if parent else os.environ.get("PLAN9_SVE_MODEL")
        if model:
            argv += ["--model", model]
        argv += ["--file", str(prompt_path), "Return the two source strings requested in the attachment."]
        raw = command(ws, directory, "model", argv, record["commands"], env=env, stdin=b"")
        if parent:
            session, messages = source_session(raw)
            worker = session_model(session, message_ids=messages, binary=binary, env=env)
            verify_worker(raw, worker, parent)
            record["model_execution"] = worker
    return raw


def archived_model(ws, source, record):
    """Use a real prior worker only when its original request and sealed inputs match."""
    historical = read_json(verify_ref(ws, source))
    if historical.get("model_replay"):
        raise WorkspaceError("Reference the original source-producing model receipt directly")
    old = read_attempt(ws, source)
    immutable = ("runtime_context", "parent_tree", "source", "toolchain", "function_id", "region_digest",
                 "scope", "isa", "business_entries", "word_constraint", "word_scope")
    commands = old["commands"]
    generator_rejected = (old["status"] == "generation_failed" and len(commands) == 2 and
                          commands[1]["name"] == "generate" and commands[1]["exit_code"] != 0)
    if (not record.get("runtime_context") or (old["status"] != "generated" and not generator_rejected)
            or any(old[k] != record[k] for k in immutable) or old["commands"][0]["name"] != "model"
            or old["commands"][0]["exit_code"] or not old.get("model_execution")):
        raise WorkspaceError("Archived model source belongs to a different sealed generation request")
    def semantic_request(attempt):
        text = verify_ref(ws, attempt["model_request"]).read_text()
        instructions, raw = text.rsplit("\n", 1)
        context = json.loads(raw)
        plan = read_json(verify_ref(ws, attempt["resource_plan"]))
        # Resealing after an emitter change assigns a new resource reference,
        # revision and generated symbol. All semantic and model inputs must match.
        metadata = {"resource_plan": attempt["resource_plan"], "revision": plan["revision"],
                    "candidate_id": plan["candidate_id"], "symbol": plan["generation"]["function"]}
        if any(context.pop(k) != value for k, value in metadata.items()):
            raise WorkspaceError("Archived worker metadata differs from its own frozen plan")
        return instructions, context
    if semantic_request(old) != semantic_request(record):
        raise WorkspaceError("Archived source-producing model saw different instructions, resources or integration requirements")
    return old


def replay_request_lineage(ws, record):
    """Rebuild a donor's real corrective prompt before comparing the entire source request."""
    path = ws.env.get("PLAN9_REUSE_MODEL_ATTEMPT")
    previous = record.get("previous_attempt")
    if not path or not record.get("runtime_context"):
        return None, previous
    source = ref(ws, ws.path(path))
    original = read_attempt(ws, source)
    if (original.get("region_id"), original.get("function_id")) != (record["region_id"], record["function_id"]):
        return None, previous
    if original.get("model_replay"):
        raise WorkspaceError("Reference the original source-producing model receipt directly")
    correction = original.get("previous_attempt")
    if previous and previous != correction:
        raise WorkspaceError("The current generation failure differs from the archived worker's corrective input")
    return source, correction


def assembler_examples(goroot, diagnostic):
    """Show real operand spellings from the locked SDK after a mnemonic error."""
    from difflib import get_close_matches

    missing = sorted(set(re.findall(r'unrecognized instruction "([A-Za-z][A-Za-z0-9.]*)"',
                                    diagnostic.replace('\\"', '"'))))
    if not goroot or not missing:
        return {}
    directory = Path(goroot) / "src/cmd/asm/internal/asm/testdata"
    samples = {}
    for name in ("arm64enc.s", "arm64.s"):
        path = directory / name
        if not path.is_file():
            continue
        for line_no, line in enumerate(path.read_text().splitlines(), 1):
            text = line.partition("//")[0].strip()
            match = re.fullmatch(r"([A-Z][A-Z0-9.]*)\s+(.+)", text)
            if match and len(samples.setdefault(match[1], [])) < 2:
                samples[match[1]].append({"instruction": text, "source": name, "line": line_no})
    return {op: [item for near in get_close_matches(op, samples, n=3, cutoff=0.65)
                 for item in samples[near]] for op in missing}


def model_recipe(ws, directory, observed, region, record, symbol, package, parent_tree, guidance):
    # The child returns source text only. The parent owns every file and invokes
    # the locked assembler. An isolated cwd also avoids loading the migration skill recursively.
    evidence = region.get("evidence", [])
    lines = set(region.get("source_lines", [])) or {item["line"] for item in evidence
                if isinstance(item, dict) and "line" in item}
    instructions = observed["instructions"]
    excerpt = {line: text for line, text in instructions.items() if not lines or int(line) in lines}
    context = {"function_id": observed["id"], "region": region, "instructions": excerpt,
               "symbol": symbol, "package": package, "business_entries": record["business_entries"]}
    if record.get("model_request_schema") == 3:
        context["measured_runtime"] = model_runtime_input(ws.root, record["runtime_context"])
    from plan9_regional import regional_resources
    frozen = read_json(verify_ref(ws, record["resource_plan"]))
    function = next(row for row in frozen["functions"] if row["id"] == observed["id"])
    inventory = regional_resources(observed, region, ws)
    if digest(inventory) != record["regional_resources_sha256"]:
        raise WorkspaceError("Regional resource inventory changed before specialist delegation")
    context.update(inventory)
    context.update(resource_plan=record["resource_plan"], candidate_id=frozen["candidate_id"],
                   revision=frozen["revision"], planned_slots=frozen["generation"]["blocks"],
                   dispositions=function["resources"], model_gaps=function["model_gaps"])
    bound = record.get("model_slot_schema") == 1
    if bound:
        from plan9_model_slots import plan_slots
        context["slot_contract"] = plan_slots(function, context["planned_slots"], inventory)
    if record.get("sve_specialist"):
        context["sve_specialist"] = specialist_contract(ws, record["sve_specialist"])
    if guidance:
        context["sve_guidance"] = guidance
    if observed.get("semantics"):
        context["semantics"] = scoped_semantics(read_json(verify_ref(ws, observed["semantics"])), region)
    source = ws.git_bytes("cat-file", "blob", f"{parent_tree}:{observed['file']}")
    if hashlib.sha256(source).hexdigest() != observed["source_sha256"]:
        raise WorkspaceError("Model source differs from the inspected Git blob")
    loop_scope = region.get("scope") in ("complete_loop", "loop_block")
    if lines and not loop_scope:
        code = source.decode().splitlines()
        context["source_context"] = {n: code[n-1] for n in sorted({n for line in lines
                                     for n in range(max(1, line-5), min(len(code), line+5)+1)})}
    vector = region.get("isa", "sve") == "sve"
    if loop_scope:
        context.pop("instructions")  # The complete pinned TEXT carries each instruction once.
        context.update(loop_model_context(ws, observed, region, parent_tree, source, frozen["go"]))
    replay, previous = replay_request_lineage(ws, record)
    if previous:
        failure = read_attempt(ws, previous)
        if failure["status"] != "generation_failed":
            raise WorkspaceError("A corrective model request must reference the actual rejected generation")
        last = failure["commands"][-1]
        correction = {"receipt": previous, "failed_command": last["name"], "exit_code": last["exit_code"],
                      "error": failure["error"], "stderr": verify_ref(ws, last["stderr"]).read_text(errors="replace")[-4000:]}
        if last["name"] == "generate":
            correction["stdout"] = verify_ref(ws, last["stdout"]).read_text(errors="replace")[-4000:]
            examples = assembler_examples(frozen["toolchain"].get("goroot"),
                                           correction["stderr"] + correction["stdout"] + failure["error"])
            if examples:
                correction["sdk_spelling_examples"] = examples
        model_step = next((step for step in failure["commands"] if step["name"] == "model"), None)
        if model_step:
            events = verify_ref(ws, model_step["stdout"]).read_text(errors="replace").splitlines()
            parts = [json.loads(line) for line in events if line.startswith("{")]
            previous_text = "".join((event.get("part") or event).get("text", "") for event in parts
                                    if event.get("type") == "text")
            if previous_text:
                correction["previous_model_output"] = previous_text
                correction["model_stdout"] = model_step["stdout"]
        context["previous_attempt"] = correction
    task = ("Implement this complete hot loop as one bounded callable ARM64 assembly routine. "
            "Consume multiple work units, perform the parent's state and output commits in source order, "
            "and return the exact consumed/written progress and continuation state on every exit. "
            "An implementation of the child alone cannot satisfy this contract. "
            if region.get("scope") == "complete_loop" else
            "Produce the smallest callable bounded Go ARM64 assembly kernel for this specific source region. ")
    if "sve_specialist" in context:
        task += "Execute the Stage 4.1 SVE specialist's generation instructions in sve_specialist.instructions. "
    if vector:
        task += ("Use SVE lanes on the identified data. For each actual SVE instruction emit a separate "
                 "// SVE: <GNU AArch64 instruction> line. This marker emits the instruction itself, so omit any "
                 "second mnemonic or WORD for the same operation. Keep ordinary branches in Go Plan 9 syntax. "
                 "Apply the supplied sve_guidance only where the pinned region and its caller satisfy its "
                 "conditions. Honor the source bounds and continuation state at the planned business entries. "
                 "Consulting guidance does not count as generating a template or mapping. ")
    else:
        task += f"Use the planned {region.get('isa', 'scalar')} ARM64 implementation. "
    if "measured_runtime" in context:
        task += ("Use only the target features verified in measured_runtime. Its sve_vl_bytes is the measured "
                 "process VL in bytes; bound every vector access and report exact active-lane progress on tails. ")
    if bound:
        task += ("Each slot_contract row already freezes the instance ID, template, source positions and operand schema. "
                 "Place one // BLOCK: <id> INSIDE the TEXT exactly where that computation executes; "
                 "assembly order follows dataflow and branch targets. The marker emits the ENTIRE reusable block from "
                 "reusable_blocks[].assembly, including its internal labels. Supply just the marker between the "
                 "surrounding computations. Additional instructions for the same source row would execute twice. "
                 "Return a slot_bindings JSON object keyed by instance ID, or put its JSON object after the inline marker. "
                 "For EACH ID supply bindings (target registers/immediates/labels by role), live_registers, live_flags, "
                 "conditions_checked (the listed condition keys and real evidence). For repeated facts you may supply "
                 "shared_conditions and use @key as the condition value. The tool fills id, template_id, source and recipe order. "
                 "Implement the remaining sealed model gaps and host glue, preserving bounds and continuation. ")
    else:
        task += ("Use exactly the planned_slots in order as // BLOCK: instanceName slots in asm and instances "
             "in the blocks JSON array. Each instance requires id, template_id, bindings, conditions_checked, "
             "live_registers and live_flags. Repeated template IDs require source.source_lines per slot. "
             "Implement only the sealed model_gaps and host glue. "
             "Reference-only mapping hits supply context. Preserve bounds and ordinary Go continuation. ")
    if previous:
        task += "Correct the failure shown in previous_attempt and return a complete corrected implementation. "
    shape = ('Return one JSON object containing "asm", "go" and the required slot bindings.' if bound else
             'Return exactly one JSON object with string fields "asm" and "go".')
    prompt = task + "\n" + shape + """ No tools. No prose.
asm is Go Plan 9 with #include "textflag.h", TEXT ·{{FUNCTION}}(SB), NOSPLIT, $frame-args and ordinary branches.
Use the Go ABI0 calling convention. Honor bounds, tail and side effects. No raw WORD or external calls.
go is package {{PACKAGE}} and a matching bodyless Go declaration with named parameters/results.
Every ABI0 FP operand must use the identifier from that Go declaration and its ARM64 stack offset.
Use allocated local workspace; the compiler saves LR at hardware SP+0 and may save FP below SP.
The caller will validate the host contract and dispatch before integration.
""" + json.dumps(context, ensure_ascii=False)
    prompt_path = directory / "request.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    record["model_request"] = ref(ws, prompt_path)
    if replay:
        old = archived_model(ws, replay, record)
        record.update(model_replay=replay, model_execution=old["model_execution"])
        record["commands"].append(old["commands"][0])
        raw = verify_ref(ws, old["commands"][0]["stdout"])
    else:
        raw = invoke_model(ws, directory, record, prompt_path)
    chunks = []
    for line in raw.read_text(errors="replace").splitlines():
        if not line.lstrip().startswith("{"):
            continue
        event = json.loads(line)
        if event.get("type") == "text":
            chunks.append((event.get("part") or event).get("text", ""))
    payload = "".join(chunks).strip()
    if payload.startswith("```"):
        payload = re.sub(r"^```(?:json)?\s*|\s*```$", "", payload)
    if not payload:
        raise WorkspaceError("OpenCode returned no candidate source; inspect the model log")
    draft = json.loads(payload)
    if not isinstance(draft, dict) or not all(isinstance(draft.get(k), str) and draft[k].strip() for k in ("asm", "go")):
        raise WorkspaceError("Expected Go declaration and Plan 9 source from OpenCode")
    if bound:
        from plan9_model_slots import bind_slots
        draft["asm"], blocks = bind_slots(draft, context["slot_contract"])
    else:
        blocks = draft.get("blocks", [])
    allowed = {item["id"] for item in context.get("reusable_blocks", [])}
    if not isinstance(blocks, list) or any(not isinstance(item, dict) or item.get("template_id") not in allowed
                                           for item in blocks):
        raise WorkspaceError("Loop recipe used a block outside the inspected resource inventory")
    if [slot["template_id"] for slot in blocks] != context["planned_slots"]:
        raise WorkspaceError("Returned resource slots differ from the sealed plan; record an alternative under a new revision")
    if vector and not blocks and not re.search(r"(?m)^\s*// SVE:\s*\S", draft["asm"]):
        raise WorkspaceError("Expected Go and Plan 9 source with actual SVE instruction markers")
    for suffix in ("asm", "go"):
        (directory / ("kernel." + suffix + ".in")).write_text(draft[suffix], encoding="utf-8")
    recipe = directory / "recipe.json"
    write_json(recipe, {"schema_version": 1, "route": "plan9", "blocks": blocks,
                        **({"model_callable": {"source_symbol": asm_symbol_name(observed["symbol"])},
                            "model_frame_operands": 1, "model_frame_writes": 1}
                           if record.get("model_callable") else {}),
                        **({"model_scope": region["scope"]} if loop_scope else {}),
                        "asm_source": "kernel.asm.in", "go_source": "kernel.go.in"})
    return recipe


def emitted_resources(ws, attempt, plan, *, current_catalog=True):
    """Locate each tool-emitted slot. Delivery separately verifies its use in the integrated tree."""
    from plan9_blocks import assembly_fragment, expand_block, DEFAULT_BLOCKS
    from plan9_resources import RULE_OPCODES, verify_rule_immediates

    manifest = read_json(verify_ref(ws, attempt["manifest"]))
    if (manifest.get("resource_plan") or {}).get("sha256") != attempt["resource_plan"]["sha256"]:
        raise WorkspaceError("Generator manifest identifies another resource plan")
    assembly, = [file for file in attempt["outputs"] if file["path"].endswith(".s")]
    lines = verify_ref(ws, assembly).read_text().splitlines()
    result = []
    slots = list(manifest.get("blocks", []))
    if slots and attempt.get("model_slot_schema") == 1:
        from plan9_model_slots import verify_sites
        verify_sites(lines, slots)
    by_id = {asset["id"]: asset for asset in read_json(DEFAULT_BLOCKS / "index.json")["templates"]} if slots and current_catalog else {}
    for function in plan["functions"]:
        for category, decisions in function["resources"].items():
            for row in decisions:
                if row["status"] != "use":
                    continue
                use = {"function_id": function["id"], "category": category, "id": row["id"],
                       "source_lines": row.get("covered_source_lines") or row.get("source_lines", []),
                       "generated": assembly}
                if category == "templates":
                    if manifest.get("template_id") != row["id"]:
                        raise WorkspaceError("Manifest omitted the adopted whole-function template")
                else:
                    block_id = row.get("block_id", row["id"])
                    options = [slot for slot in slots if slot["template_id"] == block_id]
                    # Repeated variants need an explicit source location to tell their instances apart.
                    if len(options) > 1:
                        options = [slot for slot in options if (slot.get("source") or {}).get("source_lines") == use["source_lines"]]
                    if len(options) != 1:
                        raise WorkspaceError("Identify a distinct emitted slot for " + row["id"] + " at " + str(use["source_lines"]))
                    slot, = options
                    anchor = slot.get("source") or {}
                    if "source_lines" in anchor and anchor["source_lines"] != use["source_lines"]:
                        raise WorkspaceError("Emitted slot was bound to different source instructions")
                    slots.remove(slot)
                    span = slot["emitted"]
                    code = assembly_fragment("\n".join(lines[span["first_line"] - 1:span["last_line"]]))
                    if hashlib.sha256(code.encode()).hexdigest() != span["sha256"]:
                        raise WorkspaceError("Emitted slot hash differs from the assembly")
                    if category == "mappings" and current_catalog:
                        expected, _ = expand_block(DEFAULT_BLOCKS, by_id[block_id], slot)
                        verify_rule_immediates(block_id, row["source_forms"], slot["bindings"])
                        if assembly_fragment(expected) != code:
                            raise WorkspaceError("Emitted mapping differs from its verified slot bindings")
                        ops = {line.split()[0] for line in code.splitlines()}
                        for form in row["source_forms"]:
                            opcode = RULE_OPCODES.get((row["id"], form["text"].split()[0]))
                            if opcode and opcode not in ops:
                                raise WorkspaceError("Emitted mapping requires " + opcode)
                    use.update(instance_id=slot["id"], emitted=span)
                result.append(use)
    if slots:
        raise WorkspaceError("Generated assembly contains unplanned resource slots")
    return result


def verify_outputs(ws, record, directory):
    manifest_path = verify_ref(ws, record["manifest"])
    if manifest_path.parent != directory / "kernel" or not manifest_path.name.endswith("_plan9_manifest.json"):
        raise WorkspaceError("SVE generator manifest belongs to another attempt")
    manifest = read_json(manifest_path)
    refs = {Path(item["path"]).name: item for item in record["outputs"]}
    isa = record.get("isa", "sve")
    encoding = manifest.get("encoding") or {}
    if ((encoding.get("mode") not in ("native", "word") if isa == "sve" else bool(encoding))
            or manifest.get("validation", {}).get("assembly") != "passed"
            or manifest.get("go") != record["toolchain"]
            or not any(name.endswith("_arm64.s") for name in refs)
            or not any(name.endswith("_arm64.go") for name in refs)
            or manifest["outputs"] != {name: item["sha256"] for name, item in refs.items()}):
        raise WorkspaceError("Expected a successfully assembled SVE kernel for the inspected Go toolchain")
    for item in refs.values():
        if verify_ref(ws, item).parent != directory / "kernel":
            raise WorkspaceError("SVE job output is outside its generator directory")
    if record.get("model_callable"):
        from plan9_callable import bind_callable
        plan = read_json(verify_ref(ws, record["resource_plan"]))
        generation = plan["generation"]
        symbol, package = generation["function"], generation["package"]
        source = next(f for f in plan["functions"] if f["id"] == record["function_id"])["symbol"]
        source = asm_symbol_name(source)
        planned = asm_symbol_name(plan["first_entry"]["implementation"]["symbol"])
        proof = manifest.get("callable") or {}
        if (planned != symbol or proof.get("package") != package or proof.get("function") != symbol
                or proof.get("source_symbol") != source or proof.get("returned_symbol") not in {source, symbol}
                or not proof.get("object_text", "").endswith("." + symbol)):
            raise WorkspaceError("Generated callable does not attest the frozen first-entry symbol and package")
        asm, = [verify_ref(ws, item) for name, item in refs.items() if name.endswith("_arm64.s")]
        decl, = [verify_ref(ws, item) for name, item in refs.items() if name.endswith("_arm64.go")]
        recipe = read_json(verify_ref(ws, record["recipe"]))
        version = recipe.get("model_frame_operands")
        if recipe.get("model_frame_writes") != proof.get("frame_writes"):
            raise WorkspaceError("Generated callable omitted the planned object frame-store check")
        if version != proof.get("frame_operands"):
            raise WorkspaceError("Generated callable does not retain the planned ABI0 frame check")
        bind_callable(asm.read_text(), decl.read_text(), package, symbol, record["toolchain"]["path"],
                      check_frame=version == 1)


def require_measured_model_request(ws, receipt_ref, runtime_ref):
    """Only a worker that actually received the measured target can close a model-generated slot."""
    record = read_attempt(ws, receipt_ref)
    if record.get("runtime_context") != runtime_ref or not runtime_ref:
        raise WorkspaceError("Candidate does not belong to the required measured runtime")
    frozen = read_json(verify_ref(ws, record["resource_plan"]))
    generation = frozen["generation"]
    model_call = any(step["name"] == "model" for step in record["commands"])
    if not model_call and (generation["mode"] != "compose" or generation.get("recipe")):
        return
    if not model_call or record.get("model_request_schema") != 3:
        raise WorkspaceError("regenerate_with_measured_runtime: the source-producing worker did not receive the measured target")
    # read_attempt has checked the request's owner, argv and full input against
    # the kernel probe. A reused message must also have seen that exact input.
    if record.get("model_replay"):
        original = read_attempt(ws, record["model_replay"])
        if original.get("model_request_schema") != 3 or original.get("runtime_context") != runtime_ref:
            raise WorkspaceError("regenerate_with_measured_runtime: the original worker lacks measured target evidence")


def read_attempt(ws, reference):
    path = verify_ref(ws, reference)
    record = read_json(path)
    job_path = verify_ref(ws, record["job"])
    spec = read_json(job_path)
    identity = spec["identity"]
    expected_group = root_directory(ws, identity["task_plan"]) / "jobs" / digest(identity)
    if (job_path != path.parent / "job.json" or path.parent.parent != expected_group
            or record["inspection"] != spec["inspection"] or any(record[k] != v for k, v in identity.items())):
        raise WorkspaceError("The attempted SVE job differs from its scheduled region")
    verify_ref(ws, record["inspection"])
    steps = record.get("commands")
    if not isinstance(steps, list) or not steps:
        raise WorkspaceError("SVE attempt needs actual command logs")
    if [step.get("name") for step in steps] not in (["generate"], ["model"], ["model", "generate"]):
        raise WorkspaceError("SVE capture requires a generator or a source-producing model command")
    if identity.get("resource_plan"):
        frozen = read_json(verify_ref(ws, identity["resource_plan"]))
        if any(frozen[k] != identity[k] for k in ("candidate_id", "revision", "task_plan", "task_id", "parent_tree")):
            raise WorkspaceError("Attempt identity differs from the sealed candidate revision")
        plan = read_json(verify_ref(ws, identity["task_plan"]))
        specialist = plan.get("sve_specialist") if identity.get("isa", "sve") == "sve" else None
        if record.get("sve_specialist") != specialist or identity.get("sve_specialist") != specialist:
            raise WorkspaceError("Candidate differs from the Stage 4.1 specialist bound to the task plan")
        if specialist:
            specialist_contract(ws, specialist)
        if frozen["inspection"] != record["inspection"]:
            raise WorkspaceError("Attempt uses a different resource inspection")
        if record.get("recipe"):
            verify_ref(ws, record["recipe"])
    if identity.get("model_request_schema") in (1, 2, 3):
        if not isinstance(record.get("model_request"), dict):
            raise WorkspaceError("Missing archived request for the source-producing model command")
        request = verify_ref(ws, record["model_request"])
        model = steps[0]
        owned_request = request
        if record.get("model_replay"):
            old = archived_model(ws, record["model_replay"], record)
            owned_request = verify_ref(ws, old["model_request"])
            if old["commands"][0] != model or old["model_execution"] != record["model_execution"]:
                raise WorkspaceError("Replayed source must retain its original command and attested worker")
        if (request != path.parent / "request.txt" or model["name"] != "model" or
                model.get("argv", [])[-3:-1] != ["--file", str(owned_request)]):
            raise WorkspaceError("Model command and archived request do not belong to this attempt")
        context = json.loads(request.read_text(encoding="utf-8").rsplit("\n", 1)[-1])
        specialist = identity.get("sve_specialist")
        if context.get("sve_specialist") != (specialist_contract(ws, specialist) if specialist else None):
            raise WorkspaceError("Source-producing model did not receive its frozen Stage 4.1 specialist instructions")
        if identity.get("model_request_schema") == 3 and context.get("measured_runtime") != model_runtime_input(
                ws.root, identity.get("runtime_context")):
            raise WorkspaceError("Model request omitted or changed the measured target, probe or parent model")
        if identity.get("model_request_schema") in (2, 3) and any(
                context.get(k) != identity[k] for k in ("candidate_id", "revision", "resource_plan")):
            raise WorkspaceError("Model request was not made under this candidate plan")
        if identity.get("model_request_schema") in (2, 3):
            keys = identity["regional_resource_keys"]
            function = next(row for row in frozen["functions"] if row["id"] == identity["function_id"])
            if (digest({key: context[key] for key in keys}) != identity["regional_resources_sha256"]
                    or context.get("dispositions") != function["resources"] or context.get("model_gaps") != function["model_gaps"]
                    or context.get("planned_slots") != frozen["generation"]["blocks"]):
                raise WorkspaceError("Archived delegation changed the resource inventory, planned uses or model scope")
            if identity.get("model_slot_schema") == 1:
                from plan9_model_slots import plan_slots
                if context.get("slot_contract") != plan_slots(function, context["planned_slots"], context):
                    raise WorkspaceError("Archived instance IDs or operand contracts differ from the sealed plan")
        guidance = context.get("sve_guidance")
        if (context.get("function_id") != identity["function_id"] or context.get("region") != spec["region"]
                or context.get("business_entries") != identity["business_entries"]
                or (guidance_receipt(guidance) if guidance is not None else None) != identity.get("sve_guidance")):
            raise WorkspaceError("Archived model request differs from the scheduled region, entries or SVE guidance")
    for step in steps:
        argv = step.get("argv", [])
        prefix = 2 if argv[1:2] == ["--standalone"] else 1
        if (step["name"] == "model" and argv[prefix:prefix + 3] != ["run", "--format", "json"]
                or step["name"] == "generate" and (len(argv) < 4 or argv[2:4] not in (
                    [str(SCRIPTS / "plan9_blocks.py"), "compose"], [str(SCRIPTS / "plan9_blocks.py"), "candidate"],
                    [str(SCRIPTS / "plan9_templates.py"), "instantiate"]))):
            raise WorkspaceError("SVE attempt did not run the expected generator")
        if step["name"] == "generate" and identity.get("resource_plan"):
            if ("--resource-plan" not in argv or
                    argv[argv.index("--resource-plan") + 1] != str(verify_ref(ws, identity["resource_plan"]))):
                raise WorkspaceError("Generator command omitted or replaced the frozen resource plan")
        if not step.get("argv") or type(step["exit_code"]) != int:
            raise WorkspaceError("Missing SVE command or process exit status")
        for stream in ("stdout", "stderr"):
            owner = owned_request.parent if step["name"] == "model" and record.get("model_replay") else path.parent
            expected = owner / (step["name"] + "." + stream)
            if verify_ref(ws, step[stream]) != expected:
                raise WorkspaceError("SVE process log belongs to another attempt")
    if identity.get("model_request_schema") and identity.get("runtime_context"):
        _, runtime = run_context(ws.root, identity["runtime_context"])
        parent = runtime["parent"]
        step = steps[0]
        if (step["argv"].count("--model") != 1 or step["argv"][step["argv"].index("--model") + 1]
                != model_selector(parent["model"])):
            raise WorkspaceError("Worker command omitted or replaced the parent model")
        if record.get("model_execution") or record["status"] == "generated":
            verify_worker(verify_ref(ws, step["stdout"]), record.get("model_execution") or {}, parent)
    if record["status"] == "generated":
        if identity.get("resource_plan") and record.get("emitted_resources") != emitted_resources(ws, record, frozen, current_catalog=False):
            raise WorkspaceError("Recorded emitted resources differ from the generated output")
        if steps[-1]["name"] != "generate" or steps[-1]["exit_code"]:
            raise WorkspaceError("SVE generation did not finish successfully")
        verify_outputs(ws, record, path.parent)
        report = read_json(verify_ref(ws, steps[-1]["stdout"]))
        outputs = [*record["outputs"], record["manifest"]]
        if (report.get("status") != "candidate_generated" or
                set(report.get("files_written", [])) != {str(verify_ref(ws, item)) for item in outputs}):
            raise WorkspaceError("SVE assembly report differs from its emitted files")
    elif record["status"] != "generation_failed" or not record.get("error"):
        raise WorkspaceError("Invalid SVE attempt outcome")
    return record


def word_scope(ws, plan, inspection, source, region, restriction):
    if not restriction or not restriction["allowed"]:
        return None
    task = next(task for task in plan["tasks"] if task["id"] == inspection["task_id"])
    explicit = (task.get("word_scopes", {}).get(source["id"]) or task.get("word_scope")
                or region.get("word_scope"))
    if explicit:
        return explicit
    allowed = set(restriction["scopes"])
    if source["id"] in allowed:
        return source["id"]

    # Older decisions identify a logical unit as <module/import/path>:<unit>.
    # A common package alone cannot assign one unit's authorization to a sibling.
    tree = inspection["parent_tree"]
    directory = Path(source["file"]).parent
    for ancestor in (directory, *directory.parents):
        path = ancestor / "go.mod"
        if not ws.git("ls-tree", "--name-only", tree, "--", str(path)):
            continue
        declaration = ws.git_bytes("cat-file", "blob", f"{tree}:{path}")
        match = re.search(rb'(?m)^\s*module\s+("[^"]+"|[^\s"]+)', declaration)
        if not match:
            break
        package = str(Path(match[1].decode().strip('"')) / directory.relative_to(ancestor))
        units = {source["symbol"].strip("·").removesuffix("(SB)"),
                 Path(source["file"]).stem.removesuffix("_" + source["goarch"]), task["id"],
                 task["id"].removeprefix("task-")}
        handoff = read_json(verify_ref(ws, plan["handoff"]))
        for group in handoff.get("groups", []):
            if source["id"] in group["functions"]:
                units.update((group["id"], group["id"].removeprefix("grp-")))
        matches = allowed & {f"{package}:{unit}" for unit in units}
        if len(matches) == 1:
            return matches.pop()
        break
    return None


def generate(ws, directory, inspection, observed, region, record, guidance):
    frozen = read_json(verify_ref(ws, record["resource_plan"]))
    generation = frozen["generation"]
    version = inspection["go_version"]
    symbol, package = generation["function"], generation["package"]
    cwd = Path(inspection["toolchain"]["build_cwd"])
    common = ["--phase", "4", "--resource-plan", str(verify_ref(ws, record["resource_plan"])),
              "--go", inspection["toolchain"]["path"], "--build-cwd", str(cwd),
              "--go-version", version, "--package", package, "--function", symbol,
              "--output", str(directory / "kernel"), "--encoding", "auto"]
    if record.get("word_constraint") is not None:
        common.extend(["--decisions", str(ws.path("reports/plan9_decisions.json")),
                       "--scope", record.get("word_scope") or observed["id"]])
    for feature in inspection["features"]:
        common.extend(["--feature", feature])
    for flag in inspection["toolchain"]["asmflags"]:
        common.append("--asmflag=" + flag)
    route = generation["mode"]
    if route == "instantiate":
        argv = [SCRIPTS / "plan9_templates.py", "instantiate", region["template_id"]]
    elif route == "candidate":
        cfg = verify_ref(ws, observed["context"]["cfg"])
        argv = [SCRIPTS / "plan9_blocks.py", "candidate", "--cfg", cfg,
                "--source-function", observed["id"], "--region", region["region_id"],
                "--template-id", region["template_id"]]
        if observed.get("semantics") and region["region_id"] not in {
                item["kernel_match"]["region_id"] for item in (observed.get("automatic_regions") or {}).get("regions", [])}:
            argv.extend(["--regions", verify_ref(ws, observed["semantics"])])
        else:
            argv.extend(["--auto-region", "--project-root", ws.repo])
    else:
        recipe = (verify_ref(ws, generation["recipe"]) if generation.get("recipe") else
                  model_recipe(ws, directory, observed, region, record, symbol, package, inspection["parent_tree"], guidance))
        argv = [SCRIPTS / "plan9_blocks.py", "compose", "--recipe", recipe]
    if route == "compose":
        record["recipe"] = ref(ws, recipe)
    command(ws, directory, "generate", [sys.executable, "-B", *argv, *common], record["commands"])
    if route == "candidate":
        record["recipe"] = ref(ws, directory / "kernel" / "compose-inputs" / "recipe.json")
    manifest_path, = (directory / "kernel").glob("*_plan9_manifest.json")
    record["manifest"] = ref(ws, manifest_path)
    record["outputs"] = [ref(ws, manifest_path.parent / name) for name in read_json(manifest_path)["outputs"]]
    verify_outputs(ws, record, directory)


def recorded_generation(ws, identity):
    """Recover reviewed output when the coordinator code changed after the candidate was recorded."""
    cid, revision = identity["candidate_id"], identity["revision"]
    path = ws.path(f"reports/plan9-candidates/{cid}/{revision}/replay.json")
    if not path.is_file():
        return None
    archive = read_json(path)
    if archive.get("status") != "recorded":
        return None
    resources = archive.get("resources", {})
    if (archive.get("candidate_id") != cid or archive.get("revision") != revision
            or resources.get("plan") != identity["resource_plan"] or archive.get("parent_tree") != identity["parent_tree"]):
        raise WorkspaceError("Recorded candidate differs from the requested resource, tree or revision")
    reference = resources.get("generation_attempt")
    if not reference:
        return None
    attempt = read_attempt(ws, reference)
    # All generation inputs remain pinned. Only the coordinator's code digest can differ.
    if attempt["status"] != "generated" or any(attempt.get(k) != v for k, v in identity.items() if k != "runner"):
        return None
    original = verify_ref(ws, attempt["manifest"])
    archived = verify_ref(ws, archive["generator"]["manifest"])
    if sha256_file(original) != sha256_file(archived):
        raise WorkspaceError("Recorded implementation differs from the generated manifest for this resource")
    return reference, attempt


def earlier_generation(ws, groups, identity):
    """Find the same read-only job across coordinator releases; integration still requires its own archive."""
    if not groups.is_dir():
        return None
    # Groups are named by the entire identity, including the coordinator hash. Discover only that
    # hash from old job headers. Select and validate the receipt using the full expected identity.
    stamp = groups.stat().st_mtime_ns
    cache = getattr(ws, "_plan9_runner_inventory", {})
    runners = cache.get((groups, stamp))
    if runners is None:
        runners = set()
        ready = True
        for group in groups.iterdir():
            if not group.is_dir():
                continue
            header = next(group.glob("attempt-*/job.json"), None)
            if header is None:
                ready = False
                continue
            runner = read_json(header)["identity"]["runner"]
            if re.fullmatch("[0-9a-f]{64}", runner):
                runners.add(runner)
        if ready:
            ws._plan9_runner_inventory = {(groups, stamp): runners}
    matches = []
    for runner in runners - {identity["runner"]}:
        previous = {**identity, "runner": runner}
        directory = groups / digest(previous)
        matches.extend((p, previous) for p in directory.glob("attempt-*/receipt.json"))
    if not matches:
        return None
    path, previous = max(matches, key=lambda item: (item[0].stat().st_mtime_ns, str(item[0])))
    reference = ref(ws, path)
    attempt = read_attempt(ws, reference)
    if any(attempt.get(key) != value for key, value in previous.items()):
        raise WorkspaceError("Historical generation attempt differs from the scheduled contract")
    return reference, attempt


def job(ws, active, plan, inspection_ref, inspection, observed, region, frozen, plan_ref, *, execute, retry,
        retry_after=None):
    restriction = workspace_word_constraint(ws)
    identity = {"task_plan": active, "task_id": inspection["task_id"], "function_id": observed["id"],
                "resource_plan": plan_ref, "candidate_id": frozen["candidate_id"], "revision": frozen["revision"],
                "region_id": region["region_id"], "template_id": region.get("template_id"),
                "scope": region.get("scope", "region"), "isa": region.get("isa", "sve"),
                "parent_tree": inspection["parent_tree"], "source": observed["source_sha256"],
                "toolchain": inspection["toolchain"], "features": inspection["features"],
                "cfg": observed["context"]["cfg"], "catalog": inspection["catalog"],
                "semantics": observed.get("semantics"), "region_digest": digest(region),
                "word_constraint": restriction, "word_scope": word_scope(ws, plan, inspection, observed, region, restriction),
                "runner": sha256_file(__file__)}
    if plan.get("runtime_context"):
        reference, runtime = run_context(ws.root, plan["runtime_context"])
        if sorted(inspection["features"]) != runtime["target"]["features"]:
            raise WorkspaceError("Generation target does not match the measured runtime")
        identity["runtime_context"] = reference
    if identity["isa"] == "sve" and plan.get("sve_specialist"):
        identity["sve_specialist"] = plan["sve_specialist"]
    guidance = None
    if frozen["generation"]["mode"] == "compose" and not frozen["generation"].get("recipe"):
        from plan9_first_entry import planned_entries

        from plan9_regional import regional_resources
        inventory = regional_resources(observed, region, ws)
        identity.update(model_request_schema=2, regional_resources_sha256=digest(inventory),
                        regional_resource_keys=sorted(inventory), business_entries=planned_entries(plan, inspection["task_id"], observed["id"]))
        if identity.get("runtime_context"):
            identity["model_request_schema"] = 3
            identity["model_callable"] = True
            if frozen["generation"]["blocks"]:
                identity["model_slot_schema"] = 1
        if identity["isa"] == "sve":
            guidance = selected_guidance(ws, observed, region)
            identity["sve_guidance"] = guidance_receipt(guidance)
    group = root_directory(ws, active) / "jobs" / digest(identity)

    def existing():
        archives = sorted(group.glob("attempt-*/receipt.json"), key=lambda p: (p.stat().st_mtime_ns, p.name))
        if archives:
            reference = ref(ws, archives[-1])
            record = read_attempt(ws, reference)
            if any(record[k] != value for k, value in identity.items()):
                raise WorkspaceError("SVE attempt belongs to another source or plan")
        else:
            saved = recorded_generation(ws, identity)
            if saved is None and not execute:
                saved = earlier_generation(ws, group.parent, identity)
            if saved is None:
                return None
            reference, record = saved
        fields = ("task_id", "function_id", "region_id", "template_id", "status", "outputs", "inspection",
                  "scope", "isa", "model_request", "sve_guidance", "sve_specialist", "candidate_id", "revision",
                  "resource_plan", "recipe", "emitted_resources", "runtime_context", "model_execution", "failure_class")
        return {k: record[k] for k in fields if k in record} | {"receipt": reference}

    if not execute:
        prior = existing()
        if prior is None:
            raise MissingAttempt("Missing SVE generation attempt: " + observed["id"] + " / " + region["region_id"])
        return prior
    group.mkdir(parents=True, exist_ok=True)
    with (group / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = existing()
        if retry_after is not None and (not prior or prior["receipt"] != retry_after):
            if not prior:
                raise WorkspaceError("The generation attempt selected for correction is missing")
            return prior
        if prior and (prior["status"] == "generated" or not retry):
            return prior
        directory = Path(tempfile.mkdtemp(prefix="attempt-", dir=group))
        job_path = directory / "job.json"
        write_json(job_path, {"identity": identity, "inspection": inspection_ref, "region": region})
        record = {**identity, "job": ref(ws, job_path), "inspection": inspection_ref, "commands": [], "outputs": []}
        if prior and prior["status"] == "generation_failed":
            record["previous_attempt"] = prior["receipt"]
        try:
            generate(ws, directory, inspection, observed, region, record, guidance)
            record["emitted_resources"] = emitted_resources(ws, record, frozen)
            record["status"] = "generated"
        except (OSError, ValueError, KeyError, TypeError, StopIteration, Plan9Error) as exc:
            # Pre-command configuration errors aren't generator attempts.
            if not record["commands"]:
                raise
            message = str(exc)
            if isinstance(exc, ModelServiceError):
                record["failure_class"] = "model_service_blocked"
            if restriction and restriction.get("allowed") and "word_not_authorized" in message:
                message += ("; bind this function's confirmed WORD scope in tasks[].word_scopes[function_id] "
                            "or tasks[].word_scope, then activate the revised plan. Allowed: "
                            + ", ".join(restriction["scopes"]))
            record.update(status="generation_failed", error=message, outputs=[])
        write_json(directory / "receipt.json", record)
        return existing()


def register_inspection(ws, active, reference):
    directory = root_directory(ws, active) / "inspections"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (digest(reference) + ".json")
    try:
        write_json(target, reference)
    except FileExistsError:
        if read_json(target) != reference:
            raise WorkspaceError("Conflicting SVE inspection registry")


def after_inspect(ws, active, plan, reference):
    register_inspection(ws, active, reference)
    return {"status": "inspected", "inspection": reference}


def candidate_sources(ws, plan):
    from plan9_tasks import planned_features
    sources = {item["id"]: item for item in plan["functions"]}
    sve = "sve" in (planned_features(ws, plan) or [])
    return {task["id"]: [sources[name] for name in task["functions"]
                         if sve or sources[name].get("loop_candidates")
                         or declared_sve_regions(ws, plan["base_commit"], sources[name])] for task in plan["tasks"]}


def inspect_missing(ws, active, plan, task_id, sources, root, previous):
    from plan9_resources import inspect
    locked = plan["build_context"]["go"]
    output = subprocess.check_output([locked, "version"], cwd=ws.repo, text=True, stderr=subprocess.STDOUT,
                                     env={**ws.env, "GOTOOLCHAIN": "local"}, timeout=60)
    match = re.search(r"\bgo(\d+\.\d+(?:\.\d+)?(?:rc\d+|beta\d+)?)\b", output)
    if not match:
        raise WorkspaceError("Cannot determine the locked Go version: " + output)
    version = match[1]
    directory = Path(tempfile.mkdtemp(prefix="inspect-", dir=root))
    queries = []
    task = next(item for item in plan["tasks"] if item["id"] == task_id)
    for source in sources:
        terms = [item["evidence"] for item in source.get("sve_regions", [])]
        query = {"id": source["id"], "query": "", "region_queries": terms, "semantic_search": True,
                 "cfg_gap": plan.get("scope_review") or "Inspect the scheduled source region"}
        prior = previous.get(source["id"])
        if prior:
            # Retain manual search terms. Derive the signature from this frozen tree again.
            saved = prior["context"]
            legacy = (saved["region_queries"][:1] == [source["symbol"]]
                      and saved["query"] == " ".join(saved["region_queries"]))
            if not saved.get("semantic_search") and not legacy:
                query.update({k: saved[k] for k in ("region_queries", "abi")})
                query["query"] = " ".join(word for word in saved["query"].split() if word != source["symbol"])
                if not saved.get("declaration") and saved.get("signature"):
                    query["signature"] = saved["signature"]
            if prior.get("semantics"):
                query["semantics"] = prior["semantics"]
        elif source["id"] in task.get("function_semantics", {}):
            query["semantics"] = task["function_semantics"][source["id"]]
        queries.append(query)
    spec = {"schema_version": 1, "task_plan": active, "task_id": task_id, "parent_tree": plan["base_tree"],
            "go_version": version, "build_cwd": str(Path(sources[0]["file"]).parent), "functions": queries}
    write_json(directory / "spec.json", spec)
    result = inspect(ws, directory / "spec.json", directory / "inspection.json", execute_sve=False)
    if not plan.get("sve_execution_version"):
        register_inspection(ws, active, result["inspection"])


def registered_inspections(ws, active):
    registry = root_directory(ws, active) / "inspections"
    for path in sorted(registry.glob("*.json"), key=lambda p: (p.stat().st_mtime_ns, p.name)):
        reference = read_json(path)
        inspection = read_json(verify_ref(ws, reference))
        if inspection["task_plan"] != active:
            raise WorkspaceError("Registered inspection belongs to a different task plan")
        yield reference, inspection


def confirmed_targets(snapshots):
    """Use the latest qualified inspection of each function, retaining independent siblings."""
    latest = {}
    for _, inspection in snapshots:
        for source in inspection["functions"]:
            context = source.get("context", {})
            if context.get("target_features_known"):
                latest[source["id"]] = context
    return latest


class CurrentTargetError(WorkspaceError):
    """The planned route needs a capability no longer confirmed for this target."""


class MissingAttempt(WorkspaceError):
    """The resource is frozen but its generator has not finished recording an attempt."""


def current_target_check(ws, frozen, inspection, *, confirmed=None, sve_host=False):
    from plan9_blocks import DEFAULT_BLOCKS
    from plan9_region_match import ISA_FEATURE
    from plan9_templates import DEFAULT_ASSETS, hardware_features

    templates, blocks = None, None
    for function in frozen["functions"]:
        required = {"sve"} if sve_host else set()
        direction = frozen.get("regional_sve")
        if direction and direction["function_id"] == function["id"]:
            observed = next(row for row in inspection["functions"] if row["id"] == function["id"])
            item = specialist_region(observed, frozen) or direction
            isa = ISA_FEATURE[item.get("isa", "sve")]
            if isa:
                required.add(isa)
            required.update(item.get("required_features", []))
        for category, rows in function["resources"].items():
            for row in rows:
                if row["status"] != "use":
                    continue
                if category == "templates":
                    if templates is None:
                        templates = {a["id"]: a["features"] for a in read_json(DEFAULT_ASSETS / "index.json")["templates"]}
                    required.update(templates[row["id"]])
                else:
                    if blocks is None:
                        blocks = {a["id"]: a["features"] for a in read_json(DEFAULT_BLOCKS / "index.json")["templates"]}
                    required.update(blocks[row.get("block_id", row["id"])])
        if not required:
            continue
        if confirmed is None:
            # check_generation already validated the pinned catalog; avoid re-hashing the skill here.
            snapshots = (item for item in registered_inspections(ws, frozen["task_plan"])
                         if item[1]["catalog"] == inspection["catalog"])
            confirmed = confirmed_targets(snapshots)
        latest = confirmed.get(function["id"])
        if latest:
            missing = set(hardware_features(required)) - set(hardware_features(latest["features"]))
            if missing:
                raise CurrentTargetError("Current target inspection does not confirm required ISA for "
                                         + function["id"] + ": " + ", ".join(sorted(missing)))


def process(ws, active, plan, *, execute, retry=False, fill_missing=True, prepare_only=False):
    from plan9_generation_inventory import process as inventory

    return inventory(ws, active, plan, execute=execute, retry=retry, fill_missing=fill_missing, prepare_only=prepare_only)


def specialist_region(observed, frozen):
    region = frozen["regional_sve"]
    items = [row for row in opportunities(observed) if row["region_id"] == region["region_id"]]
    exact = next((row for row in items if row.get("template_id") == region.get("template_id")), None)
    if exact:
        return exact
    if region.get("template_id") is None and frozen["generation"]["mode"] == "compose":
        # A separately reviewed alternative owns the same source range. Keep the tool candidate in the queue.
        source = next((row for row in items if row.get("scope") not in {"whole_function", "complete_loop"}), None)
        if source:
            return {**source, "template_id": None, "generation_route": "compose", "next_action": "model_generate"}
        from plan9_regional import isa_eligibility
        if any(row["region_id"] == region["region_id"] for row in (observed.get("match") or {}).get("regions", [])):
            match = next(row for row in observed["match"]["regions"] if row["region_id"] == region["region_id"])
            direction = {"region_id": region["region_id"], "template_id": None, "isa": region.get("isa", "sve"),
                         "function_id": observed["id"], "blocks": match.get("blocks", []),
                         "generation_route": "compose", "next_action": "model_generate"}
            if isa_eligibility(observed, direction) == "supported":
                return direction
    return None


def execute_plan(ws, plan_ref, *, execute=True, retry=False, confirmed=None):
    from plan9_resources import load_plan
    from plan9_tasks import require_active_plan

    frozen = load_plan(ws, verify_ref(ws, plan_ref), current_catalog=True)
    archived = ws.path(f"reports/plan9-candidates/{frozen['candidate_id']}/{frozen['revision']}/replay.json")
    if execute and archived.is_file() and read_json(archived).get("status") == "not_generated":
        raise WorkspaceError("This ungenerated revision was archived; seal a new revision to start generation")
    active = frozen["task_plan"]
    require_active_plan(ws, active)
    plan = read_json(verify_ref(ws, active))
    region = frozen.get("regional_sve")
    if not region:
        raise WorkspaceError("Specialist execution requires a sealed regional candidate")
    if frozen.get("word_constraint") != workspace_word_constraint(ws):
        raise WorkspaceError("WORD constraints changed after resource planning")
    toolchain = frozen["toolchain"]
    if (sha256_file(toolchain["path"]) != toolchain["binary_sha256"]
            or sha256_file(toolchain["assembler_path"]) != toolchain["assembler_sha256"]):
        raise WorkspaceError("Project toolchain changed after resource planning")
    reference = frozen["inspection"]
    inspection = read_json(verify_ref(ws, reference))
    current_target_check(ws, frozen, inspection, confirmed=confirmed)
    observed = next(row for row in inspection["functions"] if row["id"] == region["function_id"])
    item = specialist_region(observed, frozen)
    if item is None:
        raise WorkspaceError("The sealed region has no eligible opportunity in the pinned inspection")
    if execute and plan.get("runtime_context"):
        from plan9_auto_plan import record_start
        record_start(ws, frozen, plan_ref)
    args = (ws, active, plan, reference, inspection, observed, item, frozen, plan_ref)
    result = job(*args, execute=execute, retry=retry)
    if (execute and not retry and plan.get("runtime_context") and item.get("scope") == "complete_loop"
            and frozen["generation"]["mode"] == "compose" and not frozen["generation"].get("recipe")
            and result["status"] == "generation_failed" and result.get("model_execution")):
        failed = read_attempt(ws, result["receipt"])
        if not failed.get("previous_attempt") and not failed.get("failure_class"):
            # The chosen model returned source. Give it the actual validator or assembler
            # diagnostic once, under the same frozen contract, before moving on to siblings.
            return job(*args, execute=True, retry=True, retry_after=result["receipt"])
    return result


def template_alternative(ws, active, reference, source, region, trial, saved, result, *, retry, confirmed=None):
    from plan9_auto_plan import candidate_id, freeze_automatic

    if (trial and result["status"] == "generation_failed" and saved["generation"]["mode"] in {"candidate", "instantiate"}
            and saved["candidate_id"] == candidate_id(reference, source, region, trial["entry"])):
        alternative = freeze_automatic(ws, root_directory(ws, active), reference, source, region, trial,
                                       revision=saved["revision"] + 1, rejection={"attempt": result["receipt"]})
        return execute_plan(ws, alternative, retry=retry, confirmed=confirmed)
    return result


def execute_scheduled(ws, active, plan, row, *, retry=False):
    """Run the frozen job, retaining the synchronous path's alternate route on a rejected template."""
    from plan9_auto_plan import entry_trials

    reference = row["resource_plan"]
    result = execute_plan(ws, reference, retry=retry)
    if result["status"] == "generation_failed":
        frozen = read_json(verify_ref(ws, reference))
        if frozen["generation"]["mode"] in {"candidate", "instantiate"}:
            inspected = read_json(verify_ref(ws, frozen["inspection"]))
            source = next(s for s in inspected["functions"] if s["id"] == row["function_id"])
            region = specialist_region(source, frozen)
            owner = next(t for t in plan["tasks"] if t["id"] == row["task_id"])
            trial = entry_trials(ws, owner).get((row["function_id"], row["entry"]))
            result = template_alternative(ws, active, frozen["inspection"], source, region, trial, frozen, result, retry=retry)
    if row["satisfied_regions"]:
        result["satisfied_regions"] = row["satisfied_regions"]
    return result


def start(workspace, active_ref, plan, *, retry=False):
    return process(workspace, active_ref, plan, execute=True, retry=retry)


def validate_attempts(workspace, active_ref, plan):
    return process(workspace, active_ref, plan, execute=False)


def bind_failed_archive(ws, plan, failure_log):
    """Keep unsuccessful regional revisions linked to the command that actually ran."""
    region = plan.get("regional_sve")
    if not region:
        return None
    active = plan["task_plan"]
    task_plan = read_json(verify_ref(ws, active))
    if task_plan.get("sve_execution_version") != 1:
        return None
    plan_ref = ref(ws, f"asm_graph/resource-plans/{plan['candidate_id']}/{plan['revision']}.json")
    path = ws.path(failure_log) if failure_log else None
    for receipt_path in root_directory(ws, active).glob("jobs/*/attempt-*/receipt.json"):
        record = read_json(receipt_path)
        if record.get("resource_plan") != plan_ref:
            continue
        if path is None:
            raise WorkspaceError("This candidate has already run; retain its actual generation history")
        if record.get("status") != "generation_failed":
            continue
        receipt = ref(ws, receipt_path)
        attempt = read_attempt(ws, receipt)
        step = attempt["commands"][-1]
        if any(path == verify_ref(ws, step[stream]) and path.stat().st_size for stream in ("stdout", "stderr")):
            return receipt
    if path is None:
        return None
    raise WorkspaceError("Archive the failed command's actual stdout or stderr from this candidate revision")
