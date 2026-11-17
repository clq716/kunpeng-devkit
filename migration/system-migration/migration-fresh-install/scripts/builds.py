#!/usr/bin/env python3
"""Application build, decompilation and repackaging in the task workspace."""
import copy
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import uuid
import zipfile

from runtime import InstallError, inside, read_json, require_commands, run_command, task_directory, write_json
from packages import INSTALL_BUILD_SCRIPT, acquire_tool_package, bounded_operation, tool_config


def configuration(source):
    source = Path(source)
    if not (source / 'package.json').is_file():
        raise InstallError('FRONTEND_DESCRIPTOR_MISSING', 'Frontend source needs its actual package.json')
    package = read_json(source / 'package.json')
    declared = package.get('packageManager', '')
    match = re.fullmatch(r'(npm|pnpm|yarn)@(\d+\.\d+\.\d+)(?:\+[^\s]+)?', declared) if declared else None
    if declared and not match:
        raise InstallError('PACKAGE_MANAGER_UNSUPPORTED', 'Use the concrete npm/pnpm/yarn version declared by the project')
    locks = {'npm': [name for name in ('npm-shrinkwrap.json', 'package-lock.json') if (source / name).is_file()],
             'pnpm': ['pnpm-lock.yaml'] if (source / 'pnpm-lock.yaml').is_file() else [],
             'yarn': ['yarn.lock'] if (source / 'yarn.lock').is_file() else []}
    managers = [name for name, files in locks.items() if files]
    manager = match.group(1) if match else (managers[0] if len(managers) == 1 else 'npm')
    if len(managers) > 1 or (managers and manager not in managers):
        raise InstallError('PACKAGE_MANAGER_CONFLICT', 'Resolve conflicting packageManager/lockfiles; do not remove a lock to get a build through')
    lock = locks[manager][0] if locks[manager] else None
    return {'manager': manager, 'version': match.group(2) if match else None, 'lockfile': lock,
            'scripts': package.get('scripts', {}), 'engines': package.get('engines', {}),
            'manifest': package}


def dependency_snapshot(source, settings):
    # Configuration identity, not a package integrity/security scan or a checksum.
    fields = ('dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies',
              'overrides', 'resolutions', 'pnpm', 'packageManager', 'engines', 'workspaces')
    return {'source': str(source), 'manager': settings['manager'], 'version': settings['version'],
            'manifest': {key: settings['manifest'][key] for key in fields if key in settings['manifest']},
            'lockfile': settings['lockfile'],
            'lock_configuration': (source / settings['lockfile']).read_text(encoding='utf-8') if settings['lockfile'] else None}


def build_frontend(step, work, component_id, log, log_root, secrets):
    source = inside(step['source'], work)
    settings = configuration(source)
    args = step.get('args', [])
    declared = settings['scripts'].get('build', '')
    bypass = args[:1] == ['run'] and len(args) > 1 and args[1] != 'build'
    if (bypass and not step.get('build_override_approval')
            and any(marker in declared for marker in ('type-check', 'typecheck', 'vue-tsc', 'tsc '))):
        raise InstallError('BUILD_CONTRACT_CHANGED', 'Do not bypass the declared build/type checks without an explicit user decision')
    manager = settings['manager']
    if step.get('package_manager', manager) != manager:
        raise InstallError('PACKAGE_MANAGER_CONFLICT', 'The planned manager must agree with the actual project/lockfile')
    env = dict(step.get('env', {}), COREPACK_ENABLE_NETWORK='0', COREPACK_ENABLE_DOWNLOAD_PROMPT='0')
    version_log = Path(log).with_name(Path(log).stem + '-manager.log')
    version_result = run_command([manager, '--version'], source, version_log, env=env, timeout=20, secrets=secrets,
                                 stderr_path=version_log.with_name(version_log.stem + '-stderr.log'))
    observed = version_log.read_text(encoding='utf-8').strip()
    if version_result['exit_code'] or (settings['version'] and observed != settings['version']):
        raise InstallError('PACKAGE_MANAGER_VERSION', 'Provide the project-declared package manager/version through a reviewed bounded install',
                           dict(version_result, manager=manager, expected=settings['version'], observed=observed))
    env.update(FRESH_INSTALL_PACKAGE_MANAGER=manager, FRESH_INSTALL_YARN_MAJOR=observed.split('.')[0])
    argv = ['bash', str(INSTALL_BUILD_SCRIPT), 'frontend', str(source)]
    cache_path = inside(Path(work) / 'state' / 'frontend-dependencies.json', work)
    cache = read_json(cache_path) if cache_path.exists() else {}
    current = dependency_snapshot(source, settings)
    reused = cache.get(component_id) == current and (source / 'node_modules').is_dir()
    if not reused:
        def install(attempt):
            install_log = Path(log_root) / ('frontend-' + component_id + '-dependencies-{}.log'.format(attempt))
            evidence = run_command(argv, source, install_log, env=dict(env, FRESH_INSTALL_FRONTEND_PHASE='install'),
                                   timeout=step.get('timeout', 1800), secrets=secrets)
            if evidence['exit_code']:
                raise InstallError('DEPENDENCIES_FAILED', 'Frontend dependencies failed; diagnose before resuming', evidence)
            return evidence
        bounded_operation(work, 'frontend-deps-' + component_id, 3, install, log_root, secrets,
                          retry_failure=False, exhausted_code='BUILD_RETRY_EXHAUSTED')
        cache[component_id] = dependency_snapshot(source, configuration(source))
        write_json(cache_path, cache)
    result = run_command(argv + args, source, log,
                         env=dict(env, FRESH_INSTALL_FRONTEND_PHASE='build'),
                         timeout=step.get('timeout', 1800), secrets=secrets)
    if result['exit_code']:
        raise InstallError('BUILD_FAILED', 'Frontend build/type checks failed; repair source without reinstalling unchanged dependencies', result)
    result.update(package_manager=manager, package_manager_version=observed,
                  package_manager_probe=version_result, dependency_install_reused=reused)
    return result


def java_build_tools(step):
    return ('mvn', 'mvnw') if step['tool'] == 'maven' else ('gradle', 'gradlew')


def build_artifact(step, work, component_id, log, log_root, secrets):
    """Build once after a real repair; publication/backup belongs to execution."""
    source = inside(step['source'], work)
    if not source.is_dir():
        raise InstallError('SOURCE_MISSING', 'Build source directory does not exist: ' + str(source))
    if step['type'] == 'frontend_build':
        return build_frontend(step, work, component_id, log, log_root, secrets)
    manager, wrapper = java_build_tools(step)
    env = step.get('env', {})
    java = str(Path(env['JAVA_HOME']) / 'bin' / 'java') if env.get('JAVA_HOME') else 'java'
    commands = ['bash', java]
    if not (source / wrapper).is_file():
        commands.append(manager)
    require_commands({'env': env, 'requires_commands': commands}, source, step=step['id'])
    argv = ['bash', str(INSTALL_BUILD_SCRIPT), 'java', step['tool'], str(source)] + step.get('args', [])

    def build_once(_attempt):
        result = run_command(argv, source, log, env=step.get('env'), timeout=step.get('timeout', 1800), secrets=secrets)
        if result['exit_code']:
            raise InstallError('BUILD_FAILED', 'Build failed: ' + component_id + '/' + step['id'], result)
        return result
    return bounded_operation(work, 'build-' + component_id + '-' + step['id'], 3, build_once,
                             log_root, secrets, retry_failure=False)


# Java archive preparation and repackaging.
JAVA_ARCHIVES = ('.jar', '.war')
RESOURCE_SUFFIXES = {'.sql', '.xml', '.properties', '.yml', '.yaml', '.json', '.conf', '.cfg', '.ini'}
PREPARATION_RECORD = 'preparation.json'


def member_path(name):
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or '..' in path.parts or path.as_posix() != name
            or '\\' in name or any(ord(char) < 32 for char in name)):
        raise InstallError('JAVA_ARCHIVE_PATH_INVALID', 'Use a normalized relative archive entry: ' + name)
    return path


def open_archive(package):
    try:
        return zipfile.ZipFile(str(package))
    except (OSError, zipfile.BadZipFile) as exc:
        raise InstallError('JAVA_ARCHIVE_INVALID', 'Cannot open Java archive: ' + str(package)) from exc


def archive_entries(archive, package):
    entries, seen = {}, set()
    for info in archive.infolist():
        name = info.filename.rstrip('/') if info.is_dir() else info.filename
        member_path(name)
        if name in seen or info.filename != info.orig_filename or stat.S_ISLNK(info.external_attr >> 16):
            raise InstallError('JAVA_ARCHIVE_PATH_INVALID', 'Duplicate or unsupported archive entry: ' + name)
        seen.add(name)
        if not info.is_dir():
            entries[name] = info
    if any(name.startswith('META-INF/versions/') for name in entries):
        raise InstallError('JAVA_ARCHIVE_UNSUPPORTED', 'Use the original build to adapt a multi-release archive')
    for name in entries:
        upper = name.upper()
        signature = upper[len('META-INF/'):]
        if (upper.startswith('META-INF/') and '/' not in signature
                and (signature.startswith('SIG-') or signature.endswith(('.SF', '.RSA', '.DSA', '.EC')))):
            raise InstallError('JAVA_ARCHIVE_UNSUPPORTED', 'Use the authorized build and signing process for a signed archive')
    if package.suffix.lower() == '.war':
        classes, libraries = 'WEB-INF/classes/', ('WEB-INF/lib/', 'WEB-INF/lib-provided/')
    elif any(name.startswith('BOOT-INF/classes/') for name in entries):
        classes, libraries = 'BOOT-INF/classes/', ('BOOT-INF/lib/',)
    else:
        classes, libraries = '', ()
    return entries, classes, [name for name in entries if name.startswith(libraries) and name.endswith('.jar')]


def archive_snapshot(package):
    metadata = package.stat()
    return {'package': str(package), 'size': metadata.st_size, 'mtime_ns': metadata.st_mtime_ns}


def extract_member(archive, entry, root, relative):
    target = inside(root / member_path(relative), root)
    target.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(entry) as source, target.open('wb') as destination:
        shutil.copyfileobj(source, destination)


def decompile_archive(package, output, work, component_id, vineflower=None, java='java',
                      classpath=(), only=(), timeout=1800):
    """Create a task-local editable source tree without launching the application."""
    boundary = task_directory(work)
    package = inside(package, boundary)
    output = inside(output, work)
    if not package.is_file() or package.suffix.lower() not in JAVA_ARCHIVES:
        raise InstallError('JAVA_ARCHIVE_INVALID', 'Select an imported JAR or WAR')
    if output == Path(work) or output == package or output in package.parents:
        raise InstallError('JAVA_ARCHIVE_PATH_INVALID', 'Use a separate preparation directory under task work')
    external = [inside(value, boundary) for value in classpath]
    if any(not item.is_file() or item.suffix.lower() != '.jar' for item in external):
        raise InstallError('JAVA_DEPENDENCY_MISSING', 'Supply the actual external dependency JARs in this task')
    for prefix in only:
        member_path(prefix.rstrip('/'))
    if timeout <= 0:
        raise InstallError('JAVA_DECOMPILE_TIMEOUT_INVALID', 'Specify a positive decompilation timeout')
    snapshot = archive_snapshot(package)
    request = dict(snapshot, component_id=component_id, classpath=[str(p) for p in external], java=java,
                   only=list(only), vineflower_input=str(inside(vineflower, boundary)) if vineflower else None)
    record = output / PREPARATION_RECORD
    if output.exists():
        if record.is_file() and (output / 'src').is_dir():
            saved = read_json(inside(record, output))
            if saved.get('status') == 'JAVA_SOURCES_READY' and saved.get('request') == request:
                return saved
        raise InstallError('JAVA_PREPARATION_EXISTS', 'Use a new preparation directory for a different archive or decompilation request')
    if not shutil.which(java):
        raise InstallError('COMMAND_UNAVAILABLE', 'Provide the Java 17+ launcher with --java')
    output.parent.mkdir(parents=True, exist_ok=True)
    log = inside(Path(work) / 'logs' / ('vineflower-' + uuid.uuid4().hex[:12] + '.log'), work)
    with open_archive(package) as archive:
        entries, classes, libraries = archive_entries(archive, package)
        app_classes = [name for name in entries if name.startswith(classes) and name.endswith('.class')]
        if not app_classes:
            raise InstallError('JAVA_ARCHIVE_UNSUPPORTED', 'Select an archive containing the application classes')
        if vineflower:
            tool = Path(request['vineflower_input'])
            version = None
            tool_source = 'USER_SUPPLIED'
        else:
            settings = tool_config('vineflower')
            version = settings['version']
            filename = '{}-{}.jar'.format(settings['toolname'], version)
            tool = inside(Path(work) / 'packages' / filename, work)
            tool_source = 'TASK_CACHE'
            if not tool.is_file() or not zipfile.is_zipfile(str(tool)):
                acquired = acquire_tool_package({'artifact_id': 'vineflower', 'destination': str(tool),
                                                 'urls': settings['download_urls']}, work, log.parent)
                tool_source = acquired.get('source', 'CONFIGURED_DOWNLOAD')
        if not tool.is_file() or not zipfile.is_zipfile(str(tool)):
            raise InstallError('VINEFLOWER_INVALID', 'Provide a usable Vineflower release JAR')
        with tempfile.TemporaryDirectory(prefix='.java-prepare-', dir=str(output.parent)) as temporary:
            staging = Path(temporary) / 'prepared'
            for name in ('classes', 'src', 'resources', 'lib'):
                (staging / name).mkdir(parents=True)
            for name in app_classes:
                extract_member(archive, entries[name], staging / 'classes', name[len(classes):])
            for name in libraries:
                extract_member(archive, entries[name], staging / 'lib', name)
            for name in entries:
                if PurePosixPath(name).suffix.lower() in RESOURCE_SUFFIXES:
                    extract_member(archive, entries[name], staging / 'resources', name)
            argv = [java, '-jar', str(tool), '--folder']
            argv.extend('-e=' + str(item) for item in [staging / 'lib' / name for name in libraries] + external)
            argv.extend('--only=' + prefix for prefix in only)
            argv.extend([str(staging / 'classes'), str(staging / 'src')])
            result = run_command(argv, work, log, timeout=timeout)
            source_count = sum(path.is_file() for path in (staging / 'src').rglob('*.java'))
            if result['exit_code'] or not source_count:
                raise InstallError('JAVA_DECOMPILE_FAILED', 'Vineflower needs Java 17+ and usable application class files; inspect its log', result)
            if archive_snapshot(package) != snapshot:
                raise InstallError('JAVA_PREPARATION_STALE', 'The original archive changed during decompilation')
            evidence = {'status': 'JAVA_SOURCES_READY', 'request': request, 'class_prefix': classes,
                        'source_dir': str(output / 'src'), 'resources_dir': str(output / 'resources'),
                        'prepared_dir': str(output), 'source_files': source_count, 'nested_libraries': libraries,
                        'vineflower': str(tool), 'configured_version': version, 'tool_source': tool_source,
                        'log': str(log)}
            write_json(staging / PREPARATION_RECORD, evidence)
            staging.rename(output)
    return evidence


def compiler(step):
    home = step.get('env', {}).get('JAVA_HOME')
    return str(Path(home) / 'bin' / 'javac') if home else 'javac'


def repack_inputs(step):
    source = Path(step['source'])
    return ([step['package'], str(source / PREPARATION_RECORD)] + step.get('classpath', [])
            + [item['source'] for item in step.get('libraries', [])]
            + [str(source / 'src' / name) for name in step.get('sources', [])]
            + [str(source / 'resources' / name) for name in step.get('resources', [])])


def class_release(header):
    if len(header) != 8 or header[:4] != b'\xca\xfe\xba\xbe' or header[4:6] != b'\x00\x00':
        raise InstallError('JAVA_CLASS_VERSION_UNSUPPORTED', 'Recompilation needs an ordinary Java class file without preview bytecode')
    return int.from_bytes(header[6:8], 'big') - 44


def compile_classes(step, archive, entries, prefix, source, dependencies, temporary, cwd, log, secrets):
    selected = [member_path(name) for name in step['sources']]
    original = {}
    for item in selected:
        top = prefix + item.with_suffix('').as_posix()
        name = top + '.class'
        if name not in entries:
            raise InstallError('JAVA_SOURCE_MISMATCH', 'No original class for edited source: ' + str(item))
        original.update((entry[len(prefix):], entries[entry]) for entry in entries
                        if entry == name or (entry.startswith(top + '$') and entry.endswith('.class')))
    releases = set()
    for entry in original.values():
        with archive.open(entry) as class_file:
            releases.add(class_release(class_file.read(8)))
    if len(releases) != 1:
        raise InstallError('JAVA_CLASS_VERSION_UNSUPPORTED', 'Group edited classes by their original Java release')
    release = releases.pop()
    compiled = temporary / 'compiled'
    compiled.mkdir()
    class_root = inside(source / 'classes', source)
    if not class_root.is_dir():
        raise InstallError('JAVA_PREPARATION_STALE', 'Restore the original classes from the preparation directory')
    source_files = [inside(source / 'src' / item, source) for item in selected]
    argv = [compiler(step), '--release', str(release), '-encoding', 'UTF-8', '-proc:none', '-implicit:none',
            '-parameters', '-g', '-classpath', os.pathsep.join(str(path) for path in [class_root] + dependencies),
            '-d', str(compiled)] + [str(path) for path in source_files]
    result = run_command(argv, cwd, log, env=step.get('env'), timeout=step.get('timeout', 1800), secrets=secrets)
    if result['exit_code']:
        raise InstallError('JAVA_RECOMPILE_FAILED', 'Repair the decompiled source or supply its dependencies and a compatible JDK', result)
    generated = {path.relative_to(compiled).as_posix(): path for path in compiled.rglob('*.class')}
    if generated.keys() != original.keys():
        raise InstallError('JAVA_CLASS_LAYOUT_CHANGED', 'Recompilation must reproduce the original names of edited classes and their nested classes',
                           {'missing': sorted(original.keys() - generated.keys()), 'unexpected': sorted(generated.keys() - original.keys()),
                            'log': str(log)})
    return {prefix + name: path for name, path in generated.items()}, release


def write_archive(archive, package, output, overlays):
    # Preserve a launch-script prefix and each existing entry's compression and metadata.
    with package.open('rb') as original, output.open('wb') as target:
        remaining = min(info.header_offset for info in archive.infolist())
        while remaining:
            block = original.read(min(remaining, 65536))
            if not block:
                raise InstallError('JAVA_ARCHIVE_INVALID', 'Incomplete launcher prefix')
            target.write(block)
            remaining -= len(block)
        with zipfile.ZipFile(target, 'w') as rebuilt:
            rebuilt.comment = archive.comment
            for info in archive.infolist():
                entry = copy.copy(info)
                changed = overlays.get(info.filename)
                if changed:
                    entry.file_size = changed.stat().st_size
                source = changed.open('rb') if changed else archive.open(info)
                with source, rebuilt.open(entry, 'w') as destination:
                    shutil.copyfileobj(source, destination)
    output.chmod(package.stat().st_mode & 0o777)


def repackage_archive(step, work, component_id, cwd, log, secrets):
    boundary = task_directory(work)
    cwd = inside(cwd, work)
    package = inside(step['package'], boundary)
    source = inside(step['source'], work)
    output = inside(step['output'], work)
    if output == package or source == output or source in output.parents or output.suffix.lower() != package.suffix.lower():
        raise InstallError('JAVA_ARCHIVE_PATH_INVALID', 'Write a separate artifact of the same format outside the preparation directory')
    for value in repack_inputs(step):
        if not inside(value, boundary).is_file():
            raise InstallError('JAVA_REPACK_INPUT_MISSING', 'Required repack input is missing: ' + value)
    receipt = read_json(inside(source / PREPARATION_RECORD, source))
    snapshot = dict(archive_snapshot(package), component_id=component_id)
    if receipt.get('status') != 'JAVA_SOURCES_READY' or any(
            receipt.get('request', {}).get(key) != value for key, value in snapshot.items()):
        raise InstallError('JAVA_PREPARATION_STALE', 'Prepare this exact original archive for this component first')
    output.parent.mkdir(parents=True, exist_ok=True)
    with open_archive(package) as archive, tempfile.TemporaryDirectory(prefix='.java-repack-', dir=str(output.parent)) as temporary:
        entries, prefix, libraries = archive_entries(archive, package)
        replacements = {item['entry']: inside(item['source'], boundary) for item in step.get('libraries', [])}
        if replacements.keys() - set(libraries):
            raise InstallError('JAVA_LIBRARY_ENTRY_INVALID', 'Declare existing nested library entries to replace')
        external = [inside(path, boundary) for path in step.get('classpath', [])]
        for item in external + list(replacements.values()):
            if item.suffix.lower() != '.jar' or not zipfile.is_zipfile(str(item)):
                raise InstallError('JAVA_DEPENDENCY_MISSING', 'A declared dependency is not a usable JAR: ' + str(item))
        if output in external or output in replacements.values():
            raise InstallError('JAVA_ARCHIVE_PATH_INVALID', 'Keep the output separate from dependency JARs')
        overlays = dict(replacements)
        for name in step.get('resources', []):
            member_path(name)
            if name not in entries or PurePosixPath(name).suffix.lower() not in RESOURCE_SUFFIXES:
                raise InstallError('JAVA_RESOURCE_ENTRY_INVALID', 'Select an existing configuration or SQL resource: ' + name)
            overlays[name] = inside(source / 'resources' / name, source)
        compiled, release = {}, None
        if step.get('sources'):
            dependencies = [replacements.get(name, inside(source / 'lib' / name, source)) for name in libraries] + external
            if any(not item.is_file() for item in dependencies):
                raise InstallError('JAVA_DEPENDENCY_MISSING', 'Prepare the nested libraries and supply the compile-time classpath')
            compiled, release = compile_classes(step, archive, entries, prefix, source, dependencies,
                                                Path(temporary), cwd, log, secrets)
            overlays.update(compiled)
        draft = Path(temporary) / output.name
        write_archive(archive, package, draft, overlays)
        if dict(archive_snapshot(package), component_id=component_id) != snapshot:
            raise InstallError('JAVA_PREPARATION_STALE', 'The original archive changed during repackaging')
        draft.replace(output)
    return {'artifact': str(output), 'original_archive': str(package), 'compiled_classes': sorted(compiled),
            'java_release': release, 'updated_resources': step.get('resources', []),
            'replaced_libraries': list(replacements), 'compiler_log': str(log) if compiled else None}
