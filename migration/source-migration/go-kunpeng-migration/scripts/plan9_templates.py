#!/usr/bin/env python3
"""Search and instantiate reviewed Plan 9 candidates; encode SVE with an assembler.

The index describes candidates, not proof of semantic or performance correctness.
Use the generator identified by the source project for Native/Loader inputs.
Only the Python standard library is required. Build tools are used as subprocesses.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile

# Keep direct CLI runs from creating a cache in the skill directory.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from plan9_sve_syntax import DIALECTS, lower_sve, unsupported_sve_form


DEFAULT_ASSETS = Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64"
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
GO_KEYWORDS = set("break default func interface select case defer go map struct chan else goto package switch const fallthrough if range type continue for import return var".split())
SVE_MARKER = re.compile(r"^\s*//\s*SVE:\s*(.*?)\s*$")
PLACEHOLDER = re.compile(r"{{\s*([^{}]+?)\s*}}")
# This is an encoding-helper vocabulary, not the scope of functions the skill can
# migrate. Instructions outside it require model analysis or another checked path.
INHERENT_SVE = set("ptrue ptrues pfalse whilelo whilels whilelt whilele whilehi whilehs whilegt whilege cntb cnth cntw cntd incb inch incw incd decb dech decw decd incp decp addvl addpl rdvl cntp ptest pfirst pnext brka brkb brkn brkpa brkpb".split())


class Plan9Error(Exception):
    def __init__(self, message, code="invalid_request", **details):
        super().__init__(message)
        self.code = code
        self.details = details


def digest(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Plan9Error("Cannot read JSON %s: %s" % (path, exc))


def generation_resource_plan(args, mode, requested):
    path = getattr(args, "resource_plan", None)
    locations = [Path(getattr(args, name, None) or ".").resolve() for name in ("build_cwd", "output")]
    managed = {root for location in locations for root in (location, *location.parents)
               if (root / "asm_graph/task-plan-active.json").is_file()}
    if path is None:
        if managed:
            # Archived regeneration uses its own checkout and captured arguments. Its caller checks output bytes.
            from plan9_replay import authorize_replay_generation
            if not authorize_replay_generation(managed, args, mode, requested):
                raise Plan9Error("Managed generation requires a sealed --resource-plan", "invalid_resource_plan")
        return None
    if managed and any(not Path(path).resolve().is_relative_to(root) for root in managed):
        raise Plan9Error("Use the resource plan belonging to this migration workspace", "invalid_resource_plan")

    from plan9_resources import check_generation

    try:
        reference = check_generation(path, mode, args, requested)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise Plan9Error(str(exc), "invalid_resource_plan") from exc
    sha256 = reference["sha256"]
    if sha256 != getattr(args, "expected_resource_plan_sha256", sha256):
        raise Plan9Error("Resource plan changed during generation", "invalid_resource_plan")
    return {"sha256": sha256}


def go_version(value):
    match = re.fullmatch(r"(?:go)?(\d+)\.(\d+)(?:\.(\d+))?(?:(?:rc|beta)\d+)?", value)
    if not match:
        raise Plan9Error("Expected a Go version such as 1.16 or go1.26.0, got %r" % value)
    return tuple(int(part or "0") for part in match.groups())


def asset_path(root, relative):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise Plan9Error("Template file must be a relative path: %r" % relative)
    resolved = (root / relative).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        raise Plan9Error("Template file escapes the asset root: %s" % relative)
    if not resolved.is_file():
        raise Plan9Error("Missing template file: %s" % relative)
    return resolved


def load_index(root, index_name="index.json"):
    root = Path(root).resolve()
    index = read_json(asset_path(root, index_name))
    if not isinstance(index, dict) or index.get("schema_version") != 1 or not isinstance(index.get("templates"), list):
        raise Plan9Error("Expected schema_version=1 and templates array")
    seen = set()
    for item in index["templates"]:
        validate_entry(root, item)
        if item["id"] in seen:
            raise Plan9Error("Duplicate template id: " + item["id"])
        seen.add(item["id"])
    return index


def validate_entry(root, item):
    if not isinstance(item, dict):
        raise Plan9Error("Each template must be an object")
    for field in ("id", "semantic", "signature", "min_go", "abi", "vl", "toolchain_flavor"):
        if not isinstance(item.get(field), str) or not item[field]:
            raise Plan9Error("Template requires nonempty string %s" % field)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", item["id"]):
        raise Plan9Error("Invalid template id: " + item["id"])
    if item.get("variant") not in ("scalar", "neon", "sve", "structure"):
        raise Plan9Error("Invalid variant: " + item["id"])
    if item.get("kind") not in ("kernel", "structure") or item["vl"] not in ("none", "agnostic"):
        raise Plan9Error("Invalid kind or VL policy: " + item["id"])
    if item["abi"] != "ABI0":
        raise Plan9Error("This template library currently requires ABI0: " + item["id"])
    go_version(item["min_go"])
    if "max_go" in item:
        if not isinstance(item["max_go"], str):
            raise Plan9Error("max_go must be a version string: " + item["id"])
        if go_version(item["max_go"]) < go_version(item["min_go"]):
            raise Plan9Error("max_go precedes min_go: " + item["id"])
    for field in ("keywords", "features", "constraints", "registers", "sources"):
        if not isinstance(item.get(field), list) or any(not isinstance(x, str) for x in item[field]):
            raise Plan9Error("Expected string array %s in %s" % (field, item["id"]))
    corpus_ids = item.get("corpus_ids", [])
    if not isinstance(corpus_ids, list) or any(
            not isinstance(identifier, str) or not re.fullmatch(r"[SVCM]\d+", identifier)
            for identifier in corpus_ids):
        raise Plan9Error("Invalid corpus_ids in " + item["id"])
    validation = item.get("validation", {})
    if not isinstance(validation, dict) or validation.get("status") not in ("candidate", "functionally-validated") or not isinstance(validation.get("evidence"), list):
        raise Plan9Error("Expected candidate/functionally-validated status and evidence array: " + item["id"])
    if any(not isinstance(evidence, str) or not evidence.strip() for evidence in validation["evidence"]):
        raise Plan9Error("Validation evidence must contain nonempty scoped strings: " + item["id"])
    if validation["status"] == "functionally-validated" and not validation["evidence"]:
        raise Plan9Error("Functionally validated template must carry scoped evidence: " + item["id"])
    files = item.get("files", {})
    if not isinstance(files, dict) or set(files) not in ({"asm", "go"}, {"asm", "go", "test"}):
        raise Plan9Error("Template needs asm and go files, with an optional test file: " + item["id"])
    found_sve = False
    for role, relative in files.items():
        text = asset_path(root, relative).read_text(encoding="utf-8")
        unknown = set(PLACEHOLDER.findall(text)) - {"PACKAGE", "FUNCTION"}
        if unknown:
            raise Plan9Error("Unknown placeholders in %s: %s" % (relative, sorted(unknown)))
        if re.search(r"\b(?:WORD|DWORD)\s+\$", text):
            raise Plan9Error("Pre-encoded WORD/DWORD is not accepted in templates: %s; use an SVE marker with recorded provenance" % relative)
        for line in text.splitlines():
            marker = SVE_MARKER.fullmatch(line)
            if marker:
                if role != "asm":
                    raise Plan9Error("SVE markers must occur in asm files: " + relative)
                check_sve_instruction(marker.group(1))
                found_sve = True
    if found_sve and "sve" not in item["features"]:
        raise Plan9Error("SVE template must declare sve feature: " + item["id"])


def check_route(route):
    if route != "plan9":
        raise Plan9Error("This helper accepts Plan 9 inputs. Use the source project's generator for Native/Loader inputs.", "native_route_not_supported")


# Catalog signatures use simple Go value types. Keep unhandled forms on the
# existing textual search path (functions, maps with compound types, etc.).
GO_TYPE = r"(?:\*|\[\d*\])*(?:[^\W\d]\w*\.)?[^\W\d]\w*"
GO_PARAM = re.compile(rf"(?:(?P<name>[^\W\d]\w*)\s+)?(?P<type>{GO_TYPE})")
GO_TYPE_ALIASES = {"byte": "uint8", "rune": "int32"}


def signature_types(fields):
    named = False
    pending = []
    types = []
    for field in fields.split(","):
        if not field.strip():
            continue
        match = GO_PARAM.fullmatch(field.strip())
        if not match:
            return None
        name, kind = match.group("name", "type")
        if name:
            named = True
        kind = re.sub(r"(?<![.\w])(?:byte|rune)$", lambda alias: GO_TYPE_ALIASES[alias[0]], kind)
        if name:
            types.extend([kind] * (len(pending) + 1))
            pending.clear()
        else:
            pending.append(kind)
    if named:
        return tuple(types) if not pending else None
    return tuple(pending)


def signature_shape(signature):
    match = re.fullmatch(
        rf"func\s+(?:[^\W\d]\w*|\{{\{{FUNCTION\}}\}})\s*\(([^()]*)\)\s*(?:\(([^()]*)\)|({GO_TYPE}))?",
        signature.strip(),
    )
    if not match:
        return None
    parameters = signature_types(match[1])
    results = signature_types(match[2] or match[3] or "")
    return (parameters, results) if parameters is not None and results is not None else None


def hardware_features(values):
    """Canonical capability names used by the resource catalog; absence stays unknown."""
    if values is None:
        return None
    names = {feature.strip().lower() for feature in values}
    if "neon" in names:
        names.remove("neon")
        names.add("asimd")
    return sorted(names)


def compatible(item, args):
    version = getattr(args, "go_version", None)
    if version:
        requested = go_version(version)
        if requested < go_version(item["min_go"]) or (item.get("max_go") and requested > go_version(item["max_go"])):
            return False
    for arg, field in (("abi", "abi"), ("vl", "vl"), ("variant", "variant"), ("kind", "kind"), ("toolchain_flavor", "toolchain_flavor")):
        value = getattr(args, arg, None)
        # An SVE source template can be adapted to another assembler dialect.
        # Its recorded flavor still describes its historical evidence.
        if (arg == "toolchain_flavor" and "sve" in item["features"]
                and getattr(args, "encoding", None) in ("auto", "native")):
            continue
        if value and value != item[field]:
            return False
    features = getattr(args, "feature", None)
    if features is not None and not set(item["features"]).issubset(set(features)):
        return False
    signature = getattr(args, "signature", None)
    if signature:
        declaration = re.sub(r"^\s*func\s+[^\W\d]\w*\s*(?=\()", "func {{FUNCTION}}", signature, count=1)
        shape = signature_shape(declaration)
        template_shape = signature_shape(item["signature"])
        if shape is not None and template_shape is not None:
            if shape != template_shape:
                return False
        elif re.sub(r"\s+", "", declaration).lower() not in re.sub(r"\s+", "", item["signature"]).lower():
            return False
    return True


def template_validation(validation):
    """Public template verification fields; the catalog retains the underlying audit evidence."""
    return {key: validation[key] for key in ("status", "source_sha256") if key in validation}


def candidate_contract(entry, fields=("id", "kind", "semantic", "keywords", "corpus_ids", "variant",
                                      "signature", "abi", "min_go", "max_go", "toolchain_flavor", "features",
                                      "vl", "writable_slices", "constraints", "registers", "files", "scope")):
    """Expose implementation requirements and template identity, leaving corpus history in the index."""
    contract = {key: entry[key] for key in fields if key in entry}
    if "validation" in entry:
        contract["validation"] = template_validation(entry["validation"])
    return contract


def search(index, args):
    # A pasted Plan 9 symbol locates the source. Its spelling carries no contract.
    query = re.sub(r"(?<!\S)(?:[^\s]*·[^\s]*|[^\s]+\(SB\))(?=\s|$)", "", args.query)
    tokens = query.casefold().split()
    ranked = getattr(args, "semantic_search", False)
    words = set(re.findall(r"[^\W_]+", query.casefold()))
    result = []
    scores = {}
    for item in index["templates"]:
        if not compatible(item, args):
            continue
        haystack = " ".join([item["id"], item["semantic"], item["signature"]] + item["keywords"]).casefold()
        if ranked:
            vocabulary = " ".join([item["semantic"], *item["keywords"]]).casefold()
            overlap = words.intersection(re.findall(r"[^\W_]+", vocabulary))
            if not overlap and not args.signature:
                continue
            scores[item["id"]] = len(overlap)
        elif (args.query.strip() and not tokens and not getattr(args, "signature", None)
              or not all(token in haystack for token in tokens)):
            continue
        result.append(candidate_contract(item))
    if ranked:
        result.sort(key=lambda item: -scores[item["id"]])
    return {"status": "ok", "candidates": result, "note": "Search matches are candidates; suitability, toolchain support and target performance still require validation."}


def check_sve_instruction(instruction):
    if not instruction or any(c in instruction for c in (";", "//", "/*", "\n", "\r", "\x00")):
        raise Plan9Error("SVE marker must contain one instruction", "needs_model_plan9_analysis")
    if not re.fullmatch(r"[A-Za-z0-9_.,{}\[\] /+#\-]+", instruction):
        raise Plan9Error("Unsupported symbol or syntax in SVE marker: " + instruction, "needs_model_plan9_analysis")
    tokens = instruction.lower().split(None, 1)
    # The target encoder determines whether this opcode exists in the selected ISA.
    # A local vocabulary only covers reviewed native Go spellings. It must not
    # veto legitimate GNU forms before the verified WORD path can assemble them.
    if not tokens or not re.fullmatch(r"[a-z][a-z0-9]*", tokens[0]):
        raise Plan9Error("Expected an instruction mnemonic: " + instruction, "needs_model_plan9_analysis")
    if re.search(r"\b(?:sp|wsp|x(?:18|27|28|29|30)|w(?:18|27|28|29|30))\b", instruction, re.I):
        raise Plan9Error("Stack/reserved-register handling must remain explicit Plan 9 logic: " + instruction, "needs_model_plan9_analysis")
    if tokens[0] not in INHERENT_SVE and not re.search(r"\b[ZP]\d+(?:\b|\.)", instruction, re.I):
        raise Plan9Error("Marker is not an identifiable SVE instruction: " + instruction, "needs_model_plan9_analysis")


def run(command, **kwargs):
    try:
        completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   encoding="utf-8", errors="replace", timeout=60, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Plan9Error("Tool invocation failed: %s" % exc, "tool_error")
    if completed.returncode:
        raise Plan9Error("Tool failed (%s): %s" % (Path(command[0]).name, completed.stderr.strip() or completed.stdout.strip()), "tool_error")
    return completed.stdout


def discover_encoder(explicit=None, kind=None):
    executable = None
    if explicit:
        executable = shutil.which(explicit) or (str(Path(explicit).resolve()) if Path(explicit).is_file() else None)
    else:
        executable = shutil.which("llvm-mc")
        if not executable:
            paths = sorted(Path("/usr/lib").glob("llvm-*/bin/llvm-mc"), key=lambda p: p.as_posix(), reverse=True)
            executable = str(next((p for p in paths if p.is_file() and os.access(str(p), os.X_OK)), "")) or None
        executable = executable or shutil.which("clang")
    if not executable:
        raise Plan9Error("No LLVM MC or clang assembler found; supply --encoder", "encoder_unavailable")
    name = Path(executable).name
    if not kind:
        kind = "llvm-mc" if "llvm-mc" in name else ("clang" if "clang" in name else None)
    if kind not in ("llvm-mc", "clang"):
        raise Plan9Error("Specify --encoder-kind llvm-mc or clang for this executable")
    executable = str(Path(executable).resolve())
    version = run([executable, "--version"]).strip()
    flags = (["-triple=aarch64-unknown-linux-gnu", "-mattr=+sve", "-filetype=obj"] if kind == "llvm-mc" else
             ["--target=aarch64-unknown-linux-gnu", "-march=armv8-a+sve", "-c", "-x", "assembler"])
    return {"kind": kind, "path": executable, "version": version, "flags": flags,
            "binary_sha256": digest(Path(executable).read_bytes())}


def elf_text_without_relocations(data):
    """Read ELF64 little-endian AArch64 .text, rejecting relocation-bearing input."""
    if len(data) < 64 or data[:6] != b"\x7fELF\x02\x01":
        raise Plan9Error("Encoder did not produce a little-endian ELF64 object", "invalid_encoder_output")
    if struct.unpack_from("<HH", data, 16) != (1, 183):
        raise Plan9Error("Encoder object is not relocatable AArch64 ELF", "invalid_encoder_output")
    offset = struct.unpack_from("<Q", data, 40)[0]
    entsize, count, names_index = struct.unpack_from("<HHH", data, 58)
    if entsize != 64 or not count or names_index >= count or offset + count * entsize > len(data):
        raise Plan9Error("Invalid ELF section table", "invalid_encoder_output")
    sections = [struct.unpack_from("<IIQQQQIIQQ", data, offset + i * entsize) for i in range(count)]

    def contents(section):
        start, size = section[4:6]
        if start + size > len(data):
            raise Plan9Error("Truncated ELF section", "invalid_encoder_output")
        return data[start:start + size]

    names = contents(sections[names_index])
    text_indices = [i for i, section in enumerate(sections) if names[section[0]:].split(b"\x00", 1)[0] == b".text"]
    if len(text_indices) != 1:
        raise Plan9Error("Expected exactly one ELF .text section", "invalid_encoder_output")
    text_index = text_indices[0]
    for section in sections:
        if section[1] in (4, 9) and section[7] == text_index and section[5]:
            raise Plan9Error("Unresolved relocation/fixup in encoded instructions; use model analysis and explicit Plan 9 symbols", "needs_model_plan9_analysis")
    return contents(sections[text_index])


def encode_sve(instructions, template_hash, encoder, cache_dir=None):
    for instruction in instructions:
        check_sve_instruction(instruction)
    provenance = {"schema_version": 1, "instructions": instructions, "template_sha256": template_hash, "encoder": encoder}
    key = digest(json_bytes(provenance))
    cache_file = Path(cache_dir).expanduser() / (key + ".json") if cache_dir else None
    if cache_file and cache_file.is_file():
        try:
            record = json.loads(cache_file.read_text(encoding="utf-8"))
            words = record["words"]
            valid = (record.get("key") == key and record.get("provenance") == provenance and
                     isinstance(words, list) and len(words) == len(instructions) and
                     all(type(word) is int and 0 <= word <= 0xffffffff and word & 0x1e000000 == 0x04000000 for word in words) and
                     record.get("words_sha256") == digest(json_bytes(words)))
            if valid:
                return words, {"key": key, "hit": True, "provenance": provenance}
        except (ValueError, KeyError, OSError, TypeError):
            pass
    with tempfile.TemporaryDirectory(prefix="plan9-sve-") as temporary:
        source = Path(temporary) / "instructions.s"
        output = Path(temporary) / "instructions.o"
        source.write_text(".text\n" + "\n".join(instructions) + "\n", encoding="utf-8")
        run([encoder["path"]] + encoder["flags"] + [str(source), "-o", str(output)])
        encoded = elf_text_without_relocations(output.read_bytes())
    if len(encoded) != 4 * len(instructions):
        raise Plan9Error("Expected exactly one 4-byte instruction per marker; expand aliases/prefixes explicitly", "needs_model_plan9_analysis")
    words = list(struct.unpack("<%dI" % len(instructions), encoded))
    if any(word & 0x1e000000 != 0x04000000 for word in words):
        raise Plan9Error("Encoder emitted an instruction outside the SVE encoding space", "invalid_encoder_output")
    if cache_file:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        record = {"key": key, "provenance": provenance, "words": words, "words_sha256": digest(json_bytes(words))}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(cache_file.parent), delete=False) as stream:
            temporary_name = stream.name
            json.dump(record, stream, ensure_ascii=False, sort_keys=True)
        os.replace(temporary_name, str(cache_file))
    return words, {"key": key, "hit": False, "provenance": provenance}


def word_authorization(decisions, scope):
    try:
        raw = Path(decisions).read_bytes()
    except OSError as exc:
        raise Plan9Error("Cannot read phase-3 WORD decision: " + str(exc), "word_not_authorized") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise Plan9Error("Invalid phase-3 WORD decision JSON: %s" % exc, "word_not_authorized")
    if not isinstance(data, dict) or data.get("stage") != 3:
        raise Plan9Error("Expected a stage-3 decision object", "word_not_authorized")
    if "word" not in data:
        return None
    word = data["word"]
    if not isinstance(word, dict):
        raise Plan9Error("Phase-3 WORD decision must be an object", "word_not_authorized")
    scopes = word.get("scopes", [])
    if word.get("allowed") is not True or not scope or not isinstance(scopes, list) or scope not in scopes:
        raise Plan9Error("No phase-3 WORD authorization for exact scope %r" % scope, "word_not_authorized")
    return {"path": str(Path(decisions).resolve()), "sha256": digest(raw), "scope": scope}


def word_policy(decisions, args, probe):
    """Use measured capability by default and honor an explicit narrower policy."""
    restriction = word_authorization(decisions, args.scope) if decisions else None
    if "sve" not in (getattr(args, "feature", None) or []):
        raise Plan9Error("Automatic SVE WORD requires confirmed target capability (--feature sve)",
                         "target_sve_unconfirmed")
    dialects = [args.sve_dialect] if getattr(args, "sve_dialect", None) else list(DIALECTS)
    attempts = probe.get("attempts", [])
    if (probe.get("status") != "unsupported" or probe.get("control", {}).get("status") != "passed"
            or not probe.get("required_forms") or [item.get("dialect") for item in attempts] != dialects
            or not all(item.get("status") == "unsupported" and
                       (item.get("rejected_forms") or item.get("dialect_opcode_rejected") is True
                        and item.get("dialect_probe", {}).get("exit_code") not in (None, 0))
                       for item in attempts)):
        raise Plan9Error("Automatic SVE WORD requires actual rejection of a required form or the dialect opcode probe",
                         "native_probe_inconclusive")
    return restriction or {"policy": "automatic_sve", "target_feature": "sve", "scope": args.scope}


ASM_VALUE_FLAGS = {"-D", "-I", "-d", "-p", "-spectre", "-trimpath"}
ASM_SWITCHES = {"-dynlink", "-shared", "-linkshared", "-std", "-e", "-v", "-debug"}
LISTING_INSTRUCTION = re.compile(r"^\s+0x([0-9a-f]+)\s+\d+\s+\((.+):(\d+)\)\s+(\S+)")
LISTING_BYTES = re.compile(r"^\s+0x([0-9a-f]+) ((?:[0-9a-f]{2}(?: |$))+)")


def asm_flags(args, goflags):
    """Use the caller's resolved package flags, not Go's package-pattern syntax."""
    flags = getattr(args, "asmflag", None) or []
    try:
        driver_flags = {flag.split("=", 1)[0] for flag in shlex.split(goflags)}
    except ValueError as exc:
        raise Plan9Error("Cannot read effective GOFLAGS: " + str(exc), "probe_configuration_error") from exc
    if "-toolexec" in driver_flags:
        raise Plan9Error("A direct assembler probe cannot reproduce GOFLAGS -toolexec", "probe_configuration_error")
    if "-asmflags" in driver_flags and not flags:
        raise Plan9Error("Pass the effective package assembler arguments with --asmflag when GOFLAGS contains -asmflags",
                         "probe_configuration_error")
    index = 0
    while index < len(flags):
        option, equal, _ = flags[index].partition("=")
        index += 1
        if option in ASM_VALUE_FLAGS:
            if not equal:
                if index == len(flags) or flags[index].startswith("-"):
                    raise Plan9Error("Missing value for assembler option " + option, "probe_configuration_error")
                index += 1
        elif option not in ASM_SWITCHES:
            raise Plan9Error("Unsupported probe assembler option: " + option, "probe_configuration_error")
    return flags


def assembler_context(args):
    requested = getattr(args, "go", None)
    executable = shutil.which(requested) if requested else None
    if not executable:
        raise Plan9Error("Pass the project's locked Go executable with --go", "probe_configuration_error")
    executable = str(Path(executable).resolve())
    cwd = Path(getattr(args, "build_cwd", None) or Path.cwd()).resolve()
    if not cwd.is_dir():
        raise Plan9Error("Invalid project build directory: " + str(cwd), "probe_configuration_error")
    env = dict(os.environ, GOOS="linux", GOARCH="arm64", GOTOOLCHAIN="local")
    keys = ("GOROOT", "GOTOOLDIR", "GOEXPERIMENT", "GOARM64", "GOFLAGS")
    try:
        version = run([executable, "version"], env=env, cwd=cwd).strip()
        effective = json.loads(run([executable, "env", "-json", *keys], env=env, cwd=cwd))
        if not all(isinstance(effective[key], str) for key in keys):
            raise ValueError("go env returned invalid assembler settings")
        assembler = Path(effective["GOTOOLDIR"]) / ("asm.exe" if os.name == "nt" else "asm")
        asm_version = run([executable, "tool", "asm", "-V=full"], env=env, cwd=cwd).strip()
    except (ValueError, KeyError, TypeError, Plan9Error) as exc:
        raise Plan9Error("Cannot identify the project assembler: " + str(exc), "probe_configuration_error") from exc
    if not assembler.is_file():
        raise Plan9Error("Project assembler is missing: " + str(assembler), "probe_configuration_error")
    release = r"(go\d+\.\d+(?:\.\d+)?(?:rc\d+|beta\d+)?)(?:\s|$)"
    driver_release = re.match(r"go version " + release, version)
    asm_release = re.match(r"asm version " + release, asm_version)
    if driver_release and asm_release and driver_release[1] != asm_release[1]:
        raise Plan9Error(f"Locked Go reports {driver_release[1]} but {assembler} reports {asm_release[1]}. "
                         "Use the locked SDK's GOROOT and rerun the probe.", "probe_configuration_error")
    flags = asm_flags(args, effective["GOFLAGS"])
    env.update({key: effective[key] for key in ("GOEXPERIMENT", "GOARM64")})
    include = str(Path(effective["GOROOT"]) / "pkg" / "include")
    context = {"path": executable, "version": version, "goroot": effective["GOROOT"],
               "binary_sha256": digest(Path(executable).read_bytes()),
               "reported_flavor": getattr(args, "toolchain_flavor", None) or "unknown",
               "assembler_path": str(assembler),
               "assembler_sha256": digest(assembler.read_bytes()), "assembler_version": asm_version,
               "build_cwd": str(cwd), "target": "linux/arm64", "goexperiment": effective["GOEXPERIMENT"],
               "goarm64": effective["GOARM64"], "asmflags": flags}
    return context, [executable, "tool", "asm", "-I", include, "-D", "GOOS_linux", "-D", "GOARCH_arm64", *flags], env, cwd


def probe_assembly(command, env, cwd, source, output, listing=False):
    args = [*command, "-o", str(output), str(source)]
    if listing:
        args.insert(len(command), "-S")
    try:
        result = subprocess.run(args, env=env, cwd=cwd, capture_output=True,
                                encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Plan9Error("Assembler probe could not run: " + str(exc), "probe_error") from exc
    if result.returncode < 0 or (result.returncode == 0 and not output.is_file()):
        raise Plan9Error("Assembler probe exited without an assembled object", "probe_error")
    return result


def sve_rejection_rows(diagnostic, source, lines):
    """Return reviewed rejected rows only if every diagnostic identifies one."""
    location = rf"{re.escape(source.name)}:(\d+)"
    # The two dialects parse predicate modifiers and indexed operands differently.
    parser_rejection = re.compile(
        location + r''': (?:unrecognized instruction "[^"]+"|unsupported data size: [ZM]'''
        + r"|expected '\)', found (?:<<|\.)|expected end of operand, found /)$"
    )
    observed = set()
    for text in diagnostic.splitlines():
        if not text.strip() or text == "asm: assembly failed":
            continue
        if re.fullmatch(r"asm: assembly of .+ failed", text):
            continue
        match = parser_rejection.search(text)
        if not match and text.startswith(("asm: illegal combination:", "asm: illegal combination from SVE:")):
            match = re.search(location + r"\)", text)
        if not match and text.startswith(("asm: unexpected index register:", "asm: incorrect shift amount:")):
            match = re.search(location + r"\)\s*ZLD1W\s+\(R\d+\)\(Z\d+\.S\.UXTW<<2\),", text)
        if not match or int(match.group(1)) not in lines:
            return set()
        observed.add(int(match.group(1)))
    return observed


def verify_sve_listing(listing, source, expected):
    """Verify 4-byte encodings at the exact source rows across assembly functions."""
    offsets, segment, verified = {}, {}, set()

    def verify_segment():
        for row, offset in offsets.items():
            if row in verified or any(offset + n not in segment for n in range(4)):
                raise Plan9Error(f"Ambiguous or missing encoding for SVE source line {row}", "probe_encoding_mismatch")
            actual = int.from_bytes(bytes(segment[offset + n] for n in range(4)), "little")
            if actual != expected[row]:
                raise Plan9Error(f"SVE source line {row} encoded as 0x{actual:08x}; expected 0x{expected[row]:08x}",
                                 "probe_encoding_mismatch")
            verified.add(row)

    for line in listing.splitlines():
        if line and not line[0].isspace():
            verify_segment()
            offsets, segment = {}, {}
        match = LISTING_INSTRUCTION.match(line)
        if match:
            pc, filename, number, opcode = match.groups()
            row = int(number)
            if Path(filename).name == source.name and row in expected and opcode not in {
                "TEXT", "FUNCDATA", "PCDATA", "NOP",
            }:
                if row in offsets:
                    raise Plan9Error(f"Multiple instructions emitted for SVE source line {row}", "probe_encoding_mismatch")
                offsets[row] = int(pc, 16)
        data = LISTING_BYTES.match(line)
        if data:
            start = int(data[1], 16)
            for i, value in enumerate(bytes.fromhex(data[2])):
                segment[start + i] = value
    verify_segment()
    if verified != set(expected):
        raise Plan9Error("Assembly listing lacks machine code for one or more SVE source lines", "probe_encoding_mismatch")


def sve_markers(source_text):
    return {row: match[1] for row, line in enumerate(source_text.splitlines(), 1)
            if (match := SVE_MARKER.fullmatch(line))}


def render_sve_dialect(source_text, dialect):
    lines = source_text.splitlines()
    expected, probe_only, missing = {}, set(), set()
    for row, instruction in sve_markers(source_text).items():
        lowered = lower_sve(instruction, dialect)
        if lowered:
            spelling, reference, word = lowered
            expected[row] = reference if word is None else word
        else:
            spelling = unsupported_sve_form(instruction, dialect)
            if spelling is None:
                missing.add(row)
                continue
            probe_only.add(row)
        lines[row - 1] = f"\t{spelling} // SVE: {instruction}"
    return "\n".join(lines) + "\n", expected, probe_only, missing


def check_assembler_version(context, item, args):
    from_version = re.search(r"\bgo(\d+\.\d+(?:\.\d+)?(?:rc\d+|beta\d+)?)\b", context["version"])
    if not from_version:
        raise Plan9Error("Could not determine the locked assembler's Go version", "probe_configuration_error")
    requested = getattr(args, "go_version", None)
    actual_version = from_version[1]
    actual_base = go_version(actual_version)
    if requested:
        requested_base = go_version(requested)
        minor_only = re.fullmatch(r"(?:go)?\d+\.\d+", requested)
        requested_release = requested[2:] if requested.startswith("go") else requested
        if (minor_only and actual_base[:2] != requested_base[:2]) or (not minor_only and actual_version != requested_release):
            raise Plan9Error(f"--go-version {requested} does not match {context['version']}", "probe_configuration_error")
    if actual_base < go_version(item["min_go"]) or (item.get("max_go") and actual_base > go_version(item["max_go"])):
        raise Plan9Error("Actual project Go version is outside the template's range", "incompatible_candidate")
    return actual_version


def probe_diagnostic(result, source):
    return (result.stderr.strip() or result.stdout.strip()).replace(str(source), source.name)


def native_sve_candidate(source_text, item, args, assembly):
    go, command, env, cwd = assembly
    actual_version = check_assembler_version(go, item, args)
    dialect = getattr(args, "sve_dialect", None)
    if dialect and dialect not in DIALECTS:
        raise Plan9Error("No SVE lowering rules for " + dialect, "needs_model_native_lowering")
    markers = sve_markers(source_text)
    attempts = []
    probe_record = {"go": go, "actual_go_version": actual_version, "attempts": attempts,
                    "source_sha256": digest(source_text),
                    "required_forms": [{"line": row, "instruction": instruction} for row, instruction in markers.items()]}
    with tempfile.TemporaryDirectory(prefix="plan9-native-sve-") as temporary:
        work = Path(temporary)
        source = work / "candidate_arm64.s"
        source.write_text(source_text, encoding="utf-8")
        try:
            control = probe_assembly(command, env, cwd, source, work / "control.o")
            if control.returncode:
                raise Plan9Error("Non-SVE control failed to assemble: " + probe_diagnostic(control, source), "probe_error")
        except Plan9Error as exc:
            probe_record.update(status="error", control={"status": "failed", "diagnostic": str(exc)})
            exc.details["probe"] = probe_record
            raise
        probe_record["control"] = {"status": "passed"}
        for dialect in (dialect,) if dialect else DIALECTS:
            candidate, expected, probe_only, missing = render_sve_dialect(source_text, dialect)
            entry = {"dialect": dialect, "source_sha256": digest(candidate)}
            attempts.append(entry)
            if missing:
                entry["missing_forms"] = [markers[row] for row in sorted(missing)]
            tested = set(expected) | probe_only
            if not tested:
                # A new GNU operand form may lack a Plan 9 translation. Probe a
                # known ordinary SVE instruction for this dialect, in the same
                # assembler context. Only an unknown opcode proves its absence.
                sentinel = "whilelo p0.b, x3, x2"
                spelling, _, _ = lower_sve(sentinel, dialect)
                baseline = work / "dialect_arm64.s"
                baseline_source = f"TEXT ·dialect(SB), 0, $0\n\t{spelling}\n\tRET\n"
                baseline.write_text(baseline_source, encoding="utf-8")
                trial = probe_assembly(command, env, cwd, baseline, work / f"base-{dialect}.o")
                diagnostic = probe_diagnostic(trial, baseline)
                entry["dialect_probe"] = {"instruction": sentinel, "spelling": spelling,
                                          "source_sha256": digest(baseline_source), "exit_code": trial.returncode,
                                          "diagnostic": diagnostic}
                if trial.returncode:
                    if (sve_rejection_rows(diagnostic, baseline, {2}) != {2}
                            or f'unrecognized instruction "{spelling.split()[0]}"' not in diagnostic):
                        raise Plan9Error("Dialect probe failed: " + diagnostic, "probe_error", probe=probe_record)
                    entry.update(status="unsupported", dialect_opcode_rejected=True)
                else:
                    entry["status"] = "incomplete"
                continue
            source.write_text(candidate, encoding="utf-8")
            try:
                attempt = probe_assembly(command, env, cwd, source, work / f"{dialect}.o", listing=True)
                if attempt.returncode:
                    diagnostic = probe_diagnostic(attempt, source)
                    rejected = sve_rejection_rows(diagnostic, source, tested)
                    if not rejected:
                        raise Plan9Error("Candidate assembly probe failed: " + diagnostic, "probe_error")
                    entry.update(status="unsupported", diagnostic=diagnostic,
                                 rejected_forms=[{"line": row, "instruction": markers[row]} for row in sorted(rejected)])
                    continue
                if missing or probe_only:
                    entry.update(status="incomplete", missing_forms=[markers[row] for row in sorted(missing | probe_only)])
                    continue
                dynamic = {row: reference for row, reference in expected.items() if isinstance(reference, str)}
                if dynamic:
                    encoder = discover_encoder(args.encoder, args.encoder_kind)
                    words, evidence = encode_sve(list(dynamic.values()), digest(candidate), encoder, args.cache_dir)
                    expected.update(zip(dynamic, words))
                    entry["reference_encoding"] = evidence
                verify_sve_listing(attempt.stdout, source, expected)
            except Plan9Error as exc:
                entry.update(status="error", code=exc.code, diagnostic=str(exc))
                continue
            entry.update(status="supported", verified_instructions=len(expected), candidate_sha256=digest(candidate))
            probe_record.update({key: value for key, value in entry.items() if key != "source_sha256"})
            return candidate, probe_record

    error = next((attempt for attempt in attempts if attempt["status"] == "error"), None)
    if error:
        probe_record.update(status="error")
        raise Plan9Error(error["diagnostic"], error["code"], probe=probe_record)
    incomplete = next((attempt for attempt in attempts if attempt["status"] == "incomplete"), None)
    if incomplete:
        probe_record.update(status="incomplete")
        raise Plan9Error("No verified Plan 9 mapping for: " + ", ".join(incomplete["missing_forms"]),
                         "needs_model_native_lowering", probe=probe_record)
    # Every applicable reviewed spelling was rejected on a required SVE line.
    probe_record.update(status="unsupported", dialect=attempts[0]["dialect"])
    return None, probe_record


def encode_assembly(source, item, args, template_hash, assembly=None):
    """Shared probed encoding selection for functions and composed blocks."""
    check_route(args.route)
    if args.phase not in (4, 5):
        raise Plan9Error("Assembly generation is only allowed in phases 4 and 5", "phase_does_not_allow_generation")
    instructions = list(sve_markers(source).values())
    if not instructions:
        return source, None, None
    for instruction in instructions:
        check_sve_instruction(instruction)
    candidate, probe_record = native_sve_candidate(source, item, args, assembly or assembler_context(args))
    if candidate is not None:
        if args.encoding == "word":
            raise Plan9Error("The locked assembler encodes these forms natively; use --encoding auto",
                             "word_unnecessary", probe=probe_record)
        return candidate, {"mode": "native", "probe": probe_record}, None
    if args.encoding == "native":
        raise Plan9Error("Project assembler rejected one or more required native SVE instructions",
                         "native_sve_unsupported", probe=probe_record)
    try:
        authorization = word_policy(args.decisions, args, probe_record)
        encoder = discover_encoder(args.encoder, args.encoder_kind)
        words, encoding = encode_sve(instructions, template_hash, encoder, args.cache_dir)
    except Plan9Error as exc:
        exc.details["probe"] = probe_record
        raise
    encoding.update(mode="word", probe=probe_record)
    lines = source.splitlines()
    for (row, instruction), word in zip(sve_markers(source).items(), words):
        lines[row - 1] = f"\tWORD $0x{word:08x} // SVE: {instruction}"
    return "\n".join(lines) + "\n", encoding, authorization


def final_assembly(source_text, item, args, assembly, encoding, *, callable_name=None, slot_spans=None, protect_frame=False):
    context, command, env, cwd = assembly
    check_assembler_version(context, item, args)
    try:
        with tempfile.TemporaryDirectory(prefix="plan9-assembly-") as temporary:
            source = Path(temporary) / "candidate_arm64.s"
            source.write_text(source_text, encoding="utf-8")
            words = {row: int(match[1], 16) for row, line in enumerate(source_text.splitlines(), 1)
                     if (match := re.match(r"\s*WORD \$0x([\da-fA-F]{8}) // SVE:", line))}
            result = probe_assembly(command, env, cwd, source, source.with_suffix(".o"), listing=bool(words or slot_spans))
            if result.returncode:
                raise Plan9Error("Final candidate did not assemble: " + probe_diagnostic(result, source), "probe_error")
            if words:
                verify_sve_listing(result.stdout, source, words)
                encoding["verified_word_rows"] = len(words)
            if slot_spans:
                emitted = {int(match[3]) for line in result.stdout.splitlines()
                           if (match := LISTING_INSTRUCTION.match(line)) and Path(match[2]).name == source.name
                           and match[4] not in {"TEXT", "FUNCDATA", "PCDATA", "NOP"}}
                for name, (first, last) in slot_spans.items():
                    if not emitted.intersection(range(first, last + 1)):
                        raise Plan9Error(f"Object listing contains no instruction for bound slot {name}")
            if callable_name:
                listing = run([context["path"], "tool", "nm", str(source.with_suffix(".o"))], env=env, cwd=cwd)
                symbols = re.findall(r"^\s*[0-9a-fA-F]+ [Tt] (\S+)$", listing, re.M)
                if len(symbols) != 1 or symbols[0].rsplit(".", 1)[-1] != callable_name:
                    raise Plan9Error(f"Expected one assembled TEXT for {callable_name}; object contains {symbols}")
                if protect_frame:
                    from plan9_frame_writes import from_source

                    objdump = run([context["path"], "tool", "objdump", str(source.with_suffix(".o"))], env=env, cwd=cwd)
                    from_source(objdump, source_text, callable_name)
                return symbols[0]
    except Plan9Error as exc:
        if encoding is not None:
            exc.details["probe"] = encoding["probe"]
        raise


def instantiate(root, index, args):
    if args.phase not in (4, 5):
        raise Plan9Error("Instantiation is only allowed in phases 4 and 5; phase 2 may search candidates", "phase_does_not_allow_generation")
    for name, value in (("package", args.package), ("function", args.function)):
        if not IDENTIFIER.fullmatch(value) or value in GO_KEYWORDS or value == "_":
            raise Plan9Error("Invalid Go %s identifier: %r" % (name, value))
    item = next((x for x in index["templates"] if x["id"] == args.template_id), None)
    if not item:
        raise Plan9Error("Unknown template id: " + args.template_id)
    if not compatible(item, args):
        raise Plan9Error("Template requirements do not match the requested toolchain/ABI/features/signature", "incompatible_candidate")
    resource_plan = generation_resource_plan(args, "instantiate", {"template_id": item["id"]})
    texts = {}
    for role, path in item["files"].items():
        text = asset_path(root, path).read_text(encoding="utf-8")
        text = text.replace("{{PACKAGE}}", args.package).replace("{{FUNCTION}}", args.function)
        if PLACEHOLDER.search(text):
            raise Plan9Error("Unexpanded placeholder in template")
        texts[role] = text
    source_hashes = {path: digest(asset_path(root, path).read_bytes()) for path in item["files"].values()}
    template_hash = digest(json_bytes({"entry": item, "files": source_hashes}))
    assembly = assembler_context(args) if resource_plan or sve_markers(texts["asm"]) or getattr(args, "go", None) else None
    texts["asm"], encoding, authorization = encode_assembly(texts["asm"], item, args, template_hash, assembly)
    if assembly:
        final_assembly(texts["asm"], item, args, assembly, encoding)
    basename = args.function.lower()
    if basename.startswith("_"):
        basename = "plan9" + basename  # Go ignores filenames beginning with '_'.
    filenames = {"asm": basename + "_arm64.s", "go": basename + "_arm64.go",
                 "test": basename + "_arm64_test.go"}
    rendered = {filenames[role]: text for role, text in texts.items()}
    manifest_name = basename + "_plan9_manifest.json"
    manifest = {"schema_version": 1, "status": "candidate", "template_id": item["id"],
                "route": "plan9", "phase": args.phase, "scope": args.scope,
                "go_version_requested": args.go_version, "package": args.package, "function": args.function,
                "toolchain_flavor_requested": args.toolchain_flavor or "unknown",
                "template_sha256": template_hash, "template_sources": source_hashes,
                "template_validation": template_validation(item["validation"]), "source_references": item["sources"],
                "constraints": item["constraints"], "signature": item["signature"].replace("{{FUNCTION}}", args.function),
                "encoding": encoding, "word_authorization": authorization,
                "outputs": {name: digest(text) for name, text in rendered.items()},
                "validation": {"status": "candidate", "evidence": [],
                               "required": ["actual project toolchain build", "semantic differential and boundary tests", "target arm64 execution", "target performance comparison"]}}
    if item.get("corpus_ids"):
        manifest["corpus_ids"] = item["corpus_ids"]
    if assembly:
        manifest["go"] = assembly[0]
        manifest["validation"]["assembly"] = "passed"
    if resource_plan is not None:
        manifest["resource_plan"] = resource_plan
    rendered[manifest_name] = json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    destination = Path(args.output).expanduser().resolve()
    collisions = [str(destination / name) for name in rendered if (destination / name).exists()]
    if collisions:
        raise Plan9Error("Refusing to overwrite existing files: " + ", ".join(collisions), "output_exists")
    destination.mkdir(parents=True, exist_ok=True)
    written = []
    try:
        for name, text in rendered.items():
            path = destination / name
            with path.open("x", encoding="utf-8") as stream:
                written.append(path)
                stream.write(text)
    except OSError:
        for path in written:
            path.unlink()
        raise
    result = {"status": "candidate_generated", "template_id": item["id"], "files_written": [str(p) for p in written],
              "encoding_mode": encoding["mode"] if encoding else "plan9",
              "note": "Encoding is not semantic verification; the manifest remains candidate until project and target evidence is recorded."}
    if resource_plan is not None:
        result["resource_plan"] = resource_plan
    return result


def probe(args):
    if args.phase not in (4, 5):
        raise Plan9Error("Assembler probes are only allowed in phases 4 and 5; phase 2 may search candidates", "phase_does_not_allow_generation")
    go, command, env, cwd = assembler_context(args)
    result = {"status": "needs_native_sample", "go": go,
              "phase": args.phase, "native_sve": "unknown", "runtime_sve": "not_probed", "word_emission": "automatic_on_confirmed_target_and_rejected_forms"}
    if args.sample:
        sample = Path(args.sample).resolve()
        if not sample.is_file():
            raise Plan9Error("Native sample is not a file: " + str(sample))
        result["sample"] = {"path": str(sample), "sha256": digest(sample.read_bytes())}
        with tempfile.TemporaryDirectory(prefix="plan9-probe-") as temporary:
            attempt = probe_assembly(command, env, cwd, sample, Path(temporary) / "probe.o")
            if attempt.returncode == 0:
                result.update({"status": "sample_assembled", "sample_assembly": "passed", "native_sve": "not_inferred_from_sample"})
            else:
                result.update({"status": "sample_rejected", "sample_assembly": "failed", "native_sve": "not_inferred_from_sample",
                               "diagnostic": attempt.stderr.strip() or attempt.stdout.strip()})
        result["note"] = "This proves only that this exact sample assembles; it does not prove instruction coverage, semantics, hardware support or performance."
    return result


def add_filters(parser):
    parser.add_argument("--go-version", help="Actual project Go version; does not imply vendor assembler capabilities")
    parser.add_argument("--toolchain-flavor", help="Exact declared toolchain family, e.g. upstream-go; unknown is not treated as verified")
    parser.add_argument("--abi", choices=["ABI0"])
    parser.add_argument("--feature", action="append", default=None, help="Available feature; repeat to require candidate features to be a subset")
    parser.add_argument("--vl", choices=["none", "agnostic"])
    parser.add_argument("--signature", help="Whitespace-insensitive signature substring, ignoring a declaration's function name")
    parser.add_argument("--variant", choices=["scalar", "neon", "sve", "structure"])
    parser.add_argument("--kind", choices=["kernel", "structure"])


def add_build_context(parser, default_go=None):
    parser.add_argument("--go", default=default_go, help="Locked Go executable for the Linux/arm64 assembler probe")
    parser.add_argument("--build-cwd", help="Project build directory used to resolve relative assembler flags")
    parser.add_argument("--asmflag", action="append", help="One effective package assembler argument; repeat using --asmflag=ARG")


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", default=str(DEFAULT_ASSETS), help="Template asset root")
    parser.add_argument("--index", default="index.json", help="Index path relative to asset root")
    commands = parser.add_subparsers(dest="command", required=True)
    search_parser = commands.add_parser("search", help="Find candidates without generating files")
    search_parser.add_argument("query", nargs="?", default="")
    search_parser.add_argument("--phase", type=int, default=2)
    add_filters(search_parser)
    instantiate_parser = commands.add_parser("instantiate", help="Generate a candidate bundle in phase 4 or 5")
    instantiate_parser.add_argument("template_id")
    instantiate_parser.add_argument("--package", required=True)
    instantiate_parser.add_argument("--function", required=True)
    instantiate_parser.add_argument("--output", required=True)
    instantiate_parser.add_argument("--phase", type=int, required=True)
    instantiate_parser.add_argument("--resource-plan", help="Reviewed resource plan for this migration candidate")
    instantiate_parser.add_argument("--scope")
    instantiate_parser.add_argument("--decisions", help="Optional explicit WORD restriction or legacy scope decision")
    instantiate_parser.add_argument("--encoding", choices=["auto", "native", "word"], default="auto")
    instantiate_parser.add_argument("--encoder", help="LLVM MC or clang executable")
    instantiate_parser.add_argument("--encoder-kind", choices=["llvm-mc", "clang"])
    instantiate_parser.add_argument("--cache-dir", help="Optional content-addressed encoding cache directory")
    instantiate_parser.add_argument("--sve-dialect", help="Try only this reviewed native SVE dialect (%s)" % ", ".join(DIALECTS))
    add_build_context(instantiate_parser)
    add_filters(instantiate_parser)
    commands.add_parser("validate", help="Validate index/files; does not certify semantics")
    probe_parser = commands.add_parser("probe", help="Fingerprint actual Go toolchain and optionally assemble a native sample")
    add_build_context(probe_parser, default_go="go")
    probe_parser.add_argument("--phase", type=int, required=True)
    probe_parser.add_argument("--toolchain-flavor", help="User-reported toolchain family; defaults to unknown")
    probe_parser.add_argument("--sample", help="Complete Plan 9 sample in the actual vendor dialect")
    for sub in (search_parser, instantiate_parser, commands.choices["validate"], probe_parser):
        sub.add_argument("--route", default="plan9", help="Accepts plan9. Native inputs use the generator identified by the source project.")
    return parser


def main(argv=None):
    args = make_parser().parse_args(argv)
    if hasattr(args, "feature"):
        args.feature = hardware_features(args.feature)
    try:
        check_route(args.route)
        if args.command == "probe":
            result = probe(args)
        else:
            root = Path(args.assets).resolve()
            index = load_index(root, args.index)
            if args.command == "search":
                result = search(index, args)
            elif args.command == "instantiate":
                result = instantiate(root, index, args)
            else:
                result = {"status": "index_valid", "templates": len(index["templates"]),
                          "candidate_count": sum(x["validation"]["status"] == "candidate" for x in index["templates"]),
                          "functionally_validated_count": sum(x["validation"]["status"] == "functionally-validated" for x in index["templates"]),
                          "note": "Schema and files checked; correctness and performance are not certified."}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (Plan9Error, OSError, UnicodeError, struct.error) as exc:
        print(json.dumps({"status": "error", "code": getattr(exc, "code", "io_error"), "message": str(exc),
                          **getattr(exc, "details", {})}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
