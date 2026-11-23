"""Bind ordinary Plan 9 sources and verify ARM64 encodings with the project assembler."""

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

from plan9_sve_syntax import DIALECTS, lower_sve


DEFAULT_ASSETS = Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64"
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
GO_KEYWORDS = set(
    "break default func interface select case defer go map struct chan else goto package switch const fallthrough if range type continue for import return var".split()
)
SVE_MARKER = re.compile(r"^\s*//\s*SVE:\s*(.*?)\s*$")
PLACEHOLDER = re.compile(r"{{\s*([^{}]+?)\s*}}")
INHERENT_SVE = set(
    "ptrue ptrues pfalse whilelo whilels whilelt whilele whilehi whilehs whilegt whilege cntb cnth cntw cntd incb inch incw incd decb dech decw decd incp decp addvl addpl rdvl cntp ptest pfirst pnext brka brkb brkn brkpa brkpb".split()
)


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


def load_index(root, index_name="kernels.json", *, check_files=True):
    root = Path(root).resolve()
    index = read_json(asset_path(root, index_name))
    if (
        not isinstance(index, dict)
        or index.get("schema_version") != 1
        or not isinstance(index.get("templates"), list)
    ):
        raise Plan9Error("Expected schema_version=1 and templates array")
    seen = set()
    for item in index["templates"]:
        validate_entry(root, item, check_files=check_files)
        if item["id"] in seen:
            raise Plan9Error("Duplicate template id: " + item["id"])
        seen.add(item["id"])
    return index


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
        rf"func(?:\s+(?:[^\W\d]\w*|\{{\{{FUNCTION\}}\}}))?\s*\(([^()]*)\)\s*(?:\(([^()]*)\)|({GO_TYPE}))?",
        signature.strip(),
    )
    if not match:
        return None
    parameters = signature_types(match[1])
    results = signature_types(match[2] or match[3] or "")
    return (parameters, results) if parameters is not None and results is not None else None


def validate_entry(root, item, *, check_files=True):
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
        for identifier in corpus_ids
    ):
        raise Plan9Error("Invalid corpus_ids in " + item["id"])
    validation = item.get("validation", {})
    if (
        not isinstance(validation, dict)
        or validation.get("status") not in ("candidate", "build-validated", "functionally-validated")
        or not isinstance(validation.get("evidence"), list)
    ):
        # build-validated (z5): scoped build passed on a real ARM64 host;
        # functional evidence pending — may not be cited as functionally
        # validated but is no longer an unverified candidate either.
        raise Plan9Error("Expected candidate/build-validated/functionally-validated status and evidence array: " + item["id"])
    if any(not isinstance(evidence, str) or not evidence.strip() for evidence in validation["evidence"]):
        raise Plan9Error("Validation evidence must contain nonempty scoped strings: " + item["id"])
    if validation["status"] in ("functionally-validated", "build-validated") and not validation["evidence"]:
        raise Plan9Error("Functionally validated template must carry scoped evidence: " + item["id"])
    files = item.get("files", {})
    if not isinstance(files, dict) or set(files) not in ({"asm", "go"}, {"asm", "go", "test"}):
        raise Plan9Error("Template needs asm and go files, with an optional test file: " + item["id"])
    if check_files:
        load_template(root, item)


def load_template(root, item):
    """Read and validate the implementation text that will be bound to this source match."""
    sources = {}
    found_sve = False
    for role, relative in item["files"].items():
        text = asset_path(root, relative).read_text(encoding="utf-8")
        sources[role] = text
        unknown = set(PLACEHOLDER.findall(text)) - {"PACKAGE", "FUNCTION"}
        if unknown:
            raise Plan9Error("Unknown placeholders in %s: %s" % (relative, sorted(unknown)))
        if re.search(r"\b(?:WORD|DWORD)\s+\$", text):
            raise Plan9Error(
                "Pre-encoded WORD/DWORD is not accepted in templates: %s; use an SVE marker with recorded provenance"
                % relative
            )
        for line in text.splitlines():
            marker = SVE_MARKER.fullmatch(line)
            if marker:
                if role != "asm":
                    raise Plan9Error("SVE markers must occur in asm files: " + relative)
                instruction, _ = split_base_declaration(marker.group(1))
                check_sve_instruction(instruction)
                check_base_declaration(marker.group(1), strict=False)
                found_sve = True
    if found_sve and "sve" not in item["features"]:
        raise Plan9Error("SVE template must declare sve feature: " + item["id"])
    return sources


BASE_DECL = re.compile(r"\s*;\s*base=x\d+\(addr\)\s*$", re.I)


def split_base_declaration(marker_text):
    """Split '; base=xN(addr)' metadata off an SVE marker; return (instruction, decl)."""
    m = BASE_DECL.search(marker_text)
    return (marker_text[: m.start()].rstrip(), m.group(0)) if m else (marker_text, None)


def check_base_declaration(marker_text, strict=False):
    """z2 SIGSEGV lesson: an SVE memory marker assumes its base register holds an
    ADDRESS, but skeletons may pass absolute positions. The marker must declare
    '; base=xN(addr)' so the assumption is reviewed against the skeleton's
    dataflow. Pipeline mode warns (legacy templates migrate gradually); the
    standalone CLI enforces."""
    instruction, decl = split_base_declaration(marker_text)
    if "[" not in instruction or decl:
        return
    message = (
        "SVE memory marker lacks a base-register declaration '; base=xN(addr)' — "
        "verify the base register holds a real address, not a position index "
        "(z2 SIGSEGV: ld1b [x24, x20] with x24 holding a position): " + marker_text
    )
    if strict:
        raise Plan9Error(message, "sve_base_semantics")
    sys.stderr.write("[emit] warning: " + message + "\n")


def check_sve_instruction(instruction):
    if not instruction or any(c in instruction for c in (";", "\n", "\r", "\x00")):
        raise Plan9Error("SVE marker must contain one instruction", "needs_model_plan9_analysis")
    if not re.fullmatch(r"[A-Za-z0-9_.,{}\[\] /+#\-;()]+", instruction):
        raise Plan9Error(
            "Unsupported symbol or syntax in SVE marker: " + instruction, "needs_model_plan9_analysis"
        )
    tokens = instruction.lower().split(None, 1)
    if not tokens or not re.fullmatch(r"[a-z][a-z0-9]*", tokens[0]):
        raise Plan9Error("Invalid instruction mnemonic: " + instruction)
    if re.search(r"\b(?:sp|wsp|x(?:18|27|28|29|30)|w(?:18|27|28|29|30))\b", instruction, re.I):
        raise Plan9Error(
            "Stack/reserved-register handling must remain explicit Plan 9 logic: " + instruction,
            "needs_model_plan9_analysis",
        )
    if tokens[0] not in INHERENT_SVE and not re.search(r"\b[ZP]\d+(?:\b|\.)", instruction, re.I):
        raise Plan9Error(
            "Marker is not an identifiable SVE instruction: " + instruction, "needs_model_plan9_analysis"
        )



def run(command, **kwargs):
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            **kwargs,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Plan9Error("Tool invocation failed: %s" % exc, "tool_error")
    if completed.returncode:
        raise Plan9Error(
            "Tool failed (%s): %s"
            % (Path(command[0]).name, completed.stderr.strip() or completed.stdout.strip()),
            "tool_error",
        )
    return completed.stdout


def discover_encoder(explicit=None, kind=None):
    executable = None
    if explicit:
        executable = shutil.which(explicit) or (
            str(Path(explicit).resolve()) if Path(explicit).is_file() else None
        )
    else:
        executable = shutil.which("llvm-mc")
        if not executable:
            paths = sorted(
                (*Path("/usr/lib").glob("llvm-*/bin/llvm-mc"), *Path("/opt").glob("llvm-*/bin/llvm-mc")),
                reverse=True,
            )
            executable = (
                str(next((p for p in paths if p.is_file() and os.access(str(p), os.X_OK)), "")) or None
            )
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
    flags = (
        ["-triple=aarch64-unknown-linux-gnu", "-mattr=+sve", "-filetype=obj"]
        if kind == "llvm-mc"
        else ["--target=aarch64-unknown-linux-gnu", "-march=armv8-a+sve", "-c", "-x", "assembler"]
    )
    return {
        "kind": kind,
        "path": executable,
        "version": version,
        "flags": flags,
        "binary_sha256": digest(Path(executable).read_bytes()),
    }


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
        return data[start : start + size]

    names = contents(sections[names_index])
    text_indices = [
        i for i, section in enumerate(sections) if names[section[0] :].split(b"\x00", 1)[0] == b".text"
    ]
    if len(text_indices) != 1:
        raise Plan9Error("Expected exactly one ELF .text section", "invalid_encoder_output")
    text_index = text_indices[0]
    for section in sections:
        if section[1] in (4, 9) and section[7] == text_index and section[5]:
            raise Plan9Error(
                "Unresolved relocation/fixup in encoded instructions; use model analysis and explicit Plan 9 symbols",
                "needs_model_plan9_analysis",
            )
    return contents(sections[text_index])


def encode_sve(instructions, template_hash, encoder, cache_dir=None):
    for instruction in instructions:
        check_sve_instruction(instruction)
    provenance = {
        "schema_version": 1,
        "instructions": instructions,
        "template_sha256": template_hash,
        "encoder": encoder,
    }
    key = digest(json_bytes(provenance))
    cache_file = Path(cache_dir).expanduser() / (key + ".json") if cache_dir else None
    if cache_file and cache_file.is_file():
        try:
            record = json.loads(cache_file.read_text(encoding="utf-8"))
            words = record["words"]
            valid = (
                record.get("key") == key
                and record.get("provenance") == provenance
                and isinstance(words, list)
                and len(words) == len(instructions)
                and all(
                    type(word) is int and 0 <= word <= 0xFFFFFFFF and word & 0x1E000000 == 0x04000000
                    for word in words
                )
                and record.get("words_sha256") == digest(json_bytes(words))
            )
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
        raise Plan9Error(
            "Expected exactly one 4-byte instruction per marker; expand aliases/prefixes explicitly",
            "needs_model_plan9_analysis",
        )
    words = list(struct.unpack("<%dI" % len(instructions), encoded))
    if any(word & 0x1E000000 != 0x04000000 for word in words):
        raise Plan9Error(
            "Encoder emitted an instruction outside the SVE encoding space", "invalid_encoder_output"
        )
    if cache_file:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "key": key,
            "provenance": provenance,
            "words": words,
            "words_sha256": digest(json_bytes(words)),
        }
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(cache_file.parent), delete=False
        ) as stream:
            temporary_name = stream.name
            json.dump(record, stream, ensure_ascii=False, sort_keys=True)
        os.replace(temporary_name, str(cache_file))
    return words, {"key": key, "hit": False, "provenance": provenance}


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
        raise Plan9Error(
            "A direct assembler probe cannot reproduce GOFLAGS -toolexec", "probe_configuration_error"
        )
    if "-asmflags" in driver_flags and not flags:
        raise Plan9Error(
            "Pass the effective package assembler arguments with --asmflag when GOFLAGS contains -asmflags",
            "probe_configuration_error",
        )
    index = 0
    while index < len(flags):
        option, equal, _ = flags[index].partition("=")
        index += 1
        if option in ASM_VALUE_FLAGS:
            if not equal:
                if index == len(flags) or flags[index].startswith("-"):
                    raise Plan9Error(
                        "Missing value for assembler option " + option, "probe_configuration_error"
                    )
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
        for optional in ("GOARM64", "GOEXPERIMENT"):
            effective.setdefault(optional, "")
        if not all(isinstance(effective[key], str) for key in keys):
            raise ValueError("go env returned invalid assembler settings")
        assembler = Path(effective["GOTOOLDIR"]) / ("asm.exe" if os.name == "nt" else "asm")
        asm_version = run([executable, "tool", "asm", "-V=full"], env=env, cwd=cwd).strip()
    except (ValueError, KeyError, TypeError, Plan9Error) as exc:
        raise Plan9Error(
            "Cannot identify the project assembler: " + str(exc), "probe_configuration_error"
        ) from exc
    if not assembler.is_file():
        raise Plan9Error("Project assembler is missing: " + str(assembler), "probe_configuration_error")
    release = r"(go\d+\.\d+(?:\.\d+)?(?:rc\d+|beta\d+)?)(?:\s|$)"
    driver_release = re.match(r"go version " + release, version)
    asm_release = re.match(r"asm version " + release, asm_version)
    if driver_release and asm_release and driver_release[1] != asm_release[1]:
        raise Plan9Error(
            f"Locked Go reports {driver_release[1]} but {assembler} reports {asm_release[1]}. "
            "Use the locked SDK's GOROOT and rerun the probe.",
            "probe_configuration_error",
        )
    flags = asm_flags(args, effective["GOFLAGS"])
    env.update({key: effective[key] for key in ("GOEXPERIMENT", "GOARM64")})
    include = str(Path(effective["GOROOT"]) / "pkg" / "include")
    context = {
        "path": executable,
        "version": version,
        "goroot": effective["GOROOT"],
        "binary_sha256": digest(Path(executable).read_bytes()),
        "reported_flavor": getattr(args, "toolchain_flavor", None) or "unknown",
        "assembler_path": str(assembler),
        "assembler_sha256": digest(assembler.read_bytes()),
        "assembler_version": asm_version,
        "build_cwd": str(cwd),
        "target": "linux/arm64",
        "goexperiment": effective["GOEXPERIMENT"],
        "goarm64": effective["GOARM64"],
        "asmflags": flags,
    }
    return (
        context,
        [executable, "tool", "asm", "-I", include, "-D", "GOOS_linux", "-D", "GOARCH_arm64", *flags],
        env,
        cwd,
    )


def probe_assembly(command, env, cwd, source, output, listing=False):
    args = [*command, "-o", str(output), str(source)]
    if listing:
        args.insert(len(command), "-S")
    try:
        result = subprocess.run(
            args, env=env, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Plan9Error("Assembler probe could not run: " + str(exc), "probe_error") from exc
    if result.returncode < 0 or (result.returncode == 0 and not output.is_file()):
        raise Plan9Error("Assembler probe exited without an assembled object", "probe_error")
    return result


def sve_rejection_rows(diagnostic, source, lines):
    """Only classify diagnostics pointing at the isolated, independently encoded SVE row."""
    location = re.compile(rf"(?:^|[/\s(]){re.escape(source.name)}:(\d+)(?=[:)\s]|$)")
    observed = set()
    for text in diagnostic.splitlines():
        if (
            not text.strip()
            or text == "asm: assembly failed"
            or re.fullmatch(r"asm: assembly of .+ failed", text)
        ):
            continue
        rows = {int(m[1]) for m in location.finditer(text)}
        if not rows or not rows <= lines:
            return set()
        observed.update(rows)
    return observed


def verify_sve_listing(listing, source, expected):
    """Verify 4-byte encodings at the exact source rows across assembly functions."""
    offsets, segment, verified = {}, {}, {}
    symbol = None

    def verify_segment():
        for row, offset in offsets.items():
            if row in verified or any(offset + n not in segment for n in range(4)):
                raise Plan9Error(
                    f"Ambiguous or missing encoding for SVE source line {row}", "probe_encoding_mismatch"
                )
            actual = int.from_bytes(bytes(segment[offset + n] for n in range(4)), "little")
            if actual != expected[row]:
                raise Plan9Error(
                    f"SVE source line {row} encoded as 0x{actual:08x}; expected 0x{expected[row]:08x}",
                    "probe_encoding_mismatch",
                )
            verified[row] = {"symbol": symbol, "offset": offset}

    for line in listing.splitlines():
        if line and not line[0].isspace():
            verify_segment()
            offsets, segment = {}, {}
            symbol = line.split()[0]
        match = LISTING_INSTRUCTION.match(line)
        if match:
            pc, filename, number, opcode = match.groups()
            row = int(number)
            if (
                Path(filename).name == source.name
                and row in expected
                and opcode
                not in {
                    "TEXT",
                    "FUNCDATA",
                    "PCDATA",
                    "NOP",
                }
            ):
                if row in offsets:
                    raise Plan9Error(
                        f"Multiple instructions emitted for SVE source line {row}",
                        "probe_encoding_mismatch",
                    )
                offsets[row] = int(pc, 16)
        data = LISTING_BYTES.match(line)
        if data:
            start = int(data[1], 16)
            for i, value in enumerate(bytes.fromhex(data[2])):
                segment[start + i] = value
    verify_segment()
    if set(verified) != set(expected):
        raise Plan9Error(
            "Assembly listing lacks machine code for one or more SVE source lines",
            "probe_encoding_mismatch",
        )
    return verified


def sve_markers(source_text):
    return {
        row: split_base_declaration(match[1])[0]
        for row, line in enumerate(source_text.splitlines(), 1)
        if (match := SVE_MARKER.fullmatch(line))
    }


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
        if (minor_only and actual_base[:2] != requested_base[:2]) or (
            not minor_only and actual_version != requested_release
        ):
            raise Plan9Error(
                f"--go-version {requested} does not match {context['version']}", "probe_configuration_error"
            )
    if actual_base < go_version(item["min_go"]) or (
        item.get("max_go") and actual_base > go_version(item["max_go"])
    ):
        raise Plan9Error(
            "Actual project Go version is outside the template's range", "incompatible_candidate"
        )
    return actual_version


def probe_diagnostic(result, source):
    return (result.stderr.strip() or result.stdout.strip()).replace(str(source), source.name)


def lower_assembly(source_text, item, args):
    """Select native forms independently and verify bytes in the complete Go object listing."""
    if PLACEHOLDER.search(source_text):
        raise Plan9Error("Unbound template parameter in assembly")
    context, command, env, cwd = assembler_context(args)
    check_assembler_version(context, item, args)
    markers = sve_markers(source_text)
    modes = {}
    lines = source_text.splitlines()
    expected = {}
    with tempfile.TemporaryDirectory(prefix="plan9-emit-") as tmp:
        directory = Path(tmp)
        source = directory / "candidate_arm64.s"
        obj = directory / "candidate.o"

        def assemble(body, listing=False):
            source.write_text(body, encoding="utf-8")
            return probe_assembly(command, env, cwd, source, obj, listing=listing)

        if markers:
            encoder = discover_encoder(args.encoder, args.encoder_kind)
            cache = getattr(args, "cache_dir", None)
            forms = list(dict.fromkeys(markers.values()))
            words, _ = encode_sve(forms, digest(source_text), encoder, cache)
            encodings = dict(zip(forms, words))
            # C3: the dictionary's precomputed words used to be dead data (never
            # read). Cross-check them against the encoder now — a disagreement
            # fails loudly instead of letting one side silently win.
            for form in forms:
                dict_word = None
                for dialect in DIALECTS:
                    lowered = lower_sve(form, dialect)
                    if lowered:
                        dict_word = lowered[2]
                        break
                if dict_word is not None and dict_word != encodings[form]:
                    raise Plan9Error(
                        f"SVE dictionary word 0x{dict_word:08x} disagrees with the encoder "
                        f"0x{encodings[form]:08x} for {form}",
                        "dictionary_mismatch",
                    )
            bindings = {}
            for ins in forms:
                selected = ("word", f"WORD $0x{encodings[ins]:08x}", encodings[ins])
                for dialect in DIALECTS:
                    lowered = lower_sve(ins, dialect)
                    if not lowered:
                        continue
                    spelling, reference, word = lowered
                    probe = assemble("TEXT ·probe(SB), 4, $0-0\n\t" + spelling + "\n\tRET\n", True)
                    if probe.returncode:
                        message = probe_diagnostic(probe, source)
                        if not sve_rejection_rows(message, source, {2}):
                            raise Plan9Error(
                                f"Assembler probe failed for {spelling}: {message}", "probe_error"
                            )
                        continue
                    if reference not in encodings:
                        encoded, _ = encode_sve([reference], digest(reference), encoder, cache)
                        encodings[reference] = encoded[0]
                    word = encodings[reference]
                    try:
                        verify_sve_listing(probe.stdout, source, {2: word})
                    except Plan9Error as exc:
                        if exc.code != "probe_encoding_mismatch":
                            raise
                        # A spelling that assembles to other bytes than the independent
                        # reference (e.g. an indexed form with swapped base and index) is
                        # not trusted: keep the WORD form.
                        continue
                    selected = ("native", spelling, word)
                    break
                bindings[ins] = selected

            for row, ins in markers.items():
                mode, spelling, word = bindings[ins]
                lines[row - 1] = f"\t{spelling} // {ins}"
                expected[row] = word
                modes[row] = {"gnu": ins, "mode": mode, "plan9": spelling, "word": f"0x{word:08x}"}

        body = "\n".join(lines) + "\n"
        final = assemble(body, bool(expected))
        if final.returncode:
            raise Plan9Error("Complete assembly failed: " + probe_diagnostic(final, source), "assembly_error")
        if expected:
            locations = verify_sve_listing(final.stdout, source, expected)
            for row, details in locations.items():
                modes[row].update(details)
        variants = {form["mode"] for form in modes.values()}
        encoding = next(iter(variants)) if len(variants) == 1 else ("mixed" if variants else "plan9")
        return body, {
            "mode": encoding,
            "forms": modes,
            "go": context,
            "encoder": encoder if markers else None,
            "object_sha256": digest(obj.read_bytes()),
        }


# ---------------------------------------------------------------------------
# Standalone CLI: WORD-encode every "// SVE:" marker in a .s file without the
# orchestrator (z2: the pipeline generate route crashed and the documented
# "main chain" was unreachable; the fallback was a manual SOP). Encodings come
# from the same authoritative external encoder (llvm-mc/clang) used inside
# lower_assembly, and the SVE base-semantics declaration is enforced strictly.
# ---------------------------------------------------------------------------

def _cli_main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Lower // SVE: markers in an arm64 Plan 9 .s file to WORD encodings "
        "(route C' authoritative encoder + strict base-declaration check)."
    )
    parser.add_argument("--input", required=True, type=Path, help="source .s containing // SVE: markers")
    parser.add_argument("--output", required=True, type=Path, help="destination .s with WORD lines")
    parser.add_argument("--encoder", help="explicit encoder executable (default: discover llvm-mc/clang)")
    parser.add_argument("--encoder-kind", choices=("llvm-mc", "clang"))
    parser.add_argument("--cache-dir", type=Path, help="encoding cache directory")
    args = parser.parse_args()

    text = args.input.read_text(encoding="utf-8")
    markers = sve_markers(text)
    report = {
        "input": str(args.input),
        "output": str(args.output),
        "markers": len(markers),
        "words": {},
        "strict_base_check": "enforced",
    }
    if not markers:
        args.output.write_text(text, encoding="utf-8")
        report["note"] = "no SVE markers found; file copied verbatim"
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    for row, line in enumerate(text.splitlines(), 1):
        m = SVE_MARKER.fullmatch(line)
        if m:
            check_base_declaration(m.group(1), strict=True)
    for ins in markers.values():
        check_sve_instruction(ins)

    encoder = discover_encoder(args.encoder, args.encoder_kind)
    forms = list(dict.fromkeys(markers.values()))
    words, _ = encode_sve(forms, digest(text), encoder, args.cache_dir)
    report["encoder"] = str(encoder)
    for ins, word in zip(forms, words):
        report["words"][ins] = f"0x{word:08x}"

    lines = text.splitlines()
    for row, ins in markers.items():
        lines[row - 1] = f"\tWORD $0x{words[forms.index(ins)]:08x} // {ins}"
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--input", "-h", "--help"):
        sys.exit(_cli_main())
    sys.dont_write_bytecode = True
