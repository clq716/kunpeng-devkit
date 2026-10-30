#!/usr/bin/env python3
"""Agent-side discovery and durable, evidence-bound analysis (standard library only)."""
import argparse
import csv
try:
    import fcntl
except ImportError:  # Windows development/test only; file locking is a no-op
    fcntl = None
import hashlib
import json
import os
import posixpath
import re
import shlex
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

TABLES = {
    "process-details.tsv": "pid exe cwd java_home selected_env",
    "process-args.tsv": "pid arg_index argument",
    "java-launches.tsv": "pid component launch_mode entry_point working_directory deployment_root",
    "java-classpath.tsv": "pid component deployment_root path role",
    "file-index.tsv": "path size mtime hint",
    "component-versions.tsv": "pid component product version version_status source_path detection_method raw_output",
    "collected-artifacts.tsv": "category classification component_hint source_path collected_path size sha256 confidence detection_basis status",
    "service-details.tsv": "unit state enabled fragment_path exec_start working_directory environment_files",
    "installed-packages.tsv": "provider name version arch status",
    "containers.tsv": "runtime id name image state command mounts ports",
    "scan-coverage.tsv": "probe scope status count limit reason error_ref",
    "supplement-evidence.tsv": "action category source_path evidence_path status truncated reason",
    "deployment-clues.tsv": "path kind evidence",
}
ACTIONS = {"READ_TEXT", "READ_MANIFEST", "LIST_PATH", "QUERY_PACKAGE"}
CATEGORIES = {"application", "component", "service", "config", "frontend", "source", "business_data", "log", "database", "middleware", "runtime", "unknown"}
DISPOSITIONS = {"recognized", "excluded", "needs_evidence", "needs_confirmation"}
DISPOSITION_ALIASES = {"include": "recognized", "exclude": "excluded"}
MAX_EVIDENCE_REFS = 32
MAX_LIBRARY_SAMPLES = 4
MAX_FACTS = 12
HASH_MODULUS = 1 << 256
BROAD_ROOTS = {"/", "/opt", "/srv", "/app", "/apps", "/data", "/home", "/usr", "/usr/local", "/var", "/var/www", "/etc"}
# Deployments inside containers are out of collection scope by policy: container
# runtime storage (image layers, writable layers, mounts metadata) is never scanned
# nor requested; container inventory stays as host fact only.
CONTAINER_STORAGE_ROOTS = ("/var/lib/docker", "/var/lib/containerd", "/var/lib/containers", "/var/run/docker")

def container_storage_path(path):
    return isinstance(path, str) and any(path == root or path.startswith(root + "/") for root in CONTAINER_STORAGE_ROOTS)
BINARY_ARTIFACT = re.compile(r"(?i)\.(?:jar|war|ear|zip|tar|gz|bz2|xz|7z|rpm|deb|so(?:\.[0-9.]+)?|class|exe|dll|bin)$")
MAX_REQUESTS = 20
MAX_ROUNDS = 3
SECRET_KEY = re.compile(r"(?i)(?:password|passwd|pwd|secret|token|credential|authorization|api[-_]?key|access[-_]?key|private[-_]?key|license(?:[-_]?key)?)")
FORBIDDEN = re.compile(r"(?i)(?:^|/)(?:\.ssh|\.aws|\.gnupg|\.kube|credentials?|secrets?|licenses?)(?:/|$)|(?:^|/)(?:shadow|gshadow|id_rsa|id_ed25519|authorized_keys|[^/]*\.(?:pem|key|p12|pfx|jks|keystore|lic|license))$|(?:^|/)[^/]*(?:password|passwd|token|credential|secret|license)[^/]*$")
PRODUCTS = {
    "nacos": "middleware", "rocketmq": "middleware", "tongweb": "middleware",
    "oracle": "database", "dm": "database", "jboss-wildfly": "middleware",
    "resin": "middleware", "docker": "runtime", "podman": "runtime",
    "tomcat": "middleware", "nginx": "middleware", "httpd": "middleware",
    "apache": "middleware", "redis": "middleware", "kafka": "middleware",
    "zookeeper": "middleware", "rabbitmq": "middleware", "activemq": "middleware",
    "mysql": "database", "mariadb": "database", "postgres": "database",
    "dmserver": "database", "kingbase": "database", "java": "runtime",
    "jdk": "runtime", "jre": "runtime", "jetty": "middleware", "weblogic": "middleware",
    "elasticsearch": "middleware", "mongodb": "database", "mongod": "database",
}
PRODUCT_PATTERNS = [(re.compile(r"(?<![a-z])" + re.escape(product) + r"(?:[0-9.-]|[^a-z]|$)"), product, category)
                    for product, category in PRODUCTS.items()]
PRODUCT_ALIASES = [(re.compile(pattern), product) for pattern, product in (
    (r"\b(?:mqbroker|mqnamesrv|org\.apache\.rocketmq)\b", "rocketmq"),
    (r"\b(?:ora_pmon_[\w]+|tnslsnr|sqlplus)\b", "oracle"),
    (r"\b(?:dmserver|dmmonitor|dmap|dm8)\b", "dm"),
    (r"com\.tongweb\b", "tongweb"))]


def is_relative_to(path, root):
    """Python 3.6 equivalent of Path.is_relative_to; never resolve links here."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def redact(value):
    """Never export raw credential/license bodies; redact keys, CLI pairs and URLs."""
    if isinstance(value, dict):
        return {k: "[REDACTED]" if SECRET_KEY.search(k) else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if not isinstance(value, str):
        return value
    value = re.sub(r"(?is)-----BEGIN .*?(?:PRIVATE KEY|CERTIFICATE)-----.*?-----END .*?-----", "[REDACTED BODY]", value)
    if re.search(r"(?i)(?:license\s+(?:agreement|certificate)|begin\s+license)", value):
        return "[REDACTED LICENSE BODY]"
    value = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+:[^/@\s]+@", r"\1[REDACTED]@", value)
    if "\n" in value:
        lines = value.splitlines()
        # Block-valued YAML/JSON and multiline assignments: fail closed for that body.
        if any(SECRET_KEY.search(line) and re.search(r"[:=]\s*[|>]\s*$", line) for line in lines):
            return "[REDACTED SENSITIVE TEXT BODY]"
        value = "\n".join("[REDACTED SENSITIVE LINE]" if SECRET_KEY.search(line) else line for line in lines)
    value = re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9+/=._-]+", r"\1 [REDACTED]", value)
    value = re.sub(r'(?i)([\"\'][^\"\']*(?:password|passwd|secret|token|credential|api[_-]?key|license)[^\"\']*[\"\']\s*:\s*)(?:\"[^\"]*\"|\'[^\']*\'|[^,}\s]+)', r'\1"[REDACTED]"', value)
    value = re.sub(r"(?i)((?:[\w.-]*(?:password|passwd|pwd|secret|token|credential|authorization|api[-_]?key|access[-_]?key|private[-_]?key|license)[\w.-]*)\s*(?:=|:|\s)\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)", r"\1[REDACTED]", value)
    return value


def safe_path(path):
    if not isinstance(path, str) or not path.startswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError("absolute, control-free path required")
    if ".." in path.split("/") or posixpath.normpath(path) != path or path == "/":
        raise ValueError("normalized non-root path required")
    if path.split("/")[1] in {"dev", "proc", "sys", "run"} or FORBIDDEN.search(path):
        raise ValueError("device, runtime or credential path forbidden")
    if container_storage_path(path):
        raise ValueError("deployments inside containers are not collected; container runtime storage forbidden")
    return path


def checked_request(request):
    if not isinstance(request, dict) or not isinstance(request.get("action"), str) or request.get("action") not in ACTIONS:
        raise ValueError("only READ_TEXT/READ_MANIFEST/LIST_PATH/QUERY_PACKAGE requests allowed")
    category = request.get("category", "component")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ValueError("invalid request category")
    source = request.get("source_path", "")
    if request["action"] == "QUERY_PACKAGE":
        if not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.:@-]{0,127}", source):
            raise ValueError("invalid package name")
    else:
        safe_path(source)
        if request["action"] == "READ_TEXT" and BINARY_ARTIFACT.search(source):
            raise ValueError("binary artifacts require metadata-only READ_MANIFEST or manual restricted collection")
        if request["action"] == "READ_MANIFEST" and not re.search(r"(?i)(?:\.jar|\.war|/manifest\.mf|/pom\.xml|/package\.json)$", source):
            raise ValueError("READ_MANIFEST requires archive or manifest metadata")
    reason = request.get("reason", "")
    if not isinstance(reason, str) or not reason.strip() or any(c in reason for c in "\t\r\n") or len(reason) > 500:
        raise ValueError("request requires a short, single-line reason")
    return {"action": request["action"], "category": category, "source_path": source, "reason": redact(reason)}


def bound_request(request, candidate):
    request = checked_request(request)
    source = request["source_path"]
    if request["action"] == "QUERY_PACKAGE":
        allowed = source in candidate.get("observed_packages", [])
    else:
        allowed = source in candidate.get("observed_paths", []) or any(
            source == root or source.startswith(root + "/")
            for root in candidate.get("observed_roots", []) if root not in BROAD_ROOTS)
    if not allowed:
        raise ValueError("request target is not bound to candidate evidence/observed deployment roots")
    return request


def user_reason(reason):
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > 4000 or
            reason.strip().lower() in {"default", "unknown", "n/a", "默认", "自动接受"}):
        raise ValueError("explicit real user response reason required; no default acceptance")
    return redact(reason.strip())


def confirm(run_dir, input_path):
    payload = json.loads(Path(input_path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("confirmation object required")
    reason = user_reason(payload.get("reason"))
    decisions = payload.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("nonempty decisions required")
    with locked(run_dir) as out:
        state = read_state(out)
        candidates = {c["candidate_id"]: c for c in state["candidates"]}
        checked = {}
        for item in decisions:
            if not isinstance(item, dict) or not isinstance(item.get("candidate_id"), str):
                raise ValueError("invalid confirmation decision")
            cid = item["candidate_id"]
            if cid not in candidates:
                raise ValueError("unknown candidate_id")
            if cid in checked:
                raise ValueError("duplicate confirmation decision")
            if item.get("revision") != candidates[cid]["revision"]:
                raise ValueError("stale confirmation revision")
            if type(item.get("in_scope")) is not bool:
                raise ValueError("in_scope must be a boolean")
            analysis = state["analyses"].get(cid)
            if not analysis or analysis["disposition"] != "needs_confirmation":
                raise ValueError("confirmation requires needs_confirmation analysis")
            check_analysis(analysis, candidates=candidates)
            checked[cid] = {"candidate_id": cid, "revision": item["revision"],
                            "in_scope": item["in_scope"], "reason": reason}
        state.setdefault("confirmations", {}).update(checked)
        commit(out, state)
        return {"confirmed": len(checked)}


def atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path, value):
    atomic_text(path, encode(value) + "\n")


def scan_dir(run_dir):
    root = Path(run_dir).resolve()
    for path in (root / "details/internal/scan-results", root / "scan-results", root):
        if path.is_dir() and (path.name == "scan-results" or any((path / name).exists() for name in TABLES)):
            return path
    raise ValueError("scan-results directory not found")


@contextmanager
def locked(run_dir):
    out = scan_dir(run_dir) / "discovery"
    out.mkdir(parents=True, exist_ok=True)
    internal = out / "analysis"
    internal.mkdir(mode=0o700, exist_ok=True)
    with (internal / ".lock").open("a") as stream:
        if fcntl is not None:
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield out


class LoadedState(dict):
    """Transient commit identity; never persisted in the state schema."""


def file_signature(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def read_state(out, recover=True):
    path = out / "analysis/state.json"
    if not path.exists():
        raise ValueError("build required before this command")
    data = path.read_bytes()
    state = LoadedState(json.loads(data.decode("utf-8")))
    state.committed_digest = hashlib.sha256(data).hexdigest()
    state.committed_signature = file_signature(path)
    # Even read-only commands recover exports after state committed but export failed.
    if recover:
        export(out, state)
    return state


def rows(path, fields):
    """Stream TSV rows, preserving optional/new columns without loading the index."""
    if not path.is_file():
        return
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as stream:
        reader = csv.reader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
        first = next(reader, None)
        if first is None:
            return
        columns = fields.split()
        if first[0] == columns[0]:
            columns = first
        else:
            yield dict(zip(columns, first))
        for row in reader:
            if row:
                yield dict(zip(columns, row))


# Mirror component-rules.sh without spawning a shell per indexed record.
# Differential tests below keep the shared common-product contract synchronized.
PACKAGE_RULES = (
    (r"nginx(?:-core|-full|-light)?", "nginx"),
    (r"redis(?:-server)?", "redis"), (r"rabbitmq-server", "rabbitmq"),
    (r"elasticsearch", "elasticsearch"), (r"tomcat[0-9]*", "tomcat"),
    (r"(?:wildfly|jboss-as)", "jboss-wildfly"),
    (r"(?:mysql-server|mysql-community-server)", "mysql"),
    (r"mariadb-server", "mariadb"), (r"(?:docker-ce|docker.io|moby-engine)", "docker"),
    (r"podman", "podman"), (r"nacos(?:-server)?", "nacos"),
    (r"rocketmq(?:-server)?", "rocketmq"), (r"tongweb", "tongweb"),
    (r"resin", "resin"), (r"weblogic", "weblogic"), (r"(?:dm8|dameng)", "dm"),
    (r"(?:java-[0-9.]+-openjdk|openjdk-[0-9]+-(?:jdk|jre)(?:-headless)?)", "java-runtime"))
PROCESS_RULES = (
    (r"nacos|com\.alibaba\.nacos\.", "nacos"),
    (r"rocketmq|mqbroker|mqnamesrv|org\.apache\.rocketmq\.", "rocketmq"),
    (r"nginx", "nginx"), (r"redis-server|redis_sentinel|redis-sentinel", "redis"),
    (r"rabbitmq|rabbitmq-server|rabbitmq_server", "rabbitmq"),
    (r"elasticsearch", "elasticsearch"), (r"tongweb", "tongweb"),
    (r"tomcat[0-9]*|catalina|org\.apache\.catalina\.", "tomcat"),
    (r"wildfly|jboss|org\.jboss\.", "jboss-wildfly"),
    (r"weblogic|weblogic\.server", "weblogic"), (r"resin", "resin"),
    (r"mariadbd|mariadb", "mariadb"), (r"mysqld", "mysql"),
    (r"tnslsnr|ora_pmon_", "oracle"), (r"dmserver|dameng", "dm"),
    (r"dockerd", "docker"), (r"podman", "podman"), (r"java|java[.]bin", "java-runtime"))


def component_match(scope, text):
    lower = text.lower()
    if scope == "package":
        lower = re.sub(r":[a-z0-9_-]+$", "", lower)
        for pattern, product in PACKAGE_RULES:
            if re.fullmatch(pattern, lower):
                return product
        return ""
    for pattern, product in PROCESS_RULES:
        alternatives = pattern.split("|")
        if scope == "service" and product in {"redis", "mysql", "docker"}:
            alternatives.append(product)
        for alternative in alternatives:
            # Shared rules deliberately accept JVM class and Oracle prefixes.
            prefix = alternative.endswith(r"\.") or alternative in {"ora_pmon_", "rabbitmq_server"}
            regex = alternative if prefix else r"(?<![a-z0-9_])(?:" + alternative + r")(?![a-z0-9_])"
            if re.search(regex, lower):
                return product
    return ""


def product_hint(text, scope="deployment"):
    matched = component_match(scope, text)
    if matched:
        product = "java" if matched == "java-runtime" else matched
        return product, PRODUCTS[product]
    if scope == "package":
        return "unknown", "unknown"
    lower = text.lower()
    for pattern, product in PRODUCT_ALIASES:
        if pattern.search(lower):
            return product, PRODUCTS[product]
    for pattern, product, category in PRODUCT_PATTERNS:
        if pattern.search(lower):
            return product, category
    return "unknown", "unknown"


def business_path(path):
    return bool(re.match(r"^/(?:opt|srv|app|apps|data|home|usr/local|usr/lib|var/www)(?:/|$)", path or ""))


def deployment(path):
    """Library jars belong to their deployment, never to individual candidates."""
    path = posixpath.normpath(path)
    if "/WEB-INF/" in path:
        return path.split("/WEB-INF/", 1)[0], "exploded-war"
    match = re.search(r"/(?:lib|libs)/", path)
    if match:
        return path[:match.start()], "directory"
    if path.lower().endswith((".jar", ".war")):
        return path, "archive"
    if path.endswith(("/pom.xml", "/build.gradle", "/package.json")):
        return posixpath.dirname(path), "directory"
    return "", ""


def legacy_processes(path):
    if not path.is_file():
        return
    with path.open(encoding="utf-8", errors="replace") as stream:
        header = None
        for line in stream:
            parts = line.split()
            if not parts:
                continue
            if "PID" in parts and any(x in parts for x in ("CMD", "COMMAND", "ARGS")):
                header = parts
                continue
            if header:
                command_index = next(i for i, x in enumerate(header) if x in {"CMD", "COMMAND", "ARGS"})
                fields = line.split(None, command_index)
                if len(fields) <= command_index:
                    continue
                pid, command = fields[header.index("PID")], fields[command_index].strip()
            elif len(parts) >= 5 and parts[0].isdigit() and parts[1].isdigit():
                # collect.sh: pid,ppid,user,comm,args (no header).
                fields = line.split(None, 4)
                pid, command = fields[0], fields[4].strip()
            elif len(parts) >= 2 and parts[0].isdigit():
                pid, command = parts[0], line.split(None, 1)[1].strip()
                if "\t" in line and len(line.rstrip().split("\t")) >= 3:
                    fields = line.rstrip().split("\t", 2)
                    command = fields[2] or fields[1]
            else:
                continue
            try:
                argv = shlex.split(redact(command))
            except ValueError:
                argv = redact(command).split()
            if pid.isdigit() and argv and not argv[0].isdigit():
                yield {"pid": pid, "exe": argv[0], "cwd": "", "command": redact(command)}


LIBRARY_PATH = re.compile(r"/(?:lib|libs|plugins|modules|bin|deps)/", re.I)

# Aggregation-time noise folding (方案A): files under high-confidence noise
# source directories are folded so they never become individual candidates and
# do not inflate the LLM batches. This folds only transparent sources of noise
# (JDK bundled tooling, test/sample/temp collection dirs, Maven build output)
# and never decides product/category. Large deployable artifacts inside such
# directories are still kept as candidates via noise_exempt().
LARGE_ARTIFACT_BYTES = 30 * 1024 * 1024
NOISE_SOURCE_PATTERNS = (
    (re.compile(r"(?:^|/)missioncontrol(?:/|$)", re.I), "jdk_bundled"),
    (re.compile(r"(?:^|/)visualvm(?:/|$)", re.I), "jdk_bundled"),
    (re.compile(r"(?:^|/)[^/]*(?:[-_])?test[-_]?data(?:/|$)", re.I), "test_data"),
    (re.compile(r"(?:^|/)[^/]*testdata(?:/|$)", re.I), "test_data"),
    (re.compile(r"(?:^|/)(?:tests?|samples?|demos?|examples?|fixtures?)(?:/|$)", re.I), "test_data"),
    (re.compile(r"(?:^|/)collect(?:/|$)", re.I), "test_data"),
    (re.compile(r"(?:^|/)target/(?:classes|generated[-_]?sources)(?:/|$)", re.I), "build_output"),
)


def noise_source(path):
    """Return a noise-source tag for high-confidence noise paths, else None."""
    if not isinstance(path, str):
        return None
    lower = path.lower()
    for pattern, tag in NOISE_SOURCE_PATTERNS:
        if pattern.search(lower):
            return tag
    return None


def noise_exempt(row):
    """Large deployable artifacts inside a noise directory stay candidates."""
    try:
        size = int(str(row.get("size", "0") or "0"))
    except (TypeError, ValueError):
        size = 0
    path = row.get("path", row.get("source_path", ""))
    return size >= LARGE_ARTIFACT_BYTES and bool(BINARY_ARTIFACT.search(path))


def java_launch(argv, cwd="", environment="", metadata=None):
    """Parse launcher options only: classpath values are never startup archives."""
    metadata = metadata or {}
    cwd = metadata.get("working_directory") or cwd

    def resolve(path):
        if not path or "$" in path:
            return ""
        if not path.startswith("/"):
            if not cwd.startswith("/"):
                return ""
            path = posixpath.join(cwd, path)
        path = posixpath.normpath(path)
        return "" if FORBIDDEN.search(path) else path

    mode, entry, classpaths = "", "", []
    java = next((i for i, arg in enumerate(argv)
                 if re.fullmatch(r"java(?:[0-9]+)?", posixpath.basename(arg))), None)
    if java is not None:
        i = java + 1
        while i < len(argv):
            arg = argv[i]
            if arg in {"-cp", "-classpath", "--class-path"}:
                if i + 1 < len(argv):
                    classpaths.append(argv[i + 1])
                i += 2
                continue
            if arg.startswith(("--class-path=", "-Djava.class.path=")):
                classpaths.append(arg.split("=", 1)[1])
            elif arg == "-jar":
                if i + 1 < len(argv):
                    mode, entry = "jar", resolve(argv[i + 1])
                break
            elif arg in {"-m", "--module"}:
                if i + 1 < len(argv):
                    mode, entry = "module", argv[i + 1]
                break
            elif arg in {"--module-path", "-p", "--add-modules", "--limit-modules",
                         "--upgrade-module-path", "--patch-module", "--add-exports",
                         "--add-opens", "--add-reads", "--enable-native-access"}:
                i += 2
                continue
            elif not arg.startswith("-"):
                mode, entry = "mainclass", arg
                break
            i += 1
        if not classpaths:
            match = re.search(r"(?:^|[;\n\s])CLASSPATH=([^;\n]*)", environment)
            if match:
                classpaths.append(match.group(1).strip().strip("\"'"))
    supplied_mode = metadata.get("launch_mode", "").lower().lstrip("-")
    if supplied_mode:
        mode = {"main-class": "mainclass", "main_class": "mainclass", "classpath": "mainclass"}.get(supplied_mode, supplied_mode)
        entry = metadata.get("entry_point") or entry
        if mode == "jar":
            entry = resolve(entry)
    resolved_paths = set()
    for value in classpaths:
        for part in value.split(":"):
            resolved = resolve(part or ".")
            if resolved:
                resolved_paths.add(resolved)
    paths = sorted(resolved_paths)
    root = resolve(metadata.get("deployment_root", "")) or (cwd if cwd.startswith("/") else "")
    return {"is_java": java is not None or bool(metadata), "launch_mode": mode,
            "entry_point": entry, "working_directory": cwd, "deployment_root": root,
            "classpath": paths}


def split_command(command):
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def aggregate(scan, run_dir):
    # Memory is proportional to candidates, not all index/package rows.
    candidates, coverage, roots, statistics = {}, [], {}, {}
    archive_parents = {}
    ignored = {"os_processes": 0, "os_packages": 0, "system_services": 0,
               "inventory_versions": 0, "unrelated_files": 0, "container_deployments": 0}

    def table(name):
        return rows(scan / name, TABLES[name])

    def nearest(path):
        while path and path != "/":
            if path in roots:
                return roots[path]
            path = posixpath.dirname(path)
        return None

    def clean(facts):
        return redact({k: v for k, v in facts.items() if k not in {"pid", "raw_output"}})

    def attach(cid, source, facts, library=False):
        facts = clean(facts)
        item = {"source": source, "facts": facts}
        item_digest = digest(item)
        eid = "e-" + item_digest[:24]
        stat = statistics[cid]
        stat["count"] += 1
        stat["hash"] = (stat["hash"] + int(item_digest, 16)) % HASH_MODULUS
        if library:
            stat["libraries"] += 1
        # Deterministic bounded samples; digest covers unsampled relevant facts.
        critical = source in {"component-versions.tsv", "process-details.tsv", "service-details.tsv", "supplement-evidence.tsv", "deployment-clues.tsv", "installed-packages.tsv", "containers.tsv", "java-launches.tsv"}
        classpath = source == "java-classpath.tsv"
        bucket = stat["classpath"] if classpath else stat["lib"] if library else stat["critical"] if critical else stat["key"]
        cap = MAX_LIBRARY_SAMPLES if library or classpath else 12 if critical else 11
        bucket[eid] = {"evidence_id": eid, **item}
        if len(bucket) > cap:
            del bucket[max(bucket)]

    def add(kind, identity, facts, source, category="unknown", product="unknown"):
        identity = redact(identity)
        cid = "c-" + digest([kind, identity])[:24]
        if cid not in candidates:
            candidates[cid] = {"candidate_id": cid, "kind": kind, "identity": identity,
                               "category_hint": category, "product_hint": product,
                               "facts": [], "evidence_refs": [], "related_candidates": [],
                               "observed_paths": [], "observed_roots": [], "observed_packages": []}
            statistics[cid] = {"count": 0, "hash": 0, "libraries": 0, "critical": {}, "key": {}, "lib": {}, "classpath": {}}
        candidate = candidates[cid]
        facts = clean(facts)
        if facts not in candidate["facts"]:
            candidate["facts"] = sorted(candidate["facts"] + [facts], key=encode)[:MAX_FACTS]
        attach(cid, source, facts)
        return cid

    def observe(cid, path, directory=False):
        try:
            safe_path(path)
        except ValueError:
            return
        c = candidates[cid]
        key = "observed_roots" if directory else "observed_paths"
        if path not in c[key]:
            c[key] = sorted(c[key] + [path])[:32]
        if directory:
            roots[path] = cid

    def artifact(root, style, row, source, category="application"):
        product, hint = product_hint(root)
        if root in explicit_entries or "/webapps/" in root:
            product, hint = "unknown", "application"
        cid = add("artifact", root, {"deployment_path": root, "deployment_style": style},
                  source, hint if product != "unknown" else category, product)
        observe(cid, root, style != "archive")
        roots[root] = cid
        if style == "archive" and business_path(root):
            # Observed deployment parent permits sibling metadata requests only.
            c = candidates[cid]
            c["observed_roots"] = sorted(set(c["observed_roots"] + [posixpath.dirname(root)]))
            parent = posixpath.dirname(root)
            archive_parents[parent] = min(cid, archive_parents.get(parent, cid))
        attach(cid, source, row)
        return cid

    for name in TABLES:
        if name not in {"supplement-evidence.tsv", "deployment-clues.tsv", "java-launches.tsv", "java-classpath.tsv"} and not (scan / name).is_file():
            coverage.append({"probe": name, "status": "missing", "reason": "input not supplied"})
    for row in table("scan-coverage.tsv"):
        if row.get("status", "unknown").lower() not in {"ok", "success", "complete", "completed"}:
            coverage.append(clean(row))

    # Establish dependency/entry roles before the index can propose applications.
    args_by_pid = {}
    for row in table("process-args.tsv"):
        args_by_pid.setdefault(row.get("pid", ""), []).append(row)
    launch_metadata = {row.get("pid", ""): row for row in table("java-launches.tsv")}
    classpath_metadata = {}
    for row in table("java-classpath.tsv"):
        classpath_metadata.setdefault(row.get("pid", ""), []).append(row)
    processes = list(table("process-details.tsv") if (scan / "process-details.tsv").is_file()
                     else legacy_processes(scan / "processes.txt"))
    launches, commands, explicit_entries, dependency_paths = {}, {}, set(), set()
    dependency_owners = {}
    dependency_paths.update(row.get("path", "") for refs in classpath_metadata.values()
                            for row in refs if row.get("path", "").startswith("/"))
    process_products = {}
    for row in table("component-versions.tsv"):
        detected = product_hint(row.get("component", "") + " " + row.get("product", ""), "process")
        if detected[1] in {"middleware", "database"}:
            process_products[row.get("pid", "")] = detected

    def argv_for(row):
        def index(arg):
            try:
                return int(arg.get("arg_index", "0"))
            except ValueError:
                return 0
        args = sorted(args_by_pid.get(row.get("pid", ""), []), key=index)
        return ([arg.get("argument", "") for arg in args] if args else
                split_command(row.get("command", "")) or [row.get("exe", "")])

    def prepare_launch(key, argv, cwd, environment=""):
        model = java_launch(argv, cwd, environment, launch_metadata.get(key))
        refs = {path: {"path": path, "role": "dependency"} for path in model["classpath"]}
        for row in classpath_metadata.get(key, []):
            path = row.get("path", "")
            if path and not path.startswith("/") and model["working_directory"].startswith("/"):
                path = posixpath.join(model["working_directory"], path)
            if not path.startswith("/") or FORBIDDEN.search(path):
                continue
            path = posixpath.normpath(path)
            refs[path] = {**row, "path": path, "role": row.get("role") or "dependency"}
            if not model["deployment_root"]:
                model["deployment_root"] = row.get("deployment_root", "")
        model["classpath"] = sorted(refs)
        model["references"] = refs
        # 'entry' metadata alone cannot turn a CP jar into an executable owner.
        dependency_paths.update(refs)
        if model["launch_mode"] == "jar" and model["entry_point"]:
            explicit_entries.add(model["entry_point"])
        launches[key] = model
        commands[key] = redact(" ".join(shlex.quote(arg) for arg in argv))

    known_pids = {row.get("pid", "") for row in processes}
    for pid, metadata in launch_metadata.items():
        if pid not in known_pids and not pid.startswith("service:"):
            processes.append({"pid": pid, "exe": "/usr/bin/java",
                              "cwd": metadata.get("working_directory", "")})
    for row in processes:
        prepare_launch(row.get("pid", ""), argv_for(row), row.get("cwd", ""), row.get("selected_env", ""))
    services = list(table("service-details.tsv"))
    for row in services:
        prepare_launch("service:" + row.get("unit", ""), split_command(row.get("exec_start", "")),
                       row.get("working_directory", ""), row.get("environment", ""))

    for row in table("collected-artifacts.tsv"):
        if (row.get("classification") == "primary" and
                re.search(r"(?:java\s+)?-jar\b", row.get("detection_basis", ""))):
            path = row.get("source_path", "")
            if path.startswith("/") and not FORBIDDEN.search(path):
                explicit_entries.add(path)
        if row.get("component_hint", "").lower() == "java-classpath":
            dependency_paths.add(row.get("source_path", ""))

    def reference_keys(path):
        yield path
        # JVM wildcards load immediate JAR children, not nested deployments.
        if path.lower().endswith(".jar"):
            yield posixpath.dirname(path) + "/*"
        # Directory classpaths supply classes/resources, not the jars below them.
        if not path.lower().endswith((".jar", ".war", ".ear")):
            current = posixpath.dirname(path)
            while current and current != "/":
                yield current
                current = posixpath.dirname(current)

    def dependency_record(path, row):
        return (row.get("component_hint", "").lower() == "java-classpath" or
                any(key in dependency_paths for key in reference_keys(path)))

    def link_classpath(cid, model):
        paths = model["classpath"]
        summary = {"launch_mode": model["launch_mode"], "entry_point": model["entry_point"],
                   "deployment_root": model["deployment_root"],
                   "working_directory": model["working_directory"],
                   "classpath_count": len(paths), "classpath_samples": paths[:MAX_LIBRARY_SAMPLES],
                   "classpath_digest": digest([clean(model["references"][p]) for p in paths]),
                   "entry_owner_status": "archive" if model["launch_mode"] == "jar" else "unknown"}
        candidates[cid]["java_launch"] = clean(summary)
        attach(cid, "java-launches.tsv", summary)
        for path in paths:
            dependency_owners.setdefault(path, set()).add(cid)
            attach(cid, "java-classpath.tsv", model["references"][path], library=True)
            observe(cid, path)

    # Explicit deployment clues group startup/config/archive structure by root.
    clues = {}
    for row in table("deployment-clues.tsv"):
        path = row.get("path", "")
        if not business_path(path) or FORBIDDEN.search(path):
            continue
        root, style = deployment(path)
        if not root or style == "archive":
            root = posixpath.dirname(path)
            if posixpath.basename(root) in {"bin", "conf", "config", "lib", "libs"}:
                root = posixpath.dirname(root)
        clue = clues.setdefault(root, {"kinds": set(), "count": 0, "hash": 0, "samples": {}})
        clue["kinds"].add(row.get("kind", "unknown"))
        clue["count"] += 1
        clue["hash"] = (clue["hash"] + int(digest(clean(row)), 16)) % HASH_MODULUS
        clue["samples"][digest(row)] = clean(row)
        if len(clue["samples"]) > 3:
            del clue["samples"][max(clue["samples"])]
    for root, clue in sorted(clues.items()):
        if "startup-script" in clue["kinds"] or "deployment-structure" in clue["kinds"]:
            facts = {"path": root, "kinds": sorted(clue["kinds"]), "count": clue["count"],
                     "facts_digest": format(clue["hash"], "064x"),
                     "samples": [clue["samples"][k] for k in sorted(clue["samples"])]}
            artifact(root, "directory", facts, "deployment-clues.tsv", "unknown")
    del clues

    # Discover proposals without consulting mutable roots. Only deployment-sized
    # metadata is retained; evidence rows remain streamed in the attachment pass.
    proposals = {}
    installations = {}
    for name in ("file-index.tsv", "collected-artifacts.tsv"):
        for row in table(name):
            path = row.get("path", row.get("source_path", ""))
            if not path.startswith("/") or FORBIDDEN.search(path):
                continue
            if container_storage_path(path):
                ignored["container_deployments"] += 1
                continue
            noise_tag = noise_source(path)
            if noise_tag and path not in explicit_entries and not noise_exempt(row):
                ignored.setdefault("noise_" + noise_tag, 0)
                ignored["noise_" + noise_tag] += 1
                continue
            root, style = deployment(path)
            library = bool(LIBRARY_PATH.search(path))
            category = "application"
            webapp = style == "exploded-war" or bool(re.search(r"/webapps/[^/]+\.(?:war|jar)$", path, re.I))
            if path in explicit_entries:
                root, style, library = path, "archive", False
            elif not webapp and dependency_record(path, row):
                continue
            if style == "exploded-war":
                pass
            elif root and not library and (business_path(root) or row.get("category") == "application"):
                pass
            elif name == "collected-artifacts.tsv" and not library and row.get("category") in {"application", "frontend", "source"}:
                root, style, category = path, "directory", row["category"]
            else:
                if not library and product_hint(path)[0] != "unknown" and business_path(path):
                    parent = posixpath.dirname(path)
                    product, hint = product_hint(path)
                    proposal = (name, product, hint)
                    installations[parent] = min(proposal, installations.get(parent, proposal))
                continue
            proposal = (style, name, category)
            proposals[root] = min(proposal, proposals.get(root, proposal))

    # Materialize directory/exploded deployments before independent archives.
    # A pom or parent directory must never swallow a standalone jar/war.
    for archive_phase in (False, True):
        for root in sorted(proposals, key=lambda p: (p.count("/"), p)):
            style, name, category = proposals[root]
            if (style == "archive") != archive_phase or root in roots:
                continue
            artifact(root, style, {"deployment_path": root}, name, category)
    for root in sorted(installations, key=lambda p: (p.count("/"), p)):
        if nearest(root) is None:
            name, product, category = installations[root]
            cid = add("installation", root, {"installation_path": root}, name, category, product)
            observe(cid, root, True)
    del proposals, installations

    counts, pid_candidates = {}, {}
    for row in processes:
        pid = row.get("pid", "")
        command = commands[pid]
        model = launches[pid]
        exe, cwd = row.get("exe", ""), model["working_directory"]
        product, category = product_hint(exe + " " + command, "process")
        if product in {"unknown", "java"} and pid in process_products:
            product, category = process_products[pid]
        if product in {"unknown", "java"} and pid in launch_metadata:
            detected = product_hint(launch_metadata[pid].get("component", ""), "process")
            if detected[0] not in {"unknown", "java"}:
                product, category = detected
        argv = split_command(command)
        startup = []
        if model["is_java"]:
            if model["launch_mode"] == "jar" and model["entry_point"]:
                startup = [model["entry_point"]]
        else:
            for arg in argv:
                if arg.startswith("-D") or SECRET_KEY.search(arg):
                    continue
                if arg.endswith((".jar", ".war", ".py", ".sh", ".js")):
                    path = arg if arg.startswith("/") else posixpath.join(cwd, arg)
                    if path.startswith("/") and not FORBIDDEN.search(path):
                        startup.append(posixpath.normpath(path))
        custom = business_path(exe) or business_path(cwd) or business_path(model["deployment_root"]) or any(business_path(p) for p in startup)
        if (container_storage_path(exe) or container_storage_path(cwd) or
                container_storage_path(model["deployment_root"])):
            ignored["container_deployments"] += 1
            continue
        if product == "unknown" and not custom:
            ignored["os_processes"] += 1
            continue
        facts = {k: v for k, v in row.items() if k not in {"pid", "command"}}
        facts.update({"command": command, "startup_paths": sorted(set(startup))})
        identity = {"exe": exe, "cwd": cwd, "startup_paths": sorted(set(startup)), "command": command}
        if model["is_java"]:
            identity.update({"launch_mode": model["launch_mode"], "entry_point": model["entry_point"],
                             "deployment_root": model["deployment_root"]})
        cid = add("instance", identity, facts, "process-details.tsv",
                  "application" if custom and product in {"java", "unknown"} else category, product)
        counts[cid] = counts.get(cid, 0) + 1
        pid_candidates[pid] = cid
        if model["is_java"]:
            link_classpath(cid, model)
        observe(cid, exe)
        if business_path(cwd):
            observe(cid, cwd)
            candidates[cid]["observed_roots"] = [cwd]
        for path in startup:
            observe(cid, path)
            if path.endswith((".jar", ".war")):
                aid = roots.get(path) or artifact(path, "archive", facts, "process-details.tsv")
                candidates[cid]["related_candidates"].append(aid)
        root = model["deployment_root"] if model["is_java"] else cwd
        if custom and business_path(root) and not startup and product in {"java", "unknown"}:
            aid = roots.get(root) or artifact(root, "directory", {"deployment_path": root}, "process-details.tsv")
            candidates[cid]["related_candidates"].append(aid)
            if model["is_java"]:
                # Shared deployment, distinct launch identities and CP associations.
                attach(aid, "java-launches.tsv", candidates[cid]["java_launch"])
                for path in model["classpath"]:
                    dependency_owners.setdefault(path, set()).add(aid)
                    attach(aid, "java-classpath.tsv", model["references"][path], library=True)
        aid = nearest(root)
        if aid and (product in {"java", "unknown"} or candidates[aid]["category_hint"] != "application"):
            candidates[cid]["related_candidates"].append(aid)
    for cid, count in counts.items():
        candidates[cid]["facts"].append({"instance_count": count})

    # Service units are discovered before version attachment. A valid detected
    # product can identify an otherwise generic unit, but inventory placeholders
    # must not manufacture installations (or ordinary system services).
    detected_services = {}
    for row in table("component-versions.tsv"):
        pid = row.get("pid", "")
        version = row.get("version", "").strip()
        if (pid.startswith("service:") and row.get("version_status", "").upper() == "DETECTED"
                and version and version.lower() not in {"unknown", "n/a", "-"}):
            hint = product_hint(row.get("product", "") + " " + row.get("component", ""))
            if hint[0] != "unknown":
                unit = pid[len("service:"):]
                detected_services[unit] = min(hint, detected_services.get(unit, hint))
    service_candidates = {}
    for row in services:
        unit = row.get("unit", "")
        product, category = product_hint(unit + " " + row.get("exec_start", ""), "service")
        if product == "unknown" and unit in detected_services:
            product, category = detected_services[unit]
        working = row.get("working_directory", "")
        custom = business_path(working) or bool(re.search(r"/(?:opt|srv|app|data|home|usr/local)/", row.get("exec_start", ""))) or row.get("fragment_path", "").startswith("/etc/systemd/system/")
        if product == "unknown" and not custom:
            ignored["system_services"] += 1
            continue
        cid = add("service", unit, row, "service-details.tsv",
                  "application" if custom and category in {"unknown", "runtime"} else category, product)
        service_candidates[unit] = cid
        observe(cid, row.get("fragment_path", ""))
        model = launches["service:" + unit]
        if model["is_java"]:
            link_classpath(cid, model)
            if model["launch_mode"] == "jar" and model["entry_point"]:
                path = model["entry_point"]
                aid = roots.get(path) or artifact(path, "archive", row, "service-details.tsv")
                candidates[cid]["related_candidates"].append(aid)
        root = model["deployment_root"] if model["is_java"] else working
        if business_path(root):
            candidates[cid]["observed_roots"] = [root]
            if product in {"java", "unknown"} and not (model["is_java"] and model["launch_mode"] == "jar"):
                aid = roots.get(root) or artifact(root, "directory", {"deployment_path": root}, "service-details.tsv")
                candidates[cid]["related_candidates"].append(aid)
                if model["is_java"]:
                    attach(aid, "java-launches.tsv", candidates[cid]["java_launch"])
                    for path in model["classpath"]:
                        dependency_owners.setdefault(path, set()).add(aid)
                        attach(aid, "java-classpath.tsv", model["references"][path], library=True)
        for path in re.findall(r"/[^\s;{}]+", row.get("exec_start", "") + " " + row.get("environment_files", "")):
            observe(cid, path)
            aid = nearest(path)
            if aid:
                candidates[cid]["related_candidates"].append(aid)

    # Inventory version emissions are NOT installation discovery.
    package_paths = {}
    for row in table("component-versions.tsv"):
        pid = row.get("pid", "")
        if pid.startswith("service:"):
            cid = service_candidates.get(pid[len("service:"):])
            if cid:
                attach(cid, "component-versions.tsv", row)
                observe(cid, row.get("source_path", ""))
            else:
                ignored["inventory_versions"] += 1
            continue
        if pid.startswith("installed:"):
            if business_path(row.get("source_path", "")):
                parts = pid.split(":")
                if len(parts) >= 3:
                    package_paths[(parts[1], parts[2])] = row["source_path"]
            ignored["inventory_versions"] += 1
            continue
        if pid in pid_candidates:
            attach(pid_candidates[pid], "component-versions.tsv", row)
        else:
            path = row.get("source_path", "")
            product, category = product_hint(row.get("product", "") + " " + row.get("component", ""))
            if product != "unknown" or business_path(path):
                cid = add("installation", {"product": row.get("product", product), "source_path": path},
                          row, "component-versions.tsv", category, product)
                observe(cid, path)

    for row in table("installed-packages.tsv"):
        path = package_paths.get((row.get("provider", ""), row.get("name", "")))
        if path:
            row = {**row, "source_path": path}
        product, category = product_hint(row.get("name", ""), "package")
        owned = any(business_path(row.get(k, "")) for k in ("source_path", "path", "install_path", "prefix"))
        if product == "unknown" and not owned:
            ignored["os_packages"] += 1
            continue
        cid = add("package", {k: row.get(k, "") for k in ("provider", "name", "arch")},
                  row, "installed-packages.tsv", category, product)
        candidates[cid]["observed_packages"] = [row.get("name", "")]
        for key in ("source_path", "path", "install_path", "prefix"):
            observe(cid, row.get(key, ""), key in {"install_path", "prefix"})
    for row in table("containers.tsv"):
        # Deployments inside containers are out of collection scope: the container
        # inventory is retained as a host fact only (containers.tsv) and is never
        # surfaced as a migration candidate.
        ignored["container_deployments"] += 1

    # Second index pass: O(path depth), not O(files*candidates).
    for name in ("file-index.tsv", "collected-artifacts.tsv"):
        for row in table(name):
            path = row.get("path", row.get("source_path", ""))
            if FORBIDDEN.search(path):
                continue
            if container_storage_path(path):
                ignored["container_deployments"] += 1
                continue
            owners = set().union(*(dependency_owners.get(key, set()) for key in reference_keys(path)))
            if owners and path not in explicit_entries and "/webapps/" not in path:
                for owner in sorted(owners):
                    attach(owner, name, row, library=True)
                continue
            if dependency_record(path, row) and path not in explicit_entries and "/webapps/" not in path:
                cid = nearest(path)
                if cid:
                    attach(cid, name, row, library=True)
                else:
                    ignored["unrelated_files"] += 1
                continue
            cid = nearest(path)
            if cid is None:
                cid = archive_parents.get(posixpath.dirname(path))
            if cid is None and LIBRARY_PATH.search(path):
                # Sibling libraries of a standalone archive are aggregate evidence.
                parent = path[:LIBRARY_PATH.search(path).start()]
                cid = archive_parents.get(parent)
            if cid:
                attach(cid, name, row, bool(LIBRARY_PATH.search(path) and path.lower().endswith((".jar", ".war", ".ear", ".class"))))
            else:
                ignored["unrelated_files"] += 1

    run_root = Path(run_dir).resolve()
    for row in table("supplement-evidence.tsv"):
        cleaned = dict(row)
        local = row.get("evidence_path", "")
        if local:
            unresolved = run_root / local
            path = unresolved.resolve()
            symlink = unresolved.is_symlink() or any(p.is_symlink() for p in unresolved.parents if p != run_root and is_relative_to(p, run_root))
            if not is_relative_to(path, run_root) or symlink or not path.is_file():
                raise ValueError("supplement evidence escapes run directory or is missing")
            if FORBIDDEN.search(row.get("source_path", "")):
                cleaned["content"] = "[REDACTED]"
            else:
                with path.open("rb") as stream:
                    content = stream.read(65537)
                metadata = row.get("action") in {"READ_TEXT", "READ_MANIFEST", "LIST_PATH", "QUERY_PACKAGE"}
                binary = b"\x00" in content or content.startswith((b"PK\x03\x04", b"\x7fELF", b"\x1f\x8b"))
                if not metadata or binary:
                    cleaned["content"] = "[OMITTED NON-TEXT/ARTIFACT BODY]"
                else:
                    cleaned["content"] = redact(content[:65536].decode("utf-8", errors="replace"))
                cleaned["content_truncated"] = len(content) > 65536
        source = row.get("source_path", "")
        cid = nearest(source)
        attached = False
        for other, c in candidates.items():
            if other == cid or source in c["observed_paths"] or source in c["observed_packages"] or any(source.startswith(root + "/") for root in c["observed_roots"]):
                attach(other, "supplement-evidence.tsv", cleaned)
                attached = True
        if not attached and row.get("status") in {"success", "partial"}:
            add("supplement", source, cleaned, "supplement-evidence.tsv")
        if row.get("status") != "success" or row.get("truncated", "false").lower() == "true":
            coverage.append({"probe": "supplement", "scope": source, "status": row.get("status", "unknown")})

    evidence = {}
    for cid, c in candidates.items():
        stat = statistics[cid]
        summary = {"source": "directory-summary", "facts": {
            "observed_records": stat["count"], "library_records": stat["libraries"],
            "facts_digest": format(stat["hash"], "064x"), "samples_bounded": True}}
        eid = "e-" + digest([cid, summary])[:24]
        selected = {**stat["critical"], **stat["key"], **stat["lib"], **stat["classpath"], eid: {"evidence_id": eid, **summary}}
        evidence.update(selected)
        c["evidence_refs"] = sorted(selected)
        c["facts"] = sorted(c["facts"], key=encode)
        c["related_candidates"] = sorted(set(c["related_candidates"]))[:32]
        c["evidence_summary"] = summary["facts"]
        c["revision"] = digest(c)
    return sorted(evidence.values(), key=lambda e: e["evidence_id"]), sorted(candidates.values(), key=lambda c: c["candidate_id"]), sorted(coverage, key=encode), ignored


def compact(value, chars=160):
    if isinstance(value, str):
        return value if len(value) <= chars else value[:max(0, chars - 3)] + "..."
    if isinstance(value, dict):
        priority = {"deployment_path": 0, "exe": 0, "cwd": 1, "deployment_style": 1,
                    "startup_paths": 2, "command": 3, "version": 0, "product": 0}
        keys = sorted(value, key=lambda k: (priority.get(k, 4), k))[:5]
        return {k: compact(value[k], chars) for k in keys}
    if isinstance(value, list):
        return [compact(v, chars) for v in value[:2]]
    return value


def candidate_card(candidate, evidence, max_chars):
    lookup = evidence if isinstance(evidence, dict) else {e["evidence_id"]: e for e in evidence}
    card = {k: candidate[k] for k in ("candidate_id", "revision", "kind", "category_hint", "product_hint")}
    card.update({"identity": compact(candidate["identity"], 180),
                 "facts": compact(candidate["facts"][:2], 140),
                 "evidence_refs": candidate["evidence_refs"][:2], "truncated": True})
    for chars in (100, 60, 25, 8):
        if len(encode(card)) <= max_chars:
            break
        card["identity"] = compact(candidate["identity"], chars)
        card["facts"] = compact(candidate["facts"][:1], chars)
        card["evidence_refs"] = candidate["evidence_refs"][:1]
    if len(encode(card)) > max_chars:
        # Retain meaningful identity and a key fact even at the minimum budget.
        card["identity"] = compact(encode(candidate["identity"]), 30)
        card["facts"] = [compact(encode(candidate["facts"][0]), 30)] if candidate["facts"] else []
    if len(encode(card)) > max_chars:
        raise ValueError("card budget cannot accommodate candidate summary")
    for ref in candidate["evidence_refs"]:
        if ref in card["evidence_refs"]:
            continue
        trial = {**card, "evidence_refs": card["evidence_refs"] + [ref]}
        if len(encode(trial)) > max_chars:
            break
        card = trial
    for key in ("java_launch", "identity", "facts", "related_candidates", "evidence_summary"):
        if key not in candidate:
            continue
        trial = {**card, key: candidate[key]}
        if len(encode(trial)) <= max_chars:
            card = trial
    for ref in card["evidence_refs"]:
        trial = {**card, "evidence": card.get("evidence", []) + [lookup[ref]]}
        if len(encode(trial)) > max_chars:
            break
        card = trial
    return card


def candidate_evidence(run_dir, candidate_id, offset=0, limit=10, max_chars=6000):
    """Bounded retained evidence, not a gateway to raw credential-bearing files."""
    if offset < 0 or not 1 <= limit <= MAX_EVIDENCE_REFS or not 512 <= max_chars <= 24000:
        raise ValueError("offset >=0, limit 1..32 and max-chars 512..24000 required")
    with locked(run_dir) as out:
        state = read_state(out)
        candidate = next((c for c in state["candidates"] if c["candidate_id"] == candidate_id), None)
        if candidate is None:
            raise ValueError("unknown candidate_id")
        lookup = {e["evidence_id"]: e for e in state["evidence"]}
        refs = candidate["evidence_refs"]
        result = {"candidate_id": candidate_id, "revision": candidate["revision"],
                  "total": len(refs), "offset": offset, "next_offset": min(offset, len(refs)),
                  "has_more": offset < len(refs), "evidence": []}
        for ref in refs[offset:offset + limit]:
            item = lookup[ref]
            trial = {**result, "evidence": result["evidence"] + [item],
                     "next_offset": result["next_offset"] + 1}
            trial["has_more"] = trial["next_offset"] < len(refs)
            if len(encode(trial)) > max_chars:
                if result["evidence"]:
                    break
                for chars in (160, 80, 30, 8):
                    clipped = {"evidence_id": ref, "source": item["source"],
                               "facts": compact(item["facts"], chars), "truncated": True}
                    trial["evidence"] = [clipped]
                    if len(encode(trial)) <= max_chars:
                        break
                if len(encode(trial)) > max_chars:
                    trial["evidence"] = [{"evidence_id": ref, "source": item["source"],
                                          "facts": compact(encode(item["facts"]), 30), "truncated": True}]
            result = trial
        return result


def page_candidates(candidates, evidence, batch_size, max_batch_chars, max_card_chars):
    if batch_size < 1 or max_card_chars < 512 or max_batch_chars < max_card_chars + 256:
        raise ValueError("batch size >=1, card >=512 and batch chars >= card+256 required")
    lookup = {e["evidence_id"]: e for e in evidence}
    cards = [candidate_card(c, lookup, max_card_chars) for c in candidates]
    batches = []
    current = []
    def batch(items):
        return {"batch_id": "b-" + digest([(c["candidate_id"], c["revision"]) for c in items])[:24], "candidates": items}
    for card in cards:
        if current and (len(current) >= batch_size or len(encode(batch(current + [card]))) > max_batch_chars):
            batches.append(batch(current))
            current = []
        current.append(card)
    if current:
        batches.append(batch(current))
    return batches


MAX_OVERVIEW_CHARS = 24000
PREVIEW_LIMIT = 5


def summary_sample(items, limit=PREVIEW_LIMIT):
    """Bound every item, including nested dictionaries and long user strings."""
    result = []
    for item in items[:limit]:
        clipped = compact(item, 160)
        if len(encode(clipped)) > 600:
            clipped = {"preview": compact(encode(item), 300), "truncated": True}
        result.append(clipped)
    return result


def overview_page(state, section, offset=0, limit=20, max_chars=6000):
    if section not in {"gaps", "batches"}:
        raise ValueError("section must be gaps or batches")
    if offset < 0 or not 1 <= limit <= 100 or not 512 <= max_chars <= MAX_OVERVIEW_CHARS:
        raise ValueError("offset >=0, limit 1..100 and max-chars 512..24000 required")
    items = state["coverage_gaps" if section == "gaps" else "batches"]
    result = {"section": section, "total": len(items), "offset": offset,
              "next_offset": min(offset, len(items)), "has_more": offset < len(items), "items": []}
    for index in range(offset, min(offset + limit, len(items))):
        item = items[index]
        if section == "batches":
            item = {"batch_id": item["batch_id"], "count": len(item["candidates"])}
        trial = {**result, "items": result["items"] + [item],
                 "next_offset": index + 1, "has_more": index + 1 < len(items)}
        if len(encode(trial)) > max_chars:
            if result["items"]:
                break
            # Oversized rows still advance the cursor; full facts stay in state.
            for chars in (160, 80, 30):
                clipped = {"preview": compact(encode(item), chars), "truncated": True}
                trial["items"] = [clipped]
                if len(encode(trial)) <= max_chars:
                    break
            if len(encode(trial)) > max_chars:
                trial["items"] = [{"truncated": True}]
        result = trial
    return result


def overview_state(state, max_chars=MAX_OVERVIEW_CHARS):
    if not 1024 <= max_chars <= MAX_OVERVIEW_CHARS:
        raise ValueError("overview max-chars 1024..24000 required")
    result = {"schema_version": 1, "generation": state["generation"],
              "candidate_count": len(state["candidates"]), "evidence_count": len(state["evidence"]),
              "batch_count": len(state["batches"]), "coverage_gap_count": len(state["coverage_gaps"]),
              "analysis_count": len(state["analyses"]),
              "confirmation_count": len(state.get("confirmations", {})),
              "build_budget": state.get("build_budget"), "supplement_rounds": state["rounds"],
              "ignored": compact(state["ignored"]),
              "gap_acceptance": summary_sample([state.get("gap_acceptance")])[0]}
    # Each preview has its own cursor; never inline candidate batch bodies.
    remaining = max_chars - len(encode(result)) - 40
    if remaining >= 1024:
        for section in ("gaps", "batches"):
            result[section] = overview_page(state, section, limit=PREVIEW_LIMIT,
                                            max_chars=min(remaining // 2, 6000))
    else:
        result["has_more"] = {"gaps": bool(state["coverage_gaps"]), "batches": bool(state["batches"])}
    if len(encode(result)) > max_chars:
        raise ValueError("overview budget cannot accommodate summary")
    return result


def overview(run_dir, section=None, offset=0, limit=20, max_chars=MAX_OVERVIEW_CHARS):
    with locked(run_dir) as out:
        state = read_state(out)
        if section:
            return overview_page(state, section, offset, limit, max_chars)
        if offset != 0 or limit != 20:
            raise ValueError("offset/limit require --section gaps or batches")
        return overview_state(state, max_chars)


def read_export_manifest(out):
    path = out / "analysis/export-manifest.json"
    if file_signature(path) is None:
        return {}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if (isinstance(manifest, dict) and manifest.get("version") == 1 and
                isinstance(manifest.get("files"), dict)):
            return manifest
    except (ValueError, OSError):
        pass
    return {}


def derived_file_digest(path):
    """Never follow a leaf symlink or trust a non-private file for a skip."""
    if file_signature(path) is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except (FileNotFoundError, OSError):
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            return None
        result = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
        return result.hexdigest()


def export(out, state, repair=False):
    # state.json is the sole transaction commit. This disposable manifest is
    # published LAST; a crash at any earlier point leaves recoverable stale metadata.
    for directory in (out / "analysis", out / "batches"):
        if directory.is_symlink():
            raise ValueError("discovery export directory must not be a symlink")
        directory.mkdir(exist_ok=True)
    old = read_export_manifest(out)
    files = {}
    facts_key = [state["generation"], state.get("build_budget")]
    facts_current = old.get("facts") == facts_key

    def publish(name, make_text, current=False):
        path = out / name
        previous = old.get("files", {}).get(name)
        signature = file_signature(path)
        if (current and not repair and signature is not None and
                isinstance(previous, dict) and previous.get("signature") == signature):
            files[name] = previous
            return
        text = make_text()
        expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # Compare only on rebuild, explicit repair, or changed/missing metadata;
        # steady-state commits do not read or serialize giant fact exports.
        if derived_file_digest(path) != expected:
            atomic_text(path, text)
        files[name] = {"sha256": expected, "signature": file_signature(path)}

    publish("evidence.jsonl", lambda: "".join(encode(e) + "\n" for e in state["evidence"]), facts_current)
    publish("candidates.jsonl", lambda: "".join(encode(c) + "\n" for c in state["candidates"]), facts_current)
    overview_text = encode(overview_state(state)) + "\n"
    overview_digest = hashlib.sha256(overview_text.encode("utf-8")).hexdigest()
    previous_overview = old.get("files", {}).get("overview.json", {})
    publish("overview.json", lambda: overview_text,
            isinstance(previous_overview, dict) and previous_overview.get("sha256") == overview_digest)
    names = set()
    for batch in state["batches"]:
        name = batch["batch_id"] + ".json"
        if Path(name).name != name:
            raise ValueError("invalid batch export name")
        names.add(name)
        publish("batches/" + name, lambda batch=batch: encode(batch) + "\n", facts_current)
    removed = False
    for path in (out / "batches").glob("*.json"):
        if path.name not in names:
            path.unlink()
            removed = True
    if removed:
        fd = os.open(out / "batches", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    manifest = {"version": 1, "facts": facts_key, "files": files}
    if manifest != old or file_signature(out / "analysis/export-manifest.json") is None:
        atomic_json(out / "analysis/export-manifest.json", manifest)


def commit(out, state, previous=None):
    path = out / "analysis/state.json"
    text = encode(state) + "\n"
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    identity = state if isinstance(state, LoadedState) else previous
    if not (isinstance(identity, LoadedState) and
            fingerprint == identity.committed_digest and
            identity.committed_signature is not None and
            file_signature(path) == identity.committed_signature):
        atomic_text(path, text)
    if isinstance(state, LoadedState):
        state.committed_digest = fingerprint
        state.committed_signature = file_signature(path)
    export(out, state)


def build(run_dir, batch_size=None, max_batch_chars=None, max_card_chars=None):
    with locked(run_dir) as out:
        old = read_state(out) if (out / "analysis/state.json").exists() else {}
        saved = old.get("build_budget", {})
        budget = {"batch_size": batch_size if batch_size is not None else saved.get("batch_size", 20),
                  "max_batch_chars": max_batch_chars if max_batch_chars is not None else saved.get("max_batch_chars", 24000),
                  "max_card_chars": max_card_chars if max_card_chars is not None else saved.get("max_card_chars", 3000)}
        evidence, candidates, gaps, ignored = aggregate(out.parent, run_dir)
        batches = page_candidates(candidates, evidence, **budget)
        generation = digest([evidence, candidates, gaps])
        current = {c["candidate_id"]: c for c in candidates}
        analyses = {cid: {**a, "disposition": DISPOSITION_ALIASES.get(a.get("disposition"), a.get("disposition"))}
                    for cid, a in old.get("analyses", {}).items()
                    if cid in current and a.get("revision") == current[cid]["revision"]}
        confirmations = {cid: decision for cid, decision in old.get("confirmations", {}).items()
                         if cid in current and decision.get("revision") == current[cid]["revision"]}
        state = {"schema_version": 1, "generation": generation, "build_budget": budget, "evidence": evidence, "candidates": candidates, "batches": batches, "coverage_gaps": gaps, "ignored": ignored, "analyses": analyses, "confirmations": confirmations, "analysis_history": old.get("analysis_history", [])[-100:], "rounds": old.get("rounds", 0), "request_history": old.get("request_history", []), "last_request_generation": old.get("last_request_generation"), "last_request_evidence": old.get("last_request_evidence"), "outbox": old.get("outbox", {}), "gap_acceptance": old.get("gap_acceptance") if old.get("gap_fingerprint") == digest(gaps) else None, "gap_fingerprint": digest(gaps), "stale_analyses": {**old.get("stale_analyses", {}), **{cid: a for cid, a in old.get("analyses", {}).items() if cid not in analyses}}}
        commit(out, state, previous=old)
        return {"candidates": len(candidates), "batches": len(batches), "gaps": len(gaps), "generation": generation, "build_budget": budget}


def check_analysis(item, state=None, *, candidates=None):
    required = {"candidate_id", "revision", "category", "product", "version", "evidence_refs", "disposition", "reason", "requested_evidence"}
    if not isinstance(item, dict) or not required.issubset(item):
        raise ValueError("analysis requires all contract fields")
    if candidates is None:
        candidates = {c["candidate_id"]: c for c in state["candidates"]}
    cid = item["candidate_id"]
    if not isinstance(cid, str) or cid not in candidates:
        raise ValueError("unknown candidate_id")
    candidate = candidates[cid]
    if item["revision"] != candidate["revision"]:
        raise ValueError("stale revision")
    if not isinstance(item["disposition"], str):
        raise ValueError("invalid disposition")
    item = {**item, "disposition": DISPOSITION_ALIASES.get(item["disposition"], item["disposition"])}
    if (not isinstance(item["category"], str) or not isinstance(item["disposition"], str) or
            item["category"] not in CATEGORIES or item["disposition"] not in DISPOSITIONS):
        raise ValueError("invalid category or disposition")
    for field in ("product", "version", "reason"):
        if not isinstance(item[field], str) or not item[field].strip():
            raise ValueError(field + " must be nonempty (version may be unknown)")
    refs = item["evidence_refs"]
    if not isinstance(refs, list) or not refs or any(not isinstance(r, str) for r in refs) or len(refs) != len(set(refs)) or not set(refs).issubset(candidate["evidence_refs"]):
        raise ValueError("nonempty unique candidate-bound evidence_refs required, including exclusions")
    requests = item["requested_evidence"]
    if not isinstance(requests, list) or len(requests) > MAX_REQUESTS:
        raise ValueError("requested_evidence must be a bounded list")
    checked = [bound_request(r, candidate) for r in requests]
    if item["disposition"] == "needs_evidence" and not checked:
        raise ValueError("needs_evidence requires a request")
    if item["disposition"] != "needs_evidence" and checked:
        raise ValueError("requests only permitted for needs_evidence")
    return {**redact(item), "requested_evidence": checked}


def ingest(run_dir, input_path, batch_id=None, replace=False):
    payload = json.loads(Path(input_path).read_text(encoding="utf-8-sig"))
    with locked(run_dir) as out:
        state = read_state(out)
        supplied = payload.get("batch_id") if isinstance(payload, dict) else None
        if batch_id and supplied and batch_id != supplied:
            raise ValueError("conflicting batch_id")
        bid = batch_id or supplied
        if not bid:
            raise ValueError("batch_id required to prevent partial ingestion")
        batch = next((b for b in state["batches"] if b["batch_id"] == bid), None)
        if batch is None:
            raise ValueError("unknown/stale batch_id")
        if isinstance(payload, dict) and "results" in payload and "analyses" in payload and payload["results"] != payload["analyses"]:
            raise ValueError("conflicting results and analyses")
        items = payload.get("results", payload.get("analyses")) if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise ValueError("results array required")
        candidates = {c["candidate_id"]: c for c in state["candidates"]}
        checked = [check_analysis(item, candidates=candidates) for item in items]
        ids = [a["candidate_id"] for a in checked]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate candidate analysis")
        if set(ids) != {c["candidate_id"] for c in batch["candidates"]}:
            raise ValueError("batch omissions or extra candidates")
        # Replays are idempotent; --replace explicitly permits correction of any decision.
        for item in checked:
            old = state["analyses"].get(item["candidate_id"])
            if old and old != item and old["disposition"] != "needs_evidence" and not replace:
                raise ValueError("conflicting duplicate analysis; use ingest --replace for reanalysis")
        for item in checked:
            cid = item["candidate_id"]
            old = state["analyses"].get(cid)
            if old and old != item:
                state.setdefault("analysis_history", []).append({"previous": old, "replacement": item, "explicit_replace": replace})
                state.setdefault("confirmations", {}).pop(cid, None)
                state["outbox"] = {}
            state["analyses"][cid] = item
        state["analysis_history"] = state.get("analysis_history", [])[-100:]
        commit(out, state)
        return {"ingested": len(checked), "batch_id": bid}


def validate_state(state, final=False):
    """Pure validation shared by validate and render, without export side effects."""
    errors = []
    budget = state.get("build_budget")
    if not isinstance(budget, dict) or any(type(budget.get(k)) is not int or budget[k] <= 0
            for k in ("batch_size", "max_batch_chars", "max_card_chars")):
        errors.append("persisted build_budget is missing or invalid")
    elif budget["max_card_chars"] < 512 or budget["max_batch_chars"] < budget["max_card_chars"] + 256:
        errors.append("invalid persisted paging budget")
    if type(state.get("rounds")) is not int or not 0 <= state["rounds"] <= MAX_ROUNDS:
        errors.append("invalid supplement rounds")
    candidates = {c["candidate_id"]: c for c in state["candidates"]}
    if len(candidates) != len(state["candidates"]):
        errors.append("duplicate candidate_id")
    for cid, item in state["analyses"].items():
        try:
            if cid != item.get("candidate_id"):
                raise ValueError("analysis key mismatch")
            check_analysis(item, candidates=candidates)
        except (ValueError, TypeError) as exc:
            errors.append(str(exc))
    missing = [c["candidate_id"] for c in state["candidates"] if c["candidate_id"] not in state["analyses"]]
    pending = [cid for cid, a in state["analyses"].items() if a["disposition"] == "needs_evidence"]
    unconfirmed = []
    for cid, decision in state.get("confirmations", {}).items():
        if (cid not in candidates or decision.get("candidate_id") != cid or
                decision.get("revision") != candidates[cid]["revision"] or
                type(decision.get("in_scope")) is not bool):
            errors.append("invalid/stale confirmation: " + cid)
        try:
            user_reason(decision.get("reason"))
        except ValueError as exc:
            errors.append(str(exc))
    for cid, analysis in state["analyses"].items():
        if analysis["disposition"] == "needs_confirmation":
            decision = state.get("confirmations", {}).get(cid)
            if not decision or decision.get("revision") != analysis["revision"]:
                unconfirmed.append(cid)
    if final:
        if missing:
            errors.append("unanalyzed candidates: " + str(len(missing)))
        if pending:
            errors.append("unresolved supplement requests: " + str(len(pending)))
        if unconfirmed:
            errors.append("user confirmation required: " + str(len(unconfirmed)))
        if state["coverage_gaps"]:
            acceptance = state.get("gap_acceptance")
            try:
                if not isinstance(acceptance, dict):
                    raise ValueError("coverage gaps require explicit user reason via accept-gaps")
                user_reason(acceptance.get("reason"))
                if (state.get("gap_fingerprint") != digest(state["coverage_gaps"]) or
                        acceptance.get("gap_fingerprint") != state["gap_fingerprint"]):
                    raise ValueError("coverage gap acceptance is stale")
            except ValueError as exc:
                errors.append(str(exc))
    collections = {"errors": errors, "missing": missing, "pending": pending,
                   "unconfirmed": unconfirmed, "coverage_gaps": state["coverage_gaps"]}
    return {"valid": not errors,
            "counts": {**{key: len(items) for key, items in collections.items()},
                       "candidates": len(candidates), "analyses": len(state["analyses"]),
                       "confirmations": len(state.get("confirmations", {}))},
            "has_more": {key: len(items) > PREVIEW_LIMIT for key, items in collections.items()},
            "sample": {key: summary_sample(items) for key, items in collections.items()}}


def validate(run_dir, final=False):
    with locked(run_dir) as out:
        state = read_state(out, recover=False)
        result = validate_state(state, final)
        export(out, state, repair=True)
        return result


def requests(run_dir, output):
    with locked(run_dir) as out:
        state = read_state(out)
        output_path = Path(output).resolve()
        if is_relative_to(output_path, out) or output_path in {out.parent / name for name in TABLES}:
            raise ValueError("request output cannot overwrite discovery state or scan inputs")
        proposed = []
        candidates = {c["candidate_id"]: c for c in state["candidates"]}
        for item in state["analyses"].values():
            normalized = check_analysis(item, candidates=candidates)
            for request in normalized["requested_evidence"]:
                if not any(r["action"] == request["action"] and r["source_path"] == request["source_path"] for r in proposed):
                    proposed.append(request)
        outbox = state.get("outbox", {})
        if proposed and (outbox.get("generation") == state["generation"] and
                outbox.get("output") == str(Path(output).resolve()) and not Path(output).exists()):
            atomic_text(Path(output), outbox["text"])
            return {"requests": len(outbox["text"].splitlines()), "round": state["rounds"], "recovered": True}
        if not proposed:
            atomic_text(Path(output), "")
            return {"requests": 0, "round": state["rounds"]}
        if len(proposed) > MAX_REQUESTS:
            raise ValueError("too many requests in one round (maximum 20)")
        if state["rounds"] >= MAX_ROUNDS:
            raise ValueError("supplement round budget exhausted")
        evidence_progress = digest(state["evidence"])
        if (state.get("last_request_generation") == state["generation"] or
                state.get("last_request_evidence") == evidence_progress):
            raise ValueError("no evidence progress since previous supplement round")
        keys = [digest([r["action"], r["source_path"]]) for r in proposed]
        if set(keys).intersection(state["request_history"]):
            raise ValueError("repeated evidence request without a new target/action")
        text = "".join("\t".join(r[k] for k in ("action", "category", "source_path", "reason")) + "\n" for r in proposed)
        # Durable outbox: commit requests first; interrupted output can be recovered from state.
        state.update({"rounds": state["rounds"] + 1, "last_request_generation": state["generation"], "last_request_evidence": evidence_progress, "request_history": state["request_history"] + keys, "outbox": {"generation": state["generation"], "text": text, "output": str(Path(output).resolve())}})
        commit(out, state)
        atomic_text(Path(output), text)
        return {"requests": len(proposed), "round": state["rounds"]}


def accept_gaps(run_dir, reason):
    reason = user_reason(reason)
    with locked(run_dir) as out:
        state = read_state(out)
        state["gap_acceptance"] = {"reason": redact(reason.strip()), "gap_fingerprint": state["gap_fingerprint"]}
        commit(out, state)
        return {"accepted_gaps": len(state["coverage_gaps"])}


STATE_PROJECTION_KEYS = ("generation", "candidates", "analyses", "coverage_gaps",
                         "gap_acceptance", "confirmations", "build_budget")
ANALYSIS_FIELDS = ("candidate_id", "revision", "category", "product", "version",
                   "evidence_refs", "disposition", "reason", "requested_evidence")
REPORT_BEGIN = "<!-- discovery:begin -->"
REPORT_END = "<!-- discovery:end -->"
REPORT_HEADINGS = ("# 鲲鹏迁移采集与规划报告", "## 1. 采集概览", "## 2. 部署架构",
                   "## 3. 已确认迁移范围", "## 4. 应用迁移方式", "## 5. 已确认迁移路线",
                   "## 6. 已采集制品", "## 7. 目标侧待处理事项")


def markdown_cell(value):
    """Escape untrusted text, including HTML, table delimiters and line breaks."""
    text = value if isinstance(value, str) else encode(value)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"([\\\\`*_{}\[\]()#+.!|~>-])", r"\\\1", text)
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>").replace("\t", "&#9;")


def report_region(state, discovery):
    lines = [REPORT_BEGIN, "discovery-state-sha256: " + discovery["state_sha256"],
             "### 全部发现候选", "", "| " + " | ".join(ANALYSIS_FIELDS) + " |",
             "| " + " | ".join("---" for _ in ANALYSIS_FIELDS) + " |"]
    for item in discovery["candidates"]:
        lines.append("| " + " | ".join(markdown_cell(item[k]) for k in ANALYSIS_FIELDS) + " |")
    lines.extend(["", "### 排除项与依据", ""])
    for item in discovery["excluded_candidates"]:
        lines.append("- " + markdown_cell(item))
    if not discovery["excluded_candidates"]:
        lines.append("无排除项。")
    lines.extend(["", "### 扫描缺口与用户确认", "",
                  "补采轮数 rounds: " + str(state["rounds"]),
                  "输入预算 build_budget: " + markdown_cell(discovery["budget"])])
    for gap in discovery["scan_gaps"]:
        lines.append("- 扫描缺口: " + markdown_cell(gap))
    if not discovery["scan_gaps"]:
        lines.append("无扫描缺口。")
    lines.append("缺口接受 gap_acceptance: " + markdown_cell(discovery["gap_acceptance"]))
    for candidate in state["candidates"]:
        decision = discovery["user_confirmations"].get(candidate["candidate_id"])
        if decision:
            lines.append("- 用户范围确认 in_scope=" + str(decision["in_scope"]).lower() + ": " + markdown_cell(decision))
    if not discovery["user_confirmations"]:
        lines.append("无用户范围确认记录（不推定已确认）。")
    lines.extend([REPORT_END, ""])
    return "\n".join(lines)


def replace_report_region(report, region):
    begin, end = report.count(REPORT_BEGIN), report.count(REPORT_END)
    if begin != end or begin > 1:
        raise ValueError("invalid discovery report markers")
    if begin:
        start, finish = report.index(REPORT_BEGIN), report.index(REPORT_END)
        if finish < start:
            raise ValueError("reversed discovery report markers")
        # Consume only the generated markers; preserve everything outside verbatim.
        finish += len(REPORT_END)
        base = report[:start] + report[finish:]
        updated = report[:start] + region.rstrip("\n") + report[finish:]
    else:
        base = report
        updated = report + ("" if report.endswith("\n\n") else "\n\n") + region
    if any(line.startswith("discovery-state-sha256:") for line in base.splitlines()):
        raise ValueError("discovery fingerprint outside managed region")
    if any(heading not in base.lstrip("\ufeff").splitlines() for heading in REPORT_HEADINGS):
        raise ValueError("existing collection report must contain the seven base sections")
    return updated


def replace_existing_outputs(outputs):
    """Stage and fsync every output before atomic per-file replacement.

    No portable filesystem primitive atomically replaces two paths. An interrupted
    replacement is detected by the package fingerprint gate and recovered by render.
    """
    staged = []
    try:
        for path, text in outputs:
            fd, temporary = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
            staged.append((path, temporary))
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
        for path, temporary in staged:
            os.replace(temporary, path)
        for parent in {path.parent for path, _ in staged}:
            fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        for _, temporary in staged:
            if os.path.exists(temporary):
                os.unlink(temporary)


def render(run_dir):
    root = Path(run_dir).resolve()
    report_path = root / "collection-report.md"
    summary_path = root / "details/internal/architecture-summary.json"
    for path in (report_path, summary_path):
        if (not path.is_file() or path.is_symlink() or
                any(p.is_symlink() for p in path.parents if is_relative_to(p, root))):
            raise ValueError("render requires existing non-symlink report and architecture files")
    with locked(run_dir) as out:
        # Preserve render's no-side-effects preflight and staging failure contract.
        state = read_state(out, recover=False)
        validation = validate_state(state, final=True)
        if not validation["valid"]:
            raise ValueError("final discovery validation failed: " + "; ".join(str(error) for error in validation["sample"]["errors"]))
        report = report_path.read_bytes().decode("utf-8")
        summary = json.loads(summary_path.read_text(encoding="utf-8-sig"))
        if not isinstance(summary, dict) or any(not isinstance(summary.get(k), list) for k in ("components", "relations")):
            raise ValueError("existing architecture requires components and relations arrays")
        projection = {key: state.get(key) for key in STATE_PROJECTION_KEYS}
        fingerprint = digest(projection)
        analyses = [{key: state["analyses"][c["candidate_id"]][key] for key in ANALYSIS_FIELDS}
                    for c in state["candidates"]]
        discovery = {"state_ref": "scan-results/discovery/", "generation": state["generation"],
                     "candidates": analyses,
                     "excluded_candidates": [{key: a[key] for key in ("candidate_id", "revision", "reason", "evidence_refs")}
                                             for a in analyses if a["disposition"] == "excluded"],
                     "scan_gaps": state["coverage_gaps"], "user_confirmations": state.get("confirmations", {}),
                     "gap_acceptance": state.get("gap_acceptance"), "budget": state["build_budget"],
                     "state_sha256": fingerprint}
        summary["discovery"] = discovery
        updated = replace_report_region(report, report_region(state, discovery))
        # Finish all validation and serialization before touching either output.
        encoded_summary = encode(summary) + "\n"
        replace_existing_outputs([(summary_path, encoded_summary), (report_path, updated)])
        export(out, state)
        return {"rendered": len(analyses), "state_sha256": fingerprint, "generation": state["generation"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    sub.required = True
    for command in ("build", "ingest", "validate", "requests", "accept-gaps", "confirm", "evidence", "render", "overview"):
        p = sub.add_parser(command)
        p.add_argument("--run-dir", required=True)
        if command == "build":
            p.add_argument("--batch-size", type=int, help="Initial default 20; omitted on rebuild preserves budget")
            p.add_argument("--max-batch-chars", type=int, help="Initial default 24000; omitted on rebuild preserves budget")
            p.add_argument("--max-card-chars", type=int, help="Initial default 3000; omitted on rebuild preserves budget")
        elif command == "ingest":
            p.add_argument("--input", required=True)
            p.add_argument("--batch-id")
            p.add_argument("--replace", action="store_true", help="Explicitly replace prior decisions for the complete batch")
        elif command == "confirm":
            p.add_argument("--input", required=True)
        elif command == "evidence":
            p.add_argument("--candidate-id", required=True)
            p.add_argument("--offset", type=int, default=0)
            p.add_argument("--limit", type=int, default=10)
            p.add_argument("--max-chars", type=int, default=6000)
        elif command == "overview":
            p.add_argument("--section", choices=("gaps", "batches"))
            p.add_argument("--offset", type=int, default=0)
            p.add_argument("--limit", type=int, default=20)
            p.add_argument("--max-chars", type=int, default=MAX_OVERVIEW_CHARS)
        elif command == "validate":
            p.add_argument("--final", action="store_true")
        elif command == "requests":
            p.add_argument("--output", required=True)
        elif command == "accept-gaps":
            p.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            result = build(args.run_dir, args.batch_size, args.max_batch_chars, args.max_card_chars)
        elif args.command == "ingest":
            result = ingest(args.run_dir, args.input, args.batch_id, args.replace)
        elif args.command == "confirm":
            result = confirm(args.run_dir, args.input)
        elif args.command == "evidence":
            result = candidate_evidence(args.run_dir, args.candidate_id, args.offset, args.limit, args.max_chars)
        elif args.command == "overview":
            result = overview(args.run_dir, args.section, args.offset, args.limit, args.max_chars)
        elif args.command == "validate":
            result = validate(args.run_dir, args.final)
        elif args.command == "requests":
            result = requests(args.run_dir, args.output)
        elif args.command == "render":
            result = render(args.run_dir)
        else:
            result = accept_gaps(args.run_dir, args.reason)
        print(encode(result))
        return 0 if result.get("valid", True) else 1
    except (ValueError, OSError, TypeError, KeyError) as exc:
        print(encode({"error": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
