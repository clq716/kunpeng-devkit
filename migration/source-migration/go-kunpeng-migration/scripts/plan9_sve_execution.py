"""Execute discovered SVE generation jobs outside the candidate checkout."""

import fcntl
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
from plan9_resources import catalog_identity, declared_sve_regions, symbol_text, workspace_word_constraint
from plan9_templates import Plan9Error
from plan9_workspace import WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json

SCRIPTS = Path(__file__).resolve().parent
PROGRESS_INTERVAL_SECONDS = 300
SVE_IDIOMS = "references/plan9-sve-idioms.md"


def selected_guidance(ws, observed, region):
    """Retrieve conditional advice using only this region, its children and their pinned instructions."""
    lines = set(region.get("source_lines", []))
    children = region.get("children", [])
    region_ids = {region["region_id"], *(item["region_id"] for item in children)}
    terms = [region.get(key) for key in ("region_id", "evidence", "family", "pattern")]
    if children:
        for item in opportunities(observed):
            if item["region_id"] in region_ids and item["region_id"] != region["region_id"]:
                terms.extend(item.get(key) for key in ("region_id", "evidence", "family", "template_id"))
    if observed.get("semantics"):
        reviewed = read_json(verify_ref(ws, observed["semantics"]))
        terms.extend(item.get("semantic_facts", {}) for item in reviewed.get("regions", [])
                     if item["id"] in region_ids)
    terms.extend(text for line, text in observed["instructions"].items() if int(line) in lines)
    evidence = json.dumps(terms, ensure_ascii=False).lower()
    selectors = {
        "first-mismatch": r"prefix|first[- _](?:mismatch|diff)|公共前缀|首差",
        "find-any-two": r"(?:find|last|scan)[- _]any[- _]?2|(?:first|last)[- _]of[- _]two|两个字节中任一",
        "overlapping-backreference": r"back[- _]?(?:ref|reference)|overlapping[- _]copy|回引",
        "widening-product": r"pmuludq|mul-even-u32|widening[- _](?:product|mul)|无符号宽乘",
        "grouped-permutation": r"v?perm(?:ps|pd)|pshufb|permutation|shuffle|table[- _]lookup|排列|查表",
        "ordered-float-reduction": r"dot[- _](?:f32|product)|(?:float|fp|f32|f64)[- _].{0,12}reduc|浮点归约|浮点点积",
    }
    wanted = {"vector-bounds-tail"} | {key for key, pattern in selectors.items() if re.search(pattern, evidence)}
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
    if code:
        raise WorkspaceError(f"{name} exited {code}: {stderr.read_text(errors='replace')[-2000:]}")
    return stdout


def loop_model_context(ws, observed, region, parent_tree, source):
    start, body = symbol_text(source.decode(), observed["symbol"])
    cfg = observed["scope"]["functions"][0]
    # Supply the actual Go declarations/callers, including the original dispatch
    # conditions and guard/continuation logic in their enclosing functions.
    pkg = Path(observed["file"]).parent
    name = observed["symbol"].removesuffix("(SB)").lstrip("·")
    token = re.compile(r"\b" + re.escape(name) + r"\b")
    host = {}
    listing = parent_tree if pkg == Path(".") else f"{parent_tree}:{pkg}"
    for filename in ws.git("ls-tree", "--name-only", listing).splitlines():
        if filename.endswith(".go") and not filename.endswith("_test.go"):
            path = str(pkg / filename)
            code = ws.git_bytes("cat-file", "blob", f"{parent_tree}:{path}").decode()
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
    return {"source_function": {"first_line": start, "lines": body}, "caller_sources": host,
            "host_locations": host_locations,
            "cfg": {"entry": cfg["entry"], "edges": cfg["edges"], "gaps": cfg["gaps"],
                    "blocks": {block["id"]: [item["line"] for item in block["instructions"]]
                               for block in cfg["blocks"]}},
            "target_features": observed["context"]["features"], "go_version": observed["context"]["go_version"]}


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
    if guidance:
        context["sve_guidance"] = guidance
    if observed.get("semantics"):
        context["semantics"] = read_json(verify_ref(ws, observed["semantics"]))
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
        context.update(loop_model_context(ws, observed, region, parent_tree, source))
    previous = record.get("previous_attempt")
    if previous:
        failure = read_attempt(ws, previous)
        last = failure["commands"][-1]
        correction = {"receipt": previous, "failed_command": last["name"], "exit_code": last["exit_code"],
                      "error": failure["error"], "stderr": verify_ref(ws, last["stderr"]).read_text(errors="replace")[-4000:]}
        if last["name"] == "generate":
            correction["stdout"] = verify_ref(ws, last["stdout"]).read_text(errors="replace")[-4000:]
            # Preserve the failed model's own slot bindings alongside the assembler/validator diagnosis.
            model_step = next((step for step in failure["commands"] if step["name"] == "model"), None)
            if model_step:
                events = verify_ref(ws, model_step["stdout"]).read_text(errors="replace").splitlines()
                parts = [json.loads(line) for line in events if line.startswith("{")]
                previous_text = "".join((event.get("part") or event).get("text", "") for event in parts
                                        if event.get("type") == "text")
                correction["previous_model_output"] = previous_text[-16000:]
        context["previous_attempt"] = correction
    task = ("Implement this complete hot loop as one bounded callable ARM64 assembly routine. "
            "Consume multiple work units, perform the parent's state and output commits in source order, "
            "and return the exact consumed/written progress and continuation state on every exit. "
            "An implementation of the child alone cannot satisfy this contract. "
            if region.get("scope") == "complete_loop" else
            "Produce the smallest callable bounded Go ARM64 assembly kernel for this specific source region. ")
    if vector:
        task += ("Use SVE lanes on the identified data. For each actual SVE instruction emit a separate "
                 "// SVE: <GNU AArch64 instruction> line. Keep ordinary branches in Go Plan 9 syntax. "
                 "Apply the supplied sve_guidance only where the pinned region and its caller satisfy its "
                 "conditions. Honor the source bounds and continuation state at the planned business entries. "
                 "Consulting guidance does not count as generating a template or mapping. ")
    else:
        task += f"Use the planned {region.get('isa', 'scalar')} ARM64 implementation. "
    task += ("Use exactly the planned_slots in order as // BLOCK: instanceName slots in asm and instances "
             "in the blocks JSON array. Each instance requires id, template_id, bindings, conditions_checked, "
             "live_registers and live_flags. Repeated template IDs require source.source_lines per slot. "
             "Implement only the sealed model_gaps and host glue. "
             "Reference-only mapping hits supply context. Preserve bounds and ordinary Go continuation. ")
    if previous:
        task += "Correct the failure shown in previous_attempt and return a complete corrected implementation. "
    prompt = task + """
Return exactly one JSON object with string fields "asm" and "go". No tools. No prose.
asm is Go Plan 9 with #include "textflag.h", TEXT ·{{FUNCTION}}(SB), NOSPLIT, $frame-args and ordinary branches.
Use the Go ABI0 calling convention. Honor bounds, tail and side effects. No raw WORD or external calls.
go is package {{PACKAGE}} and a matching bodyless Go declaration with named parameters/results.
The caller will validate the host contract and dispatch before integration.
""" + json.dumps(context, ensure_ascii=False)
    prompt_path = directory / "request.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    record["model_request"] = ref(ws, prompt_path)
    binary = os.environ.get("PLAN9_SVE_OPENCODE") or shutil.which("opencode")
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
    if model := os.environ.get("PLAN9_SVE_MODEL"):
        argv += ["--model", model]
    argv += ["--file", str(prompt_path), "Return the two source strings requested in the attachment."]
    raw = command(ws, directory, "model", argv, record["commands"], env=env, stdin=b"")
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
        if frozen["inspection"] != record["inspection"]:
            raise WorkspaceError("Attempt uses a different resource inspection")
        if record.get("recipe"):
            verify_ref(ws, record["recipe"])
    if identity.get("model_request_schema") in (1, 2):
        if not isinstance(record.get("model_request"), dict):
            raise WorkspaceError("Missing archived request for the source-producing model command")
        request = verify_ref(ws, record["model_request"])
        model = steps[0]
        if (request != path.parent / "request.txt" or model["name"] != "model" or
                model.get("argv", [])[-3:-1] != ["--file", str(request)]):
            raise WorkspaceError("Model command and archived request do not belong to this attempt")
        context = json.loads(request.read_text(encoding="utf-8").rsplit("\n", 1)[-1])
        if identity.get("model_request_schema") == 2 and any(
                context.get(k) != identity[k] for k in ("candidate_id", "revision", "resource_plan")):
            raise WorkspaceError("Model request was not made under this candidate plan")
        if identity.get("model_request_schema") == 2:
            keys = identity["regional_resource_keys"]
            function = next(row for row in frozen["functions"] if row["id"] == identity["function_id"])
            if (digest({key: context[key] for key in keys}) != identity["regional_resources_sha256"]
                    or context.get("dispositions") != function["resources"] or context.get("model_gaps") != function["model_gaps"]
                    or context.get("planned_slots") != frozen["generation"]["blocks"]):
                raise WorkspaceError("Archived delegation changed the resource inventory, planned uses or model scope")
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
            expected = path.parent / (step["name"] + "." + stream)
            if verify_ref(ws, step[stream]) != expected:
                raise WorkspaceError("SVE process log belongs to another attempt")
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


def job(ws, active, plan, inspection_ref, inspection, observed, region, frozen, plan_ref, *, execute, retry):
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
    guidance = None
    if frozen["generation"]["mode"] == "compose" and not frozen["generation"].get("recipe"):
        from plan9_first_entry import planned_entries

        from plan9_regional import regional_resources
        inventory = regional_resources(observed, region, ws)
        identity.update(model_request_schema=2, regional_resources_sha256=digest(inventory),
                        regional_resource_keys=sorted(inventory), business_entries=planned_entries(plan, inspection["task_id"], observed["id"]))
        if identity["isa"] == "sve":
            guidance = selected_guidance(ws, observed, region)
            identity["sve_guidance"] = guidance_receipt(guidance)
    group = root_directory(ws, active) / "jobs" / digest(identity)

    def existing():
        archives = sorted(group.glob("attempt-*/receipt.json"), key=lambda p: (p.stat().st_mtime_ns, p.name))
        if not archives:
            return None
        reference = ref(ws, archives[-1])
        record = read_attempt(ws, reference)
        if any(record[k] != value for k, value in identity.items()):
            raise WorkspaceError("SVE attempt belongs to another source or plan")
        fields = ("task_id", "function_id", "region_id", "template_id", "status", "outputs", "inspection",
                  "scope", "isa", "model_request", "sve_guidance", "candidate_id", "revision",
                  "resource_plan", "recipe", "emitted_resources")
        return {k: record[k] for k in fields if k in record} | {"receipt": reference}

    if not execute:
        prior = existing()
        if prior is None:
            raise WorkspaceError("Missing SVE generation attempt: " + observed["id"] + " / " + region["region_id"])
        return prior
    group.mkdir(parents=True, exist_ok=True)
    with (group / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = existing()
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


def process(ws, active, plan, *, execute, retry=False, fill_missing=True):
    from plan9_tasks import plan_lineage, require_active_plan

    require_active_plan(ws, active)
    if os.environ.get("PLAN9_SVE_MODEL_CHILD"):
        raise WorkspaceError("The source generation worker cannot run the migration workflow")
    root = root_directory(ws, active)
    if execute:
        root.mkdir(parents=True, exist_ok=True)
    errors = []

    def diagnostic(task, exc, **identity):
        if not execute:
            raise WorkspaceError(str(exc)) from exc
        log = Path(tempfile.mkdtemp(prefix="execution-error-", dir=root)) / "error.log"
        log.write_text(str(exc) + "\n", encoding="utf-8")
        errors.append({"task_id": task, **identity, "message": str(exc), "log": ref(ws, log)})

    catalog = catalog_identity()

    def registered():
        snapshots, previous = [], {}
        for reference, inspection in registered_inspections(ws, active):
            for source in inspection["functions"]:
                if source.get("semantics") or source["id"] not in previous:
                    previous[source["id"]] = source
            if inspection["catalog"] == catalog:
                snapshots.append((reference, inspection))
        return snapshots, previous

    required = candidate_sources(ws, plan)
    snapshots, previous = registered()
    if fill_missing:
        inspected = {source["id"] for _, snapshot in snapshots for source in snapshot["functions"]}
        added = False
        for task, sources in required.items():
            packages = {}
            for source in sources:
                if source["id"] not in inspected:
                    packages.setdefault(Path(source["file"]).parent, []).append(source)
            for members in packages.values():
                if not execute:
                    raise WorkspaceError("Missing automatic Stage 4 SVE inspection for " + members[0]["id"])
                try:
                    inspect_missing(ws, active, plan, task, members, root, previous)
                    added = True
                except (ValueError, KeyError, OSError, Plan9Error, subprocess.SubprocessError) as exc:
                    diagnostic(task, exc)
        if added:
            snapshots, previous = registered()

    # Each registered observation contributes independently. Prefer evidence for
    # this exact region when later inspections merely inherit the discovery.
    queued = {}
    reviews = {}
    lineage = plan_lineage(ws, active, plan)
    # Some task plans leave the target unknown until a qualified inspection.
    # Keep sibling regions from earlier inspections of the same target. A later
    # confirmed feature set supersedes the earlier ISA decisions for that function.
    confirmed = confirmed_targets(snapshots)
    for reference, inspection in snapshots:
        observations = checked_inspection(ws, reference, active, plan, lineage)
        for source in observations.values():
            context = source.get("context", {})
            if source["id"] in confirmed and (not context.get("target_features_known")
                    or set(context["features"]) != set(confirmed[source["id"]]["features"])):
                continue
            reviewed = set()
            if source.get("semantics"):
                reviewed = {row["id"] for row in read_json(verify_ref(ws, source["semantics"]))["regions"]}
            from plan9_regional import eligibility_reviews, isa_eligibility
            for item in eligibility_reviews(source):
                key = (source["id"], item["region_id"], item.get("template_id"), item["status"])
                reviews[key] = {**item, "task_id": inspection["task_id"], "function_id": source["id"],
                                "inspection": reference}
            for item in source.get("sve_regions", []):
                if (item.get("scope") == "whole_function" and item.get("contract_status") == "pending"
                        and isa_eligibility(source, item) == "supported"):
                    key = source["id"], item["region_id"], item["template_id"]
                    reviews[key] = {"task_id": inspection["task_id"], "function_id": key[0], "region_id": key[1],
                                    "template_id": key[2], "status": "pending", "inspection": reference,
                                    "next_action": "review_template_contract"}
            for region in opportunities(source):
                key = (source["id"], region["region_id"], region.get("template_id") or "")
                reviewed_here = (region.get("scope") == "whole_function" and bool(region.get("semantics"))
                                 and region["semantics"] == source.get("semantics") or region["region_id"] in reviewed)
                proved_here = any(row.get("kernel_match", {}).get("region_id") == region["region_id"]
                                  for row in (source.get("automatic_regions") or {}).get("regions", []))
                weight = 2 if reviewed_here else int(proved_here)
                prior = queued.get(key)
                # An inherited observation on a sibling's parent does not replace this region's reviewed source.
                # A new build environment always needs its own assembled and integrated candidate.
                if (prior is None or prior[2]["toolchain"] != inspection["toolchain"]
                        or prior[2]["features"] != inspection["features"] or weight > prior[0]
                        or weight == prior[0] and (prior[2]["parent_tree"] != inspection["parent_tree"]
                            or reviewed_here and prior[3].get("semantics") != source.get("semantics"))):
                    queued[key] = weight, reference, inspection, source, region
    jobs = []
    scheduled = {}
    # Prefer the latest revision of each candidate, retaining older receipts and resource plans for the report.
    for path in ws.path("asm_graph/resource-plans").glob("*/*.json"):
        saved = read_json(path)
        regional = saved.get("regional_sve")
        if not regional or saved.get("task_plan") != active:
            continue
        key = (regional["function_id"], regional["region_id"], regional.get("template_id") or "")
        if not key[2] and key not in queued:
            owner = next((row for target, row in queued.items() if key[:2] == target[:2]), None)
            if owner and saved["generation"]["mode"] == "compose":
                alternative = specialist_region(owner[3], saved)
                if alternative:
                    queued[key] = (*owner[:-1], alternative)
        bucket = scheduled.setdefault(key, {})
        prior = bucket.get(saved["candidate_id"])
        if prior is None or prior[0] < saved["revision"]:
            bucket[saved["candidate_id"]] = (saved["revision"], path)
    for key in sorted(queued):
        _, reference, inspection, source, region = queued[key]
        matched = False
        for _, path in sorted(scheduled.get(key, {}).values()):
            try:
                saved = read_json(path)
                anchor = read_json(verify_ref(ws, saved["inspection"]))
                if (saved["parent_tree"] != inspection["parent_tree"] or saved["toolchain"] != inspection["toolchain"]
                        or anchor["catalog"] != catalog):
                    continue
                pinned = next(row for row in anchor["functions"] if row["id"] == key[0])
                if source.get("semantics") != pinned.get("semantics"):
                    continue
                result = execute_plan(ws, ref(ws, path), execute=execute, retry=retry, confirmed=confirmed)
                if region.get("satisfied_regions"):
                    result["satisfied_regions"] = sorted(region["satisfied_regions"])
                jobs.append(result)
                matched = True
            except CurrentTargetError:
                continue  # Keep other applicable contracts; otherwise this path needs a new plan.
            except (OSError, ValueError, TypeError, KeyError, Plan9Error) as exc:
                diagnostic(inspection["task_id"], exc, function_id=key[0], region_id=key[1])
        if not matched:
            reviews[key] = {"task_id": inspection["task_id"], "function_id": key[0], "region_id": key[1],
                            "template_id": region.get("template_id"), "isa": region.get("isa"),
                            "status": "awaiting_resource_plan", "next_action": "freeze_resource_plan",
                            "inspection": reference}
    failed = errors or any(item["status"] != "generated" for item in jobs)
    pending = [row for row in reviews.values() if row["status"] != "inapplicable"]
    return {"status": "generation_failed" if failed else "awaiting_plan_or_review" if pending else "generated" if jobs else "empty",
            "jobs": jobs, "inspections": [reference for reference, _ in snapshots], "errors": errors,
            "reviews": list(reviews.values())}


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
    return job(ws, active, plan, reference, inspection, observed, item, frozen, plan_ref, execute=execute, retry=retry)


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
