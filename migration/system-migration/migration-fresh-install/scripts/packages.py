#!/usr/bin/env python3
"""Bounded artifact/package acquisition and the explicit DevKit integration."""
import csv
from email.parser import BytesHeaderParser
import io
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import uuid
from urllib.parse import urlsplit
import zipfile

from runtime import (SKILL_ROOT, InstallError, emit_event, inside, now, read_json, redact, redact_data,
                     require_commands, resolve, run_command, task_directory, task_work, write_json)
from intake import extract_archive

CONFIG_FILE = SKILL_ROOT / 'assets' / 'tools.json'
SHARED_TOOL_DIR = SKILL_ROOT.parent / 'toos'
INSTALL_BUILD_SCRIPT = SKILL_ROOT / 'scripts' / 'install_build.sh'

# Stable task-wide download budgets.
MAX_ATTEMPTS = 3


def check_file(path):
    path = inside(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise InstallError('DOWNLOAD_INVALID', 'Download is missing or empty: ' + str(path))
    with path.open('rb') as handle:
        head = handle.read(512).lstrip().lower()
    if head.startswith((b'<!doctype html', b'<html', b'<head', b'<body')):
        raise InstallError('DOWNLOAD_HTML_RESPONSE', 'Source returned HTML instead of the package')
    name = path.name.lower().replace('.part', '')
    if name.endswith(('.zip', '.jar', '.war')) and not zipfile.is_zipfile(str(path)):
        raise InstallError('DOWNLOAD_INVALID', 'Expected a ZIP package')
    if name.endswith(('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tar.xz')) and not tarfile.is_tarfile(str(path)):
        raise InstallError('DOWNLOAD_INVALID', 'Expected a TAR package')
    return path


def bounded_operation(work, artifact_id, maximum, operation, log_root, secrets=None, retry_failure=True,
                      exhausted_code=None):
    work = inside(work)
    inside(log_root, work)
    maximum = min(maximum, MAX_ATTEMPTS)
    ledger_path = inside(work / 'state' / 'download-state.json', work)
    ledger = read_json(ledger_path) if ledger_path.exists() else {'artifacts': {}}
    record = ledger['artifacts'].setdefault(artifact_id, {'attempts_used': 0, 'max_attempts': maximum})
    # Neither a changed URL, a new step id nor --resume replenishes this artifact's budget.
    record['max_attempts'] = min(record['max_attempts'], maximum)
    while record['attempts_used'] < record['max_attempts']:
        record['attempts_used'] += 1
        record.update(status='RUNNING', updated_at=now())
        write_json(ledger_path, ledger)  # Reserve the attempt before any network side effect.
        attempt = record['attempts_used']
        emit_event('DOWNLOAD_ATTEMPT', artifact_id=artifact_id, attempt=attempt,
                   max_attempts=record['max_attempts'])
        try:
            evidence = operation(attempt)
            record.update(status='SUCCESS', updated_at=now(), evidence=evidence)
            write_json(ledger_path, ledger)
            return evidence
        except (OSError, InstallError) as exc:
            record.update(status='FAILED', updated_at=now(),
                          last_error=redact(str(exc), secrets or []))
            if retry_failure:
                record['last_transfer'] = redact_data(getattr(exc, 'details', {}), secrets)
            code = getattr(exc, 'code', '')
            if code in ('COMMAND_INTERRUPTED', 'COMMAND_TIMEOUT'):
                record['status'] = 'INTERRUPTED'
                write_json(ledger_path, ledger)
                raise
            if code in ('TLS_CERTIFICATE_FAILED', 'DOWNLOAD_SOURCE_INVALID'):
                next_action = ('Repair the trust chain or supply an imported CA bundle/local package'
                               if code == 'TLS_CERTIFICATE_FAILED' else
                               'Confirm a correct source or import a local package and resume with the same artifact ID')
                record.update(status='WAITING_USER', next_action=next_action)
                write_json(ledger_path, ledger)
                exc.details.update(artifact_id=artifact_id, attempts_used=attempt, max_attempts=record['max_attempts'],
                                   ledger=str(ledger_path), next_action=next_action)
                raise
            write_json(ledger_path, ledger)
            if not retry_failure and record['attempts_used'] < record['max_attempts']:
                raise
    record.update(status='WAITING_USER', updated_at=now())
    write_json(ledger_path, ledger)
    details = {'artifact_id': artifact_id, 'attempts_used': record['attempts_used'],
               'max_attempts': record['max_attempts'], 'ledger': str(ledger_path),
               'last_error': record.get('last_error'),
               'next_action': 'Provide a local package in task inputs; set manual_file and resume. Do not rename artifact_id or reset the budget.'}
    if record.get('last_transfer'):
        details['last_transfer'] = record['last_transfer']
    emit_event('WAITING_USER', **details)
    code = exhausted_code or ('DOWNLOAD_EXHAUSTED' if retry_failure else 'BUILD_RETRY_EXHAUSTED')
    raise InstallError(code, 'Attempt budget exhausted; user action is required', details)


def response_headers(path):
    if path.is_file():
        for block in reversed(path.read_bytes().replace(b'\r\n', b'\n').split(b'\n\n')):
            if block.startswith(b'HTTP/') and b'\n' in block:
                return BytesHeaderParser().parsebytes(block.split(b'\n', 1)[1])
    return BytesHeaderParser().parsebytes(b'')


def download(step, work, log_root, secrets=None):
    destination = inside(step['destination'], work)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if step.get('manual_file'):
        supplied = check_file(step['manual_file'])
        if supplied != destination:
            shutil.copy2(str(supplied), str(destination))
        check_file(destination)
        ledger_path = inside(Path(work) / 'state' / 'download-state.json', work)
        ledger = read_json(ledger_path) if ledger_path.exists() else {'artifacts': {}}
        record = ledger['artifacts'].setdefault(step['artifact_id'], {'attempts_used': 0, 'max_attempts': 3})
        evidence = {'destination': str(destination), 'source': 'USER_SUPPLIED', 'manual_file': str(supplied)}
        record.update(status='SUCCESS', updated_at=now(), evidence=evidence)
        write_json(ledger_path, ledger)
        return evidence
    urls = step.get('urls', [])
    if not urls:
        raise InstallError('DOWNLOAD_SOURCE_MISSING', 'Provide explicit download URLs or a manual_file')
    require_commands({'env': step.get('env', {}), 'requires_commands': ['curl']}, work)
    rejected, prefixes = set(), {}
    next_source = 0
    timeout = step.get('timeout', 120)

    def transfer(attempt, stage):
        nonlocal next_source
        # The ledger counts attempts across runs. Source order belongs to this run's plan.
        index = next((next_source + offset) % len(urls) for offset in range(len(urls))
                     if urls[(next_source + offset) % len(urls)] not in rejected)
        next_source = (index + 1) % len(urls)
        url = urls[index]
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        source = {'source_index': index + 1, 'source_host': host}
        emit_event('DOWNLOAD_SOURCE_SELECTED', artifact_id=step['artifact_id'], attempt=attempt, **source)
        chunk = stage / ('attempt-{}-'.format(attempt) + destination.name)
        headers = stage / ('response-{}.headers'.format(attempt))
        log = inside(Path(log_root) / (step['artifact_id'] + '-download-{}.log'.format(attempt)))
        prefix, etag, total = prefixes.pop(index, (None, None, None))
        offset = prefix.stat().st_size if prefix else 0

        def reject_source(message, details):
            rejected.add(url)
            code = 'DOWNLOAD_SOURCE_INVALID' if all(value in rejected for value in urls) else 'DOWNLOAD_FAILED'
            raise InstallError(code, message, details)

        argv = ['curl', '--disable', '--fail', '--location', '--silent', '--show-error', '--retry', '0',
                '--connect-timeout', str(step.get('connect_timeout', 10)),
                '--speed-limit', '1', '--speed-time', '30',
                '--write-out', '\nFRESH_HTTP_STATUS:%{http_code}\nFRESH_HTTP_REDIRECTS:%{num_redirects}\n',
                '--max-time', str(timeout), '--dump-header', str(headers), '--output', str(chunk)]
        if step.get('ca_bundle'):
            argv.extend(['--cacert', str(inside(step['ca_bundle']))])
        if offset:
            argv.extend(['--range', '{}-'.format(offset), '--header', 'If-Range: ' + etag])
        result = run_command(argv + ['--', url], work, log, env=step.get('env'), timeout=timeout + 5, secrets=secrets)
        output = log.read_text(encoding='utf-8')
        statuses = re.findall(r'^FRESH_HTTP_STATUS:(\d{3})$', output, re.MULTILINE)
        http_status = int(statuses[-1]) if statuses else None
        direct = bool(re.search(r'^FRESH_HTTP_REDIRECTS:0$', output, re.MULTILINE))
        size = chunk.stat().st_size if chunk.is_file() else 0
        details = dict(source, **result, http_status=http_status, bytes_received=size, reused_bytes=0)
        if result['exit_code'] in (60, 77):
            raise InstallError('TLS_CERTIFICATE_FAILED', 'Certificate validation failed; repair trust or provide a CA bundle/local package', details)
        if http_status in (401, 403, 404, 410):
            reject_source('Source returned HTTP {}; verify the address or access'.format(http_status), details)

        received = response_headers(headers)
        response_tag = received.get('ETag', '').strip()
        direct = direct and received.get('Content-Encoding', 'identity').lower() == 'identity'
        interrupted = result['exit_code'] in (18, 28, 56)
        if http_status == 206:
            expected_range = 'bytes {}-{}/{}'.format(offset, total - 1, total) if total is not None else None
            if not (direct and offset and response_tag == etag and received.get('Content-Range') == expected_range
                    and 0 < size <= total - offset and (interrupted or size == total - offset)):
                raise InstallError('DOWNLOAD_FAILED', 'Invalid or changed download range; discard partial payload', details)
            with chunk.open('rb') as incoming, prefix.open('ab') as accumulated:
                shutil.copyfileobj(incoming, accumulated)
            chunk.unlink()
            chunk = prefix
            details.update(reused_bytes=offset, total_bytes=total)
        elif http_status == 200:
            length = received.get('Content-Length', '')
            total = int(length) if length.isdigit() else None
            etag = response_tag if direct and re.fullmatch(r'"[\x21\x23-\x7e]*"', response_tag) else None
            details['total_bytes'] = total

        if result['exit_code'] or http_status not in (200, 206):
            retained = details['reused_bytes'] + size
            if interrupted and http_status in (200, 206) and etag and total and 0 < retained < total:
                prefixes[index] = (chunk, etag, total)
                emit_event('DOWNLOAD_PARTIAL_RETAINED', artifact_id=step['artifact_id'], attempt=attempt,
                           source_index=index + 1, retained_bytes=retained, total_bytes=total)
            else:
                if chunk.exists():
                    chunk.unlink()
            raise InstallError('DOWNLOAD_FAILED', 'Transfer failed; see ' + str(log), details)
        try:
            check_file(chunk)
        except InstallError as exc:
            if exc.code == 'DOWNLOAD_HTML_RESPONSE':
                reject_source('Source returned HTML instead of the package', details)
            raise
        chunk.replace(destination)
        return dict(details, destination=str(destination), attempt=attempt, size_bytes=destination.stat().st_size)

    with tempfile.TemporaryDirectory(prefix='.download-', dir=str(destination.parent)) as temporary:
        return bounded_operation(work, step['artifact_id'], step.get('max_attempts', 3),
                                 lambda attempt: transfer(attempt, Path(temporary)), log_root, secrets)


# Configured versions and sources for bundled tool integrations.
def tool_config(name=None):
    tools = read_json(CONFIG_FILE)
    if not isinstance(tools, dict):
        raise InstallError('TOOL_CONFIG_INVALID', 'Tool configuration must be an object', {'config_file': str(CONFIG_FILE)})
    if name is None:
        return {'config_file': str(CONFIG_FILE), 'tools': tools}
    settings = tools.get(name)
    if not isinstance(settings, dict) or settings.keys() != {'toolname', 'version', 'download_urls'}:
        raise InstallError('TOOL_CONFIG_INVALID', 'Use toolname, version and download_urls for ' + name,
                           {'config_file': str(CONFIG_FILE)})
    for key in ('toolname', 'version'):
        value = settings[key]
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', value):
            raise InstallError('TOOL_CONFIG_INVALID', 'Invalid {} for {}'.format(key, name))
    urls = settings['download_urls']
    if not isinstance(urls, list) or len(urls) > MAX_ATTEMPTS or not all(
            isinstance(url, str) and url.startswith(('http://', 'https://')) for url in urls):
        raise InstallError('TOOL_CONFIG_INVALID', 'Use zero to three HTTP(S) download URLs for ' + name)
    return dict(settings, config_file=str(CONFIG_FILE))


def devkit_config():
    settings = tool_config('devkit')
    directory = '{}-{}-Linux-Kunpeng'.format(settings['toolname'], settings['version'])
    # Freeze the resolved layout in the plan so existing checkpoints stay usable.
    return dict(version=settings['version'], download_urls=settings['download_urls'],
                archive_name=directory + '.tar.gz', directory=directory, executable='ai-migration',
                config_file=settings['config_file'])


def shared_tool_package(filename):
    direct = SHARED_TOOL_DIR / filename
    if direct.is_file():
        return inside(direct, SHARED_TOOL_DIR)
    for candidate in sorted(SHARED_TOOL_DIR.rglob(filename)):
        if candidate.name == filename and candidate.is_file():
            return inside(candidate, SHARED_TOOL_DIR)
    return None


def cached_download(work, artifact_id, destination):
    ledger_path = inside(Path(work) / 'state' / 'download-state.json', work)
    if not ledger_path.is_file() or not destination.is_file():
        return None
    record = read_json(ledger_path)['artifacts'].get(artifact_id, {})
    saved = record.get('evidence', {})
    if (record.get('status') != 'SUCCESS' or saved.get('destination') != str(destination)
            or not saved.get('attempt')):
        return None
    size = saved.get('size_bytes', saved.get('total_bytes'))
    try:
        if size is not None and destination.stat().st_size != size:
            return None
        return check_file(destination)
    except (InstallError, OSError):
        return None


def acquire_tool_package(step, work, logs, secrets=None):
    destination = inside(step['destination'], work)
    supplied = None if step.get('manual_file') else shared_tool_package(destination.name)
    if supplied is None:
        cached = None if step.get('manual_file') else cached_download(work, step['artifact_id'], destination)
        if cached is not None:
            emit_event('TOOL_PACKAGE_REUSED', artifact_id=step['artifact_id'], path=str(cached),
                       destination=str(destination), source='TASK_CACHE')
            return {'source': 'TASK_CACHE', 'destination': str(destination), 'cache_file': str(cached)}
        return download(step, work, logs, secrets)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.tool-', dir=str(destination.parent)) as temporary:
        staged = Path(temporary) / destination.name
        shutil.copy2(str(supplied), str(staged))
        check_file(staged)
        staged.replace(destination)
    emit_event('TOOL_PACKAGE_REUSED', artifact_id=step['artifact_id'], path=str(supplied),
               destination=str(destination))
    return {'source': 'SHARED_TOOLS', 'shared_file': str(supplied), 'destination': str(destination)}


def install_devkit(step, work, logs, secrets=None, settings=None):
    settings = resolve(settings or devkit_config(), {})
    source = step.get('local_archive')
    local_directory = inside(step['local_directory']) if step.get('local_directory') else None
    if local_directory:
        if not local_directory.is_dir() or local_directory.name != settings['directory']:
            raise InstallError('DEVKIT_VERSION_MISMATCH', 'The submitted directory must match the configured package layout')
        for path in local_directory.rglob('*'):
            inside(path, local_directory)
        source_evidence = {'type': 'LOCAL_DIRECTORY', 'path': str(local_directory)}
    elif source:
        archive = check_file(source)
        source_evidence = {'type': 'LOCAL_ARCHIVE', 'path': str(archive)}
    else:
        archive = inside(Path(work) / 'packages' / settings['archive_name'])
        transfer = {'artifact_id': step.get('artifact_id', 'devkit-ai-migration'),
                    'destination': str(archive), 'urls': settings['download_urls'],
                    'max_attempts': step.get('max_attempts', 3), 'timeout': step.get('timeout', 120), 'env': step.get('env', {})}
        for field in ('ca_bundle', 'connect_timeout'):
            if step.get(field):
                transfer[field] = step[field]
        if step.get('manual_file'):
            transfer['manual_file'] = step['manual_file']
        acquired = acquire_tool_package(transfer, work, logs, secrets)
        source_evidence = {'type': acquired.get('source', 'CONFIGURED_DOWNLOAD'), 'archive': str(archive)}
        local_path = acquired.get('shared_file') or acquired.get('manual_file') or acquired.get('cache_file')
        if local_path:
            source_evidence['path'] = local_path
        else:
            source_evidence['urls'] = settings['download_urls']
    base = inside(Path(work) / 'packages' / 'devkit')
    # Keep failed attempts separate; do not unpack into or overwrite a live installation.
    stage = inside(Path(work) / 'packages' / ('devkit-stage-' + uuid.uuid4().hex[:10]))
    if local_directory:
        shutil.copytree(str(local_directory), str(stage / settings['directory']))
    elif zipfile.is_zipfile(str(archive)):
        with zipfile.ZipFile(str(archive)) as handle:
            extract_archive(handle, stage)
    else:
        with tarfile.open(str(archive)) as handle:
            extract_archive(handle, stage)
    staged = inside(stage / settings['directory'] / settings['executable'])
    if not staged.is_file():
        raise InstallError('DEVKIT_VERSION_MISMATCH', 'Expected configured version/layout and its top-level launcher',
                           {'version': settings['version'], 'expected_executable': str(staged)})
    staged.chmod(staged.stat().st_mode | 0o100)
    log = inside(Path(logs) / ('devkit-help-' + uuid.uuid4().hex[:8] + '.log'))
    probe = run_command([str(staged), '--help'], stage, log, env=step.get('env'), timeout=60, secrets=secrets)
    if probe['exit_code'] or 'porting' not in log.read_text(encoding='utf-8'):
        raise InstallError('DEVKIT_UNAVAILABLE', 'Configured top-level launcher does not expose porting', probe)
    if base.exists():
        shutil.move(str(base), str(base) + '-backup-' + uuid.uuid4().hex[:8])
    stage.rename(base)
    executable = inside(base / settings['directory'] / settings['executable'])
    receipt = {'version': settings['version'], 'source': source_evidence,
               'executable': str(executable), 'installed_at': now(),
               'version_evidence': 'Configured archive directory; --help confirms capability, not a binary version string',
               'probe': probe}
    # Config may contain ${env.NAME}; preserve symbolic URLs, never resolved credentials.
    receipt = json.loads(redact(json.dumps(receipt), secrets or []))
    write_json(inside(Path(work) / 'control' / 'devkit-source.json'), receipt)
    return receipt


# porting pkg-mig reports and assessment.
def normalize(value):
    return re.sub(r"[\s（）()：:_-]", "", value.strip().lower())


def parse_reports(paths):
    aliases = {
        "result": ("分析结果", "兼容性", "兼容性结果", "迁移评估结果", "评估结果", "分析状态", "analysisresult", "result", "compatibility", "compatibilityresult", "compatibilitystatus"),
        "file": ("文件名", "依赖文件名", "依赖文件", "依赖库文件", "依赖库名称", "文件", "filename", "dependencyfile", "dependency"),
        "path": ("依赖文件存放路径", "文件路径", "存放路径", "路径", "filepath", "path", "location"),
        "package": ("软件包", "软件包名", "包名", "package", "packagename"),
        "version": ("版本", "当前版本", "version", "currentversion"),
        "recommended_version": ("推荐版本", "建议版本", "recommendedversion"),
        "suggestion": ("处理建议", "迁移建议", "修改建议", "建议", "suggestion", "recommendation", "handlingrecommendation"),
        "download_url": ("下载链接", "下载地址", "下载url", "链接", "url", "downloadurl", "downloadlink"),
    }
    aliases = {field: {normalize(name) for name in names} for field, names in aliases.items()}
    statuses = {
        "已兼容": "compatible", "compatible": "compatible",
        "可兼容": "adaptable", "待修改": "adaptable", "adaptable": "adaptable", "tobemodified": "adaptable",
        "adaptableforcompatibility": "adaptable",
        "待确认": "pending", "tobeconfirmed": "pending", "tobeverified": "pending",
        "不兼容": "incompatible", "incompatible": "incompatible",
    }
    groups = {key: [] for key in ("compatible", "adaptable", "pending", "incompatible")}
    if not paths:
        raise InstallError("PKG_REPORT_MISSING", "pkg-mig returned nonzero without a *_zh.csv report")
    success_line = re.compile(r'^任务状态\s*[:：]\s*软件迁移评估成功(?:[，,。].*)?$')
    for path in paths:
        data = None
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                data = Path(path).read_text(encoding=encoding)
                break
            except UnicodeError:
                pass
        if data is None:
            raise InstallError("PKG_REPORT_INVALID", "Cannot decode " + str(path))
        indexes, headers, count, explicit_success = None, 0, 0, False
        for line, row in enumerate(csv.reader(io.StringIO(data)), 1):
            if not explicit_success:
                explicit_success = any(success_line.match(cell.strip()) for cell in row)
            columns = [normalize(cell) for cell in row]
            possible = {}
            for field, names in aliases.items():
                for index, column in enumerate(columns):
                    if column and column in names:
                        possible[field] = index
                        break
            if "result" in possible and any(key in possible for key in ("file", "path", "package", "suggestion")):
                indexes = possible
                headers += 1
                continue
            if not any(cell.strip() for cell in row):
                indexes = None
                continue
            if indexes is None:
                continue
            item = {key: row[index].strip() if index < len(row) else "" for key, index in indexes.items()}
            if not item["result"]:
                if any(item.get(key) for key in ('file', 'path', 'package')):
                    raise InstallError('PKG_RESULT_UNKNOWN', 'Dependency row has no assessment result at {}:{}'.format(path, line))
                continue
            status = statuses.get(normalize(item["result"]))
            if status is None:
                raise InstallError("PKG_RESULT_UNKNOWN", "Unknown assessment result at {}:{}: {}".format(path, line, item["result"]))
            item.update({"report": str(path), "line": line})
            groups[status].append(item)
            count += 1
        if not headers or (not count and not explicit_success):
            raise InstallError("PKG_REPORT_INVALID", "No dependency assessment rows in " + str(path))
    return groups


def scan_package(package, devkit, report_root, log_path, timeout_minutes=60, secrets=None, env=None):
    package = inside(package)
    work = task_work(package)
    devkit = str(inside(devkit, task_directory(package)))
    report_root, log_path = inside(report_root, work), inside(log_path, work)
    if Path(devkit).name not in ('ai-migration', 'devkit'):
        raise InstallError('DEVKIT_LAUNCHER_INVALID', 'Use an explicitly configured top-level ai-migration/devkit launcher')
    if not package.is_file() or package.suffix.lower() not in (".jar", ".war"):
        raise InstallError("PKG_INPUT_INVALID", "pkg-mig input must be an explicit JAR/WAR file")
    # A new directory for each attempt prevents consuming an older report after tool failure.
    directory = Path(report_root) / ("scan-" + uuid.uuid4().hex[:12])
    directory.mkdir(parents=True, exist_ok=False)
    argv = [devkit, "porting", "pkg-mig", "-i", str(package), "-o", str(directory),
            "-r", "csv", "--set-timeout", str(timeout_minutes)]
    result = run_command(argv, directory, log_path, env=env, timeout=timeout_minutes * 60 + 60, secrets=secrets)
    reports = sorted(path for path in directory.rglob("*.csv") if path.name.lower().endswith("_zh.csv"))
    result.update({"report_dir": str(directory), "reports": [str(path) for path in reports]})
    if result["exit_code"] == 0:
        result["status"] = "SUCCESS"
        # Exit zero is authoritative. In particular, never reclassify a stale or summary CSV.
    else:
        try:
            groups = parse_reports(reports)
        except InstallError as exc:
            result.update(status='FAILED', error={'code': exc.code, 'message': str(exc)})
            write_json(directory / 'assessment.json', result)
            raise InstallError(exc.code, str(exc), result)
        result["assessment"] = groups
        result["status"] = "NEEDS_AGENT_FIX" if groups["adaptable"] else (
            "SUCCESS_WITH_NOTICES" if groups["pending"] or groups["incompatible"] else "SUCCESS")
    write_json(directory / "assessment.json", result)
    if result["status"] == "NEEDS_AGENT_FIX":
        raise InstallError("NEEDS_AGENT_FIX", "Follow the 可兼容 rows' 处理建议, replace dependencies, then rescan", result)
    return result


def install_system_packages(step, work, cwd, log_root, secrets):
    """One package-group budget; a failure returns control for diagnosis."""
    require_commands({'env': step.get('env', {}), 'requires_commands': ['bash', step['manager']]}, cwd)

    def attempt(number):
        log = Path(log_root) / (step['artifact_id'] + '-install-{}.log'.format(number))
        argv = ['bash', str(INSTALL_BUILD_SCRIPT), 'packages', step['manager']] + step['packages']
        result = run_command(argv, cwd, log, env=step.get('env'), timeout=step.get('timeout', 1800), secrets=secrets)
        if result['exit_code']:
            raise InstallError('PACKAGE_INSTALL_FAILED', 'Package manager failed; see ' + str(log))
        return result
    return bounded_operation(work, step['artifact_id'], step.get('max_attempts', 3), attempt,
                             log_root, secrets, retry_failure=False, exhausted_code='PACKAGE_RETRY_EXHAUSTED')
