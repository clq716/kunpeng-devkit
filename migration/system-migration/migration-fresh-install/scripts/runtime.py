#!/usr/bin/env python3
"""Task paths, process runtime, state I/O and events (Python >= 3.7.9)."""
import contextlib
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

INTERRUPTION_CODES = ('COMMAND_INTERRUPTED', 'COMMAND_TIMEOUT', 'EXECUTION_INTERRUPTED')

# Shared runtime and durable evidence.
class InstallError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def read_json(path):
    try:
        with open(str(path), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise InstallError("INVALID_JSON", "Cannot read {}: {}".format(path, exc))


@contextlib.contextmanager
def atomic_text_file(path, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path, value):
    with atomic_text_file(path) as handle:
        json.dump(value, handle, ensure_ascii=True, indent=2)
        handle.write("\n")


def write_text(path, text, mode=None):
    path = Path(path)
    if mode is None:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    else:
        mode = int(str(mode), 8)
    with atomic_text_file(path, mode) as handle:
        handle.write(text)


EXECUTION_LOCK = ".execution.lock"


@contextlib.contextmanager
def exclusive_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with inside(directory / EXECUTION_LOCK, directory).open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallError("WORKSPACE_BUSY", "Another execution owns this workspace")
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def execution_lock_held(directory):
    """Check for an active executor without creating a lock file."""
    lock = inside(Path(directory) / EXECUTION_LOCK, directory)
    try:
        with lock.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


TOKEN = re.compile(r"(?<!\$)\$\{([^}]+)\}")


def resolve(value, context):
    """Resolve only explicit plan variables; never evaluate shell expressions."""
    if isinstance(value, list):
        return [resolve(item, context) for item in value]
    if isinstance(value, dict):
        return {key: resolve(item, context) for key, item in value.items()}
    if not isinstance(value, str):
        return value

    def replace(match):
        name = match.group(1)
        if name.startswith("env."):
            key = name[4:]
            if key not in os.environ:
                raise InstallError("MISSING_ENV", "Required environment variable: " + key)
            return os.environ[key]
        if name not in context:
            raise InstallError("UNKNOWN_VARIABLE", "Unknown plan variable: " + name)
        return str(context[name])

    return TOKEN.sub(replace, value).replace("$${", "${")


def variable_tokens(value):
    if isinstance(value, str):
        yield from TOKEN.findall(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from variable_tokens(item)
    elif isinstance(value, list):
        for item in value:
            yield from variable_tokens(item)


def plan_tokens(plan):
    yield from variable_tokens(plan.get('components', []))
    yield from variable_tokens(plan.get('devkit_config', {}))


def required_environment(plan):
    return {token[4:] for token in plan_tokens(plan) if token.startswith('env.')}


def secret_values(plan):
    keys = required_environment(plan)
    return [os.environ[key] for key in keys if os.environ.get(key)]


def redact(text, secrets):
    for secret in sorted(set(secrets), key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    return text


def redact_data(value, secrets):
    if isinstance(value, str):
        return redact(value, secrets) if secrets else value
    if isinstance(value, dict):
        return {key: redact_data(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_data(item, secrets) for item in value]
    return value


EVENT_FILE = None


def emit_event(event, **fields):
    record = dict(fields, event=event, time=now())
    line = json.dumps(record, ensure_ascii=True)
    print(line, file=sys.stderr, flush=True)
    if EVENT_FILE is not None:
        path = inside(EVENT_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as handle:
            handle.write(line + '\n')


def inherited_environment(component):
    """Apply the same component environment to steps, precheck and acceptance."""
    for key in ('steps', 'verify'):
        component[key] = [dict(item, env=dict(component.get('env', {}), **item.get('env', {})))
                          for item in component[key]]
    return component


def command_available(executable, cwd, env):
    search = env.get('PATH', os.environ.get('PATH', os.defpath))
    if '/' in executable:
        candidate = Path(cwd) / executable
        return candidate.is_file() and os.access(str(candidate), os.X_OK)
    search = os.pathsep.join(str(Path(cwd) / path) for path in search.split(os.pathsep))
    return shutil.which(executable, path=search) is not None


def require_commands(item, cwd, **details):
    missing = [name for name in item.get('requires_commands', [])
               if not command_available(name, cwd, item.get('env', {}))]
    if missing:
        raise InstallError('COMMAND_UNAVAILABLE', 'Required commands are unavailable', dict(details, commands=missing))


def run_command(argv, cwd, log_path, env=None, timeout=1800, secrets=None, stderr_path=None):
    """Use argv, inherit the target environment, and kill the process group on timeout."""
    if not argv or not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
        raise InstallError("INVALID_COMMAND", "argv must be a nonempty string array")
    work = task_work(cwd)
    cwd = inside(cwd, work)
    log_path = inside(log_path, work)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path = inside(stderr_path, work) if stderr_path is not None else None
    if stderr_path is not None:
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
    child_env = os.environ.copy()
    child_env.update(runtime_environment(cwd, env))
    start = time.monotonic()
    try:
        # Drain continuously so the on-disk log is readable while a long command runs.
        # Redact complete lines before they reach the log, including values split across writes.
        with contextlib.ExitStack() as stack:
            log = stack.enter_context(log_path.open('w', encoding='utf-8'))
            error_log = stack.enter_context(stderr_path.open('w', encoding='utf-8')) if stderr_path else None
            process = subprocess.Popen(argv, cwd=str(cwd), env=child_env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE if error_log else subprocess.STDOUT,
                                       start_new_session=True)

            def drain(stream, destination):
                for raw in iter(stream.readline, b''):
                    destination.write(redact(raw.decode('utf-8', errors='replace'), secrets or []))
                    destination.flush()

            streams = [(process.stdout, log)]
            if error_log:
                streams.append((process.stderr, error_log))
            readers = [threading.Thread(target=drain, args=pair, daemon=True) for pair in streams]
            for reader in readers:
                reader.start()
            heartbeat = start
            try:
                while process.poll() is None:
                    elapsed = time.monotonic() - start
                    if elapsed >= timeout:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    if time.monotonic() - heartbeat >= 30:
                        emit_event('COMMAND_RUNNING', elapsed_seconds=round(elapsed), log=str(log_path))
                        heartbeat = time.monotonic()
                    try:
                        process.wait(timeout=min(0.5, max(0.01, timeout - elapsed)))
                    except subprocess.TimeoutExpired:
                        pass
                code = process.returncode
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                interrupted = isinstance(exc, KeyboardInterrupt)
                raise InstallError('COMMAND_INTERRUPTED' if interrupted else 'COMMAND_TIMEOUT',
                                   'Command interrupted' if interrupted else 'Command exceeded its time limit',
                                   {'log': str(log_path)})
            finally:
                for reader, (stream, _) in zip(readers, streams):
                    reader.join(timeout=5)
                    stream.close()
        result = {'exit_code': code, 'log': str(log_path), 'duration_seconds': round(time.monotonic() - start, 3)}
        if stderr_path is not None:
            result['stderr_log'] = str(stderr_path)
        if code in (-signal.SIGINT, -signal.SIGTERM, -signal.SIGKILL, -signal.SIGHUP):
            raise InstallError('COMMAND_INTERRUPTED', 'Command terminated by a signal', result)
        return result
    except OSError as exc:
        raise InstallError("COMMAND_UNAVAILABLE", str(exc))


def absolute(path):
    return str(Path(path).expanduser().resolve())


def output(value):
    # Surrogate-escaped filenames (e.g. GBK bytes on UTF-8 Linux) remain representable.
    print(json.dumps(value, ensure_ascii=True, indent=2), flush=True)


# Installed resources and fixed task workspace.
SKILL_ROOT = Path(__file__).resolve().parents[1]
WORK_ROOT = Path('/opt/kunpeng-migration/system_migration/fresh_install')
TASK_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')
GROUPS = {'java': 'applications', 'frontend': 'frontend',
          'middleware': 'middleware', 'database': 'database'}


def inside(path, root=None):
    path = Path(path).expanduser()
    root = Path(root or WORK_ROOT)
    if not path.is_absolute():
        raise InstallError('WORKSPACE_ESCAPE', 'An absolute managed path is required: ' + str(path))
    resolved, boundary = path.resolve(), root.resolve()
    if resolved != boundary and boundary not in resolved.parents:
        raise InstallError('WORKSPACE_ESCAPE', 'Managed path is outside {}: {}'.format(root, path))
    # Also reject a root (or root ancestor) redirected through a symlink.
    if root.absolute() != boundary:
        raise InstallError('WORKSPACE_ESCAPE', 'Workspace root must not be redirected by symlinks')
    return resolved


def task_layout(task_id):
    if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
        raise InstallError('TASK_ID_INVALID', 'Use a concrete task identifier')
    task_root = inside(WORK_ROOT / task_id)
    if task_root != WORK_ROOT / task_id:
        raise InstallError('WORKSPACE_ESCAPE', 'Task directories must not be redirected by symlinks')
    directories = {name: inside(task_root / name, task_root) for name in ('inputs', 'plans', 'work', 'runs')}
    if any(path != task_root / name for name, path in directories.items()):
        raise InstallError('WORKSPACE_ESCAPE', 'Task subdirectories must use their declared paths')
    work = directories['work']
    return {'root': str(WORK_ROOT), 'task_root': str(task_root), 'task_id': task_id,
            **{name: str(path) for name, path in directories.items()},
            'plan': str(directories['plans'] / 'fresh-install-plan.json'),
            'state': str(work / 'state' / 'execution-state.json'),
            'result': str(work / 'reports' / 'result.json')}


def task_directory(path):
    """Find the task boundary of an already-managed path."""
    path = inside(path)
    parts = path.relative_to(WORK_ROOT).parts
    if not parts or not TASK_ID.fullmatch(parts[0]):
        raise InstallError('TASK_PATH_REQUIRED', 'Use a path within a concrete task directory')
    return inside(WORK_ROOT / parts[0])


def task_work(path):
    return Path(task_layout(task_directory(path).name)['work'])


def initialize(task_id):
    layout = task_layout(task_id)
    for key in ('inputs', 'plans', 'work', 'runs'):
        Path(layout[key]).mkdir(parents=True, exist_ok=True)
    for name in ('control', 'precheck', 'packages', 'database', 'middleware',
                 'applications', 'frontend', 'state', 'reports', 'logs'):
        inside(Path(layout['work']) / name, layout['work']).mkdir(parents=True, exist_ok=True)
    write_json(Path(layout['work']) / 'control' / 'task.json', layout)
    return layout


def component_directory(plan, component):
    work = Path(plan['target']['workspace'])
    return inside(work / GROUPS[component['kind']] / component['id'], work)


def system_path(path, declarations):
    return any(path == Path(item['path']) for item in declarations)


def managed_path(path, boundary, plan, component_id, allow_system=False, deployment=False):
    path = Path(path).expanduser()
    if path == boundary or boundary in path.parents:
        return inside(path, boundary)
    if path.is_absolute():
        if allow_system and system_path(path, plan.get('system_changes', [])):
            return path.resolve()
        if deployment:
            for item in plan.get('external_install_roots', []):
                root = Path(item['path'])
                if item['component_id'] == component_id and (path == root or root in path.parents):
                    return inside(path, root)
    allowed = '{} and the declared deployment locations'.format(boundary) if allow_system or deployment else str(boundary)
    raise InstallError('WORKSPACE_ESCAPE', 'Path is outside {}: {}'.format(allowed, path))


def validate_paths(plan, component):
    """Validate resolved structured fields at precheck AND immediately before execution."""
    layout = task_layout(plan['plan_id'])
    boundary, work = Path(layout['task_root']), Path(layout['work'])
    inside(component.get('cwd', work), work)
    for step in component['steps'] + component['verify']:
        kind = step['type']
        deployed = step.get('purpose') in ('deployment', 'vendor-binaries')
        publishes = deployed and kind in ('command', 'copy', 'write', 'patch', 'package_install')
        for field in ('provides_files', 'provides_dirs'):
            for produced in step.get(field, []):
                try:
                    managed_path(produced, work, plan, component['id'], allow_system=publishes, deployment=publishes)
                except InstallError as exc:
                    exc.details.update(component_id=component['id'], step_id=step['id'], field=field)
                    raise
        for required in step.get('required_dirs', []):
            if not Path(required).is_absolute():
                raise InstallError('INVALID_PLAN', 'required_dirs needs absolute directory paths',
                                   {'component_id': component['id'], 'step_id': step['id'], 'path': required})
        for binding in step.get('port_bindings', []):
            inside(binding['pid_file'], work)
        if 'cwd' in step:
            inside(step['cwd'], work)
        for name in ('source', 'package', 'local_archive', 'local_directory', 'manual_file', 'ca_bundle'):
            if step.get(name):
                staged_source = name == 'source' and kind in ('java_build', 'java_repack', 'frontend_build')
                inside(step[name], work if staged_source else boundary)
        for name in ('destination', 'path', 'output'):
            if name in step:
                permitted = kind in ('copy', 'write', 'patch', 'file')
                try:
                    managed_path(step[name], boundary if kind == 'file' else work, plan, component['id'],
                                 allow_system=permitted, deployment=permitted and deployed)
                except InstallError as exc:
                    exc.details.update(component_id=component['id'], step_id=step['id'], field=name)
                    raise
        if step.get('devkit'):
            inside(step['devkit'], boundary)
        if 'artifact' in step and 'source' in step:
            inside(Path(step['source']) / step['artifact'], step['source'])
        if kind == 'java_repack':
            if 'source' in step:
                source = Path(step['source'])
                for folder, key in (('src', 'sources'), ('resources', 'resources')):
                    for name in step.get(key, []):
                        inside(source / folder / name, source)
            for dependency in step.get('classpath', []) + [item['source'] for item in step.get('libraries', [])]:
                inside(dependency, boundary)


OUTPUT_FIELDS = ('provides_files', 'provides_dirs')


def require_paths(item, output=False, **details):
    fields = OUTPUT_FIELDS if output else ('required_files', 'required_dirs')
    for field, predicate, kind in zip(fields, (Path.is_file, Path.is_dir), ('files', 'directories')):
        missing = [path for path in item.get(field, []) if not predicate(Path(path))]
        if missing:
            code = 'STEP_OUTPUT_MISSING' if output else ('REQUIRED_FILE_MISSING' if kind == 'files' else 'REQUIRED_DIR_MISSING')
            raise InstallError(code, 'Expected {} are missing'.format(kind), dict(details, field=field, paths=missing))


def process_identity(pid_file):
    """Read the identity of the listening process that the task's start step recorded."""
    try:
        path = Path(pid_file)
        if not path.is_file():
            return None
        pid = int(path.read_text(encoding='ascii').strip())
        if pid <= 1:
            return None
        stat = Path('/proc/{}/stat'.format(pid)).read_text()
        started = stat.rsplit(') ', 1)[1].split()[19]
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        return {'pid': pid, 'started': started, 'boot': boot}
    except (OSError, IndexError, ValueError):
        return None


def owns_listen_port(port, pid_file, identity):
    if not identity or process_identity(pid_file) != identity:
        return False
    try:
        sockets = set()
        for fd in Path('/proc/{}/fd'.format(identity['pid'])).iterdir():
            try:
                sockets.add(os.readlink(fd))
            except FileNotFoundError:
                continue
        listeners = set()
        for table in (Path('/proc/net/tcp'), Path('/proc/net/tcp6')):
            if not table.is_file():
                continue
            for line in table.read_text().splitlines()[1:]:
                fields = line.split()
                if fields[3] == '0A' and int(fields[1].rsplit(':', 1)[1], 16) == port:
                    listeners.add('socket:[{}]'.format(fields[9]))
        return bool(listeners) and listeners <= sockets and process_identity(pid_file) == identity
    except (OSError, IndexError, ValueError):
        pass
    return False


def runtime_environment(cwd, env=None):
    work = task_work(cwd)
    cwd = inside(cwd, work)
    control = inside(cwd / '.runtime', work)
    values = {'HOME': str(control / 'home'), 'TMPDIR': str(control / 'tmp'),
              'TMP': str(control / 'tmp'), 'TEMP': str(control / 'tmp'),
              'XDG_CACHE_HOME': str(control / 'cache'), 'npm_config_cache': str(control / 'npm'),
              'GRADLE_USER_HOME': str(control / 'gradle')}
    for key, value in values.items():
        if env and key in env:
            value = str(inside(env[key], work))
        inside(value, work).mkdir(parents=True, exist_ok=True)
        values[key] = value
    return dict(env or {}, **values)
