#!/usr/bin/env python3
"""Execute one reviewed plan locally on the Kunpeng target."""
import copy
from pathlib import Path
import re
import shutil
import time
import uuid

import runtime
from runtime import (INTERRUPTION_CODES, OUTPUT_FIELDS, InstallError, component_directory, emit_event,
                     exclusive_lock, execution_lock_held, inherited_environment, initialize, inside, now,
                     process_identity, read_json, redact, redact_data, require_commands, require_paths, resolve,
                     run_command, secret_values, task_directory, task_layout, validate_paths, write_json, write_text)
from plan import check as precheck
from plan import (complete_delivery, context_for, control, delivery, ensure_confirmed, ordered_components,
                  saved_execution_state, snapshot, validate)
from packages import download, install_devkit, install_system_packages, scan_package
from verification import verify, correction_recorded
from builds import build_artifact, repackage_archive


def backup(path, directory, name):
    path = Path(path)
    if not path.exists():
        return None
    destination = Path(directory) / (name + "-" + uuid.uuid4().hex[:8])
    destination.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        shutil.copytree(str(path), str(destination), symlinks=True)
    else:
        shutil.copy2(str(path), str(destination))
    return str(destination)


def copy_path(source, destination, backup_dir, step_id):
    source, destination = Path(source), Path(destination)
    if not source.exists():
        raise InstallError("ARTIFACT_MISSING", "Explicit artifact does not exist: " + str(source))
    source, destination = source.resolve(), destination.resolve()
    if source == destination or source in destination.parents or destination in source.parents:
        raise InstallError("OVERLAPPING_COPY", "Source and destination must be separate paths")
    if source.is_dir():
        boundary = task_directory(source)
        for child in source.rglob('*'):
            inside(child, boundary)
    old = backup(destination, backup_dir, step_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.is_dir():
            shutil.rmtree(str(destination))
        else:
            destination.unlink()
    if source.is_dir():
        shutil.copytree(str(source), str(destination))
    else:
        shutil.copy2(str(source), str(destination))
    return {"destination": str(destination), "backup": old}


def action(step, cwd, log_root, backup_dir, secrets, plan, component_id):
    kind = step["type"]
    sid = step["id"]
    log = Path(log_root) / (sid + "-" + uuid.uuid4().hex[:8] + ".log")
    if kind == 'download':
        return download(step, plan['target']['workspace'], log_root, secrets)
    if kind == 'devkit_install':
        return install_devkit(step, plan['target']['workspace'], log_root, secrets, plan.get('devkit_config'))
    if kind == 'package_install':
        return install_system_packages(step, plan['target']['workspace'], step.get('cwd', cwd), log_root, secrets)
    if kind == "command":
        result = run_command(step["argv"], step.get("cwd", cwd), log, env=step.get("env"),
                             timeout=step.get("timeout", 1800), secrets=secrets)
        if result["exit_code"]:
            raise InstallError("COMMAND_FAILED", "Command failed: " + sid, result)
        return result
    if kind == "copy":
        return copy_path(step["source"], step["destination"], backup_dir, sid)
    if kind in ("write", "patch"):
        path = Path(step["path"])
        if kind == "patch":
            if not path.is_file():
                raise InstallError("PATCH_INPUT_MISSING", str(path))
            original = path.read_text(encoding="utf-8")
            count = original.count(step["old"])
            if count != step.get("count", 1):
                raise InstallError("PATCH_CONTEXT_MISMATCH", "{}: expected {} matches, found {}".format(
                    path, step.get("count", 1), count))
            text = original.replace(step["old"], step["new"])
        else:
            text = step["content"]
        old = backup(path, backup_dir, sid)
        write_text(path, text, step.get("mode"))
        return {"path": str(path), "backup": old}
    if kind == "pkg_mig":
        component = next(c for c in plan['components'] if c['id'] == component_id)
        return scan_package(step["package"], step["devkit"], component_directory(plan, component) / 'reports' / sid,
                    log, step.get("timeout_minutes", 60), secrets, env=step.get('env'))
    if kind == 'java_repack':
        return repackage_archive(step, plan['target']['workspace'], component_id,
                                 step.get('cwd', cwd), log, secrets)
    if kind in ('java_build', 'frontend_build'):
        source = Path(step['source'])
        result = build_artifact(step, plan['target']['workspace'], component_id, log, log_root, secrets)
        artifact = inside(source / step["artifact"], source)
        if not artifact.exists():
            raise InstallError("BUILD_OUTPUT_MISSING", "Expected explicit build output: " + str(artifact), result)
        result.update(copy_path(artifact, step["output"], backup_dir, sid))
        result["artifact"] = str(artifact)
        return result
    raise InstallError("ACTION_UNKNOWN", "Unknown action: " + kind)


def relocated_executable(plan, component, before, after):
    if before['type'] not in ('command', 'version') or dict(before, argv=after.get('argv')) != after:
        return None
    previous, proposed = before['argv'], after['argv']
    program = previous.index('--') + 1 if Path(previous[0]).name == 'runuser' and '--' in previous else 0
    if len(previous) != len(proposed) or program >= len(previous):
        return None
    if previous[:program] != proposed[:program] or previous[program + 1:] != proposed[program + 1:]:
        return None
    context = context_for(plan, component)
    try:
        old = Path(resolve(previous[program], context))
        new = inside(resolve(proposed[program], context), plan['target']['workspace'])
        declared = resolve(component.get('provides_commands', []), context)
        for step in component['steps']:
            declared.extend(resolve(step.get('provides_commands', []), context))
    except InstallError:
        return None
    if not old.is_absolute() or old.name != new.name or str(new) not in declared:
        return None
    return {'before': str(old), 'after': str(new)}


def matches_saved_plan(saved, actual):
    if saved == actual:
        return True
    if isinstance(saved, dict) and isinstance(actual, dict) and saved.keys() == actual.keys():
        return all(matches_saved_plan(value, actual[key]) for key, value in saved.items())
    if isinstance(saved, list) and isinstance(actual, list) and len(saved) == len(actual):
        return all(matches_saved_plan(left, right) for left, right in zip(saved, actual))
    if isinstance(saved, str) and isinstance(actual, str) and '<redacted>' in saved:
        pattern = '.*'.join(re.escape(part) for part in saved.split('<redacted>'))
        return re.fullmatch(pattern, actual, re.DOTALL) is not None
    return False


def checkpoint_plan(state):
    previous = state['plan_snapshot']
    run_id = state.get('run_id') or ''
    runs = Path(task_layout(state['plan_id'])['runs'])
    saved = inside(runs / run_id / 'plan.json', runs)
    if not run_id or not saved.is_file() or not matches_saved_plan(read_json(saved), previous):
        raise InstallError('CHECKPOINT_PLAN_MISMATCH',
                           'The saved execution plan is missing or differs from the checkpoint; inspect the original run',
                           {'run_id': run_id, 'saved_plan': str(saved)})
    return previous


def checkpoint_output_issues(plan, state):
    completed = {key for key, item in state.get('steps', {}).items() if item['status'] == 'SUCCESS'}
    if not completed:
        return []
    completed_components = {key.split('/', 1)[0] for key in completed}
    issues = []
    predicates = dict(zip(OUTPUT_FIELDS, (Path.is_file, Path.is_dir)))
    for component in ordered_components(plan):
        cid = component['id']
        if cid not in completed_components:
            continue
        context = context_for(plan, component)
        expected, repairs = [], {}
        for step in component['steps']:
            key = cid + '/' + step['id']
            transient = set(step.get('transient_outputs', []))
            for field, exists in predicates.items():
                paths = resolve([path for path in step.get(field, []) if path not in transient], context)
                for path in paths:
                    if key not in completed:
                        repairs.setdefault((field, path), key)
                    elif not exists(Path(path)):
                        expected.append((key, field, path))
        issues.extend({'step': key, 'field': field, 'path': path, 'repair_step': repairs.get((field, path))}
                      for key, field, path in expected)
    return issues


def compatible_resume(state, plan, retry_interrupted=False):
    previous = checkpoint_plan(state)
    for field in ("plan_id", "target", "inputs", 'devkit_config'):
        if previous.get(field) != plan.get(field):
            raise InstallError("RESUME_IDENTITY_CHANGED", "Cannot change {} when resuming".format(field))
    current = {c["id"]: c for c in plan["components"]}
    old = {c["id"]: c for c in previous["components"]}
    receipt_path = control(plan, 'scope-confirmation.json')
    receipt = read_json(receipt_path) if receipt_path.is_file() else {}
    approved = receipt.get('acceptance_changes', {}) if (
        receipt.get('acceptance_base_run') == state['run_id'] and receipt.get('scope_snapshot') == snapshot(plan)) else {}
    for key, record in state.get("steps", {}).items():
        if record['status'] in ('RUNNING', 'INTERRUPTED') and not retry_interrupted:
            raise InstallError("INTERRUPTED_STEP", "Inspect side effects of {}; use --retry-interrupted only when a retry is intended".format(key))
        if record["status"] != "SUCCESS":
            continue
        cid, sid = key.split("/", 1)
        component = current.get(cid)
        previous_component = old[cid]
        if component is None or component.get("kind") != previous_component.get("kind") or component.get('cwd') != previous_component.get('cwd') or component.get("depends_on", []) != previous_component.get("depends_on", []):
            raise InstallError("COMPLETED_STEP_CHANGED", "Completed component identity/dependencies changed: " + cid)
        step = next((s for s in component["steps"] if s["id"] == sid), None)
        before = record['spec']
        if step != before:
            candidate = step or {}
            changed = sorted(field for field in before.keys() | candidate.keys()
                             if field not in before or field not in candidate or before[field] != candidate[field])
            raise InstallError('COMPLETED_STEP_CHANGED', 'Completed step was removed or modified: ' + key,
                               {'step': key, 'changed_fields': changed, 'checkpoint_run_id': state['run_id'],
                                'next_action': 'Keep the step from the checkpoint plan and append a separate repair'})
        # Completed launches/builds must retain the environment they actually used.
        before_env = dict(previous_component.get('env', {}), **before.get('env', {}))
        after_env = dict(component.get('env', {}), **step.get('env', {}))
        if before_env != after_env:
            raise InstallError('COMPLETED_STEP_CHANGED', 'Completed step environment changed; append an explicit repair/restart step: ' + key)
    # Keep the order of all old steps in each component. New repair steps may be inserted
    # only before the first incomplete step (or after it), never before a completed step.
    relocated = []
    for cid, component in current.items():
        # Acceptance must not be silently weakened to get a green resume.
        checks = {item['id']: item for item in component['verify']}
        prior = old.get(cid, {})
        for before in prior.get('verify', []):
            if checks.get(before['id']) != before:
                ref = cid + '/' + before['id']
                after = checks.get(before['id'])
                observed = state.get('verifications', {}).get(cid, {}).get(before['id'], {}).get('status')
                if after is not None:
                    if approved.get(ref) == {'before': before, 'after': after}:
                        continue
                    producers = after.get('after_steps', [])
                    if dict(before, after_steps=producers) == after and set(before.get('after_steps', [])) <= set(producers):
                        continue
                    if (observed != 'SUCCESS' and prior.get('env') == component.get('env')
                            and prior.get('cwd') == component.get('cwd')):
                        moved = relocated_executable(plan, component, before, after)
                        if moved:
                            relocated.append(dict(moved, check=cid + '/' + before['id']))
                            continue
                    if (observed in (None, 'FAILED') and prior.get('env') == component.get('env')
                            and prior.get('cwd') == component.get('cwd') and correction_recorded(plan, cid, before, after)):
                        continue
                raise InstallError('ACCEPTANCE_CHANGED', 'The checkpoint acceptance check changed: ' + ref,
                                   {'check_ref': ref, 'observed_status': observed or 'NOT_CHECKED',
                                    'next_action': 'Keep the check, record an equivalent probe correction, or review an explicit user-approved change'})
        successful = {key.split("/", 1)[1] for key, value in state.get("steps", {}).items()
                      if key.startswith(cid + "/") and value["status"] == "SUCCESS"}
        previous_order = [s["id"] for s in old.get(cid, {}).get("steps", []) if s["id"] in successful]
        current_order = [s["id"] for s in component["steps"] if s["id"] in successful]
        if previous_order != current_order:
            raise InstallError("RESUME_ORDER_CHANGED", "Completed steps cannot be reordered: " + cid)
        last_success = -1
        for index, step in enumerate(component["steps"]):
            if state.get("steps", {}).get(cid + "/" + step["id"], {}).get("status") == "SUCCESS":
                last_success = index
        for index, step in enumerate(component["steps"]):
            if index < last_success and state.get("steps", {}).get(cid + "/" + step["id"], {}).get("status") != "SUCCESS":
                raise InstallError("RESUME_ORDER_CHANGED", "A new/incomplete step precedes a completed step: " + cid + "/" + step["id"],
                                   {'component_id': cid, 'last_successful_step': component['steps'][last_success]['id'],
                                    'next_action': 'Append the repair after the last successful step, before its incomplete consumer; use resume-preview'})
    issues = checkpoint_output_issues(plan, state)
    if any(not item['repair_step'] for item in issues):
        raise InstallError('RESUME_OUTPUT_MISSING', 'A completed step lost a retained output',
                           {'missing_outputs': issues,
                            'next_action': 'Restore the output or add a declared repair step before its consumers'})
    return relocated, issues


def resume_preview(plan, retry_interrupted=False):
    work = Path(plan['target']['workspace'])
    if execution_lock_held(work):
        raise InstallError('WORKSPACE_BUSY', 'This task is still executing; check its status before resuming')
    path = inside(work / 'state' / 'execution-state.json', work)
    if not path.is_file():
        raise InstallError('NO_PREVIOUS_EXECUTION', 'No execution state to resume')
    state = read_json(path)
    runs = Path(task_layout(plan['plan_id'])['runs'])
    result = {'status': 'COMPATIBLE', 'plan_id': plan['plan_id'], 'mutation': False, 'components': [],
              'checkpoint_plan_file': str(inside(runs / state['run_id'] / 'plan.json', runs))}
    for component in ordered_components(plan):
        cid = component['id']
        success = [step['id'] for step in component['steps'] if state.get('steps', {}).get(cid + '/' + step['id'], {}).get('status') == 'SUCCESS']
        active = {cid + '/' + step['id'] for step in component['steps']}
        result['components'].append({'id': cid, 'skip_successful_steps': success,
                                     'insert_repairs_after': success[-1] if success else None,
                                     'retire_incomplete_steps': [key for key in state.get('steps', {}) if key.startswith(cid + '/') and key not in active]})
    try:
        ensure_confirmed(plan, state)
        result['relocated_checks'], result['missing_outputs'] = compatible_resume(state, plan, retry_interrupted)
    except InstallError as exc:
        result.update(status='BLOCKED', error={'code': exc.code, 'message': str(exc), 'details': exc.details})
    return result


def run_delivery(layout, run_id):
    if not run_id:
        return None, None
    runs = Path(layout['runs'])
    directory = inside(runs / run_id, runs)
    revised = inside(directory / 'client-acceptance.json', directory)
    path = revised if revised.is_file() else inside(directory / 'delivery.json', directory)
    return (complete_delivery(read_json(path)), path) if path.is_file() else (None, None)


def write_result_summary(layout, result, delivered, run_dir, secrets=()):
    """Publish the user-facing deployment and acceptance summary."""
    def cell(value):
        if value is None or value == '':
            return '—'
        text = ' '.join(redact(str(value), secrets).splitlines())
        return re.sub(r'([\\`*_\[\]<>|~])', r'\\\1', text)

    lines = ['# 系统迁移新装结果汇总', '',
             '- 任务 ID {}'.format(cell(delivered['plan_id'])),
             '- 执行状态 {}'.format(cell(delivered['status'])),
             '- 更新时间 {}'.format(cell(delivered['generated_at']))]
    lines.extend(['', '## 部署目标', '', cell(delivered['goal'])])

    def table(title, headings, rows):
        if not rows:
            return
        lines.extend(['', '## ' + title, '', '| ' + ' | '.join(headings) + ' |',
                      '| ' + ' | '.join('---' for _ in headings) + ' |'])
        lines.extend('| ' + ' | '.join(cell(value) for value in row) + ' |' for row in rows)

    table('业务验收', ('编号', '目标', '状态', '检查'), [
        (item['id'], item['description'], item['status'], ', '.join(item.get('checks', [])))
        for item in delivered['outcomes']])
    categories = {'pending': '待确认', 'incompatible': '不兼容'}
    table('软件包迁移评估', ('扫描步骤', '结果', '依赖', '处理建议', '报告'), [
        (item['assessment_step'], categories[finding['category']],
         finding.get('file') or finding.get('path') or finding.get('package'),
         finding.get('suggestion'), finding.get('report'))
        for item in delivered['outcomes'] for finding in item.get('assessment_findings', [])])
    table('访问入口', ('序号', '入口', '方法', '访问地址', '认证说明', '服务端检查', '客户端验收'), [
        (item['entry'], item['name'], item['method'], item['url'], item.get('authentication'),
         item['probe_status'], item['client_status']) for item in delivered['access']])
    table('组件国产化结果', ('组件', '路线', '目标技术', '目标版本', '验收状态'), [
        (item['component_id'], item['mode'], item['target_technology'], item.get('target_version'), item['status'])
        for item in delivered['component_localization']])
    table('数据库兼容模式', ('组件', '源数据库', '模式', '作用范围', '目标对象', '处理结果'), [
        (item['component_id'], item['reference_technology'],
         setting.get('mode') if setting['supported'] else None,
         setting.get('scope'), setting.get('object'), item['status'] if setting['supported'] else '已跳过')
        for item in delivered['component_localization']
        for setting in [(item.get('adaptation') or {}).get('database_compatibility')]
        if isinstance(setting, dict) and type(setting.get('supported')) is bool])
    network = {item['entry']: item.get('network') for item in delivered['access']}
    table('待验收事项', ('事项', '状态', '原因或后续动作'), [
        (item['description'], item['status'], ' · '.join(str(note) for note in
         (item.get('reason'), network.get(item.get('access_entry'))) if note))
        for item in delivered['pending_acceptance']])
    table('偏离与运行条件', ('说明', '有效期'), [
        (item['description'], item.get('expires_on'))
        for item in delivered['deviations'] + delivered['operational_conditions']])

    error = result.get('error')
    if error:
        lines.extend(['', '## 执行阻塞或失败', '', '- 错误代码 ' + cell(error['code']),
                      '- 说明 ' + cell(error['message'])])
        if error.get('step'):
            lines.append('- 步骤或验收 ' + cell(error['step']))
        if error.get('details', {}).get('next_action'):
            lines.append('- 后续处理 ' + cell(error['details']['next_action']))
        for item in error.get('details', {}).get('missing_outputs', []):
            lines.append('- 缺失产物 {} · {}'.format(cell(item['step']), cell(item['path'])))
        for check in result.get('precheck', {}).get('checks', []):
            if check['status'] == 'FAIL':
                lines.append('- 预检阻塞 {} · {}'.format(cell(check['name']), cell(check['detail'])))

    content = '\n'.join(lines) + '\n'
    path = run_dir / 'summary.md'
    write_text(path, content, mode='600')
    work = Path(layout['work'])
    latest = inside(work / 'state' / 'last-attempt.json', work)
    if latest.is_file() and read_json(latest).get('run_id') == delivered['run_id']:
        write_text(inside(work / 'reports', work) / 'summary.md', content, mode='600')
    return str(path)


def confirm_access(task_id, run_id, entry, response_file, response_ref):
    return confirm_delivery(task_id, run_id, response_file, response_ref, entry=entry)


def confirm_delivery(task_id, run_id, response_file, response_ref, entry=None, outcome_id=None):
    layout = task_layout(task_id)
    work = Path(layout['work'])
    if not work.is_dir():
        raise InstallError('TASK_NOT_FOUND', 'No task workspace for ' + task_id)
    with exclusive_lock(work):
        state_path = Path(layout['state'])
        state = read_json(state_path) if state_path.is_file() else {}
        details = {'checkpoint_status': state.get('status')}
        if state.get('status') == 'SUCCESS':
            details['successful_run_id'] = state.get('run_id')
        if state.get('run_id') != run_id or state.get('status') != 'SUCCESS':
            raise InstallError('CLIENT_ACCESS_NOT_READY', 'Use the current successful run ID', details)
        delivered, _ = run_delivery(layout, run_id)
        if (not delivered or delivered['run_id'] != run_id or delivered['plan_id'] != task_id
                or delivered['status'] != 'SUCCESS'):
            raise InstallError('CLIENT_ACCESS_NOT_READY', 'Use delivery evidence from the current successful run', details)
        if entry is not None:
            if not 1 <= entry <= len(delivered['access']):
                raise InstallError('CLIENT_ACCESS_NOT_READY', 'Choose the access entry shown in this run delivery', details)
            item = delivered['access'][entry - 1]
            if item['scope'] != 'client' or item['probe_status'] != 'SUCCESS':
                raise InstallError('CLIENT_ACCESS_NOT_READY', 'The entry needs a successful server probe and client access scope')
            status, selection, field = 'CLIENT_ACCESS_CONFIRMED', {'entry': entry}, 'client_confirmation'
        else:
            item = next((item for item in delivered['outcomes'] if item['id'] == outcome_id), None)
            if not item or (item['status'] != 'PENDING_MANUAL' and not item.get('manual_confirmation')):
                raise InstallError('OUTCOME_NOT_READY', 'Choose a pending manual outcome from the current run', details)
            checks = state.get('verifications', {})
            for ref in item.get('checks', []):
                cid, check_id = ref.split('/', 1)
                if checks.get(cid, {}).get(check_id, {}).get('status') != 'SUCCESS':
                    raise InstallError('OUTCOME_NOT_READY', 'Pass the declared server checks before confirming the outcome',
                                       dict(details, failed_check=ref))
            status, selection, field = 'MANUAL_OUTCOME_CONFIRMED', {'outcome_id': outcome_id}, 'manual_confirmation'
        source = inside(response_file, layout['task_root'])
        if not response_ref.strip() or not source.is_file() or not source.read_text(encoding='utf-8').strip():
            raise InstallError('CLIENT_ACCESS_EVIDENCE_REQUIRED', 'Record the actual reply confirming this observation')
        for name in ('analysis-confirmation.json', 'scope-confirmation.json'):
            path = inside(work / 'control' / name, work)
            if path.is_file() and read_json(path).get('user_response_ref') == response_ref:
                raise InstallError('CLIENT_ACCESS_EVIDENCE_REQUIRED', 'Use a reply from this run confirming this observation')
        item[field] = {'confirmed_at': now(), 'user_response_ref': response_ref, 'user_response_file': str(source)}
        if outcome_id is not None:
            item['status'] = 'SUCCESS'
        delivered['generated_at'] = now()
        path = inside(Path(layout['runs']) / run_id / 'client-acceptance.json', layout['runs'])
        write_json(path, complete_delivery(delivered))
        result_path = inside(path.parent / 'result.json', path.parent)
        summary_file = write_result_summary(layout, read_json(result_path) if result_path.is_file() else state,
                                            delivered, path.parent)
    return dict(selection, status=status, task_id=task_id, run_id=run_id, completion=delivered['completion'],
                pending_acceptance=delivered['pending_acceptance'], delivery_file=str(path), summary_file=summary_file)


def execute(plan, confirmed=False, resume=False, retry_interrupted=False):
    validate(plan)
    if not confirmed:
        raise InstallError("EXECUTION_CONFIRMATION_REQUIRED", "Review the concrete plan, obtain user authorization, then pass --yes")
    layout = task_layout(plan['plan_id'])
    work = inside(plan["target"]["workspace"])
    state_path, result_path = Path(layout['state']), Path(layout['result'])
    secrets = secret_values(plan)
    with exclusive_lock(work):
        started = time.monotonic()
        timing = {'precheck_seconds': 0.0, 'steps_seconds': 0.0, 'verification_seconds': 0.0}
        executed, skipped = 0, 0
        # Read the checkpoint and authorization under the lock shared with review.
        state = saved_execution_state(plan) or None
        scope_receipt = ensure_confirmed(plan, state if resume else None)
        initialize(plan['plan_id'])
        run_id = 'run-' + uuid.uuid4().hex[:12]
        run_dir = inside(Path(layout['runs']) / run_id)
        run_dir.mkdir(parents=True)
        runtime.EVENT_FILE = run_dir / 'progress.jsonl'
        emit_event('EXECUTION_STARTED', plan_id=plan['plan_id'], run_id=run_id,
                   resume=resume, workspace=str(work), state_file=str(state_path))
        previous_run = read_json(result_path).get('run_id') if result_path.is_file() else None
        write_json(result_path, {'plan_id': plan['plan_id'], 'run_id': run_id, 'status': 'RUNNING', 'updated_at': now()})
        write_json(run_dir / 'plan.json', redact_data(plan, secrets))
        active_key, state_writable, readiness = None, False, None
        try:
            if state is not None:
                if not resume:
                    raise InstallError('RESUME_REQUIRED', 'Workspace already has execution state; inspect it and use --resume')
                relocated, missing_outputs = compatible_resume(state, plan, retry_interrupted)
                for change in relocated:
                    emit_event('VERIFY_EXECUTABLE_RELOCATED', **change)
                if missing_outputs:
                    emit_event('RESUME_OUTPUT_REPAIRS', missing_outputs=redact_data(missing_outputs, secrets))
            elif resume:
                raise InstallError('NO_PREVIOUS_EXECUTION', 'No execution state to resume')
            applied_changes = {}
            if (state and scope_receipt.get('acceptance_changes')
                    and scope_receipt.get('acceptance_base_run') == state['run_id']):
                checks = {component['id'] + '/' + check['id']: check
                          for component in plan['components'] for check in component['verify']}
                applied = {ref: change for ref, change in scope_receipt['acceptance_changes'].items()
                           if checks.get(ref) == change['after']}
                if applied:
                    applied_changes = dict(checks=applied, user_response_ref=scope_receipt['user_response_ref'],
                                           base_run_id=state['run_id'])
            if state is None:
                state = {'plan_id': plan['plan_id'], 'created_at': now(), 'steps': {}, 'verifications': {}}
            state_writable = True
            # Preserve replaced/removed incomplete records without showing them as active failures.
            current_keys = {c['id'] + '/' + s['id'] for c in plan['components'] for s in c['steps']}
            retired = state.setdefault('retired_steps', [])
            for key in list(state['steps']):
                if key not in current_keys:
                    retired.append({'step': key, 'retired_at': now(), 'record': state['steps'].pop(key)})
            state.update({'plan_snapshot': copy.deepcopy(plan), 'run_id': run_id, 'previous_run_id': previous_run,
                          'status': 'RUNNING', 'updated_at': now(), 'verifications': {},
                          'acceptance_changes': applied_changes})
            state.pop('error', None)
            state.pop('finished_at', None)
            state.setdefault('confirmations', []).append({'confirmed_at': now(), 'resume': resume, 'run_id': run_id,
                                                         'user_response_ref': scope_receipt['user_response_ref']})
            write_json(state_path, state)
            phase_started = time.monotonic()
            try:
                readiness = precheck(plan, state=state)
            finally:
                timing['precheck_seconds'] = time.monotonic() - phase_started
            write_json(work / 'precheck' / 'precheck-result.json', readiness)
            write_json(run_dir / 'precheck.json', readiness)
            if readiness['status'] != 'PASS':
                raise InstallError('PRECHECK_BLOCKED', 'Target precheck failed', readiness)
            for component in ordered_components(plan):
                cid = component["id"]
                context = context_for(plan, component)
                directory = Path(context["component"])
                directory.mkdir(parents=True, exist_ok=True)
                logs = inside(directory / 'logs' / run_id, work)
                backups = inside(directory / 'backups', work)
                resolved = inherited_environment(resolve(component, context))
                validate_paths(plan, resolved)
                cwd = resolved.get("cwd", str(directory))
                for original, step in zip(component["steps"], resolved["steps"]):
                    key = cid + "/" + step["id"]
                    if state["steps"].get(key, {}).get("status") == "SUCCESS":
                        skipped += 1
                        emit_event('STEP_SKIPPED', step=key, reason='previously succeeded')
                        continue
                    active_key = key
                    previous_record = state['steps'].get(key)
                    history = list(previous_record.get('history', [])) if previous_record else []
                    if previous_record:
                        history.append({k: v for k, v in previous_record.items() if k != 'history'})
                    record = {'status': 'RUNNING', 'started_at': now(), 'run_id': run_id,
                              'history': history, 'spec': copy.deepcopy(original)}
                    state["steps"][key] = record
                    state['active_step'] = key
                    write_json(state_path, state)
                    # Recheck resolved paths immediately before each mutation, including symlinks.
                    validate_paths(plan, dict(resolved, steps=[step], verify=[]))
                    emit_event('STEP_STARTED', step=key, type=step['type'], logs=str(logs))
                    executed += 1
                    phase_started = time.monotonic()
                    try:
                        require_paths(step, step=key)
                        command_cwd = step.get('cwd', cwd)
                        if step['type'] in ('java_build', 'frontend_build'):
                            command_cwd = step['source']
                        elif step['type'] == 'download':
                            command_cwd = work
                        require_commands(step, command_cwd, step=key)
                        evidence = action(step, cwd, logs, backups, secrets, plan, cid)
                        require_paths(step, output=True, step=key, log=evidence.get('log'))
                    finally:
                        duration = time.monotonic() - phase_started
                        timing['steps_seconds'] += duration
                        record['duration_seconds'] = round(duration, 3)
                    record.update({"status": "SUCCESS", "finished_at": now(), "evidence": redact_data(evidence, secrets)})
                    if step.get('port_bindings'):
                        record['port_owners'] = {str(binding['port']): process_identity(binding['pid_file'])
                                                 for binding in step['port_bindings']}
                    write_json(state_path, state)
                    emit_event('STEP_SUCCEEDED', step=key, duration_seconds=record['duration_seconds'])
                    active_key = None
                # Recheck even previously completed components on every resume.
                state["verifications"][cid] = {}
                for check in resolved["verify"]:
                    state['active_step'] = cid + '/verify/' + check['id']
                    emit_event('VERIFY_STARTED', step=state['active_step'])
                    def progress(event, values):
                        state['verifications'][cid][check['id']] = values
                        state['updated_at'] = now()
                        if event != 'VERIFY_ATTEMPT_FINISHED':
                            write_json(state_path, state)
                        emit_event(event, component_id=cid, run_id=run_id, **values)
                    phase_started = time.monotonic()
                    try:
                        validate_paths(plan, dict(resolved, steps=[], verify=[check]))
                        require_paths(check)
                        require_commands(check, check.get('cwd', cwd), step=state['active_step'])
                        evidence = verify(check, cwd, logs, secrets, progress=progress)
                    except InstallError as exc:
                        state['verifications'][cid][check['id']] = redact_data(
                            {'status': 'FAILED', 'error': str(exc), 'details': exc.details}, secrets)
                        raise
                    finally:
                        timing['verification_seconds'] += time.monotonic() - phase_started
                    state["verifications"][cid][check["id"]] = redact_data(evidence, secrets)
                    write_json(state_path, state)
                    emit_event('VERIFY_SUCCEEDED', step=state['active_step'])
            state.pop('active_step', None)
            missing_outputs = checkpoint_output_issues(plan, state)
            if missing_outputs:
                raise InstallError('STEP_OUTPUT_MISSING', 'Retained step outputs are missing at delivery',
                                   {'missing_outputs': missing_outputs,
                                    'next_action': 'Restore the declared outputs before completing delivery'})
            state.update({"status": "SUCCESS", "finished_at": now()})
        except (Exception, KeyboardInterrupt) as exc:
            code = getattr(exc, "code", "EXECUTION_INTERRUPTED" if isinstance(exc, KeyboardInterrupt) else "EXECUTION_FAILED")
            blocked = ('PRECHECK_BLOCKED', 'RESUME_REQUIRED', 'NO_PREVIOUS_EXECUTION', 'RESUME_IDENTITY_CHANGED',
                       'COMPLETED_STEP_CHANGED', 'ACCEPTANCE_CHANGED', 'RESUME_ORDER_CHANGED', 'INTERRUPTED_STEP',
                       'CHECKPOINT_PLAN_MISMATCH', 'RESUME_OUTPUT_MISSING')
            waiting = ('DOWNLOAD_EXHAUSTED', 'DOWNLOAD_SOURCE_INVALID', 'BUILD_RETRY_EXHAUSTED',
                       'PACKAGE_RETRY_EXHAUSTED', 'TLS_CERTIFICATE_FAILED')
            if code in INTERRUPTION_CODES:
                status = 'INTERRUPTED'
            elif code in waiting:
                status = 'WAITING_USER'
            elif code in blocked:
                status = 'BLOCKED'
            else:
                status = 'NEEDS_AGENT_FIX' if code == 'NEEDS_AGENT_FIX' else 'FAILED'
            if not state_writable:
                # A rejected invocation must not rewrite the checkpoint it failed to resume.
                state = {'plan_id': plan['plan_id'], 'steps': {}, 'verifications': {},
                         'run_id': run_id, 'previous_run_id': previous_run}
            state.update({"status": status,
                          "finished_at": now(), "error": redact_data({"code": code, "message": str(exc),
                                                               "step": state.get('active_step'),
                                                               "details": getattr(exc, "details", {})}, secrets)})
            if active_key:
                state["steps"][active_key].update({"status": state["status"], "finished_at": now(), "error": state["error"]})
        if state["status"] == "SUCCESS":
            state.pop("error", None)
        state["updated_at"] = now()
        state.pop('active_step', None)
        if state_writable:
            write_json(state_path, state)
        result = {key: state[key] for key in ("plan_id", 'run_id', 'previous_run_id', "status", "steps", "verifications", "updated_at")}
        result['retired_steps'] = state.get('retired_steps', [])
        if "error" in state:
            result["error"] = state["error"]
        result["state_file"] = str(state_path)
        result["result_file"] = str(result_path)
        if readiness is not None:
            result['precheck'] = readiness
        delivered = redact_data(delivery(plan, state), secrets)
        delivery_path = work / 'reports' / 'delivery.json'
        write_json(delivery_path, delivered)
        write_json(run_dir / 'delivery.json', delivered)
        result['delivery_file'] = str(delivery_path)
        result['access'] = delivered['access']
        result['accepted_deviations'] = delivered['deviations']
        result['component_localization'] = delivered['component_localization']
        result['completion'] = delivered['completion']
        result['pending_acceptance'] = delivered['pending_acceptance']
        timing['elapsed_seconds'] = time.monotonic() - started
        result['timing'] = {key: round(value, 3) for key, value in timing.items()}
        result['timing'].update(executed_steps=executed, skipped_steps=skipped)
        write_json(result_path, result)
        write_json(run_dir / 'result.json', result)
        write_json(work / 'state' / 'last-attempt.json', {
            key: result[key] for key in ('run_id', 'status', 'updated_at', 'result_file', 'timing', 'error') if key in result})
        result['summary_file'] = write_result_summary(layout, result, delivered, run_dir, secrets)
        emit_event('EXECUTION_FINISHED', status=state['status'], result_file=str(result_path), run_id=run_id,
                   summary_file=result['summary_file'], timing=result['timing'])
        runtime.EVENT_FILE = None
        return result
