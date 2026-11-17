#!/usr/bin/env python3
"""Real acceptance probes with bounded retries; success requires all probes to pass."""
from contextlib import nullcontext
from pathlib import Path
import json
import re
import socket
import time
import urllib.error
import urllib.request
import uuid

from runtime import (InstallError, emit_event, exclusive_lock, inside, now, read_json, redact, redact_data, require_paths, resolve,
                     run_command, task_directory, write_json)


def image_signature(data, content_type):
    if content_type == 'image/jpeg':
        return len(data) > 4 and data.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9')
    if content_type == 'image/png':
        return len(data) >= 24 and data.startswith(b'\x89PNG\r\n\x1a\n') and b'IEND' in data[-16:]
    if content_type == 'image/gif':
        return len(data) >= 14 and data[:6] in (b'GIF87a', b'GIF89a') and data.endswith(b';')
    if content_type == 'image/webp':
        return len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    return False


def command_matches(check, output):
    if check['type'] == 'version':
        match = re.search(check['version_regex'], output)
        return (match.group(1) if match else None) == check['expected']
    return check.get('stdout_contains', '') in output and (
        not check.get('stdout_regex') or re.search(check['stdout_regex'], output) is not None)


def once(check, cwd, log_path, secrets):
    kind = check["type"]
    timeout = check.get("timeout", 10)
    if kind in ('command', 'version'):
        result = run_command(check["argv"], check.get("cwd", cwd), log_path,
                             env=check.get("env"), timeout=timeout, secrets=secrets)
        if result["exit_code"] != check.get("exit_code", 0):
            return False, result
        text = Path(log_path).read_text(encoding="utf-8")
        if kind == 'version':
            match = re.search(check['version_regex'], text)
            observed = match.group(1) if match else None
            matched = observed == check['expected']
            result.update(matched=matched, expected=check['expected'], observed=observed)
            return matched, result
        matched = command_matches(check, text)
        result["matched"] = matched
        return matched, result
    if kind == "http":
        data = check.get('request_body')
        if isinstance(data, str):
            data = data.encode('utf-8')
        request = urllib.request.Request(check["url"], data=data, headers=check.get("headers", {}),
                                         method=check.get('method', 'GET'))
        class Redirects(urllib.request.HTTPRedirectHandler):
            def __init__(self):
                self.visited = []

            def redirect_request(self, req, fp, code, msg, headers, newurl):
                self.visited.append({'status_code': code, 'url': newurl})
                if not check.get('allow_redirects', True) or len(self.visited) > check.get('max_redirects', 5):
                    return None
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        redirects = Redirects()
        try:
            response = urllib.request.build_opener(redirects).open(request, timeout=timeout)
        except urllib.error.HTTPError as response_error:
            response = response_error
        with response:
            code = response.getcode()
            maximum = check.get('max_bytes', 1048576)
            raw = response.read(maximum + 1)
            content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            final_url = response.geturl()
        body = raw.decode('utf-8', errors='replace')
        matched = code == check.get("status_code", 200) and len(raw) <= maximum
        if check.get('expected_final_url'):
            matched = matched and final_url == check['expected_final_url']
        matched = matched and len(redirects.visited) <= check.get('max_redirects', 5)
        if check.get('content_type'):
            matched = matched and content_type == check['content_type'].lower()
        if check.get('min_bytes') is not None:
            matched = matched and len(raw) >= check['min_bytes']
        signature = None
        if check.get('response_kind') == 'image':
            signature = image_signature(raw, content_type)
            matched = matched and signature
        if check.get('body_magic_hex'):
            signature = raw.startswith(bytes.fromhex(check['body_magic_hex']))
            matched = matched and signature
        if check.get("body_contains"):
            matched = matched and check["body_contains"] in body
        if check.get("body_regex"):
            matched = matched and re.search(check["body_regex"], body) is not None
        assertions = []
        if check.get('response_kind') == 'json':
            try:
                document = json.loads(body)
                for assertion in check['json_assertions']:
                    value = document
                    for key in assertion['path']:
                        value = value[key]
                    ok = ('equals' not in assertion or
                          (type(value) is type(assertion['equals']) and value == assertion['equals']))
                    if assertion.get('nonempty'):
                        ok = ok and isinstance(value, (str, list, dict)) and len(value) > 0
                    assertions.append({'path': assertion['path'], 'matched': ok})
                matched = matched and all(item['matched'] for item in assertions)
            except (ValueError, KeyError, IndexError, TypeError):
                matched = False
        return matched, {"status_code": code, 'content_type': content_type, 'bytes_read': len(raw),
                         'truncated': len(raw) > maximum, 'signature_matched': signature,
                         'requested_url': redact(check['url'], secrets), 'effective_url': redact(final_url, secrets),
                         'redirects': [dict(item, url=redact(item['url'], secrets)) for item in redirects.visited], 'json_assertions': assertions,
                         "body_matched": bool(matched)}
    if kind == "tcp":
        with socket.create_connection((check["host"], check["port"]), timeout=timeout):
            return True, {"connected": True, "scope": "connectivity-only"}
    if kind == "file":
        path = Path(check["path"])
        matched = path.exists()
        if check.get("min_bytes") is not None:
            matched = path.is_file() and path.stat().st_size >= check["min_bytes"]
        if check.get("contains") is not None:
            matched = path.is_file() and check["contains"] in path.read_text(encoding="utf-8")
        return matched, {"exists": path.exists(), "matched": matched}
    raise InstallError("CHECK_UNKNOWN", "Unknown verification: " + kind)


def version_query(check):
    return check.get('type') == 'version' and check.get('argv', [])[1:] in (['--version'], ['-version'])


def command_probe_approval(plan):
    from plan import control, ensure_confirmed
    receipt = ensure_confirmed(plan)
    path = control(plan, 'review.json')
    reviewed = read_json(path) if path.is_file() else {}
    if (reviewed.get('plan_snapshot') != plan or not reviewed.get('reviewed_at')
            or receipt.get('reviewed_at') != reviewed['reviewed_at']):
        raise InstallError('PROBE_CONFIRMATION_REQUIRED', 'Review and authorize this exact plan before running its command probe')
    return {'reviewed_at': receipt['reviewed_at'], 'user_response_ref': receipt['user_response_ref']}


def probe(plan, component_id, check_id, out, allow_command=False):
    """Capture evidence from an HTTP, version or explicitly authorized command check."""
    from runtime import secret_values, validate_paths
    from plan import context_for, ensure_confirmed, saved_execution_state
    component = next((item for item in plan['components'] if item['id'] == component_id), None)
    if component is None:
        raise InstallError('CHECK_UNKNOWN', 'Unknown component')
    check = next((item for item in component['verify'] if item['id'] == check_id), None)
    if not check:
        raise InstallError('CHECK_UNKNOWN', 'Unknown acceptance check')
    command = check['type'] in ('command', 'version')
    if not ((command and (allow_command or version_query(check)))
            or (check['type'] == 'http' and check.get('method', 'GET') in ('GET', 'HEAD'))):
        raise InstallError('PROBE_READ_ONLY', 'Use HTTP GET/HEAD, a direct version query or --run-command with a reviewed plan')
    work = inside(plan['target']['workspace'])
    out = inside(out, work)
    context = context_for(plan, component)
    resolved = resolve(check, context)
    cwd = work
    log = work / 'logs' / ('probe-' + uuid.uuid4().hex[:12] + '.log')
    if command:
        resolved['env'] = dict(resolve(component.get('env', {}), context), **resolved.get('env', {}))
        cwd = resolve(component.get('cwd', context['component']), context)
    authorized_command = command and allow_command
    with exclusive_lock(work) if authorized_command else nullcontext():
        approval = command_probe_approval(plan) if authorized_command else None
        if command and not authorized_command:
            ensure_confirmed(plan, saved_execution_state(plan))
        validate_paths(plan, {'id': component_id, 'cwd': cwd, 'steps': [], 'verify': [resolved]})
        require_paths(resolved)
        passed, evidence = once(resolved, cwd, log, secret_values(plan))
        result = {'probe_at': now(), 'component_id': component_id,
                  'check_snapshot': check, 'passed': passed, 'evidence': evidence}
        if approval:
            result['command_approval'] = approval
        write_json(out, result)
    return result


def valid_image_correction(before, after, details):
    if before['type'] != 'http' or after['type'] != 'http':
        return False
    from urllib.parse import urlsplit
    old_url, new_url = urlsplit(before.get('url', '')), urlsplit(after.get('url', ''))
    same_endpoint = (old_url.scheme, old_url.netloc, old_url.path) == (new_url.scheme, new_url.netloc, new_url.path)
    allowed = {'id', 'type', 'url', 'body_contains', 'body_regex', 'response_kind', 'content_type', 'min_bytes',
               'max_bytes', 'attempts', 'interval', 'timeout', 'status_code'}
    unchanged = all(before.get(k) == after.get(k) for k in (set(before) | set(after)) - allowed)
    return (same_endpoint and unchanged
            and before.get('status_code', 200) == after.get('status_code', 200) == details.get('status_code')
            and after.get('response_kind') == 'image' and after.get('min_bytes', 0) >= max(1, before.get('min_bytes', 0))
            and details.get('signature_matched') is True and details.get('body_matched') is True)


def valid_version_correction(before, after, details, work):
    if not (version_query(before) and version_query(after)
            and dict(before, version_regex=after['version_regex']) == after
            and details.get('matched') is True and details.get('observed') == before['expected']
            and details.get('exit_code') == before.get('exit_code', 0)
            and isinstance(details.get('log'), str) and details['log']):
        return False
    log = inside(details['log'], work)
    if not log.is_file():
        return False
    output = log.read_text(encoding='utf-8')
    original = re.search(before['version_regex'], output)
    corrected = re.search(after['version_regex'], output)
    return corrected is not None and corrected.group(1) == before['expected'] and (
        original is None or original.group(1) != before['expected'])


def valid_command_correction(plan, component_id, before, after, probe_result, work):
    details = probe_result['evidence']
    approval = probe_result.get('command_approval', {})
    if not (before['type'] in ('command', 'version') and before.get('argv') != after.get('argv')
            and dict(before, argv=after.get('argv')) == after
            and (before['type'] == 'version' or before.get('stdout_contains') or before.get('stdout_regex'))
            and isinstance(approval, dict) and approval.get('reviewed_at') and approval.get('user_response_ref')
            and details.get('matched') is True and details.get('exit_code') == before.get('exit_code', 0)
            and isinstance(details.get('log'), str) and details['log']):
        return False
    log = inside(details['log'], work)
    from plan import context_for
    component = next(item for item in plan['components'] if item['id'] == component_id)
    assertions = {key: before[key] for key in ('type', 'version_regex', 'expected', 'stdout_contains', 'stdout_regex')
                  if key in before}
    return log.is_file() and command_matches(resolve(assertions, context_for(plan, component)),
                                             log.read_text(encoding='utf-8'))


def correction_evidence(plan, component_id, before, after, path):
    work = Path(plan['target']['workspace'])
    path = inside(path, task_directory(work))
    try:
        evidence = read_json(path)
    except InstallError as exc:
        raise InstallError('PROBE_CORRECTION_INVALID', 'Supply the JSON produced by probe --out',
                           {'evidence_file': str(path), 'error': str(exc)})
    if (not isinstance(evidence, dict) or evidence.get('check_snapshot') != after or evidence.get('component_id') != component_id
            or evidence.get('passed') is not True or not isinstance(evidence.get('evidence'), dict)):
        raise InstallError('PROBE_CORRECTION_INVALID', 'The captured successful probe must match the candidate check')
    value = plan['deployment_contract']
    ref = component_id + '/' + after['id']
    outcomes = [item['id'] for item in value['outcomes'] if ref in item.get('checks', [])]
    linked = (outcomes or any(item['component_id'] == component_id and item['check_id'] == after['id']
                             for item in value['versions'])
              or any(ref in (item.get('adaptation') or {}).get('check_refs', []) for item in value['routes']))
    details = evidence['evidence']
    if not ((outcomes and valid_image_correction(before, after, details))
            or (linked and valid_version_correction(before, after, details, work))
            or valid_command_correction(plan, component_id, before, after, evidence, work)):
        raise InstallError('PROBE_CORRECTION_INVALID', 'The probe must retain the original acceptance assertions and have valid evidence')
    return evidence, outcomes


def record_correction(plan, component_id, check_id, evidence_file, source_ref, reason):
    """Record an evidenced correction while keeping the original acceptance requirement."""
    from plan import control, ensure_confirmed, saved_execution_state
    from execution import checkpoint_plan
    work = inside(plan['target']['workspace'])
    with exclusive_lock(work):
        state = saved_execution_state(plan)
        ensure_confirmed(plan, state)
        if not state:
            raise InstallError('PROBE_CORRECTION_INVALID', 'An execution checkpoint is required to correct an existing probe')
        previous_component = next((c for c in checkpoint_plan(state)['components'] if c['id'] == component_id), None)
        current_component = next((c for c in plan['components'] if c['id'] == component_id), None)
        before = next((c for c in (previous_component or {}).get('verify', []) if c['id'] == check_id), None)
        after = next((c for c in (current_component or {}).get('verify', []) if c['id'] == check_id), None)
        if not before or not after or not source_ref or not reason:
            raise InstallError('PROBE_CORRECTION_INVALID', 'Keep the existing check identity and cite actual client/controller evidence')
        observed = state.get('verifications', {}).get(component_id, {}).get(check_id, {}).get('status')
        if observed not in (None, 'FAILED'):
            raise InstallError('PROBE_CORRECTION_INVALID', 'Only an unreached or failed probe may use this correction path',
                               {'observed_status': observed})
        evidence_file = inside(evidence_file, task_directory(work))
        evidence, outcome_ids = correction_evidence(plan, component_id, before, after, evidence_file)
        if evidence.get('command_approval') and any(previous_component.get(key) != current_component.get(key) for key in ('cwd', 'env')):
            raise InstallError('PROBE_CORRECTION_INVALID', 'Keep the original component working directory and environment')
        if evidence.get('command_approval') and evidence['command_approval'] != command_probe_approval(plan):
            raise InstallError('PROBE_CONFIRMATION_REQUIRED', 'Capture a new command probe under the current authorization')
        path = control(plan, 'probe-corrections.json')
        records = read_json(path) if path.exists() else {'corrections': []}
        record = {'recorded_at': now(), 'component_id': component_id,
                  'check_id': check_id, 'outcome_ids': outcome_ids, 'before': before, 'after': after,
                  'observed_status': observed or 'NOT_CHECKED',
                  'reason': reason, 'source_ref': source_ref, 'evidence_file': str(evidence_file),
                  'probe_evidence': evidence['evidence'], 'command_approval': evidence.get('command_approval')}
        records['corrections'].append(record)
        write_json(path, records)
        return {'status': 'PROBE_CORRECTION_RECORDED', 'receipt': str(path), 'outcome_ids': outcome_ids}


def correction_recorded(plan, component_id, before, after):
    from plan import control
    path = control(plan, 'probe-corrections.json')
    if not path.exists():
        return False
    records = read_json(path)
    if not isinstance(records, dict) or not isinstance(records.get('corrections'), list):
        return False
    for item in records['corrections']:
        if (not isinstance(item, dict) or item.get('component_id') != component_id
                or item.get('before') != before or item.get('after') != after
                or not all(isinstance(item.get(key), str) and item[key] for key in ('evidence_file', 'source_ref', 'reason'))):
            continue
        try:
            evidence, _ = correction_evidence(plan, component_id, before, after, item['evidence_file'])
        except (InstallError, OSError, ValueError):
            continue
        if (evidence['evidence'] == item.get('probe_evidence')
                and evidence.get('command_approval') == item.get('command_approval')):
            return True
    return False


def retryable(check, evidence):
    if evidence.get('exit_code') in (126, 127) or evidence.get('code') == 'COMMAND_UNAVAILABLE':
        return False
    if check.get('retry_on') == 'any_failure':
        return True
    if check.get('type') == 'version':
        return 'exit_code' not in evidence
    if check.get('type') == 'http' and 'status_code' in evidence:
        code = evidence['status_code']
        return code != check.get('status_code', 200) and code in (408, 425, 429, 500, 502, 503, 504)
    return True


def verify(check, cwd, log_root, secrets=None, progress=None):
    attempts = check.get("attempts", 10)
    last, completed = None, 0
    started = time.monotonic()
    budget = check.get('total_timeout', attempts * (check.get('timeout', 10) + check.get('interval', 1)))

    def publish(event, **values):
        data = redact_data(dict(check_id=check['id'], max_attempts=attempts, total_timeout=budget,
                                elapsed_seconds=round(time.monotonic() - started, 3), updated_at=now(), **values), secrets)
        if progress:
            progress(event, data)
        else:
            emit_event(event, **data)

    for attempt in range(1, attempts + 1):
        remaining = budget - (time.monotonic() - started)
        if remaining <= 0:
            break
        log_path = Path(log_root) / (check['id'] + '-{}.log'.format(attempt))
        publish('VERIFY_ATTEMPT', attempt=attempt, status='RUNNING', log=str(log_path))
        try:
            current = dict(check, timeout=min(check.get('timeout', 10), remaining))
            ok, last = once(current, cwd, log_path, secrets or [])
        except (OSError, ValueError, InstallError) as exc:
            if getattr(exc, 'code', None) == 'COMMAND_INTERRUPTED':
                raise
            ok, last = False, {"error": str(exc), 'code': getattr(exc, 'code', None)}
        completed = attempt
        publish('VERIFY_ATTEMPT_FINISHED', attempt=attempt, status='SUCCESS' if ok else 'FAILED', evidence=last)
        if ok:
            return {"status": "SUCCESS", "attempts": attempt, 'verified_at': now(), "evidence": last}
        if not retryable(check, last):
            publish('VERIFY_RETRY_STOPPED', attempt=attempt, status='FAILED', evidence=last)
            break
        if attempt < attempts:
            delay = min(check.get('interval', 1), max(0, budget - (time.monotonic() - started)))
            publish('VERIFY_RETRY_WAIT', attempt=attempt, status='WAITING', next_retry_seconds=delay, evidence=last)
            time.sleep(delay)
    raise InstallError("ACCEPTANCE_FAILED", "Acceptance failed: " + check["id"],
                       {"attempts": completed, 'max_attempts': attempts, 'total_timeout': budget, "evidence": last})
