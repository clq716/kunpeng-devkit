"""Identify and recover previously executed, repeatable named assertions."""

import ctypes
import hashlib
import json
import os
from pathlib import Path

from plan9_workspace import WorkspaceError, read_json, ref, verify_ref


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode("ascii")).hexdigest()


def native_context():
    # A reboot, cpuset change, different ISA or SVE VL starts a fresh series.
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        libc = ctypes.CDLL(None)
        libc.getauxval.restype = ctypes.c_ulong
        hwcap, hwcap2 = libc.getauxval(16), libc.getauxval(26)
        uname = os.uname()
        vector_length = None
        if uname.machine.lower() in ("aarch64", "arm64") and hwcap & (1 << 22):
            vector_length = libc.prctl(51, 0, 0, 0, 0)  # PR_SVE_GET_VL
            if vector_length < 0:
                return None
        if boot:
            return [*uname, boot, sorted(os.sched_getaffinity(0)), hwcap, hwcap2, vector_length]
    except (AttributeError, OSError, ValueError):
        pass
    return None


def assertion_identity(required, details, spec, tree, checkout, env, effective, settings, result, test_args):
    host = native_context()
    if host is None:
        return None
    # Only verifier-owned scratch directory names change between runs. Explicit
    # environment overrides, including user-provided caches, remain in the key.
    configured = {**spec.get("env", {}), **details.get("env", {})}
    runtime = {key: value for key, value in env.items()
               if key not in ("GOCACHE", "GOTMPDIR", "GOMODCACHE") or key in configured}
    go_env = dict(effective)
    for key in ("GOMOD", "GOWORK"):
        if key in go_env and Path(go_env[key]).is_absolute():
            try:
                go_env[key] = {"checkout": Path(go_env[key]).relative_to(checkout).as_posix()}
            except ValueError:
                pass
    return {"version": 1, "host": digest(host), "environment": digest(runtime),
            "toolchain": digest([spec["go"], result["assembler_sha256"], settings, go_env]),
            "tree": tree, "overlays": digest(spec.get("overlays", [])),
            "check": digest([required, details, test_args]), "binary": result["binary"]["sha256"]}


def read_previous(ws, receipt_path):
    origin = ref(ws, receipt_path)
    return origin, read_json(verify_ref(ws, origin))


def matching_assertion(ws, receipt, required, details, spec, tree, result, args, test_results):
    """Revalidate just this check. A later failed or blocked sibling is irrelevant."""
    name = required["id"]
    rows = [row for row in receipt["checks"] if row["id"] == name]
    if (receipt.get("schema_version") != 1 or receipt.get("result_tree") != tree
            or len(rows) != 1 or not isinstance(result.get("assertion_identity"), dict)):
        raise WorkspaceError("No matching assertion in previous verification")
    row = rows[0]
    identity = row.get("assertion_identity")
    if not isinstance(identity, dict):
        raise WorkspaceError("Previous assertion has no reproducible identity")
    changed = [field for field, value in result["assertion_identity"].items() if identity.get(field) != value]
    if changed or identity != result["assertion_identity"]:
        raise WorkspaceError("Assertion identity changed: " + ", ".join(changed or ["schema"]))
    if (row["kind"] != required["kind"] or row["status"] != "pass"
            or row["exit_code"] != 0 or row["build_exit_code"] != 0
            or row["binary"]["sha256"] != result["binary"]["sha256"]
            or row["assembler_sha256"] != result["assembler_sha256"] or "test" in row.get("reused", {})):
        raise WorkspaceError("Assertion conditions or outcome differ")
    saved_proposal = read_json(verify_ref(ws, receipt["proposal"]))
    saved_spec = read_json(verify_ref(ws, receipt["spec"]))
    if (required not in saved_proposal["required_checks"] or saved_proposal["result_tree"] != tree
            or saved_spec["checks"][name] != details or saved_spec["go"] != spec["go"]
            or saved_spec.get("env", {}) != spec.get("env", {})
            or saved_spec.get("overlays", []) != spec.get("overlays", [])):
        raise WorkspaceError("Assertion spec differs")
    directory = ws.path(receipt["evidence_dir"]) / name
    for field, filename in (("go_env", "go-env.json"), ("build_log", "build.log"),
                            ("binary", "project.test"), ("log", "run.log")):
        if verify_ref(ws, row[field]) != directory / filename:
            raise WorkspaceError("Assertion evidence belongs to another check")
    argv = row["argv"]
    if (argv[:5] != [spec["go"]["path"], "tool", "test2json", "-p", details["package"]]
            or argv[6:] != ["-test.v", *args] or not Path(argv[5]).is_absolute()
            or ref(ws, argv[5])["sha256"] != result["binary"]["sha256"]):
        raise WorkspaceError("Assertion command or executed binary differs")
    tests, passed = test_results(directory / "run.log", required["tests"])
    if not passed or row["tests"] != tests:
        raise WorkspaceError("Named assertions did not pass")
    return row


def find_previous(ws, previous, required, details, spec, tree, result, args, test_results):
    if previous is None:
        return None
    try:
        origin, receipt = previous
        row = matching_assertion(ws, receipt, required, details, spec, tree, result, args, test_results)
        # Point straight to the run that executed the assertion, even on a third retry.
        if "resumed_from" in row:
            origin = row["resumed_from"]
            receipt = read_json(verify_ref(ws, origin))
            row = matching_assertion(ws, receipt, required, details, spec, tree, result, args, test_results)
        if "resumed_from" not in row:
            return origin, row
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        result["resume_miss"] = str(exc)
    return None
