#!/usr/bin/env python3
"""Run stage-5 checks on an isolated Plan 9 delivery tree and archive the results."""

import argparse
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json


BUILD_KINDS = {"amd64_build": "amd64", "arm64_build": "arm64", "asmdecl": "arm64"}
TEST_KINDS = {"differential", "dispatch", "fallback", "specialty"}
DRIVER_KINDS = {"coverage", "performance"}
CHECK_KINDS = set(BUILD_KINDS) | TEST_KINDS | DRIVER_KINDS
CHECK_ORDER = {**dict.fromkeys(BUILD_KINDS, 0), **dict.fromkeys(TEST_KINDS, 1), "coverage": 2, "performance": 3}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


def strings(values, field, nonempty=False):
    if (not isinstance(values, list) or (nonempty and not values)
            or any(not isinstance(value, str) or not value or "\0" in value for value in values)):
        raise WorkspaceError("Expected an array of strings for " + field)
    return values


def required_checks(proposal):
    if proposal.get("schema_version") != 1 or not isinstance(proposal.get("required_checks"), list):
        raise WorkspaceError("Expected a version 1 proposal with required_checks")
    checks = {}
    for check in proposal["required_checks"]:
        name, kind = check["id"], check["kind"]
        if not ID.fullmatch(name) or name in checks or kind not in CHECK_KINDS:
            raise WorkspaceError("Invalid or repeated required check: " + name)
        if kind in TEST_KINDS:
            tests = strings(check.get("tests"), name + ".tests", nonempty=True)
            if any(not test.startswith("Test") for test in tests) or len(set(tests)) != len(tests):
                raise WorkspaceError("Expected distinct Go test names for " + name)
        checks[name] = check
    if not checks:
        raise WorkspaceError("The proposal must require verification")
    return checks


def relative_path(value):
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise WorkspaceError("Expected a relative path within the verification directory: " + str(value))
    return path


def local_path(directory, value):
    path = directory / relative_path(value)
    if path.resolve() != path:
        raise WorkspaceError("Verification paths cannot traverse symbolic links: " + str(path))
    return path


def load_spec(spec, checks):
    if spec.get("schema_version") != 1 or not isinstance(spec.get("checks"), dict):
        raise WorkspaceError("Expected a version 1 verification spec with a checks object")
    if set(spec["checks"]) != set(checks):
        raise WorkspaceError("Verification spec checks must match the proposal")
    if not Path(spec["go"]["path"]).is_absolute():
        raise WorkspaceError("Use the project's locked absolute Go executable path")
    if not isinstance(spec.get("overlays", []), list):
        raise WorkspaceError("Expected an overlays array")
    for name, required in checks.items():
        details = spec["checks"][name]
        kind = required["kind"]
        if type(details.get("timeout_seconds", 600)) is not int or details.get("timeout_seconds", 600) <= 0:
            raise WorkspaceError("Expected a positive timeout_seconds for " + name)
        relative_path(details.get("cwd", "."))
        if not isinstance(details.get("inputs", []), list):
            raise WorkspaceError("Expected an inputs array for " + name)
        if kind in BUILD_KINDS:
            strings(details.get("args"), name + ".args", nonempty=True)
            if "output" in details and (kind == "asmdecl" or relative_path(details["output"]) == Path(".")):
                raise WorkspaceError("Expected a build output name relative to the evidence directory: " + name)
            continue
        package = details.get("package")
        if not isinstance(package, str) or not package or package.startswith("-") or "..." in package:
            raise WorkspaceError("Select a single Go test package for " + name)
        flags = strings(details.get("build_args", []), name + ".build_args")
        if any(flag.partition("=")[0] in ("-c", "-args", "--", "-o", "-n") for flag in flags):
            raise WorkspaceError("Build flags must preserve the locked test output for " + name)
        if kind in TEST_KINDS:
            strings(details.get("test_args", []), name + ".test_args")
            continue
        argv = strings(details.get("argv"), name + ".argv", nonempty=True)
        if not Path(argv[0]).is_absolute() or not {"@BINARY@", "@EVIDENCE_DIR@"}.issubset(argv):
            raise WorkspaceError("A verification driver must use an absolute executable, @BINARY@ and @EVIDENCE_DIR@")
        artifacts = strings(details.get("artifacts"), name + ".artifacts", nonempty=True)
        if len(set(artifacts)) != len(artifacts) or any(relative_path(item) == Path(".") for item in artifacts):
            raise WorkspaceError("Expected distinct artifact paths for " + name)
        if not details.get("inputs"):
            raise WorkspaceError("Record the driver inputs for " + name)
    return spec


def ensure_tree(ws, checkout, tree, overlays):
    if ws.index_tree(checkout) != tree or ws.git_bytes("diff", "--no-ext-diff", "--name-only", "-z", "--", cwd=checkout):
        raise WorkspaceError("Verification changed the production source tree")
    actual = ws.git_bytes("ls-files", "--others", "-z", cwd=checkout).split(b"\0")[:-1]
    if set(map(os.fsdecode, actual)) != set(overlays):
        raise WorkspaceError("Verification checkout contains unexpected files")
    for target, expected in overlays.items():
        if sha256_file(local_path(checkout, target)) != expected:
            raise WorkspaceError("Verification changed the test overlay: " + target)


def add_overlays(ws, checkout, spec):
    expected = {}
    for overlay in spec.get("overlays", []):
        destination = local_path(checkout, overlay["target"])
        target = destination.relative_to(checkout)
        if (not (destination.name.endswith("_test.go") or "testdata" in target.parts[:-1])
                or destination.exists()):
            raise WorkspaceError("Overlays must add new *_test.go or testdata files: " + overlay["target"])
        source = verify_ref(ws, overlay["source"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        expected[target.as_posix()] = overlay["source"]["sha256"]
    return expected


def verify_inputs(ws, checkout, proposal, spec):
    for detail in spec["checks"].values():
        for artifact in detail.get("inputs", []):
            verify_ref(ws, artifact)
    installed = {relative_path(item["target"]).as_posix(): item["source"] for item in spec.get("overlays", [])}
    for artifact in installed.values():
        verify_ref(ws, artifact)
    for candidate in proposal.get("candidates", []):
        scoped = [item["id"] for item in proposal["required_checks"]
                  if (item.get("candidate_id"), item.get("revision")) == (candidate["candidate_id"], candidate["revision"])]
        declared = list(installed.values())
        for check in scoped:
            declared.extend(spec["checks"][check].get("inputs", []))
        for frozen in candidate.get("validation_inputs", []):
            archived = frozen["archived"]
            verify_ref(ws, archived)
            if frozen.get("target"):
                target = local_path(checkout, frozen["target"])
                matches = target.is_file() and sha256_file(target) == archived["sha256"]
            else:
                matches = any(item["path"] in (archived["path"], frozen["source_path"])
                              and item["sha256"] == archived["sha256"] for item in declared)
            if not matches:
                raise WorkspaceError("Frozen verification input missing or changed: " + frozen["source_path"])


def arm64_binary(path):
    with path.open("rb") as stream:
        header = stream.read(20)
    return len(header) == 20 and header[:6] == b"\x7fELF\x02\x01" and header[18:] == b"\xb7\0"


def test_results(log, tests):
    # The package can succeed while an individual requested test was skipped or absent.
    seen = set()
    outcomes = {}
    package_outcome = None
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                name, action = event.get("Test"), event.get("Action")
                if name in tests:
                    if action == "run":
                        seen.add(name)
                    elif action in ("pass", "skip", "fail"):
                        if outcomes.get(name) not in ("fail", "skip"):
                            outcomes[name] = action
                elif not name and action in ("pass", "skip", "fail"):
                    package_outcome = action
    results = {name: outcomes.get(name, "missing") if name in seen else "missing" for name in tests}
    return results, package_outcome == "pass" and all(result == "pass" for result in results.values())


def run_command(argv, cwd, env, log, timeout):
    with log.open("xb") as stream:
        try:
            with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stream,
                                  stderr=subprocess.STDOUT, start_new_session=True) as process:
                try:
                    return process.wait(timeout=timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    stream.write(b"\nVerification command interrupted or timed out\n")
                    if isinstance(exc, KeyboardInterrupt):
                        raise
                    return 124
        except OSError as exc:
            stream.write((str(exc) + "\n").encode("utf-8", errors="replace"))
            return 126


def build_env(ws, spec, details, arch, cache):
    changes = {**spec.get("env", {}), **details.get("env", {})}
    if any(not isinstance(value, str) or "\0" in value or key.startswith("GIT_") for key, value in changes.items()):
        raise WorkspaceError("Expected explicit string build environment settings")
    for key, fallback in (("GOCACHE", "cache"), ("GOTMPDIR", "tmp"), ("GOMODCACHE", "modules")):
        directory = ws.path(changes.get(key, cache / fallback))
        if directory == ws.repo or ws.repo in directory.parents:
            raise WorkspaceError("Keep build caches outside the candidate repository")
        directory.mkdir(parents=True, exist_ok=True)
        changes[key] = str(directory)
    changes.update(GOOS="linux", GOARCH=arch, GOTOOLCHAIN="local")
    return changes


def tracked_config(ws, checkout, cwd, filename):
    path = (cwd / filename).resolve()
    try:
        relative = path.relative_to(checkout).as_posix()
    except ValueError as exc:
        raise WorkspaceError("Go verification config is outside the sealed checkout: " + filename) from exc
    if not path.is_file():
        raise WorkspaceError("Go verification config is missing: " + filename)
    ws.git("--literal-pathspecs", "ls-files", "--error-unmatch", "--", relative, cwd=checkout)


def verify_go_flags(ws, checkout, cwd, flags):
    remaining = iter(flags)
    for flag in remaining:
        if not flag.startswith("-"):
            continue
        name, equals, value = flag.lstrip("-").partition("=")
        if name in ("C", "n", "o", "overlay", "asmdecl"):
            raise WorkspaceError("Verification controls this Go flag: " + flag)
        if name == "modfile":
            path = value if equals else next(remaining, "")
            tracked_config(ws, checkout, cwd, path)


def verify_go_environment(ws, checkout, cwd, details, effective, arch):
    if effective.get("GOOS") != "linux" or effective.get("GOARCH") != arch:
        raise WorkspaceError("Go verification target differs from the required architecture")
    for key in ("GOWORK", "GOMOD"):
        if effective.get(key) not in (None, "", "off", os.devnull):
            tracked_config(ws, checkout, cwd, effective[key])
    verify_go_flags(ws, checkout, cwd, shlex.split(effective.get("GOFLAGS", "")))
    verify_go_flags(ws, checkout, cwd, details.get("args", details.get("build_args", [])))


def locked_toolchains(ws, proposal, spec):
    toolchains = []
    for candidate in proposal.get("candidates", []):
        recipe = read_json(verify_ref(ws, candidate["replay"]))
        identity = recipe["toolchain"]
        if identity["binary_sha256"] != spec["go"]["sha256"]:
            raise WorkspaceError("Verification Go must match the recorded candidate toolchain")
        toolchains.append(identity)
    return toolchains


def run_check(ws, required, details, spec, checkout, evidence, cache, ensure_source, toolchains):
    name, kind = required["id"], required["kind"]
    directory = evidence / name
    directory.mkdir()
    log = directory / "run.log"
    cwd = local_path(checkout, details.get("cwd", "."))
    arch = BUILD_KINDS.get(kind, "arm64")
    change_env = build_env(ws, spec, details, arch, cache)
    env = {**ws.env, **change_env}
    go = spec["go"]["path"]
    timeout = details.get("timeout_seconds", 600)
    result = {"id": name, "kind": kind, "cwd": ws.relative(cwd), "env": change_env}
    ensure_source()
    if kind in BUILD_KINDS:
        if kind == "asmdecl":
            argv = [go, "vet", "-asmdecl"]
        else:
            argv = [go, "build"]
            output = os.devnull
            if "output" in details:
                destination = local_path(directory, details["output"])
                as_directory = details["output"].endswith("/")
                (destination if as_directory else destination.parent).mkdir(parents=True, exist_ok=True)
                output = str(destination) + (os.sep if as_directory else "")
            argv.extend(("-o", output))
        argv.extend(details["args"])
    elif sys.platform != "linux" or platform.machine().lower() not in ("aarch64", "arm64"):
        log.write_text("This check requires native Linux arm64 execution.\n", encoding="utf-8")
        result.update(status="blocked", exit_code=None, log=ref(ws, log))
        return result

    env_log = directory / "go-env.json"
    env_argv = [go, "env", "-json", "GOFLAGS", "GOWORK", "GOMOD", "GOTOOLDIR", "GOVERSION", "GOOS", "GOARCH"]
    code = run_command(env_argv, cwd, env, env_log, timeout)
    result["go_env"] = ref(ws, env_log)
    if code != 0:
        log.write_text("Could not read the effective Go configuration.\n", encoding="utf-8")
        result.update(status="fail", exit_code=code, log=ref(ws, log))
        return result
    effective = read_json(env_log)
    verify_go_environment(ws, checkout, cwd, details, effective, arch)
    assembler_hash = sha256_file(Path(effective["GOTOOLDIR"]) / "asm")
    if any(assembler_hash != identity["assembler_sha256"] for identity in toolchains):
        raise WorkspaceError("Verification assembler differs from the candidate toolchain")
    result["assembler_sha256"] = assembler_hash
    ensure_source()
    if kind in BUILD_KINDS:
        result.update(argv=argv, exit_code=run_command(argv, cwd, env, log, timeout))
        result.update(status="pass" if result["exit_code"] == 0 else "fail", log=ref(ws, log))
        return result

    binary = directory / "project.test"
    build_log = directory / "build.log"
    build = [go, "test", "-c", "-o", str(binary), *details.get("build_args", []), details["package"]]
    code = run_command(build, cwd, env, build_log, timeout)
    result.update(build_argv=build, build_exit_code=code, build_log=ref(ws, build_log))
    if code != 0 or not binary.is_file() or not arm64_binary(binary):
        log.write_text("A native arm64 test executable was not produced.\n", encoding="utf-8")
        result.update(status="fail", exit_code=None, log=ref(ws, log))
        return result

    result["binary"] = ref(ws, binary)
    ensure_source()
    if kind in TEST_KINDS:
        argv = [go, "tool", "test2json", "-p", details["package"], str(binary), "-test.v", *details.get("test_args", [])]
    else:
        substitutions = {"@BINARY@": str(binary), "@EVIDENCE_DIR@": str(directory)}
        argv = [substitutions.get(value, value) for value in details["argv"]]
    code = run_command(argv, cwd, env, log, timeout)
    result.update(argv=argv, exit_code=code, log=ref(ws, log))
    passed = code == 0
    if kind in TEST_KINDS:
        result["tests"], completed = test_results(log, required["tests"])
        passed = passed and completed
    else:
        artifacts = [local_path(directory, value) for value in details["artifacts"]]
        available = [path for path in artifacts if path.is_file() and path.stat().st_size]
        result["artifacts"] = [ref(ws, path) for path in available]
        passed = passed and len(available) == len(artifacts)
    verify_ref(ws, result["binary"])
    result["status"] = "pass" if passed else "fail"
    return result


def blocked_check(ws, evidence, required, reason):
    path = evidence / (required["id"] + ".blocked.log")
    path.write_text(reason + "\n", encoding="utf-8")
    return {"id": required["id"], "kind": required["kind"], "status": "blocked", "exit_code": None,
            "log": ref(ws, path)}


def verify(ws, proposal_path, spec_path, output):
    proposal_path, spec_path = ws.path(proposal_path), ws.path(spec_path)
    output = ws.fresh_path(output)
    if output == ws.repo or ws.repo in output.parents:
        raise WorkspaceError("Keep verification receipts outside the candidate repository")
    proposal = read_json(proposal_path)
    checks = required_checks(proposal)
    tree = ws.tree(proposal["result_tree"])
    ws.commit(proposal["base_commit"])
    spec = load_spec(read_json(spec_path), checks)
    if sha256_file(spec["go"]["path"]) != spec["go"]["sha256"]:
        raise WorkspaceError("Locked Go executable digest does not match the verification spec")
    toolchains = locked_toolchains(ws, proposal, spec)
    output.parent.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix="plan9-verify-", dir=output.parent))
    archived_spec = evidence / "spec.json"
    write_json(archived_spec, spec)
    receipt = {"schema_version": 1, "proposal": ref(ws, proposal_path), "spec": ref(ws, archived_spec),
               "base_commit": proposal["base_commit"], "result_tree": tree, "evidence_dir": ws.relative(evidence),
               "host": {"system": sys.platform, "machine": platform.machine()}, "checks": [], "status": "fail"}
    checkout = evidence / "source"
    try:
        checkout = ws.checkout(tree, checkout)
        receipt["source"] = ws.relative(checkout)
        ensure_tree(ws, checkout, tree, {})
        overlays = add_overlays(ws, checkout, spec)
        receipt["overlays"] = overlays

        def ensure_source():
            ensure_tree(ws, checkout, tree, overlays)
            verify_inputs(ws, checkout, proposal, spec)

        with tempfile.TemporaryDirectory(prefix="build-", dir=evidence) as temp:
            ordered = sorted(checks.values(), key=lambda check: CHECK_ORDER[check["kind"]])
            for required in ordered:
                if required["kind"] in DRIVER_KINDS and any(item["status"] != "pass" for item in receipt["checks"]):
                    result = blocked_check(ws, evidence, required, "A prerequisite verification check failed or was blocked.")
                else:
                    result = run_check(ws, required, spec["checks"][required["id"]], spec, checkout,
                                       evidence, Path(temp), ensure_source, toolchains)
                receipt["checks"].append(result)
                ensure_source()
        if all(result["status"] == "pass" for result in receipt["checks"]):
            receipt["status"] = "pass"
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError) as exc:
        receipt["error"] = str(exc)
    except KeyboardInterrupt:
        receipt["error"] = "Verification interrupted"
    write_json(output, receipt)
    return receipt


def validate_receipt(workspace, proposal_path, verification_path):
    """Validate the evidence for the exact proposal before allowing patch publication."""
    ws = workspace
    proposal_path, verification_path = ws.path(proposal_path), ws.path(verification_path)
    proposal, receipt = read_json(proposal_path), read_json(verification_path)
    required = required_checks(proposal)
    if (receipt.get("schema_version") != 1 or receipt.get("status") != "pass"
            or receipt.get("proposal") != ref(ws, proposal_path)
            or receipt.get("base_commit") != proposal.get("base_commit")
            or receipt.get("result_tree") != proposal.get("result_tree")):
        raise WorkspaceError("Verification did not pass for this exact proposal")
    spec = load_spec(read_json(verify_ref(ws, receipt["spec"])), required)
    toolchains = locked_toolchains(ws, proposal, spec)
    checkout = ws.path(receipt["source"])
    evidence = ws.path(receipt["evidence_dir"])
    if checkout != evidence / "source":
        raise WorkspaceError("Verification source is outside its recorded evidence directory")
    declared_overlays = {relative_path(item["target"]).as_posix(): item["source"]["sha256"]
                         for item in spec.get("overlays", [])}
    if receipt.get("overlays") != declared_overlays:
        raise WorkspaceError("Verification overlay record does not match the spec")
    ensure_tree(ws, checkout, proposal["result_tree"], declared_overlays)
    verify_inputs(ws, checkout, proposal, spec)
    checks = receipt["checks"]
    if len(checks) != len(required) or {check["id"] for check in checks} != set(required):
        raise WorkspaceError("Verification evidence does not cover every required check")
    for result in checks:
        name, kind = result["id"], result["kind"]
        if kind != required[name]["kind"] or result.get("status") != "pass" or type(result.get("exit_code")) is not int or result["exit_code"] != 0:
            raise WorkspaceError("Verification evidence failed for " + name)
        directory = evidence / name
        log = verify_ref(ws, result["log"])
        env_log = verify_ref(ws, result["go_env"])
        if log != directory / "run.log" or env_log != directory / "go-env.json":
            raise WorkspaceError("Verification logs belong to a different check: " + name)
        effective = read_json(env_log)
        details = spec["checks"][name]
        cwd = local_path(checkout, details.get("cwd", "."))
        arch = BUILD_KINDS.get(kind, "arm64")
        if (result["cwd"] != ws.relative(cwd) or result["env"].get("GOARCH") != arch
                or result["env"].get("GOOS") != "linux"):
            raise WorkspaceError("Verification source directory or build target does not match " + name)
        verify_go_environment(ws, checkout, cwd, details, effective, arch)
        if any(result["assembler_sha256"] != identity["assembler_sha256"] for identity in toolchains):
            raise WorkspaceError("Verification assembler evidence does not match " + name)
        if kind in BUILD_KINDS:
            continue
        if receipt["host"].get("system") != "linux" or receipt["host"].get("machine", "").lower() not in ("aarch64", "arm64"):
            raise WorkspaceError("Native ARM verification is missing for " + name)
        binary = verify_ref(ws, result["binary"])
        if (result.get("build_exit_code") != 0 or binary != directory / "project.test"
                or not arm64_binary(binary) or verify_ref(ws, result["build_log"]) != directory / "build.log"):
            raise WorkspaceError("Verification binary is missing or incompatible for " + name)
        if kind in TEST_KINDS:
            tests, passed = test_results(log, required[name]["tests"])
            if not passed or result.get("tests") != tests:
                raise WorkspaceError("Required named Go tests did not pass for " + name)
        else:
            for artifact in spec["checks"][name]["inputs"]:
                verify_ref(ws, artifact)
            artifacts = [verify_ref(ws, artifact) for artifact in result["artifacts"]]
            expected = [local_path(directory, item) for item in details["artifacts"]]
            if artifacts != expected or any(not artifact.stat().st_size for artifact in artifacts):
                raise WorkspaceError("Verification artifacts are missing for " + name)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--repo", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Execute the checks and archive a verification receipt")
    for name in ("proposal", "spec", "output"):
        run.add_argument("--" + name, required=True)
    args = parser.parse_args()
    try:
        ws = Workspace(args.work_dir, args.repo)
        result = verify(ws, args.proposal, args.spec, args.output)
        print(json.dumps({"status": result["status"], "verification": ws.relative(args.output),
                          "evidence_dir": result["evidence_dir"]}, ensure_ascii=False))
        return 0 if result["status"] == "pass" else 1
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
