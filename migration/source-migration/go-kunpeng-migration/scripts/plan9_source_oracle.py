"""Record an independent native-source run when multiple representations satisfy a public API."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

from plan9_verify import test_results
from plan9_tasks import within
from plan9_workspace import WorkspaceError, read_json, ref, sha256_file, verify_ref, write_json

SHA = re.compile("[0-9a-f]{64}")
MARK = "PLAN9_SOURCE_ORACLE "


def checkpoints(rows):
    if not isinstance(rows, list) or not rows:
        raise WorkspaceError("The native source must actually return data at the declared boundary")
    keys = None
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"before", "after", "progress", "iterations"}:
            raise WorkspaceError("Identify the complete source state at the actual before/after boundary")
        if any(type(row[k]) is not int or row[k] < 0 for k in ("progress", "iterations")):
            raise WorkspaceError("Invalid native source progress")
        for moment in ("before", "after"):
            values = row[moment]
            if not isinstance(values, dict) or not values or any(not isinstance(k, str) or not k
                    or not SHA.fullmatch(str(v)) for k, v in values.items()):
                raise WorkspaceError("Freeze the source state fields and their canonical byte digests")
            if keys is not None and keys != values.keys():
                raise WorkspaceError("Native state coverage changed between the recorded boundaries")
            keys = values.keys()
    return rows


def output_lines(log, test):
    chunks = []
    for raw in log.read_text().splitlines():
        event = json.loads(raw)
        if event.get("Test") == test and event.get("Action") == "output":
            chunks.append(event.get("Output", ""))
    return "".join(chunks).splitlines()


def observation(log, test, input_sha):
    found = [json.loads(line[len(MARK):]) for line in output_lines(log, test) if line.startswith(MARK)]
    if len(found) != 1 or not test_results(log, [test])[1]:
        raise WorkspaceError("The frozen native source test must pass and emit one observed result")
    row = found[0]
    if (row.get("input_sha256") != input_sha or type(row.get("consumed")) is not int or row["consumed"] <= 0
            or type(row.get("raw_size")) is not int or row["raw_size"] <= 0
            or any(not SHA.fullmatch(str(row.get(k))) for k in ("logical_sha256", "raw_sha256", "state_sha256"))):
        raise WorkspaceError("Require actual source input, public result, raw representation and observed state")
    checkpoints(row.get("boundaries"))
    return row


class ArtifactRoot:
    """The source host can archive a cross-built binary without a target checkout."""

    def __init__(self, directory):
        self.root = Path(directory).resolve(strict=True)

    def path(self, value):
        return within(self.root, value)

    def relative(self, value):
        return self.path(value).relative_to(self.root).as_posix()


def read_oracle(ws, reference, function_id, entry, payload):
    from plan9_loop_compare import native_machine

    record = read_json(verify_ref(ws, reference))
    spec = read_json(verify_ref(ws, record["spec"]))
    if (record.get("schema_version") != 1 or record.get("kind") != "native-source-oracle"
            or spec.get("function_id") != function_id or spec.get("entry") != entry
            or spec["input"] != payload or spec["goarch"] != function_id.split(":", 1)[0]):
        raise WorkspaceError("The source oracle belongs to another function, entry, architecture or workload")
    for frozen in [spec["input"], spec["source"], *spec["provenance"], *(r["source"] for r in spec["overlays"])]:
        verify_ref(ws, frozen)
    _, file, _ = function_id.split(":", 2)
    if spec["source_file"] != file or not spec["provenance"]:
        raise WorkspaceError("Bind the original assembly file and reproducible native test build to the oracle")
    elf = verify_ref(ws, spec["binary"])
    listing = verify_ref(ws, record["disassembly"]).read_text()
    source_symbol = function_id.rsplit(":", 1)[-1].removeprefix("·").removesuffix("(SB)")
    linked = spec["linked_symbol"]
    headers = [line for line in listing.splitlines() if re.match(
        r"^TEXT " + re.escape(linked) + r"(?:\.abi[0-9]+)?\(SB\) ", line)]
    if (native_machine(elf) != spec["goarch"] or not record.get("host") or record.get("goarch") != spec["goarch"]
            or not linked.endswith("." + source_symbol) or not any(
                line.endswith("/" + file) or line.endswith(" " + file) for line in headers)
            or not re.search(r"\b0x[0-9a-f]+\b", listing)):
        raise WorkspaceError("Check the native source executable and linked source function")
    log = verify_ref(ws, record["log"])
    measured = observation(log, spec["test"], spec["input"]["sha256"])
    if measured != record.get("measured"):
        raise WorkspaceError("Source oracle changed after the archived native test")
    return spec, measured


def capture(ws, specification, output, go):
    from plan9_loop_compare import native_machine

    spec_ref = ref(ws, specification)
    spec = read_json(verify_ref(ws, spec_ref))
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
    binary = verify_ref(ws, spec["binary"])
    test = spec["test"]
    if (platform.system() != "Linux" or not arch or arch != spec["goarch"] or native_machine(binary) != arch
            or not re.fullmatch(r"Test\w+", test) or not spec["provenance"]):
        raise WorkspaceError("Run the original named Go test and linked function on the native source host")
    output = ws.path(output)
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        cwd = Path(temp)
        for overlay in spec["overlays"]:
            target = (cwd / overlay["target"]).resolve()
            if not target.is_relative_to(cwd) or target.exists():
                raise WorkspaceError("Invalid source input overlay")
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(verify_ref(ws, overlay["source"]), target)
        symbol = "^" + re.escape(spec["linked_symbol"]) + r"(\.abi[0-9]+)?$"
        commands = {
            "disassembly": [str(go), "tool", "objdump", "-s", symbol, str(binary)],
            "log": [str(go), "tool", "test2json", "-p", spec["entry"], str(binary), "-test.v",
                    "-test.run=^" + test + "$", "-test.count=1"],
        }
        env = {**os.environ, "GOMAXPROCS": "1", "PLAN9_ENTRY_INPUT": str(verify_ref(ws, spec["input"]))}
        for label, command in commands.items():
            with (output / label).open("xb") as log:
                process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, cwd=cwd, timeout=120, env=env)
            if process.returncode:
                raise WorkspaceError("Native source run failed. See " + str(output / label))
    measured = observation(output / "log", test, spec["input"]["sha256"])
    value = {"schema_version": 1, "kind": "native-source-oracle", "spec": spec_ref, "goarch": arch,
             "host": platform.node(), "commands": commands, "go_sha256": sha256_file(go),
             "disassembly": ref(ws, output / "disassembly"), "log": ref(ws, output / "log"), "measured": measured}
    reference = output / "receipt.json"
    write_json(reference, value)
    result = ref(ws, reference)
    read_oracle(ws, result, spec["function_id"], spec["entry"], spec["input"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--go", type=Path, required=True)
    args = parser.parse_args()
    try:
        ws = ArtifactRoot(args.work_dir)
        print(json.dumps(capture(ws, args.spec, args.output, args.go.resolve(strict=True))))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
