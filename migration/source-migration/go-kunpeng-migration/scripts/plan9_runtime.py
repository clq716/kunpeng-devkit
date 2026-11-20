"""Capture the target process and selected OpenCode session for a migration run."""

import argparse
from contextlib import contextmanager
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from plan9_workspace import WorkspaceError, read_json, sha256_file, write_json


RUNTIME_FILE = Path("reports/plan9-runtime.json")
# Linux AArch64 AT_HWCAP / AT_HWCAP2, bit numbers from asm/hwcap.h.
FEATURE_BITS = {"asimd": (0, 1), "aes": (0, 3), "pmull": (0, 4), "sha1": (0, 5),
                "sha2": (0, 6), "crc32": (0, 7), "asimddp": (0, 20), "sve": (0, 22),
                "sve2": (1, 1), "i8mm": (1, 13)}
SESSION = re.compile(r"ses_[A-Za-z0-9_-]+")
MODEL_PART = re.compile(r"[A-Za-z0-9_.:+-]+")


class ModelServiceError(WorkspaceError):
    """A shared model service problem, not an implementation rejection."""


def opencode_binary():
    candidate = os.environ.get("PLAN9_SVE_OPENCODE") or shutil.which("opencode") or Path.home() / ".opencode/bin/opencode"
    path = shutil.which(str(candidate))
    if not path:
        raise ModelServiceError("Cannot locate the configured OpenCode executable")
    return str(Path(path).resolve())


def model_selector(model):
    if (not isinstance(model, dict) or not isinstance(model.get("providerID"), str)
            or not MODEL_PART.fullmatch(model["providerID"]) or not isinstance(model.get("id"), str)
            or not all(MODEL_PART.fullmatch(component) for component in model["id"].split("/"))):
        raise ModelServiceError("Missing or invalid OpenCode provider/model identity")
    variant = model.get("variant")
    if variant is not None and (not isinstance(variant, str) or not MODEL_PART.fullmatch(variant)):
        raise ModelServiceError("Invalid OpenCode model variant")
    return model["providerID"] + "/" + model["id"] + ("#" + variant if variant else "")


def session_model(session, *, binary, env=None, message_ids=None):
    """Inspect runtime-produced message metadata, never archive transcript or credentials."""
    if not isinstance(session, str) or not SESSION.fullmatch(session):
        raise ModelServiceError("A concrete OpenCode session ID is required")
    try:
        result = subprocess.run([binary, "--standalone", "session", "export", "--sanitize", session],
                                env=env, capture_output=True, check=False, timeout=45)
        if result.returncode:
            raise ModelServiceError(f"OpenCode session export failed for {session} (exit {result.returncode})")
        export = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise ModelServiceError(f"Cannot verify the model for {session}: {exc}") from exc
    info = export.get("info") or {}
    if info.get("id") != session:
        raise ModelServiceError("OpenCode exported a different session")
    assistants = [row for row in export.get("messages", []) if row.get("type") == "assistant"]
    if message_ids is None:
        assistants = assistants[-1:]
    else:
        assistants = [row for row in assistants if row.get("id") in message_ids]
        if {row["id"] for row in assistants} != set(message_ids):
            raise ModelServiceError("No exported assistant metadata for the source-producing message")
    if not assistants:
        raise ModelServiceError("No assistant message has yet confirmed the selected model in " + session)
    models = {model_selector(row.get("model")) for row in assistants}
    if len(models) != 1 or info.get("model") and model_selector(info["model"]) not in models:
        raise ModelServiceError("OpenCode session and message model identities disagree")
    source = assistants[-1]["model"]
    model = {key: source[key] for key in ("providerID", "id", "variant") if source.get(key)}
    return {"session": session, "messages": [row["id"] for row in assistants], "model": model}


def capabilities(words, vl):
    states = {}
    for name, (word, bit) in FEATURE_BITS.items():
        value = words[word]
        states[name] = "unknown" if value is None else "supported" if value & (1 << bit) else "unsupported"
    if states["sve"] == "supported" and vl is None:
        states["sve"] = "unknown"
    if states["sve2"] == "supported" and states["sve"] != "supported":
        states["sve2"] = "unknown"
    return {key: sorted(name for name, value in states.items() if value == state) for key, state in
            (("features", "supported"), ("unknown_features", "unknown"), ("unsupported_features", "unsupported"))} | {
                "features_state": states}


def measured_target():
    host = os.uname()
    if host.sysname != "Linux" or host.machine.lower() not in ("aarch64", "arm64"):
        raise WorkspaceError("Capture target capabilities on the actual Linux ARM64 host")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.getauxval.argtypes = [ctypes.c_ulong]
    libc.getauxval.restype = ctypes.c_ulong
    words = []
    for tag in (16, 26):
        ctypes.set_errno(0)
        value = libc.getauxval(tag)
        words.append(None if ctypes.get_errno() else value)
    vl = None
    if words[0] is not None and words[0] & (1 << 22):
        value = libc.prctl(51, 0, 0, 0, 0)  # PR_SVE_GET_VL includes flags above bit 15.
        if value >= 0:
            vl = value & 0xffff
            if not 16 <= vl <= 256 or vl % 16:
                raise WorkspaceError("Invalid process SVE vector length reported by the kernel")
    return {"machine": host.machine, "system": host.sysname, "node": host.nodename, "release": host.release,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "hwcap": words, "sve_vl_bytes": vl, **capabilities(words, vl)}


def write_target_receipt(output):
    target = measured_target()
    value = {"schema_version": 1, "probe": "linux-arm64-auxv-prctl", "target": target}
    try:
        write_json(output, value)
    except FileExistsError:
        if read_json(output) != value:
            raise WorkspaceError("A different target probe already exists at " + str(output))
    return {"path": str(output), "sha256": sha256_file(output)}


def recorded_target(source):
    value = json.loads(source)
    if value.get("schema_version") != 1 or value.get("probe") != "linux-arm64-auxv-prctl":
        raise WorkspaceError("Expected an original plan9_runtime.py target probe")
    target = value["target"]
    hwcap, vl = target["hwcap"], target["sve_vl_bytes"]
    if (target.get("machine") not in ("aarch64", "arm64") or target.get("system") != "Linux"
            or not all(isinstance(target.get(key), str) and target[key] for key in ("node", "boot_id", "release"))
            or not isinstance(hwcap, list) or len(hwcap) != 2
            or any(word is not None and (type(word) != int or not 0 <= word < 2**64) for word in hwcap)
            or vl is not None and (type(vl) != int or not 16 <= vl <= 256 or vl % 16
                                   or hwcap[0] is None or not hwcap[0] & (1 << 22))
            or any(target.get(k) != v for k, v in capabilities(hwcap, vl).items())):
        raise WorkspaceError("Invalid target identity, capability bits or process SVE vector length")
    return target


def imported_probe(root, source):
    raw = Path(source).read_bytes()
    target = recorded_target(raw)
    digest = hashlib.sha256(raw).hexdigest()
    path = root / "reports" / "target-probes" / (digest + ".json")
    if path.resolve() != path:
        raise WorkspaceError("Keep the imported target probe in the run workspace")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(raw)
        tmp.flush()
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            if sha256_file(path) != digest:
                raise WorkspaceError("Different bytes exist for the imported target probe")
    return target, {"path": path.relative_to(root).as_posix(), "sha256": digest}


def run_context(work_dir, reference=None):
    root = Path(work_dir).resolve(strict=True)
    path = root / RUNTIME_FILE
    if path.resolve() != path or not path.is_file():
        raise WorkspaceError("Missing sealed target/model context; run plan9_runtime.py capture on the target")
    actual = {"path": RUNTIME_FILE.as_posix(), "sha256": sha256_file(path)}
    if reference is not None and reference != actual:
        raise WorkspaceError("The active runtime context differs from the sealed reference")
    record = read_json(path)
    target = record["target"]
    if record.get("schema_version") != 1 or any(target.get(k) != v for k, v in
            capabilities(target["hwcap"], target["sve_vl_bytes"]).items()):
        raise WorkspaceError("Target feature decisions differ from the recorded kernel probe")
    if probe := record.get("target_receipt"):
        digest = probe["sha256"]
        expected = Path("reports/target-probes") / (digest + ".json")
        archived = root / expected
        if (not re.fullmatch("[0-9a-f]{64}", digest) or probe.get("path") != expected.as_posix()
                or archived.resolve() != archived or sha256_file(archived) != digest
                or recorded_target(archived.read_bytes()) != target):
            raise WorkspaceError("Run context differs from its original target probe")
    model_selector(record["parent"]["model"])
    return actual, record


def model_runtime_input(work_dir, reference):
    """Project the sealed target probe and parent model into the worker's actual input."""
    if not reference:
        raise WorkspaceError("Model request needs the sealed runtime reference")
    source, record = run_context(work_dir, reference)
    target = record["target"]
    return {"runtime_context": source, "probe": record.get("target_receipt", source),
            "machine": target["machine"], "system": target["system"], "hwcap": target["hwcap"],
            "sve_vl_bytes": target["sve_vl_bytes"], "features": target["features"],
            "unsupported_features": target["unsupported_features"], "unknown_features": target["unknown_features"],
            "model": model_selector(record["parent"]["model"])}


def capture(work_dir, parent_session, target_receipt=None):
    root = Path(work_dir).resolve()
    path = root / RUNTIME_FILE
    if path.resolve() != path:
        raise WorkspaceError("Use a regular work-directory runtime record")
    path.parent.mkdir(parents=True, exist_ok=True)
    observed = session_model(parent_session, binary=opencode_binary())
    target, probe = imported_probe(root, target_receipt) if target_receipt else (measured_target(), None)
    value = {"schema_version": 1, "target": target, "parent": observed}
    if probe:
        value["target_receipt"] = probe
    try:
        write_json(path, value)
    except FileExistsError:
        _, existing = run_context(root)
        if (existing["target"] != target or (probe and existing.get("target_receipt") != probe)
                or existing["parent"]["session"] != parent_session
                or existing["parent"]["model"] != observed["model"]):
            raise WorkspaceError("Existing run was captured on another target, parent session or model")
    return run_context(root)[0]


def model_events(path):
    for line in path.read_text(errors="replace").splitlines():
        if line.lstrip().startswith("{"):
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                yield item


def provider_failure(path):
    for event in model_events(path):
        if event.get("type") == "error":
            error = event.get("error")
            if not isinstance(error, dict):
                continue
            status = error.get("status")
            name = str(error.get("type") or error.get("name") or "model.error")
            if (name.startswith("provider.") and status is None or status in (401, 402, 403, 404, 429)
                    or isinstance(status, int) and status >= 500):
                return f"OpenCode {name} (HTTP {status}); see original model event"
    return None


def source_session(path):
    sessions, messages = set(), set()
    for event in model_events(path):
        if event.get("type") != "text":
            continue
        part = event.get("part") or {}
        sessions.add(event.get("sessionID"))
        messages.add(part.get("messageID"))
    if len(sessions) != 1 or not all(messages) or not messages:
        raise ModelServiceError("Cannot attribute source output to one OpenCode session and its assistant messages")
    return sessions.pop(), messages


def verify_worker(path, record, parent):
    session, messages = source_session(path)
    if (record.get("session") != session or set(record.get("messages", [])) != messages
            or record.get("model") != parent["model"] or session == parent["session"]):
        raise ModelServiceError("Source-producing OpenCode worker does not match the sealed parent model")


def model_gate_dir(root, reference):
    return Path(root) / "reports" / "plan9-model-service" / reference["sha256"]


@contextmanager
def model_service(root, reference, log_path):
    """Serialize the first live request. After attestation allow other workers to run concurrently."""
    directory = model_gate_dir(root, reference)
    directory.mkdir(parents=True, exist_ok=True)
    blocked, verified = directory / "blocked.json", directory / "verified.json"
    with (directory / "gate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if blocked.exists():
            raise ModelServiceError("Model service is blocked; inspect " + str(blocked))
        first = not verified.exists()
        epoch = len(list(directory.glob("recovered-*.json")))
        if not first:
            fcntl.flock(lock, fcntl.LOCK_UN)
        try:
            yield
        except ModelServiceError as exc:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not blocked.exists() and epoch == len(list(directory.glob("recovered-*.json"))):
                log = {"log": str(log_path.relative_to(root))} if log_path.is_file() else {}
                write_json(blocked, {"error": str(exc), **log})
            raise
        else:
            if first:
                write_json(verified, {"verified_log": str(log_path.relative_to(root))})


def resume_service(root):
    reference, _ = run_context(root)
    directory = model_gate_dir(root, reference)
    with (directory / "gate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        blocked = directory / "blocked.json"
        if not blocked.is_file():
            raise WorkspaceError("No shared model service failure to resume")
        (directory / "verified.json").unlink(missing_ok=True)
        # Retain the previous block reason and path through recovery.
        with blocked.open() as stream:
            previous = json.load(stream)
        n = len(list(directory.glob("recovered-*.json")))
        write_json(directory / f"recovered-{n+1}.json", previous)
        blocked.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("capture", "verify-target", "resume-model"):
        sub = commands.add_parser(name)
        sub.add_argument("--work-dir", type=Path, required=True)
        if name == "capture":
            sub.add_argument("--parent-session", default=os.environ.get("PLAN9_PARENT_SESSION_ID"))
            sub.add_argument("--target-receipt", type=Path, help="Original probe file captured on the remote target")
    probe = commands.add_parser("target", help="Capture the target CPU directly without a model session")
    probe.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "capture":
            result = capture(args.work_dir, args.parent_session, args.target_receipt)
        elif args.command == "target":
            result = write_target_receipt(args.output)
        elif args.command == "resume-model":
            resume_service(args.work_dir.resolve())
            result = {"status": "ready_for_one_probe"}
        else:
            reference, record = run_context(args.work_dir)
            if measured_target() != record["target"]:
                raise WorkspaceError("This process is running under different target or SVE VL conditions")
            result = {"status": "verified", "runtime_context": reference}
        print(json.dumps(result, ensure_ascii=False))
    except (WorkspaceError, OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
