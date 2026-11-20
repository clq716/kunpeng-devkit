#!/usr/bin/env python3
"""Freeze and replay ordinary Plan 9 candidates in the migration workspace."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import plan9_blocks as blocks
import plan9_resources as resources
import plan9_templates as templates
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json

SKILL = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 1
MODES = {"instantiate", "compose", "patch"}
BUILD_SETTINGS = {"CGO_ENABLED", "GOARM64", "GOENV", "GOEXPERIMENT", "GOFLAGS", "GOROOT", "GOWORK"}
GENERATOR_OPTIONS = {
    "--phase", "--route", "--package", "--function", "--scope", "--encoding", "--go-version",
    "--toolchain-flavor", "--encoder-kind", "--sve-dialect", "--feature", "--recipe", "--decisions",
    "--abi", "--vl", "--signature", "--variant", "--kind",
}
RELOCATED_ARGUMENTS = {"--recipe", "--decisions"}
CONTEXT_PATHS = {"path", "build_cwd", "assembler_path", "goroot"}


def relative_name(value, allow_current=False):
    if not isinstance(value, str) or not value or "\\" in value:
        raise WorkspaceError("Expected a relative POSIX path")
    name = PurePosixPath(value)
    if name.is_absolute() or ".." in name.parts or ".git" in name.parts:
        raise WorkspaceError(f"Invalid relative path: {value}")
    if not name.parts and not allow_current:
        raise WorkspaceError(f"Expected a file path, got {value}")
    return name.as_posix()


def in_directory(directory, value):
    location = (directory / relative_name(value, allow_current=True)).resolve()
    try:
        location.relative_to(directory)
    except ValueError as exc:
        raise WorkspaceError(f"Path escapes {directory}: {value}") from exc
    return location


def string_list(value, label):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise WorkspaceError(f"{label} must be a list of strings")
    return value


def archive_file(workspace, source, destination):
    source = workspace.path(source)
    destination = workspace.path(destination)
    if not source.is_file():
        raise WorkspaceError(f"Missing input artifact: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as original, destination.open("xb") as archived:
        shutil.copyfileobj(original, archived)
    return ref(workspace, destination)


def validation_inputs(workspace, directory, inputs):
    archived = []
    for index, entry in enumerate(inputs, 1):
        if isinstance(entry, str):
            source = workspace.path(entry)
            target = source.relative_to(workspace.repo).as_posix() if workspace.repo in source.parents else None
        elif isinstance(entry, dict) and set(entry) == {"path", "target"}:
            source = workspace.path(entry["path"])
            target = relative_name(entry["target"])
        else:
            raise WorkspaceError("inputs entries must be a path or an object with path and target")
        item = {
            "source_path": workspace.relative(source),
            "archived": archive_file(workspace, source, directory / "inputs" / str(index) / source.name),
        }
        if target:
            item["target"] = target
        archived.append(item)
    return archived


def validation_identities(inputs):
    return {(item.get("target") or item["source_path"], item["archived"]["sha256"]) for item in inputs}


def candidate_directory(workspace, value):
    identifier = value["candidate_id"]
    revision = value["revision"]
    parent = value.get("parent_revision")
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", identifier):
        raise WorkspaceError("Invalid candidate_id")
    if type(revision) is not int or revision < 1:
        raise WorkspaceError("revision must be a positive integer")
    if revision == 1 and parent is not None or revision > 1 and (type(parent) is not int or parent != revision - 1):
        raise WorkspaceError("parent_revision must be null on revision 1 and the previous revision thereafter")
    return workspace.path(f"reports/plan9-candidates/{identifier}/{revision}")


def replace_project_path(value, old, new):
    # Relocate paths in explicit Go settings and assembler flags, not similarly named siblings.
    return re.sub(re.escape(str(old)) + r"(?=/|$|[\s\"'])", lambda _: str(new), value)


@contextmanager
def build_environment(settings):
    original = {key: os.environ.get(key) for key in settings}
    os.environ.update(settings)
    try:
        yield
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def fingerprint(go, cwd, asmflags, flavor, root, settings):
    probe = argparse.Namespace(go=go, build_cwd=str(cwd), asmflag=asmflags, toolchain_flavor=flavor)
    with build_environment(settings):
        context, _, env, _ = templates.assembler_context(probe)
        names = sorted(BUILD_SETTINGS - {"GOROOT", "GOENV"})
        effective = json.loads(templates.run(
            [context["path"], "env", "-json", *names], env=env, cwd=cwd,
        ))
    identity = {key: value for key, value in context.items() if key not in CONTEXT_PATHS}
    identity["asmflags"] = [replace_project_path(flag, root, "@PROJECT_ROOT@") for flag in context["asmflags"]]
    identity["build_env"] = {
        key: replace_project_path(effective[key], root, "@PROJECT_ROOT@") for key in names
    }
    include = Path(context["goroot"]) / "pkg" / "include"
    identity["headers"] = {file.name: sha256_file(file) for file in sorted(include.glob("*.h"))}
    return identity, context


def normalized_context(context, root):
    normalized = {key: value for key, value in context.items() if key not in CONTEXT_PATHS}
    normalized["asmflags"] = [
        replace_project_path(flag, root, "@PROJECT_ROOT@") for flag in context["asmflags"]
    ]
    return normalized


def generator_arguments(mode, arguments):
    forwarded = []
    paths = {}
    items = iter(string_list(arguments, "generator.arguments"))
    for item in items:
        if item.startswith("-"):
            option, separator, value = item.partition("=")
            if option not in GENERATOR_OPTIONS:
                raise WorkspaceError(f"Unsupported recorded generator option: {option}")
            if not separator:
                value = next(items, None)
                if value is None or value.startswith("--"):
                    raise WorkspaceError(f"Missing value for {option}")
            if option in RELOCATED_ARGUMENTS:
                if option in paths:
                    raise WorkspaceError(f"Duplicate recorded argument: {option}")
                paths[option] = value
                continue
            forwarded.append(f"{option}={value}")
        else:
            forwarded.append(item)
    if (mode == "compose") != ("--recipe" in paths):
        raise WorkspaceError("Only compose requires --recipe")
    parser = templates.make_parser() if mode == "instantiate" else blocks.make_parser()
    try:
        parsed = parser.parse_args([
            mode, *forwarded, "--output", ".", *([f"--recipe={paths['--recipe']}"] if mode == "compose" else []),
        ])
    except SystemExit as exc:
        raise WorkspaceError("Invalid recorded generator arguments") from exc
    if parsed.route != "plan9" or parsed.phase not in (4, 5):
        raise WorkspaceError("Generation parameters must specify ordinary Plan 9 in phase 4 or 5")
    return forwarded, paths, parsed


def generator_identity(mode, parsed, recipe, manifest):
    scripts = ["scripts/plan9_templates.py", "scripts/plan9_sve_syntax.py"]
    if mode == "instantiate":
        root = templates.DEFAULT_ASSETS
        index = templates.load_index(root)
        item = next((entry for entry in index["templates"] if entry["id"] == parsed.template_id), None)
        if item is None:
            raise WorkspaceError(f"Unknown archived template: {parsed.template_id}")
        sources = {name: sha256_file(templates.asset_path(root, name)) for name in item["files"].values()}
        expected = templates.digest(templates.json_bytes({"entry": item, "files": sources}))
        if manifest["template_sha256"] != expected or manifest["template_sources"] != sources:
            raise WorkspaceError("Template files or index entry differ from the generation manifest")
        if manifest.get("template_validation") not in (templates.template_validation(item["validation"]), item["validation"]):
            raise WorkspaceError("Template validation differs from the generation manifest")
        asset_files = sources
    else:
        root = blocks.DEFAULT_BLOCKS
        scripts += [
            "scripts/plan9_blocks.py", "scripts/plan9_region_match.py",
            "source-migration-scan/scripts/query_plan9_mapping.py",
        ]
        if recipe.get("model_callable"):
            scripts += ["scripts/plan9_callable.py", "scripts/plan9_go_declarations.go"]
        catalog, _ = blocks.load_catalog(root)
        by_id = {entry["id"]: entry for entry in catalog["templates"]}
        instances = recipe["blocks"]
        if len(instances) != len(manifest["blocks"]):
            raise WorkspaceError("Composition manifest block count differs from the recipe")
        asset_files = {}
        for instance, recorded in zip(instances, manifest["blocks"]):
            entry = by_id[instance["template_id"]]
            _, expanded = blocks.expand_block(root, entry, instance)
            recorded_contract = {key: value for key, value in recorded.items() if key != "emitted"}
            # Earlier manifests included the catalog's full validation object. Accept its exact contents only.
            if recorded_contract.get("validation") == entry["validation"]:
                recorded_contract["validation"] = expanded["validation"]
            if recorded_contract != expanded:
                raise WorkspaceError(f"Composition manifest differs for block {instance['id']}")
            asset_files[entry["file"]] = sha256_file(templates.asset_path(root, entry["file"]))
        if manifest["corpus_sha256"] != sha256_file(blocks.DEFAULT_CSV):
            raise WorkspaceError("Mapping corpus differs from the generation manifest")
        scripts.append(blocks.DEFAULT_CSV.relative_to(SKILL).as_posix())
    paths = [*(SKILL / name for name in scripts), root / "index.json", *(root / name for name in asset_files)]
    return {path.relative_to(SKILL).as_posix(): sha256_file(path) for path in paths}


def encoding_evidence(manifest):
    encoding = manifest.get("encoding") or {}
    probe = encoding.get("probe") or {}
    evidence = encoding.get("provenance") or (probe.get("reference_encoding") or {}).get("provenance") or {}
    return encoding.get("mode", "plan9"), probe.get("dialect"), evidence.get("encoder")


def verify_encoder(expected, executable):
    observed = templates.discover_encoder(executable, expected["kind"])
    def identity(encoder):
        value = {key: item for key, item in encoder.items() if key != "path"}
        value["version"] = "\n".join(
            line for line in value["version"].splitlines() if not line.startswith("InstalledDir:")
        )
        return value

    if identity(observed) != identity(expected):
        raise WorkspaceError("Current encoder differs from the recorded encoder")


def capture_generator(workspace, directory, spec, mode, context):
    forwarded, paths, args = generator_arguments(mode, spec["arguments"])
    original = workspace.path(spec["manifest"])
    manifest = read_json(original)
    if manifest.get("route") != "plan9" or manifest.get("phase") != args.phase or manifest.get("scope") != args.scope:
        raise WorkspaceError("Generator manifest disagrees about route, phase or scope")
    if mode == "instantiate" and any(manifest.get(key) != expected for key, expected in (
        ("template_id", args.template_id), ("package", args.package), ("function", args.function),
    )):
        raise WorkspaceError("Template manifest does not match generator arguments")
    observed = manifest.get("go") or ((manifest.get("encoding") or {}).get("probe") or {}).get("go")
    if observed and normalized_context(observed, workspace.repo) != normalized_context(context, workspace.repo):
        raise WorkspaceError("Current Go assembler differs from the generator manifest")
    recipe = None
    inputs = {}
    if mode == "compose":
        original_recipe = workspace.path(paths["--recipe"])
        recipe = read_json(original_recipe)
        if recipe.get("route") != "plan9" or recipe.get("schema_version") != SCHEMA_VERSION:
            raise WorkspaceError("Expected a version 1 ordinary Plan 9 composition recipe")
        if sha256_file(original_recipe) != manifest["recipe_sha256"]:
            raise WorkspaceError("Composition recipe differs from the generator manifest")
        recipe_folder = directory / "compose"
        inputs["--recipe"] = archive_file(workspace, original_recipe, recipe_folder / original_recipe.name)
        inputs["hosts"] = []
        for role in ("asm", "go"):
            relative = relative_name(recipe[f"{role}_source"])
            host = in_directory(original_recipe.parent, relative)
            if templates.digest(host.read_text(encoding="utf-8")) != manifest["source_hashes"][role]:
                raise WorkspaceError(f"Composition {role} host differs from the generator manifest")
            inputs["hosts"].append(archive_file(workspace, host, recipe_folder / relative))
    mode_used, dialect, encoder = encoding_evidence(manifest)
    decisions = workspace.path(paths["--decisions"]) if "--decisions" in paths else None
    if mode_used == "word":
        saved = manifest.get("word_authorization") or {}
        if decisions is None and saved.get("sha256") and manifest.get("resource_plan"):
            decisions = workspace.path("reports/plan9_decisions.json")
        try:
            checked = templates.word_policy(decisions, args, manifest["encoding"].get("probe") or {})
        except templates.Plan9Error as exc:
            raise WorkspaceError("Invalid WORD generation evidence: " + str(exc)) from exc
        # File locations can change when the decision is archived; its bytes and scope must match.
        if {k: v for k, v in checked.items() if k != "path"} != {k: v for k, v in saved.items() if k != "path"}:
            raise WorkspaceError("WORD policy differs from the generation manifest")
    if decisions is not None:
        inputs["--decisions"] = archive_file(workspace, decisions, directory / "plan9_decisions.json")
    requested_encoder = spec.get("encoder")
    if encoder and requested_encoder and Path(requested_encoder).resolve() != Path(encoder["path"]).resolve():
        raise WorkspaceError("Requested encoder differs from the generation manifest")
    if encoder:
        verify_encoder(encoder, requested_encoder or encoder["path"])

    basename = args.function.lower()
    if basename.startswith("_"):
        basename = "plan9" + basename
    required_outputs = {f"{basename}_arm64.s", f"{basename}_arm64.go"}
    expected = manifest["outputs"]
    allowed_outputs = required_outputs | ({f"{basename}_arm64_test.go"} if mode == "instantiate" else set())
    if not required_outputs <= set(expected) <= allowed_outputs:
        raise WorkspaceError("Unexpected generator outputs in the manifest")
    outputs = {}
    for name, expected_hash in expected.items():
        output = original.parent / name
        saved = archive_file(workspace, output, directory / "generated" / name)
        if saved["sha256"] != expected_hash:
            raise WorkspaceError(f"Generator output does not match its manifest: {name}")
        outputs[name] = saved
    if mode == "compose":
        emitted_asm = (original.parent / f"{basename}_arm64.s").read_text(encoding="utf-8").splitlines()
        for entry in manifest["blocks"]:
            if "emitted" not in entry:
                if manifest.get("resource_plan"):
                    raise WorkspaceError("Managed composition needs the emitted location of every slot")
                continue
            emitted = entry["emitted"]
            first, last = emitted["first_line"], emitted["last_line"]
            if not 1 <= first <= last <= len(emitted_asm):
                raise WorkspaceError(f"Composition manifest slot is outside the actual assembly: {entry['id']}")
            code = blocks.assembly_fragment("\n".join(emitted_asm[first - 1:last]))
            if templates.digest(code) != emitted["sha256"]:
                raise WorkspaceError(f"Composition manifest slot differs from the generated assembly: {entry['id']}")
    return {
        "arguments": spec["arguments"], "forwarded": forwarded, "inputs": inputs, "outputs": outputs,
        "manifest": archive_file(workspace, original, directory / "generated" / original.name),
        "skill_files": generator_identity(mode, args, recipe, manifest),
        "encoding": mode_used, "dialect": dialect, "encoder": encoder,
        "requested_encoder": requested_encoder,
    }


def record(workspace, source, *, require_resources=False):
    spec = read_json(workspace.path(source))
    directory = candidate_directory(workspace, spec)
    rejected = None
    checked_spec = spec
    if spec.get("status") == "integration_failed" or "first_entry_failure" in spec:
        from plan9_failed_entry import checked_failure
        if spec.get("status") != "integration_failed" or any(name in spec for name in
                ("failure_log", "resource_use", "result_tree", "first_entry_receipt", "generator")):
            raise WorkspaceError("Archive a failed integration separately from generation or a passing entry")
        rejected = checked_failure(workspace, spec)
        checked_spec = {**spec, "failure_log": rejected["first_entry_failure"]["path"]}
    resource_evidence = resources.check_record(workspace, checked_spec, required=require_resources)
    if resource_evidence and "first_entry_receipt" in resource_evidence:
        from plan9_entry_use import bind_use
        resource_evidence = bind_use(workspace, resource_evidence, spec["result_tree"], spec["differential_tests"])
    if (spec.get("schema_version") != SCHEMA_VERSION or spec.get("mode") not in MODES
            or spec.get("route", "plan9") != "plan9"):
        raise WorkspaceError("Expected schema_version=1 and mode instantiate, compose or patch")
    mode = spec["mode"]
    failed = checked_spec.get("failure_log")
    unstarted = spec.get("status") == "not_generated"
    complete = not (failed or unstarted)
    if unstarted:
        if not resource_evidence or failed or any(field in spec for field in ("result_tree", "resource_use", "generator")):
            raise WorkspaceError("An ungenerated revision needs a sealed plan and no generated result")
        resources.require_reason(spec)
    if not complete and resource_evidence:
        planned = read_json(verify_ref(workspace, resource_evidence["plan"]))
        from plan9_sve_execution import bind_failed_archive
        if rejected:
            resource_evidence.update(rejected)
        else:
            attempt = bind_failed_archive(workspace, planned, failed)
            if attempt:
                resource_evidence["generation_attempt"] = attempt
        spec.setdefault("differential_tests", planned["differential_tests"])
        files = spec.setdefault("inputs", [])
        if isinstance(files, list):
            listed = {item["path"] if isinstance(item, dict) else item for item in files}
            files.extend(item["path"] for item in planned["inputs"] if item["path"] not in listed)
        if not set(planned["differential_tests"]) <= set(spec["differential_tests"]):
            raise WorkspaceError("Keep the differential tests planned for the unsuccessful revision")
    base = workspace.commit(spec["base_commit"])
    parent = workspace.tree(spec["parent_tree"])
    source_file = relative_name(spec["source_file"])
    original = workspace.git_bytes("cat-file", "blob", f"{parent}:{source_file}")
    symbol = spec["symbol"]
    if not isinstance(symbol, str) or not symbol.strip():
        raise WorkspaceError("Expected a nonempty source symbol")
    settings = spec.get("build_env", {})
    if not isinstance(settings, dict) or set(settings) - BUILD_SETTINGS or any(not isinstance(v, str) for v in settings.values()):
        raise WorkspaceError("build_env must be a string mapping of supported Go settings")
    build_cwd = relative_name(spec.get("build_cwd", "."), allow_current=True)
    asmflags = string_list(spec.get("asmflags", []), "asmflags")
    validation = spec.get("inputs", [])
    if not isinstance(validation, list):
        raise WorkspaceError("inputs must be an array of validation artifacts")
    if failed and not workspace.path(failed).is_file():
        raise WorkspaceError("Generation failure log is missing")
    tests = string_list(spec.get("differential_tests", []), "differential_tests")
    if complete and (not tests or not validation):
        raise WorkspaceError("Record differential_tests and their fixed driver or input files before sealing")
    if len(set(tests)) != len(tests) or any(not re.fullmatch(r"Test\w*(?:/[^\s/]+)*", name) for name in tests):
        raise WorkspaceError("differential_tests must contain exact, unique Go test names")
    previous = None
    if spec["revision"] > 1:
        previous_file = candidate_directory(workspace, {
            "candidate_id": spec["candidate_id"], "revision": spec["revision"] - 1,
            "parent_revision": spec["revision"] - 2 or None,
        }) / "replay.json"
        previous = read_json(previous_file)
        identity = {
            "candidate_id": spec["candidate_id"], "revision": spec["parent_revision"],
            "base_commit": base, "source_file": source_file, "symbol": symbol,
            "source_sha256": templates.digest(original),
        }
        if any(previous.get(key) != value for key, value in identity.items()):
            raise WorkspaceError("A revision must retain the candidate identity and source function")
        if (not failed or resource_evidence) and not set(previous.get("differential_tests", [])) <= set(tests):
            raise WorkspaceError("The new revision must keep the previous revision's differential tests")

    receipt = {
        "schema_version": SCHEMA_VERSION,
        "status": "not_generated" if unstarted else "integration_failed" if rejected else "generation_failed" if failed else "recorded",
        "candidate_id": spec["candidate_id"], "revision": spec["revision"], "parent_revision": spec.get("parent_revision"),
        "base_commit": base, "parent_tree": parent, "source_file": source_file, "symbol": symbol,
        "source_sha256": templates.digest(original), "mode": mode, "route": "plan9",
        "build_cwd": build_cwd, "asmflags": asmflags, "build_env": settings,
        "source_root": str(workspace.repo), "go": spec.get("go"),
        "toolchain_flavor": spec.get("toolchain_flavor"),
        "differential_tests": tests,
    }
    if resource_evidence:
        receipt["resources"] = resource_evidence
    if unstarted:
        receipt["reason"] = spec["reason"]
    if complete:
        result = workspace.tree(spec["result_tree"])
        if result == parent:
            raise WorkspaceError("Candidate does not change the source tree")
        receipt["result_tree"] = result
        if mode != "patch":
            _, _, parsed = generator_arguments(mode, spec["generator"]["arguments"])
            receipt["toolchain_flavor"] = parsed.toolchain_flavor
        fingerprint_value, context = fingerprint(
            spec["go"], in_directory(workspace.repo, build_cwd), asmflags,
            receipt["toolchain_flavor"], workspace.repo, settings,
        )
        receipt["go"] = context["path"]
        receipt["toolchain"] = fingerprint_value
        if resource_evidence and "first_entry_receipt" in resource_evidence:
            from plan9_first_entry import check_archive_toolchain
            pilot = read_json(verify_ref(workspace, resource_evidence["first_entry_receipt"]))
            check_archive_toolchain(pilot["toolchain"], fingerprint_value)
        patch = workspace.git_bytes(
            "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv",
            "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", parent, result, "--",
        )
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir()
    pinned = {}
    try:
        receipt["validation_inputs"] = validation_inputs(workspace, directory, validation)
        if previous and (not failed or resource_evidence):
            old_inputs = previous["validation_inputs"]
            if previous["status"] == "generation_failed":
                previous_plan = (previous.get("resources") or {}).get("plan")
                fixed = read_json(verify_ref(workspace, previous_plan))["inputs"] if previous_plan else []
                fixed_ids = {(item["path"], item["sha256"]) for item in fixed}
                old_inputs = [item for item in old_inputs if item.get("target")
                              or (item["source_path"], item["archived"]["sha256"]) in fixed_ids]
            if not validation_identities(old_inputs) <= validation_identities(receipt["validation_inputs"]):
                raise WorkspaceError("The new revision must preserve the previously archived validation inputs")
        if failed:
            label = "first-entry-failure.json" if rejected else "generation-failed.log"
            receipt["failure_log"] = archive_file(workspace, failed, directory / label)
            if mode != "patch" and "generator" in spec:
                receipt["generator_attempt"] = spec["generator"]
        elif complete:
            delta = directory / "candidate.patch"
            delta.write_bytes(patch)
            receipt["patch"] = ref(workspace, delta)
            if mode != "patch":
                receipt["generator"] = capture_generator(workspace, directory, spec["generator"], mode, context)
        pin_prefix = f"refs/plan9/replay/{templates.digest(spec['candidate_id'])}/{spec['revision']}"
        trees = {"base": base, "parent": parent}
        if rejected:
            trees["rejected"] = rejected["failed_tree"]
        if complete:
            trees["result"] = result
        for role, tree in trees.items():
            name = f"{pin_prefix}/{role}"
            workspace.git("update-ref", name, tree, "0" * len(tree))
            pinned[name] = tree
        path = directory / "replay.json"
        write_json(path, receipt)
    except Exception:
        for name, tree in pinned.items():
            workspace.git("update-ref", "-d", name, tree)
        shutil.rmtree(directory)
        raise
    return {"status": receipt["status"], "recipe": str(path), "archive": ref(workspace, path)}


def authorize_replay_generation(roots, args, mode, requested):
    archive = os.environ.get("PLAN9_REPLAY_RECORD")
    if not archive or len(roots) != 1:
        return False
    root, = roots
    path = Path(archive).resolve()
    capture = read_json(path)
    if (capture.get("status") != "recorded" or capture.get("mode") != mode
            or path != root / "reports/plan9-candidates" / capture["candidate_id"] / str(capture["revision"]) / "replay.json"):
        return False
    output = Path(args.output).resolve()
    checkout = output.parent / "source"
    if (output.name != "generated" or not Path(args.build_cwd).resolve().is_relative_to(checkout)
            or checkout == Path(capture["source_root"]).resolve()):
        return False
    manifest_ref = capture["generator"]["manifest"]
    manifest_path = (root / manifest_ref["path"]).resolve()
    if manifest_path.parent != path.parent / "generated" or sha256_file(manifest_path) != manifest_ref["sha256"]:
        return False
    manifest = read_json(manifest_path)
    _, _, parsed = generator_arguments(mode, capture["generator"]["arguments"])
    if any(getattr(args, key) != getattr(parsed, key) for key in ("function", "package", "phase", "encoding")):
        return False
    if mode == "instantiate":
        return requested["template_id"] == manifest["template_id"]
    recipe = read_json(args.recipe)
    return (requested["blocks"] == [row["template_id"] for row in manifest["blocks"]]
            and sha256_file(args.recipe) == manifest["recipe_sha256"]
            and all(sha256_file(Path(args.recipe).parent / recipe[role + "_source"]) == digest
                    for role, digest in manifest["source_hashes"].items()))


def verify_generator(workspace, recipe, output, cwd, go, encoder, settings, flags):
    generator = recipe["generator"]
    manifest_path = verify_ref(workspace, generator["manifest"])
    archived = read_json(manifest_path)
    forwarded, _, _ = generator_arguments(recipe["mode"], generator["arguments"])
    if forwarded != generator["forwarded"]:
        raise WorkspaceError("Frozen generator arguments differ from the original invocation")
    mismatches = []
    for name, expected in generator["skill_files"].items():
        file = in_directory(SKILL, name)
        if not file.is_file() or sha256_file(file) != expected:
            mismatches.append(name)
    inputs = generator["inputs"]
    for host in inputs.get("hosts", []):
        verify_ref(workspace, host)
    for option in RELOCATED_ARGUMENTS:
        if option in inputs:
            forwarded += [f"{option}={verify_ref(workspace, inputs[option])}"]
    target = output / "generated"
    if mismatches:
        target.mkdir()
        if {name: item["sha256"] for name, item in generator["outputs"].items()} != archived["outputs"]:
            raise WorkspaceError("Archived generator output hashes differ from the manifest")
        for name, item in generator["outputs"].items():
            shutil.copyfile(verify_ref(workspace, item), in_directory(target, name))
        shutil.copyfile(manifest_path, in_directory(target, manifest_path.name))
        return {"status": "archived_outputs_restored", "changed_skill_files": mismatches}
    actual_encoder = encoder or (generator["encoder"] or {}).get("path") or generator.get("requested_encoder")
    if generator["encoder"]:
        expected = generator["encoder"]
        verify_encoder(expected, actual_encoder)
        if not any(option.startswith("--encoder-kind=") for option in forwarded):
            forwarded += [f"--encoder-kind={expected['kind']}"]
    if actual_encoder:
        forwarded += [f"--encoder={actual_encoder}"]
    script = "plan9_templates.py" if recipe["mode"] == "instantiate" else "plan9_blocks.py"
    temporary = output / "tmp"
    temporary.mkdir()
    with build_environment(settings), (output / "generation.log").open("wb") as log:
        process = subprocess.run(
            [sys.executable, str(SKILL / "scripts" / script), recipe["mode"], *forwarded,
             f"--go={go}", f"--build-cwd={cwd}", f"--output={target}", *(f"--asmflag={flag}" for flag in flags)],
            cwd=cwd, stdout=log, stderr=subprocess.STDOUT, check=False,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(temporary),
                     PLAN9_REPLAY_RECORD=str(candidate_directory(workspace, recipe) / "replay.json")),
        )
    if process.returncode != 0:
        raise WorkspaceError(f"Regeneration failed (exit {process.returncode}); see {output / 'generation.log'}")
    generated, = target.glob("*_plan9_manifest.json")
    manifest = read_json(generated)
    encoding, dialect, _ = encoding_evidence(manifest)
    if (encoding, dialect) != (generator["encoding"], generator["dialect"]):
        raise WorkspaceError("Regeneration selected a different encoding route")
    if manifest["outputs"] != archived["outputs"] or set(manifest["outputs"]) != set(generator["outputs"]):
        raise WorkspaceError("Regeneration changed the generator outputs")
    for name, artifact in generator["outputs"].items():
        verify_ref(workspace, artifact)
        if sha256_file(in_directory(target, name)) != artifact["sha256"]:
            raise WorkspaceError(f"Regenerated source does not match the archived bytes: {name}")
    return {"status": "regenerated"}


def replay(workspace, source, destination, go_override=None, encoder_override=None):
    source = workspace.path(source)
    recipe = read_json(source)
    if source != candidate_directory(workspace, recipe) / "replay.json":
        raise WorkspaceError("Expected the frozen candidate replay.json in its revision archive")
    if (recipe.get("schema_version") != SCHEMA_VERSION or recipe.get("status") != "recorded"
            or recipe.get("mode") not in MODES):
        raise WorkspaceError("Replay requires a complete, recorded version 1 candidate")
    workspace.commit(recipe["base_commit"])
    parent = workspace.tree(recipe["parent_tree"])
    actual_source = workspace.git_bytes("cat-file", "blob", f"{parent}:{relative_name(recipe['source_file'])}")
    if templates.digest(actual_source) != recipe["source_sha256"]:
        raise WorkspaceError("Candidate source does not match its archived digest")
    expected = workspace.tree(recipe["result_tree"])
    patch = verify_ref(workspace, recipe["patch"])
    if "resources" in recipe:
        plan = read_json(verify_ref(workspace, recipe["resources"]["plan"]))
        task_plan = read_json(verify_ref(workspace, plan["task_plan"]))
        if task_plan.get("first_entry_version") or "first_entry" in plan or "promotion_from" in plan:
            from plan9_entry_use import bind_use
            recipe["resources"] = bind_use(workspace, recipe["resources"], expected, recipe["differential_tests"], recipe["toolchain"])
            resources.verify_archive(workspace, recipe)
    for artifact in recipe["validation_inputs"]:
        verify_ref(workspace, artifact["archived"])
    output = workspace.fresh_path(destination)
    output.mkdir(parents=True)
    result = {
        "status": "replayed", "candidate_id": recipe["candidate_id"], "revision": recipe["revision"],
        "recipe": ref(workspace, source), "result_tree": expected,
    }
    try:
        checkout = workspace.checkout(parent, output / "source")
        cwd = in_directory(checkout, recipe["build_cwd"])
        original_root = recipe["source_root"]
        settings = {
            name: replace_project_path(value, original_root, checkout) for name, value in recipe["build_env"].items()
        }
        flags = [replace_project_path(flag, original_root, checkout) for flag in recipe["asmflags"]]
        toolchain, context = fingerprint(go_override or recipe["go"], cwd, flags, recipe["toolchain_flavor"], checkout, settings)
        if toolchain != recipe["toolchain"]:
            raise WorkspaceError("Current Go, assembler or build settings differ from the recorded toolchain context")
        if recipe["mode"] != "patch":
            result["generator"] = verify_generator(
                workspace, recipe, output, cwd, context["path"], encoder_override, settings, flags)
        workspace.apply_patch(checkout, patch)
        if workspace.index_tree(checkout) != expected:
            raise WorkspaceError("Replayed source tree differs from the recorded revision")
        result["source"] = str(checkout)
    except (WorkspaceError, templates.Plan9Error, OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        result.update(status="replay_failed", error=str(exc))
        write_json(output / "replay-result.json", result)
        raise
    write_json(output / "replay-result.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True, help="Isolated migration Git repository in WORK_DIR")
    commands = parser.add_subparsers(dest="command", required=True)
    inspect_command = commands.add_parser("inspect", help="Collect source-backed resource search results")
    inspect_command.add_argument("--spec", required=True)
    inspect_command.add_argument("--output", required=True)
    plan_command = commands.add_parser("plan", help="Validate and freeze a resource plan before generation")
    plan_command.add_argument("--spec", required=True)
    execute = commands.add_parser("execute", help="Seal and execute one regional resource plan, reusing its attempt")
    candidate = execute.add_mutually_exclusive_group(required=True)
    candidate.add_argument("--spec", help="Reviewed resource plan specification to seal before execution")
    candidate.add_argument("--plan", help="Previously sealed resource plan")
    execute.add_argument("--retry-failed", action="store_true")
    regions = commands.add_parser("regions", help="List independent Stage 4 regional SVE candidates")
    regions.add_argument("--inspection", required=True)
    pilot = commands.add_parser("first-entry", help="Exercise the first integrated ARM64 differential before propagation")
    pilot.add_argument("--plan", required=True)
    pilot.add_argument("--result-tree", required=True)
    pilot.add_argument("--output", required=True)
    pilot.add_argument("--qemu", help="Optional qemu-aarch64 executable for a semantics-only run")
    pilot.add_argument("--timeout", type=int, default=300, help="Per-command timeout in seconds")
    register = commands.add_parser("record", help="Freeze one candidate revision")
    register.add_argument("--spec", required=True)
    regenerate = commands.add_parser("replay", help="Restore one archived revision in a fresh directory")
    regenerate.add_argument("--recipe", required=True)
    regenerate.add_argument("--output", required=True)
    regenerate.add_argument("--go", help="Path to the same Go toolchain on the replay machine")
    regenerate.add_argument("--encoder", help="Path to the same encoder on the replay machine")
    args = parser.parse_args(argv)
    try:
        workspace = Workspace(args.work_dir, args.repo)
        if args.command == "inspect":
            result = resources.inspect(workspace, args.spec, args.output)
        elif args.command == "plan":
            result = resources.freeze_plan(workspace, args.spec)
        elif args.command == "execute":
            from plan9_sve_execution import execute_plan
            pinned = (resources.freeze_plan(workspace, args.spec)["resource_plan"] if args.spec
                      else ref(workspace, args.plan))
            result = execute_plan(workspace, pinned, retry=args.retry_failed)
        elif args.command == "regions":
            from plan9_regional import worklist

            result = worklist(workspace, args.inspection)
        elif args.command == "first-entry":
            from plan9_first_entry import run
            result = run(workspace, args.plan, args.result_tree, args.output, args.qemu, args.timeout)
        elif args.command == "record":
            result = record(workspace, args.spec, require_resources=True)
        else:
            result = replay(workspace, args.recipe, args.output, args.go, args.encoder)
    except (WorkspaceError, templates.Plan9Error, OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("status") in {"generation_failed", "integration_failed"} else 0


if __name__ == "__main__":
    sys.exit(main())
