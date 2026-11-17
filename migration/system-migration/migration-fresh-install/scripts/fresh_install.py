#!/usr/bin/env python3
"""Entry point for the independent fresh-install skill."""
import argparse
from collections import Counter
import os
from pathlib import Path
import platform
import sys
import uuid

sys.dont_write_bytecode = True

from runtime import (InstallError, WORK_ROOT, exclusive_lock, execution_lock_held, initialize, inside, output,
                     read_json, task_directory, task_layout, task_work, write_json)
from intake import (analyze_inputs, confirm_analysis, confirmed_analysis, guide_text, import_inputs, inspect_input,
                    match_plan_analysis, review_analysis)
from execution import confirm_access, confirm_delivery, execute, resume_preview, run_delivery
from builds import decompile_archive
from plan import (check, confirm as confirm_scope, contract, fill_confirmed_scope, java_database_dependencies, new_plan,
                  ordered_components, review as review_scope, validate)
from packages import devkit_config, tool_config
from verification import probe, record_correction


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command")
    init = commands.add_parser('init', help='Create the fixed task layout before any material analysis')
    init.add_argument('--task-id', default='fresh-' + uuid.uuid4().hex[:12])
    intake_copy = commands.add_parser('import-inputs', help='Copy explicitly submitted external materials into task inputs')
    intake_copy.add_argument('--task-id', required=True)
    intake_copy.add_argument('--path', action='append', required=True)
    intake_copy.add_argument('--batch', default='batch-' + uuid.uuid4().hex[:8])
    commands.add_parser('devkit-config', help='Show the explicit version and configured download sources')
    tools = commands.add_parser('tool-config', help='Show configured tool versions and sources')
    tools.add_argument('--tool', choices=('devkit', 'vineflower'), help='Show only the selected tool')
    intake = commands.add_parser("analyze-inputs", help="Aggregate mixed deployment text and actual material paths")
    intake.add_argument("--text", default="", help="Deployment requirements from the current task context")
    intake.add_argument("--text-file", help="UTF-8 plain text requirements; use --path for PDF/DOCX documents")
    intake.add_argument("--path", action="append", default=[], help="Actual material path or filename; repeat for mixed inputs")
    intake.add_argument("--base-dir", action="append", default=[], help="Known task input directory; repeat for multiple scopes")
    intake.add_argument("--unpack-to", help="Task-specific root for independent archive extraction directories")
    intake.add_argument("--out", help="Write this batch's material inventory and path evidence as JSON")
    inspect = commands.add_parser("inspect", help="Inventory a trusted ZIP/TAR, directory, JAR or WAR")
    inspect.add_argument("path")
    inspect.add_argument("--unpack-to")
    inspect.add_argument("--out")
    guide = commands.add_parser("read-guide", help="Extract TXT/Markdown/DOCX/PDF text for Agent analysis")
    guide.add_argument('--path', required=True)
    guide.add_argument("--out")
    intake_review = commands.add_parser('review-analysis', help='Save the analysis to present to the user before planning')
    intake_review.add_argument('--task-id', required=True)
    intake_review.add_argument('--analysis', required=True)
    intake_confirm = commands.add_parser('confirm-analysis', help='Record the actual reply and selected localization routes')
    intake_confirm.add_argument('--task-id', required=True)
    intake_confirm.add_argument('--review-id', required=True)
    intake_confirm.add_argument('--response-file', required=True)
    intake_confirm.add_argument('--response-ref', required=True)
    intake_confirm.add_argument('--select', action='append', default=[], metavar='COMPONENT_ID=OPTION_ID')
    prepare = commands.add_parser('java-decompile', help='Prepare editable Java sources for a confirmed database replacement')
    prepare.add_argument('--task-id', required=True)
    prepare.add_argument('--component', required=True, help='Java component ID from the confirmed analysis')
    prepare.add_argument('--package', required=True, help='Absolute path of the task-local original JAR/WAR')
    prepare.add_argument('--out', help='New preparation directory under the task work directory')
    prepare.add_argument('--vineflower', help='Task-local Vineflower JAR, or use the pinned release')
    prepare.add_argument('--java', default='java', help='Java 17+ launcher')
    prepare.add_argument('--classpath', action='append', default=[], help='Additional task-local dependency JAR; repeat as needed')
    prepare.add_argument('--only', action='append', default=[], help='Application class path prefix to decompile; repeat as needed')
    prepare.add_argument('--timeout', type=int, default=1800)
    build = commands.add_parser("plan", help="Normalize an Agent-authored concrete deployment specification")
    build.add_argument("--spec", required=True)
    build.add_argument("--out")
    build.add_argument("--workspace")
    build.add_argument('--summary', action='store_true', help='Print only the plan location and component count')
    for name in ("validate", "precheck", "readiness", "resume-preview", "review", "execute", 'confirm-scope', 'probe', 'record-probe-correction'):
        command = commands.add_parser(name)
        command.add_argument("--plan", required=True)
        if name in ('precheck', 'readiness', 'execute', 'review'):
            command.add_argument('--summary', action='store_true', help='Print status, blockers and evidence locations')
        if name == 'resume-preview':
            command.add_argument('--retry-interrupted', action='store_true')
        if name in ('precheck', 'readiness', 'resume-preview'):
            command.add_argument('--env-file', help='Task-local 0600 KEY=VALUE file, loaded without shell evaluation')
        elif name == "execute":
            command.add_argument("--yes", action="store_true", help="Confirm execution of this reviewed concrete plan")
            command.add_argument("--resume", action="store_true")
            command.add_argument("--retry-interrupted", action="store_true")
            command.add_argument("--dry-run", action="store_true")
            command.add_argument('--env-file', help='Existing task-local KEY=VALUE file, mode 0600; never print its content')
        elif name == 'confirm-scope':
            command.add_argument('--response-file', required=True, help='Actual user reply/request copied into the task; never invent a reply')
            command.add_argument('--response-ref', required=True, help='Reference to that real user reply/request')
            command.add_argument('--facts-confirmed', action='store_true')
            command.add_argument('--routes-confirmed', action='store_true')
            command.add_argument('--acceptance-change', action='append', default=[], metavar='COMPONENT_ID/CHECK_ID',
                                 help='Record a real user decision for an explicitly reviewed change to an existing check')
        elif name in ('probe', 'record-probe-correction'):
            command.add_argument('--component', required=True)
            command.add_argument('--check', required=True)
            if name == 'probe':
                command.add_argument('--out', required=True)
                command.add_argument('--env-file', help='Task-local 0600 KEY=VALUE file for the probe')
                command.add_argument('--run-command', action='store_true', help='Run this exact reviewed and authorized command check')
            else:
                command.add_argument('--evidence-file', required=True)
                command.add_argument('--source-ref', required=True)
                command.add_argument('--reason', required=True)
    access = commands.add_parser('confirm-access', help='Record real client access confirmation for a successful run')
    access.add_argument('--entry', required=True, type=int, help='Entry number in this run delivery')
    outcome = commands.add_parser('confirm-outcome', help='Record a verified manual business outcome for a successful run')
    outcome.add_argument('--outcome', required=True, help='Pending manual outcome ID from this run')
    for record in (access, outcome):
        record.add_argument('--task-id', required=True)
        record.add_argument('--run-id', required=True)
        record.add_argument('--response-file', required=True)
        record.add_argument('--response-ref', required=True)
    status = commands.add_parser("status", help="Locate a task and read its execution status")
    lookup = status.add_mutually_exclusive_group(required=True)
    lookup.add_argument("--task-id", help="Existing task ID returned by init")
    lookup.add_argument("--workspace", help="Absolute work directory of the task")
    status.add_argument('--summary', action='store_true', help='Print current progress without the saved plan or step specifications')
    commands.add_parser("target-info", help="Read target OS/architecture only")
    return root


def brief(result):
    keys = ('status', 'completion', 'task_id', 'plan_id', 'workspace', 'active_step', 'run_id', 'previous_run_id',
            'execution_active', 'has_checkpoint', 'default_plan_file', 'state_file', 'result_file',
            'delivery_file', 'summary_file', 'progress_file', 'updated_at', 'last_attempt', 'latest_run_id', 'execution_state_status',
            'error', 'pending_acceptance', 'successful_run_id',
            'timing', 'diagnostics_only', 'review_file', 'scope_confirmation_required', 'acceptance_changes')
    summary = {key: result[key] for key in keys if key in result}
    precheck = result.get('precheck', result)
    if 'checks' in precheck:
        summary['check_counts'] = dict(Counter(item['status'] for item in precheck['checks']))
        summary['blockers'] = [item for item in precheck['checks'] if item['status'] == 'FAIL']
    if 'steps' in result:
        summary['step_counts'] = dict(Counter(item['status'] for item in result['steps'].values()))
    return summary


def main(argv=None):
    root = parser()
    args = root.parse_args(argv)
    try:
        # The skill installation directory is read-only; all task operations run here.
        if args.command not in ('status', 'devkit-config', 'tool-config'):
            inside(WORK_ROOT).mkdir(parents=True, exist_ok=True)
            os.chdir(str(WORK_ROOT))
        if args.command == 'init':
            result = dict(initialize(args.task_id), status='INITIALIZED')
        elif args.command == 'import-inputs':
            layout = initialize(args.task_id)
            if not args.batch or Path(args.batch).name != args.batch or args.batch in ('.', '..'):
                raise InstallError('INPUT_BATCH_INVALID', 'Use a concrete batch directory name')
            result = import_inputs(args.path, Path(layout['inputs']) / args.batch)
            write_json(Path(layout['work']) / 'control' / (args.batch + '-import.json'), result)
        elif args.command == 'devkit-config':
            result = devkit_config()
        elif args.command == 'tool-config':
            result = tool_config(args.tool)
        elif args.command == "analyze-inputs":
            out = inside(args.out, task_work(args.out)) if args.out else None
            parts = [args.text] if args.text else []
            if args.text_file:
                parts.append(inside(args.text_file).read_text(encoding="utf-8-sig"))
            result = analyze_inputs("\n\n".join(parts), args.path, args.base_dir, args.unpack_to)
            if out is not None:
                write_json(out, result)
        elif args.command == "inspect":
            out = inside(args.out, task_work(args.path)) if args.out else None
            result = inspect_input(args.path, args.unpack_to)
            if out is not None:
                write_json(out, result)
        elif args.command == "read-guide":
            out = inside(args.out, task_work(args.path)) if args.out else None
            text = guide_text(args.path)
            if not text.strip():
                raise InstallError("GUIDE_EMPTY", "No readable text; provide a text-based deployment guide")
            result = {"path": str(inside(args.path)), "text": text,
                      "next_action": "Merge this document with the request and other materials before deriving the deployment scope"}
            if out is not None:
                write_json(out, result)
        elif args.command == 'review-analysis':
            result = review_analysis(args.task_id, args.analysis)
        elif args.command == 'confirm-analysis':
            result = confirm_analysis(args.task_id, args.review_id, args.response_file, args.response_ref, args.select)
        elif args.command == 'java-decompile':
            layout = task_layout(args.task_id)
            work = Path(layout['work'])
            with exclusive_lock(work):
                receipt = confirmed_analysis(args.task_id)
                replacements = {cid for cid, choice in receipt['choices'].items() if choice['mode'] == 'replace'}
                consumers = java_database_dependencies(receipt['summary']['components'], replacements)
                if not any(args.component in apps for apps in consumers.values()):
                    raise InstallError('JAVA_SQL_ROUTE_REQUIRED', 'Select the confirmed Java consumer of a replaced database')
                destination = args.out or work / 'applications' / args.component / 'sql-prepared'
                result = decompile_archive(args.package, destination, work, args.component, vineflower=args.vineflower,
                                           java=args.java, classpath=args.classpath, only=args.only, timeout=args.timeout)
        elif args.command == "target-info":
            release = {}
            if Path("/etc/os-release").is_file():
                for line in Path("/etc/os-release").read_text().splitlines():
                    if "=" in line and not line.startswith("#"):
                        key, value = line.split("=", 1)
                        release[key] = value.strip('"')
            result = {"os": platform.system(), "arch": platform.machine(), "release": release,
                      "python": platform.python_version(), "uid": os.geteuid()}
        elif args.command == "plan":
            spec_path = inside(args.spec)
            layout = task_layout(task_directory(spec_path).name)
            out = inside(args.out or layout['plan'], layout['task_root'])
            with exclusive_lock(layout['work']):
                spec = read_json(spec_path)
                if not isinstance(spec, dict):
                    raise InstallError('INVALID_INPUT', 'Deployment spec must be an object')
                spec.setdefault('plan_id', layout['task_id'])
                if spec['plan_id'] != layout['task_id']:
                    raise InstallError('TASK_ID_MISMATCH', 'Spec plan_id must match its task directory')
                receipt = confirmed_analysis(layout['task_id'])
                fill_confirmed_scope(spec, receipt)
                result = new_plan(spec, args.workspace)
                result['analysis_confirmation_id'] = receipt['confirmation_id']
                contract(result)
                match_plan_analysis(result, receipt)
                write_json(out, result)
            if args.summary:
                result = {'status': 'PLANNED', 'plan_id': result['plan_id'], 'plan_file': str(out),
                          'component_count': len(result['components'])}
        elif args.command in ("validate", "review", "precheck", "readiness", "resume-preview", "execute", 'confirm-scope', 'probe', 'record-probe-correction'):
            plan_file = inside(args.plan)
            plan = validate(read_json(plan_file))
            inside(plan_file, task_layout(plan['plan_id'])['task_root'])
            if args.command != 'validate':
                contract(plan)
                match_plan_analysis(plan)
            if args.command in ('execute', 'precheck', 'readiness', 'resume-preview', 'probe') and args.env_file:
                env_path = inside(args.env_file, task_layout(plan['plan_id'])['task_root'])
                if env_path.stat().st_mode & 0o077:
                    raise InstallError('ENV_FILE_PERMISSIONS', 'Environment file must be accessible only to its owner (0600)')
                import re
                for line in env_path.read_text(encoding='utf-8').splitlines():
                    if not line.strip() or line.lstrip().startswith('#'):
                        continue
                    key, separator, value = line.partition('=')
                    key, value = key.strip(), value.strip()
                    if not separator or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
                        raise InstallError('ENV_FILE_FORMAT', 'Use literal KEY=VALUE lines, without shell expressions')
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                        value = value[1:-1]
                    os.environ[key] = value
            if args.command == "validate":
                result = {"status": "VALID", "plan_id": plan["plan_id"]}
                try:
                    contract(plan)
                    match_plan_analysis(plan)
                    result['scope_status'] = 'READY_FOR_REVIEW'
                except InstallError as exc:
                    result.update(scope_status='INCOMPLETE', scope_error=str(exc))
            elif args.command == "review":
                with exclusive_lock(plan['target']['workspace']):
                    result = review_scope(plan)
            elif args.command == 'confirm-scope':
                with exclusive_lock(plan['target']['workspace']):
                    result = confirm_scope(plan, args.response_file, args.response_ref, args.facts_confirmed,
                                           args.routes_confirmed, args.acceptance_change)
            elif args.command == 'probe':
                result = probe(plan, args.component, args.check, args.out, args.run_command)
            elif args.command == 'record-probe-correction':
                result = record_correction(plan, args.component, args.check, args.evidence_file, args.source_ref, args.reason)
            elif args.command == "precheck":
                result = check(plan)
            elif args.command == 'readiness':
                result = check(plan, diagnostics=True)
            elif args.command == 'resume-preview':
                result = resume_preview(plan, args.retry_interrupted)
            elif args.dry_run:
                result = {"status": "DRY_RUN", "precheck": check(plan),
                          "execution_order": [c["id"] for c in ordered_components(plan)], "plan": plan}
            else:
                result = execute(plan, args.yes, args.resume, args.retry_interrupted)
        elif args.command == 'confirm-access':
            result = confirm_access(args.task_id, args.run_id, args.entry, args.response_file, args.response_ref)
        elif args.command == 'confirm-outcome':
            result = confirm_delivery(args.task_id, args.run_id, args.response_file, args.response_ref, outcome_id=args.outcome)
        elif args.command == "status":
            task_id = args.task_id if args.task_id is not None else task_directory(args.workspace).name
            layout = task_layout(task_id)
            work = Path(layout['work'])
            if args.workspace is not None and Path(args.workspace).expanduser() != work:
                raise InstallError('TASK_WORKSPACE_REQUIRED', 'Use the exact work path of the task')
            if not work.is_dir():
                raise InstallError('TASK_NOT_FOUND', 'No task workspace for ' + task_id)
            state = inside(layout['state'], work)
            has_checkpoint = state.is_file()
            result = read_json(state) if has_checkpoint else {'status': 'NOT_STARTED'}
            if result.get('plan_id', task_id) != task_id:
                raise InstallError('TASK_ID_MISMATCH', 'Execution state belongs to another task')
            attempt = inside(work / 'state' / 'last-attempt.json', work)
            latest_run = result.get('run_id')
            if result['status'] == 'SUCCESS':
                result['successful_run_id'] = latest_run
            if attempt.is_file():
                result['last_attempt'] = read_json(attempt)
                # The latest rejected invocation has no permission to rewrite the checkpoint.
                if result['last_attempt']['run_id'] != result.get('run_id') and result['last_attempt']['updated_at'] >= result.get('updated_at', ''):
                    result['execution_state_status'] = result['status']
                    result['status'] = result['last_attempt']['status']
                    latest_run = result['last_attempt']['run_id']
                    result.pop('error', None)
                    if 'error' in result['last_attempt']:
                        result['error'] = result['last_attempt']['error']
                if latest_run == result['last_attempt']['run_id'] and 'timing' in result['last_attempt']:
                    result['timing'] = result['last_attempt']['timing']
            if latest_run:
                directory = inside(Path(layout['runs']) / latest_run, layout['runs'])
                result['latest_run_id'] = latest_run
                result['progress_file'] = str(inside(directory / 'progress.jsonl', directory))
                result['result_file'] = str(inside(directory / 'result.json', directory))
                summary_file = inside(directory / 'summary.md', directory)
                if summary_file.is_file():
                    result['summary_file'] = str(summary_file)
                delivered, path = run_delivery(layout, latest_run)
                if delivered is not None:
                    result.update(completion=delivered['completion'], pending_acceptance=delivered['pending_acceptance'],
                                  delivery_file=str(path))
            result.update(task_id=task_id, task_root=layout['task_root'], workspace=str(work),
                          default_plan_file=layout['plan'], state_file=str(state), has_checkpoint=has_checkpoint,
                          execution_active=execution_lock_held(work))
        else:
            root.print_help()
            return 2
        concise = getattr(args, 'summary', False) and args.command != 'plan'
        output(brief(result) if concise else result)
        if result.get("status") == "NEEDS_AGENT_FIX":
            return 3
        if result.get('status') == 'WAITING_USER':
            return 4
        return 1 if result.get('status') in ('FAILED', 'BLOCKED', 'INTERRUPTED') or result.get('precheck', {}).get('status') == 'BLOCKED' else 0
    except Exception as exc:
        code = getattr(exc, 'code', 'INVALID_INPUT')
        waiting = code in ('DEPLOYMENT_SCOPE_INCOMPLETE', 'SCOPE_CONFIRMATION_REQUIRED', 'SCOPE_CONFIRMATION_STALE',
                           'PROBE_CONFIRMATION_REQUIRED',
                           'REVIEW_REQUIRED', 'INPUT_ANALYSIS_REQUIRED', 'INPUT_ANALYSIS_STALE',
                           'INPUT_ANALYSIS_CONFIRMATION_REQUIRED', 'INPUT_ANALYSIS_INCOMPLETE',
                           'LOCALIZATION_SELECTION_REQUIRED', 'DOWNLOAD_EXHAUSTED',
                           'DOWNLOAD_SOURCE_INVALID', 'TLS_CERTIFICATE_FAILED', 'CLIENT_ACCESS_EVIDENCE_REQUIRED')
        result = {"status": 'WAITING_USER' if waiting else "FAILED", "code": code,
                  "message": str(exc), "details": getattr(exc, "details", {})}
        output(result)
        return 4 if waiting else (3 if result["code"] == "NEEDS_AGENT_FIX" else 1)


if __name__ == "__main__":
    sys.exit(main())
