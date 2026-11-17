"""Freeze Git inputs and run ordinary Linux/amd64 Plan 9 corpus extraction."""

from collections import Counter, defaultdict
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile

from plan9_scan import ASSEMBLY_SUFFIXES, read_blob_size, source_path
from plan9_workspace import sha256_file, write_json


SCRIPTS = Path(__file__).resolve().parent
CFG_RUNNER = SCRIPTS / "plan9-cfg" / "run.py"
OPERATING_SYSTEMS = set("aix android darwin dragonfly freebsd hurd illumos ios js linux nacl netbsd openbsd plan9 solaris wasip1 windows zos".split())
ARCHITECTURES = set("386 amd64 amd64p32 arm arm64 arm64be armbe loong64 mips mipsle mips64 mips64le mips64p32 mips64p32le ppc ppc64 ppc64le riscv riscv64 s390 s390x sparc sparc64 wasm".split())
DEPENDENCY_DIRS = {"vendor", "_vendor", "Godeps", "Godeps_workspace"}
HEADER_SUFFIXES = {".h", ".hh", ".hpp", ".hxx", ".inc"}
CONTEXT = {"goos": "linux", "goarch": "amd64", "goamd64": "v1", "compiler": "gc", "custom_tags": [],
           "cgo": None, "go_release": None}
OBJECT_ID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
TAG = re.compile(r"[\w.]+\Z")
TOKEN = re.compile(r"\s*([\w.]+|&&|\|\||[!()])")
BUILD_LINE = re.compile(r"^//\s*(go:build|\+build)(?=\s|$)\s*(.*)$")
COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
PACKAGE = re.compile(r"^\s*package\s+(\w+)")
CGO = re.compile(r'(?m)^\s*import\s+(?:\([^)]*)?(?:\w+\s+)?["`]C["`]')
TEXT = re.compile(r"(?m)^[ \t]*TEXT\s+[^\r\n,]+?\(SB\)\s*,")
MACRO_TEXT = re.compile(r"(?m)^[ \t]*#\s*define\b[^\r\n]*\bTEXT\s+[^\r\n,]+?\(SB\)\s*,")
PLAN9_DATA = re.compile(r"(?m)^[ \t]*(?:DATA|GLOBL)\s+[^\r\n,]+?\(SB\)")
INCLUDE = re.compile(r'(?m)^[ \t]*#\s*include\s*["<]([^">\r\n]+)[">]')
GAS = re.compile(r"(?m)^[ \t]*\.(?:text|intel_syntax|att_syntax|section|globl|global|type)\b")
INSTRUCTION = re.compile(r"(?m)^[ \t]*(?:[\w·.]+:[ \t]*)?([A-Z][A-Z0-9]+)(?:[ \t]+([^\r\n]*))?[ \t]*$")
X86_VECTOR = re.compile(r"V(?:BROADCAST|EXTRACT|INSERT|MASKMOV|MOVDQ|MOVUP|P[A-Z]|XOR)[A-Z0-9]*\Z")
X86_OPERAND = re.compile(r"\b(?:AX|BX|CX|DX|SI|DI|SP|BP|R(?:8|9|1[0-5])|[XYZ](?:[0-9]|[12][0-9]|3[01]))\b")
RAW_OPS = {"BYTE", "WORD", "LONG", "QUAD", "DWORD"}


def sha_bytes(data):
    return sha256(data).hexdigest()


def reject_symlinks(path):
    if any(component.is_symlink() for component in (*path.parents, path)):
        raise ValueError(f"Symlink in corpus workspace path: {path}")


def git_env():
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="")
    return env


def git_command(repo, *args):
    executable = shutil.which("git")
    if not executable:
        raise ValueError("Git executable is unavailable")
    git = Path(executable).resolve(strict=True)
    if git.is_relative_to(repo):
        raise ValueError("Git executable must be outside the scanned project")
    return [str(git), "-C", str(repo), *args]


def git_bytes(repo, *args):
    process = subprocess.run(git_command(repo, *args), env=git_env(), capture_output=True,
                             stdin=subprocess.DEVNULL, timeout=60, check=False)
    if process.returncode:
        detail = process.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {args[0]} exited {process.returncode}: {detail}")
    return process.stdout


def discover_projects(root):
    """Return real, immediate repository directories in deterministic order."""
    root = Path(root).resolve(strict=True)
    return sorted(path for path in root.iterdir() if not path.is_symlink() and path.is_dir()
                  and ((path / ".git").is_file() or (path / ".git").is_dir()))


def resolve_revision(repo, revision=None):
    top = Path(os.fsdecode(git_bytes(repo, "rev-parse", "--show-toplevel").removesuffix(b"\n"))).resolve()
    if top != repo:
        raise ValueError(f"Corpus project path is not its Git root: {repo}")
    if revision is not None and not OBJECT_ID.fullmatch(revision):
        raise ValueError("A frozen corpus revision must be a full Git commit object ID")
    frozen = git_bytes(repo, "rev-parse", "--verify", (revision or "HEAD") + "^{commit}").decode("ascii").strip()
    if not OBJECT_ID.fullmatch(frozen) or (revision is not None and revision != frozen):
        raise ValueError(f"Expected a commit object ID for {repo}")
    return frozen


def git_tree(repo, revision):
    files = {}
    for row in git_bytes(repo, "ls-tree", "-rz", revision).split(b"\0"):
        if not row:
            continue
        fields, raw_name = row.split(b"\t", 1)
        mode, kind, oid = fields.decode("ascii").split()
        name = source_path(os.fsdecode(raw_name))
        files[name] = {"mode": mode, "kind": kind, "oid": oid}
    return files


def regular(metadata):
    return metadata["kind"] == "blob" and metadata["mode"] in {"100644", "100755"}


def valid_unicode(name):
    return not any(0xD800 <= ord(character) <= 0xDFFF for character in name)


def read_blobs(repo, entries):
    """Yield exact blobs in name order without checkout, filters or per-file Git calls."""
    if not entries:
        return
    with tempfile.TemporaryFile() as requests:
        for _, metadata in entries:
            requests.write((metadata["oid"] + "\n").encode("ascii"))
        requests.seek(0)
        with subprocess.Popen(git_command(repo, "cat-file", "--batch"), env=git_env(), stdin=requests,
                              stdout=subprocess.PIPE) as process:
            try:
                for name, metadata in entries:
                    count = read_blob_size(process.stdout, metadata["oid"])
                    content = process.stdout.read(count)
                    if len(content) != count or process.stdout.read(1) != b"\n":
                        raise ValueError(f"Incomplete contents for Git object {metadata['oid']}")
                    yield name, content
                if process.stdout.read(1) or process.wait():
                    raise ValueError("Git failed to read frozen source objects")
            except BaseException:
                process.kill()
                raise


def filename_constraints(path):
    stem = path.name.split(".", 1)[0]
    _, separator, suffix = stem.partition("_")
    if not separator:
        return None, None
    parts = suffix.split("_")
    if parts[-1] == "test":
        parts.pop()
    last = parts[-1] if parts else None
    arch = last if last in ARCHITECTURES else None
    os_name = parts[-2] if arch and len(parts) > 1 else None if arch else last
    return arch, os_name if os_name in OPERATING_SYSTEMS else None


def build_lines(source):
    modern, legacy = [], []
    in_block = False
    legacy_open = True
    legacy_end = 0
    for line in source.splitlines():
        line = line.strip()
        if not line and legacy_open:
            legacy_end = len(legacy)
        if line and not line.startswith("//"):
            legacy_open = False
        if not in_block and (match := BUILD_LINE.fullmatch(line)):
            kind, value = match.groups()
            if kind == "go:build":
                modern.append(value)
            elif legacy_open:
                legacy.append(value)
        while line and not (line.startswith("//") and not in_block):
            if not in_block:
                if not line.startswith("/*"):
                    return modern, legacy[:legacy_end]
                line = line[2:]
                in_block = True
            _, close, line = line.partition("*/")
            if not close:
                break
            in_block = False
            line = line.strip()
    return modern, legacy[:legacy_end]


def parse_build(source):
    tokens = []
    remaining = source.strip()
    cursor = 0
    while cursor < len(remaining):
        match = TOKEN.match(remaining, cursor)
        if not match:
            raise ValueError("Invalid build expression token")
        tokens.append(match[1])
        cursor = match.end()
    tokens = iter(tokens)
    current = next(tokens, None)

    def take():
        nonlocal current
        token = current
        current = next(tokens, None)
        return token

    def atom():
        token = take()
        if token == "!":
            if current == "!":
                raise ValueError("Repeated build expression negation")
            return ("not", atom())
        if token == "(":
            result = either()
            if take() != ")":
                raise ValueError("Unclosed build expression parenthesis")
            return result
        if token is None or not TAG.fullmatch(token):
            raise ValueError("Expected a build tag")
        return token

    def both():
        operands = [atom()]
        while current == "&&":
            take()
            operands.append(atom())
        return ("and", *operands)

    def either():
        operands = [both()]
        while current == "||":
            take()
            operands.append(both())
        return ("or", *operands)

    result = either()
    if current is not None:
        raise ValueError("Trailing build expression tokens")
    return result


def parse_legacy(lines):
    group = ["and"]
    for line in lines:
        alternatives = ["or"]
        if not line.strip():
            raise ValueError("Empty +build expression")
        for term in line.split():
            requires = ["and"]
            for literal in term.split(","):
                tag = literal.removeprefix("!")
                if not TAG.fullmatch(tag):
                    raise ValueError("Invalid +build tag")
                requires.append(("not", tag) if tag != literal else tag)
            alternatives.append(tuple(requires))
        group.append(tuple(alternatives))
    return tuple(group)


def tag_value(tag, architecture, custom_unknown):
    if tag in ARCHITECTURES:
        return tag == architecture
    if tag in OPERATING_SYSTEMS or tag in {"unix", "gc", "gccgo", "ignore"}:
        return tag in {"linux", "unix", "gc"}
    if tag == "cgo" or tag.startswith(("go1.", "goexperiment.")):
        return None
    prefix, _, suffix = tag.partition(".")
    if prefix in ARCHITECTURES and suffix:
        if prefix != architecture:
            return False
        if architecture == "amd64" and suffix in {"v1", "v2", "v3", "v4"}:
            return True if suffix == "v1" else None if custom_unknown else False
        return None
    return None if custom_unknown else False


def evaluate(expression, architecture="amd64", *, custom_unknown=False):
    """Use three-valued logic. Unknown flags can only reduce the selected set."""
    if isinstance(expression, str):
        return tag_value(expression, architecture, custom_unknown)
    operator, *operands = expression
    values = [evaluate(item, architecture, custom_unknown=custom_unknown) for item in operands]
    if operator == "not":
        return None if values[0] is None else not values[0]
    decisive = operator == "or"
    return decisive if decisive in values else None if None in values else not decisive


def build_context(path, source):
    arch, os_name = filename_constraints(path)
    modern, legacy = build_lines(source)
    context = {"filename_arch": arch, "filename_os": os_name, "go_build": modern, "plus_build": legacy,
               "linux_amd64": "excluded", "context_evidence": "non-Linux/amd64 filename or Go-ignored filename"}
    if path.name.startswith((".", "_")) or (arch not in {None, "amd64"}) or (os_name not in {None, "linux"}):
        return context
    try:
        if len(modern) > 1:
            raise ValueError("Multiple //go:build lines")
        expression = parse_build(modern[0]) if modern else parse_legacy(legacy)
        default = evaluate(expression)
        potential = evaluate(expression, custom_unknown=True)
        requires_amd64 = all(evaluate(expression, candidate, custom_unknown=True) is False
                             for candidate in ARCHITECTURES - {"amd64"})
    except (ValueError, RecursionError) as error:
        return {**context, "linux_amd64": "unknown", "context_evidence": str(error)}
    status = "selected" if default is True else "excluded" if potential is False else "conditional"
    return {**context, "linux_amd64": status, "requires_amd64": requires_amd64,
            "context_evidence": {"selected": "matches frozen target context", "excluded": "Linux/amd64 excluded by constraints",
                                 "conditional": "depends on unpinned build tags, GOAMD64, compiler release or cgo"}[status]}


def remove_comments(source):
    return COMMENT.sub(lambda match: match[0] if match[0].startswith('"') else "\n" * match[0].count("\n") + " ", source)


def instruction_evidence(code):
    instructions = INSTRUCTION.findall(code)
    raw = sum(opcode in RAW_OPS for opcode, _ in instructions)
    escaped_native = raw >= 8 and raw * 5 >= len(instructions) * 4
    amd64 = any((opcode in {"MOVQ", "LEAQ", "CMPQ", "ADDQ", "XORQ", "SUBQ", "BSRQ", "TZCNTQ", "MOVOU", "MOVO"}
                 or X86_VECTOR.fullmatch(opcode)) and X86_OPERAND.search(operands)
                for opcode, operands in instructions)
    return amd64, raw, escaped_native


def assembly_row(name, metadata, content, packages):
    path = PurePosixPath(name)
    row = {"path": name, "git_oid": metadata["oid"], "mode": metadata["mode"], "selected": False,
           "origin": "dependency" if DEPENDENCY_DIRS.intersection(path.parts[:-1]) else "first-party",
           "route": "unknown", "linux_amd64": "unknown", "evidence": []}
    if content is None:
        row["status"] = "non-utf8-path" if regular(metadata) else "non-regular-source"
        return row
    row["sha256"] = sha_bytes(content)
    row["bytes"] = len(content)
    try:
        source = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        row["status"] = "non-utf8-source"
        return row
    row.update(build_context(path, source))
    code = remove_comments(source)
    symbols = len(TEXT.findall(code))
    macro = bool(MACRO_TEXT.search(re.sub(r"\\\r?\n", " ", code)))
    includes = INCLUDE.findall(code)
    data_only = bool(PLAN9_DATA.search(code)) and "textflag.h" in includes
    amd64_code, raw_instructions, escaped_native = instruction_evidence(code)
    row.update(text_count=symbols, macro_text=macro, includes=includes, raw_encoding_count=raw_instructions,
               package_go_files=packages.get(path.parent, []))
    plan9 = bool(symbols or macro or data_only)
    evidence = row["evidence"]
    if plan9:
        evidence.append("Go Plan 9 TEXT or DATA/GLOBL with textflag.h")
    if row["filename_arch"] == "amd64" or row.get("requires_amd64"):
        evidence.append("amd64 is required by filename or build constraints")
    if amd64_code:
        evidence.append("amd64 opcode and register combination")
    if row["package_go_files"]:
        evidence.append("ordinary Go files selected in the same package directory")
    if path.suffix == ".S" or (GAS.search(code) and not plan9):
        row.update(status="external-assembler", route="cgo-gas")
    elif path.suffix == ".asm":
        row["status"] = "unsupported-assembly-suffix"
    elif escaped_native:
        row.update(status="encoded-native-review", route="native")
        evidence.append("instruction stream consists predominantly of raw opcode directives")
    elif row["linux_amd64"] == "excluded":
        row["status"] = "other-build-context"
    elif not plan9 or GAS.search(code):
        row["status"] = "assembly-dialect-review"
    elif row["linux_amd64"] != "selected":
        row["status"] = "conditional-build-context" if row["linux_amd64"] == "conditional" else "build-context-review"
    elif not (row["filename_arch"] == "amd64" or row.get("requires_amd64") or amd64_code):
        row["status"] = "architecture-review"
    elif not row["package_go_files"]:
        row["status"] = "go-package-context-review"
    else:
        row.update(status="linux-amd64-plan9", route="plan9", selected=True)
    return row


def package_context(repo, files, directories):
    package_files = defaultdict(list)
    result = {}
    entries = [(name, metadata) for name, metadata in files.items()
               if regular(metadata) and valid_unicode(name) and name.endswith(".go") and not name.endswith("_test.go")
               and PurePosixPath(name).parent in directories]
    for name, content in read_blobs(repo, entries):
        path = PurePosixPath(name)
        try:
            source = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            result[name] = {"path": name, "sha256": sha_bytes(content), "linux_amd64": "unknown", "package": None}
            continue
        code = remove_comments(source)
        found = PACKAGE.match(code)
        row = {"path": name, "sha256": sha_bytes(content), "package": found[1] if found else None,
               **build_context(path, source)}
        if row["linux_amd64"] == "selected" and CGO.search(code):
            row.update(linux_amd64="conditional", context_evidence="Go file imports C and cgo is unpinned")
        if row["linux_amd64"] == "selected" and found:
            package_files[path.parent].append(name)
        result[name] = row
    return package_files, result


def inventory_project(repo, files):
    assembly = [(name, metadata) for name, metadata in files.items() if PurePosixPath(name).suffix in ASSEMBLY_SUFFIXES]
    directories = {PurePosixPath(name).parent for name, _ in assembly if name.endswith(".s")}
    packages, go_context = package_context(repo, files, directories)
    exact = [(name, metadata) for name, metadata in assembly if regular(metadata) and valid_unicode(name)]
    inventory = [assembly_row(name, files[name], content, packages) for name, content in read_blobs(repo, exact)]
    inventory.extend(assembly_row(name, metadata, None, packages) for name, metadata in assembly
                     if not regular(metadata) or not valid_unicode(name))
    return sorted(inventory, key=lambda row: row["path"]), go_context


def materialized_paths(files, selected, go_context):
    directories = {PurePosixPath(item["path"]).parent for item in selected}
    names = {item["path"] for item in selected}
    names.update(name for name in go_context if PurePosixPath(name).parent in directories)
    names.update(name for name in files if PurePosixPath(name).suffix in HEADER_SUFFIXES
                 and PurePosixPath(name).parent in directories)
    for row in selected:
        source = PurePosixPath(row["path"])
        for include in row["includes"]:
            if include != "textflag.h" and not PurePosixPath(include).is_absolute():
                normalized = posixpath.normpath((source.parent / include).as_posix())
                if normalized in files:
                    names.add(normalized)
    for directory in directories:
        for parent in (directory, *directory.parents):
            module = (parent / "go.mod").as_posix()
            if module in files and regular(files[module]):
                names.update((module, (parent / "go.sum").as_posix()))
                break
    return [(name, files[name]) for name in sorted(names)
            if name in files and regular(files[name]) and valid_unicode(name)]


def materialize(repo, project_root, entries):
    project_root.mkdir()
    digests = {}
    for name, content in read_blobs(repo, entries):
        path = project_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        digests[name] = sha_bytes(content)
    return digests


def run_cfg(project_root, cfg_work, extractor, revision, selected, timeout):
    routes = cfg_work / "source-routes.json"
    cfg_work.mkdir()
    write_json(routes, {"schema_version": 1, "files": [
        {"path": row["path"], "route": row["route"], "evidence": ". ".join(row["evidence"])} for row in selected
    ]})
    args = [sys.executable, "-B", str(CFG_RUNNER), "--project-root", str(project_root), "--work-dir", str(cfg_work),
            "--extractor", str(extractor), "--routes", routes.name, "--revision", revision]
    for row in selected:
        args.append("--amd64=" + row["path"])
    with subprocess.Popen(args, cwd=SCRIPTS, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            return {"status": "failed", "error": f"CFG extraction exceeded {timeout:g} seconds"}
    if process.returncode:
        detail = stderr.decode("utf-8", errors="replace").strip()[-2000:]
        return {"status": "failed", "error": f"CFG runner exited {process.returncode}: {detail}"}
    summary = json.loads(stdout)
    if summary.get("status") not in {"partial", "complete"}:
        raise ValueError("CFG runner returned an unexpected status for selected inputs")
    for key in ("json", "markdown"):
        summary[key] = Path(summary[key]).relative_to(cfg_work.parent).as_posix()
    return summary


def cache_config(repo, revision, extractor):
    paths = (Path(__file__).resolve(), CFG_RUNNER, SCRIPTS / "plan9-cfg" / "render.py", SCRIPTS / "plan9_scan.py",
             SCRIPTS / "plan9_workspace.py")
    return {"repo": str(repo), "revision": revision, "context": CONTEXT, "extractor_path": str(extractor),
            "extractor_sha256": sha256_file(extractor),
            "tools": {str(Path(path).relative_to(SCRIPTS)): sha256_file(path) for path in paths}}


def cache_receipt(directory, config):
    try:
        reject_symlinks(directory)
        receipt_path = directory / "inventory.json"
        reject_symlinks(receipt_path)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt["config"] != config or receipt["cfg"]["status"] not in {"complete", "partial", "not_applicable"}:
            return None
        source = directory / "source"
        actual = set()
        for path in source.rglob("*"):
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                return None
            if path.is_file():
                name = path.relative_to(source).as_posix()
                if sha256_file(path) != receipt["materialized"].get(name):
                    return None
                actual.add(name)
        if not source.is_dir() or source.is_symlink() or actual != set(receipt["materialized"]):
            return None
        for name, expected in receipt["cfg_artifacts"].items():
            path = directory / source_path(name)
            reject_symlinks(path)
            if sha256_file(path) != expected:
                return None
        if receipt["cfg"]["status"] in {"complete", "partial"} and not all(
                receipt["cfg"][key] in receipt["cfg_artifacts"] for key in ("json", "markdown")):
            return None
        return receipt
    except (OSError, ValueError, KeyError, TypeError):
        return None


def receipt_summary(directory, receipt, cache_hit):
    cfg = dict(receipt["cfg"])
    for key in ("json", "markdown"):
        if key in cfg:
            cfg[key] = str(directory / cfg[key])
    return {"project": receipt["project"], "repo": receipt["config"]["repo"],
            "revision": receipt["config"]["revision"], "project_root": str(directory / "source"),
            "cfg_path": cfg.get("json"), "status": cfg["status"], "cfg": cfg, "cache_hit": cache_hit,
            "tree": receipt["tree"], "inventory_path": str(directory / "inventory.json"),
            "inventory": receipt["inventory"], "go_context": receipt["go_context"], "gitlinks": receipt["gitlinks"],
            "counts": receipt["counts"]}


def prepare_project(repo, work, extractor, *, revision=None, timeout=120):
    """Cache one frozen project and extract only confirmed ordinary Plan 9 inputs."""
    repo = Path(repo).resolve(strict=True)
    work = Path(os.path.abspath(work))
    extractor = Path(extractor).resolve(strict=True)
    if work.is_relative_to(repo) or repo.is_relative_to(work) or extractor.is_relative_to(repo):
        raise ValueError("Corpus work and trusted extractor must be outside the scanned repository")
    if not extractor.is_file() or not os.access(extractor, os.X_OK):
        raise ValueError(f"Extractor is not an executable file: {extractor}")
    if timeout <= 0:
        raise ValueError("CFG timeout must be positive")
    reject_symlinks(work)
    revision = resolve_revision(repo, revision)
    config = cache_config(repo, revision, extractor)
    key = sha_bytes(json.dumps(config, sort_keys=True).encode("utf-8"))
    work.mkdir(parents=True, exist_ok=True)
    destination = work / key
    lock = os.open(work / (key + ".lock"), os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock, "rb") as descriptor:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if cached := cache_receipt(destination, config):
            return receipt_summary(destination, cached, True)
        files = git_tree(repo, revision)
        inventory, go_context = inventory_project(repo, files)
        selected = [row for row in inventory if row["selected"]]
        with tempfile.TemporaryDirectory(dir=work, prefix=".prepare-") as temporary:
            staging = Path(temporary) / "artifacts"
            staging.mkdir()
            project_root = staging / "source"
            entries = materialized_paths(files, selected, go_context)
            materialized = materialize(repo, project_root, entries)
            if selected:
                cfg = run_cfg(project_root, staging / "cfg", extractor, revision, selected, timeout)
            else:
                cfg = {"status": "not_applicable", "selected_files": 0, "reason": "no_confirmed_linux_amd64_plan9"}
            artifacts = {path.relative_to(staging).as_posix(): sha256_file(path)
                         for path in (staging / "cfg").rglob("*") if path.is_file()}
            counts = dict(Counter(row["status"] for row in inventory))
            gitlinks = {name: metadata["oid"] for name, metadata in files.items() if metadata["kind"] == "commit"}
            counts.update(tracked_assembly=len(inventory), selected=len(selected), materialized_files=len(entries),
                          unexpanded_gitlinks=len(gitlinks))
            go_context = [row for name, row in sorted(go_context.items()) if name in materialized]
            receipt = {"schema_version": 1, "project": repo.name, "config": config,
                       "tree": git_bytes(repo, "rev-parse", revision + "^{tree}").decode("ascii").strip(),
                       "inventory": inventory, "go_context": go_context, "cfg": cfg, "counts": counts, "gitlinks": gitlinks,
                       "materialized": materialized, "cfg_artifacts": artifacts}
            # ASCII escapes preserve a raw Git filename represented with surrogateescape.
            (staging / "inventory.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            reject_symlinks(destination)
            if destination.exists():
                destination.rename(Path(temporary) / "previous")
            staging.rename(destination)
        return receipt_summary(destination, receipt, False)
