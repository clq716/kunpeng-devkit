#!/usr/bin/env python3
"""Deployment plan, scope confirmation, readiness and target precheck."""
import copy
import ipaddress
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import subprocess
import uuid
from urllib.parse import urlsplit

from runtime import (GROUPS, INTERRUPTION_CODES, SKILL_ROOT, TASK_ID, WORK_ROOT, InstallError,
                     absolute, command_available, component_directory, inherited_environment, inside, now,
                     owns_listen_port, plan_tokens, read_json, required_environment, resolve, secret_values,
                     task_layout, validate_paths, write_json)
from intake import match_plan_analysis, replacement_required
from builds import JAVA_ARCHIVES, compiler, configuration, java_build_tools, member_path, repack_inputs
from packages import cached_download, shared_tool_package

ACTIONS = {"command", "copy", "write", "patch", "pkg_mig", "java_build", "java_repack", "frontend_build",
           "download", "package_install", "devkit_install"}
CHECKS = {"command", "version", "http", "tcp", "file"}


def require(condition, message):
    if not condition:
        raise InstallError("INVALID_PLAN", message)


def identifier(value, location):
    require(isinstance(value, str) and bool(TASK_ID.match(value)), location + " needs an identifier")


def command_shape(value, location):
    argv = value.get("argv")
    require(isinstance(argv, list) and bool(argv) and all(isinstance(x, str) and x for x in argv),
            location + ".argv must be a nonempty string array")


def positive(value, location):
    require(isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0,
            location + " must be positive")


def ordered_components(plan):
    components = plan["components"]
    by_id = {item["id"]: item for item in components}
    result, visiting, done = [], set(), set()

    def visit(key):
        require(key in by_id, "Unknown dependency: " + key)
        require(key not in visiting, "Dependency cycle involving " + key)
        if key in done:
            return
        visiting.add(key)
        for dependency in by_id[key].get("depends_on", []):
            visit(dependency)
        visiting.remove(key)
        done.add(key)
        result.append(by_id[key])
    for component in components:
        visit(component["id"])
    return result


def java_database_dependencies(components, replacement_ids):
    """Find the Java consumers of each database with a confirmed replacement route."""
    databases = {component['id'] for component in components
                 if component['kind'] == 'database' and component['id'] in replacement_ids}
    if not databases:
        return {}
    dependencies, consumers = {}, {}
    for component in ordered_components({'components': components}):
        cid = component['id']
        direct = set(component.get('depends_on', []))
        dependencies[cid] = direct.union(*(dependencies[parent] for parent in direct))
        if component['kind'] == 'java':
            for database in sorted(dependencies[cid] & databases):
                consumers.setdefault(database, []).append(cid)
    return consumers


def validate(plan):
    require(isinstance(plan, dict), "Plan must be an object")
    require(plan.get("schema_version") == "1.0", "schema_version must be 1.0")
    require(plan.get("scenario") == "FRESH_INSTALL", "scenario must be FRESH_INSTALL")
    identifier(plan.get("plan_id"), "plan_id")
    target = plan.get("target")
    require(isinstance(target, dict), "target must be an object")
    require(target.get("os") == "linux", "target.os must be linux")
    require(target.get("arch") in ("aarch64", "arm64"), "target.arch must be aarch64/arm64")
    require(isinstance(target.get("workspace"), str) and Path(target["workspace"]).is_absolute(),
            "target.workspace must be an absolute path")
    require("${" not in target["workspace"], "workspace cannot contain variables")
    require(inside(target['workspace']) == Path(task_layout(plan['plan_id'])['work']),
            'target.workspace must be the fixed root/<plan_id>/work path')
    changes = plan.get('system_changes', [])
    require(isinstance(plan.get('pending_decisions', []), list), 'pending_decisions must be an array')
    require(isinstance(changes, list), 'system_changes must be an array')
    for change in changes:
        require(isinstance(change, dict) and isinstance(change.get('path'), str) and
                Path(change['path']).is_absolute() and bool(change.get('reason')),
                'system_changes needs an exact absolute path and reason')
        p = Path(change['path'])
        require(p.parent != p and any(str(p).startswith(prefix) for prefix in ('/etc/', '/usr/lib/systemd/system/')),
                'system_changes lists exact system integration files; use external_install_roots for component deployment directories')
        require('${' not in str(p) and '..' not in p.parts, 'system_changes paths must be concrete')
    if 'devkit_config' in plan:
        settings = plan['devkit_config']
        require(isinstance(settings, dict), 'devkit_config must be an object')
        for field in ('version', 'archive_name', 'directory', 'executable'):
            require(isinstance(settings.get(field), str) and settings[field] and Path(settings[field]).name == settings[field]
                    and settings[field] not in ('.', '..'), 'Invalid devkit_config.' + field)
        require(settings['executable'] in ('ai-migration', 'devkit'), 'Use the explicitly configured top-level launcher')
        require(settings['version'] in settings['directory'] and settings['version'] in settings['archive_name'],
                'DevKit version, archive name and extracted directory must agree')
        require(isinstance(settings.get('download_urls'), list) and len(settings['download_urls']) <= 3 and
                all(isinstance(url, str) and url.startswith(('http://', 'https://')) for url in settings['download_urls']),
                'DevKit needs zero to three explicit HTTP(S) download sources')
    budget_ids = set()
    inputs = plan.get("inputs", [])
    require(isinstance(inputs, list), "inputs must be an array")
    input_ids = set()
    for item in inputs:
        require(isinstance(item, dict), "input must be an object")
        identifier(item.get("id"), "input.id")
        require(item["id"] not in input_ids, "Duplicate input: " + item["id"])
        input_ids.add(item["id"])
        require(isinstance(item.get("path"), str) and Path(item["path"]).is_absolute(),
                "input.path must be absolute")
        require("${" not in item["path"], "input.path cannot contain variables")
        inside(item['path'], task_layout(plan['plan_id'])['inputs'])
    components = plan.get("components")
    require(isinstance(components, list) and bool(components), "components must be a nonempty array")
    ids = set()
    for component in components:
        require(isinstance(component, dict), "component must be an object")
        cid = component.get("id")
        identifier(cid, "component.id")
        require(cid not in ids, "Duplicate component: " + cid)
        ids.add(cid)
        require(component.get("kind") in GROUPS, "Unknown component kind: " + str(component.get("kind")))
        require(isinstance(component.get('env', {}), dict) and all(isinstance(k, str) and isinstance(v, str)
                for k, v in component.get('env', {}).items()), 'component.env must map string names to string values')
        for field in ("provides_commands",):
            require(isinstance(component.get(field, []), list) and
                    all(isinstance(x, str) and x for x in component.get(field, [])), field + " must be a string array")
        require(isinstance(component.get("required_free_ports", []), list) and
                all(isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 65535
                    for x in component.get("required_free_ports", [])),
                "required_free_ports must contain ports from 1..65535")
        deps = component.get("depends_on", [])
        require(isinstance(deps, list) and all(isinstance(x, str) for x in deps), "depends_on must be a string array")
        steps = component.get("steps")
        require(isinstance(steps, list) and bool(steps), cid + ".steps must be nonempty")
        checks = component.get("verify")
        require(isinstance(checks, list) and bool(checks), cid + ".verify must contain acceptance checks")
        step_ids = set()
        for step in steps + checks:
            require(isinstance(step, dict), cid + " step/check must be an object")
            sid = step.get("id")
            identifier(sid, cid + ".step.id")
            require(sid not in step_ids, cid + " duplicate step/check id: " + sid)
            step_ids.add(sid)
            positive(step.get("timeout", 1800), cid + "." + sid + ".timeout")
            require(isinstance(step.get('env', {}), dict) and all(isinstance(k, str) and isinstance(v, str)
                    for k, v in step.get('env', {}).items()), 'env must map string names to string values')
            for declaration in ('requires_commands', 'required_files', 'required_dirs'):
                require(isinstance(step.get(declaration, []), list) and all(isinstance(x, str) and x for x in step.get(declaration, [])),
                        cid + '/' + sid + ': ' + declaration + ' must be a string array')
        for step in steps:
            action = step.get("type")
            require(action in ACTIONS, "Unknown action: " + str(action))
            if action == "command":
                command_shape(step, cid + "." + step["id"])
                command_text = ' '.join(step['argv'])
                require(not re.search(r'(^|[\s;&|])(?:/[^\s;&|]+/)?(?:curl|wget)(?:\s|$)', command_text),
                        'Package downloads must use a budgeted download action')
                require(not re.search(r'\b(?:dnf|yum|apt-get|zypper)\b[^;&|]*\binstall\b', command_text),
                        'System packages must use the budgeted package_install action')
            if action in ('download', 'package_install', 'devkit_install'):
                aid = step.get('artifact_id', 'devkit-ai-migration' if action == 'devkit_install' else None)
                identifier(aid, cid + '.' + step['id'] + '.artifact_id')
                require(aid not in budget_ids, 'Duplicate artifact_id: ' + aid)
                budget_ids.add(aid)
                maximum = step.get('max_attempts', 3)
                require(isinstance(maximum, int) and not isinstance(maximum, bool) and 1 <= maximum <= 3,
                        'Downloads allow at most 3 attempts per artifact per task')
            if action == 'download':
                require(isinstance(step.get('destination'), str), 'download.destination is required')
                require(bool(step.get('manual_file')) or bool(step.get('urls')), 'download needs urls or manual_file')
                require(isinstance(step.get('urls', []), list) and len(step.get('urls', [])) <= 3,
                        'download.urls contains at most 3 reviewed sources')
                require(all(isinstance(url, str) and url.startswith(('https://', 'http://')) for url in step.get('urls', [])),
                        'download URLs must use HTTP(S)')
                positive(step.get('connect_timeout', 10), 'download.connect_timeout')
            if action == 'package_install':
                require(step.get('manager') in ('apt-get', 'dnf', 'yum', 'zypper'), 'Unsupported package manager')
                require(isinstance(step.get('packages'), list) and bool(step['packages']) and
                        all(isinstance(p, str) and p and not p.startswith('-') for p in step['packages']),
                        'package_install.packages must list concrete package names')
            if action == 'pkg_mig':
                require(Path(step.get('devkit', '')).name in ('ai-migration', 'devkit'),
                        'pkg_mig.devkit must be an explicitly configured top-level ai-migration/devkit launcher')
            if action == 'devkit_install':
                require('devkit_config' in plan, 'devkit_install needs a frozen devkit_config in the plan')
            for declaration in ('provides_commands', 'provides_files', 'provides_dirs'):
                require(isinstance(step.get(declaration, []), list) and
                        all(isinstance(value, str) and value for value in step.get(declaration, [])),
                        declaration + ' must be an explicit string array')
            transient = step.get('transient_outputs', [])
            outputs = step.get('provides_files', []) + step.get('provides_dirs', [])
            require(isinstance(transient, list) and all(path in outputs for path in transient),
                    'transient_outputs must use paths declared in provides_files or provides_dirs')
            bindings = step.get('port_bindings', [])
            require(isinstance(bindings, list) and all(
                isinstance(item, dict) and isinstance(item.get('port'), int) and not isinstance(item['port'], bool)
                and item['port'] in component.get('required_free_ports', [])
                and item.get('pid_file') in step.get('provides_files', [])
                for item in bindings), 'port_bindings needs required_free_ports and a declared PID-file output')
            require(len({item['port'] for item in bindings}) == len(bindings), 'Duplicate port_bindings in one step')
            fields = {"copy": ("source", "destination"), "write": ("path", "content"),
                      "patch": ("path", "old", "new"), "pkg_mig": ("package", "devkit"),
                      "java_build": ("source", "tool", "artifact", "output"),
                      "java_repack": ("package", "source", "output"),
                      "frontend_build": ("source", "artifact", "output")}.get(action, ())
            for field in fields:
                require(isinstance(step.get(field), str) and (bool(step[field]) or field in ("content", "new")),
                        cid + "." + step["id"] + "." + field + " is required")
            path_fields = {"command": ("cwd",), "copy": ("source", "destination"), "write": ("path",),
                           "patch": ("path",), "pkg_mig": ("package",), "java_build": ("source", "output"),
                           "java_repack": ("package", "source", "output"),
                           "frontend_build": ("source", "output")}.get(action, ())
            for field in path_fields:
                if field in step:
                    require(step[field].startswith(("/", "${work}", "${component}", "${input.", "${env.")),
                            cid + "." + step["id"] + "." + field + " must resolve to an absolute path")
            if "mode" in step:
                require(isinstance(step["mode"], str) and bool(re.match(r"^0?[0-7]{3,4}$", step["mode"])),
                        "mode must be an octal string such as 0644 or 0755")
            if action == 'write' and re.search(r'\$\{env\.[^}]*?(?:PASSWORD|TOKEN|KEY|SECRET)[^}]*\}', step['content'], re.I):
                require(int(step.get('mode', '0644'), 8) & 0o007 == 0,
                        'Credential-bearing configuration must not be readable by other users; set mode 0600/0640')
            if action == "java_build":
                require(step["tool"] in ("maven", "gradle"), "java_build.tool must be maven/gradle")
            if action == 'java_repack':
                for field in ('sources', 'resources', 'classpath'):
                    values = step.get(field, [])
                    require(isinstance(values, list) and all(isinstance(value, str) and value for value in values)
                            and len(values) == len(set(values)), 'java_repack.' + field + ' must list distinct paths')
                for source_file in step.get('sources', []):
                    require(member_path(source_file).suffix == '.java', 'java_repack.sources must list edited .java files')
                for resource in step.get('resources', []):
                    member_path(resource)
                libraries = step.get('libraries', [])
                require(isinstance(libraries, list) and all(isinstance(item, dict)
                        and all(isinstance(item.get(key), str) and item[key] for key in ('entry', 'source'))
                        for item in libraries), 'java_repack.libraries must list entry/source pairs')
                entries = [member_path(item['entry']) for item in libraries]
                require(len(entries) == len(set(entries)), 'java_repack.libraries must list distinct entries')
                require(step.get('sources') or step.get('resources') or libraries,
                        'java_repack requires edited sources, resources or replacement libraries')
            if action in ("java_build", "frontend_build"):
                require(not Path(step["artifact"]).is_absolute() and ".." not in Path(step["artifact"]).parts,
                        "Build artifact must be an explicit path relative to the source directory")
                if action == 'frontend_build':
                    require(step.get('package_manager', 'npm') in ('npm', 'pnpm', 'yarn'), 'Unsupported package_manager')
                    env = step.get('env', {})
                    require(env.get('NODE_ENV') != 'production' and env.get('npm_config_production') not in ('true', '1')
                            and env.get('npm_config_omit') != 'dev',
                            'Frontend build must install devDependencies')
                args = step.get("args", [])
                require(isinstance(args, list) and all(isinstance(x, str) for x in args), "build args must be a string array")
            if action == "patch":
                require(bool(step["old"]), "patch.old must not be empty")
                require(isinstance(step.get("count", 1), int) and step.get("count", 1) > 0, "patch.count must be positive")
            if action == "pkg_mig":
                positive(step.get("timeout_minutes", 60), "pkg_mig.timeout_minutes")
                require(isinstance(step.get("timeout_minutes", 60), int), "timeout_minutes must be an integer")
            require(isinstance(step.get("env", {}), dict) and
                    all(isinstance(k, str) and isinstance(v, str) for k, v in step.get("env", {}).items()),
                    "env must map string names to string values")
        for check in checks:
            kind = check.get("type")
            require(kind in CHECKS, "Unknown verification type: " + str(kind))
            positive(check.get("attempts", 10), "check.attempts")
            require(isinstance(check.get("attempts", 10), int) and not isinstance(check.get('attempts', 10), bool)
                    and check.get('attempts', 10) >= 1, "check.attempts must be a positive integer")
            positive(check.get("interval", 1), "check.interval")
            positive(check.get('total_timeout', check.get('attempts', 10) * (check.get('timeout', 10) + check.get('interval', 1))),
                     'check.total_timeout')
            require(isinstance(check.get('after_steps', []), list) and all(isinstance(ref, str) for ref in check.get('after_steps', [])),
                    'check.after_steps must list component/step producer references')
            if 'retry_on' in check:
                require(kind in ('http', 'version') and check['retry_on'] in ('unavailable', 'any_failure'),
                        'check.retry_on for http/version must be unavailable or any_failure')
            for field in ("body_regex", "stdout_regex"):
                if field in check:
                    require(isinstance(check[field], str), field + " must be a string")
                    try:
                        re.compile(check[field])
                    except re.error as exc:
                        raise InstallError("INVALID_PLAN", "Invalid {}: {}".format(field, exc))
            if kind in ('command', 'version'):
                command_shape(check, cid + "." + check["id"])
            if kind == 'version':
                require(isinstance(check.get('expected'), str) and bool(check['expected']), 'version.expected is required')
                require(isinstance(check.get('version_regex'), str), 'version.version_regex is required')
                try:
                    require(re.compile(check['version_regex']).groups >= 1, 'version_regex needs capture group 1')
                except re.error as exc:
                    raise InstallError('INVALID_PLAN', 'Invalid version_regex: ' + str(exc))
            if kind in ("http", "file"):
                field = "url" if kind == "http" else "path"
                require(isinstance(check.get(field), str) and bool(check[field]), "Missing " + field)
            if kind == "http":
                require(check["url"].startswith(("http://", "https://")), "HTTP verification needs an HTTP(S) URL")
                response_kind = check.get('response_kind', 'text')
                require(response_kind in ('text', 'json', 'image', 'binary'), 'HTTP response_kind must be text/json/image/binary')
                if response_kind == 'text':
                    require(bool(check.get('body_contains')) or bool(check.get('body_regex')),
                            'Text HTTP acceptance needs a concrete body condition')
                elif response_kind == 'json':
                    require(isinstance(check.get('json_assertions'), list) and bool(check['json_assertions']), 'JSON acceptance needs typed assertions')
                    for assertion in check['json_assertions']:
                        require(isinstance(assertion, dict) and isinstance(assertion.get('path'), list) and
                                all(isinstance(p, (str, int)) and not isinstance(p, bool) for p in assertion['path']) and
                                ('equals' in assertion or assertion.get('nonempty') is True),
                                'json_assertions need a key/index path and equals/nonempty')
                else:
                    require(isinstance(check.get('content_type'), str) and check['content_type'] and
                            isinstance(check.get('min_bytes'), int) and check['min_bytes'] > 0,
                            'Binary/image acceptance needs a MIME type and positive min_bytes')
                    if response_kind == 'image':
                        require(check['content_type'].lower() in ('image/jpeg', 'image/png', 'image/gif', 'image/webp'),
                                'Use a supported explicit image MIME type')
                    else:
                        require(bool(check.get('body_magic_hex')), 'Binary acceptance needs a declared signature')
                require(check.get('method', 'GET') in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'),
                        'Declare an HTTP method')
                if 'body_magic_hex' in check:
                    try:
                        require(bool(bytes.fromhex(check['body_magic_hex'])), 'Empty body signature')
                    except (TypeError, ValueError):
                        raise InstallError('INVALID_PLAN', 'body_magic_hex must be nonempty hexadecimal bytes')
                positive(check.get('max_bytes', 1048576), 'http.max_bytes')
                require(isinstance(check.get('max_bytes', 1048576), int), 'http.max_bytes must be an integer')
                require(isinstance(check.get('allow_redirects', True), bool), 'allow_redirects must be boolean')
                require(isinstance(check.get('max_redirects', 5), int) and not isinstance(check.get('max_redirects', 5), bool)
                        and 0 <= check.get('max_redirects', 5) <= 10, 'max_redirects must be 0..10')
                if 'expected_final_url' in check:
                    require(isinstance(check['expected_final_url'], str) and check['expected_final_url'].startswith(('http://', 'https://')),
                            'expected_final_url must be an HTTP(S) URL')
            if kind == "tcp":
                require(isinstance(check.get("host"), str) and bool(check["host"]), "TCP host is required")
                port = check.get("port")
                require(isinstance(port, int) and 1 <= port <= 65535, "TCP port must be 1..65535")
    ordered = ordered_components(plan)
    known_steps = set()
    known_checks = {component['id'] + '/' + check['id'] for component in ordered for check in component['verify']}
    for component in ordered:
        for step in component['steps']:
            if 'notice_checks' in step:
                refs = step['notice_checks']
                require(step['type'] == 'pkg_mig' and isinstance(refs, list) and all(
                    isinstance(ref, str) and ref in known_checks for ref in refs),
                    'pkg_mig notice_checks must refer to actual component acceptance checks')
        known_steps.update(component['id'] + '/' + step['id'] for step in component['steps'])
        for check in component['verify']:
            require(all(ref in known_steps for ref in check.get('after_steps', [])),
                    'after_steps must name a real producer in this component or an earlier component')
    roots = plan.get('external_install_roots', [])
    require(isinstance(roots, list), 'external_install_roots must be an array')
    declared_roots = set()
    for item in roots:
        require(isinstance(item, dict) and item.get('component_id') in ids and isinstance(item.get('path'), str)
                and isinstance(item.get('reason'), str) and item['reason'].strip(),
                'Each deployment directory needs a component, exact path and reason')
        if 'decision_ref' in item:
            require(isinstance(item['decision_ref'], str) and item['decision_ref'].strip(),
                    'decision_ref must reference an actual prior user decision')
        path = Path(item['path'])
        require(path.is_absolute() and path != Path(path.anchor) and '${' not in str(path)
                and '..' not in path.parts and path == path.resolve(),
                'Use a concrete absolute component deployment directory with its real path')
        require(not any(path == root or path in root.parents or root in path.parents for root in (WORK_ROOT, SKILL_ROOT)),
                'External deployment directories must be separate from the task and skill roots')
        declaration = (item['component_id'], path)
        require(declaration not in declared_roots, 'A deployment directory is declared more than once for the component')
        declared_roots.add(declaration)
    positive(target.get("min_free_mb", 256), "target.min_free_mb")
    # Variables must be statically identifiable; missing environment values are a precheck issue.
    allowed = {"work", "component"} | {"input." + item for item in input_ids}
    for token in plan_tokens(plan):
        require(token in allowed or token.startswith("env."), "Unknown variable: " + token)
    # Catch deterministic path escapes at validate/plan time. Environment-backed
    # paths are resolved and checked again by precheck and immediately before use.
    for component in components:
        context = context_for(plan, component)
        static = copy.deepcopy(component)
        if '${env.' in static.get('cwd', ''):
            static.pop('cwd')
        elif 'cwd' in static:
            static['cwd'] = resolve(static['cwd'], context)
        for step in static['steps'] + static['verify']:
            if 'port_bindings' in step:
                step['port_bindings'] = [
                    dict(item, pid_file=resolve(item['pid_file'], context))
                    for item in step['port_bindings'] if '${env.' not in item['pid_file']]
            for field in ('provides_files', 'provides_dirs', 'required_dirs'):
                if field in step:
                    step[field] = [resolve(path, context) for path in step[field] if '${env.' not in path]
            for field in ('cwd', 'source', 'package', 'local_archive', 'local_directory', 'manual_file', 'ca_bundle', 'destination', 'path', 'output', 'devkit'):
                if field not in step:
                    continue
                if '${env.' in step[field]:
                    step.pop(field)
                else:
                    step[field] = resolve(step[field], context)
            if step['type'] == 'java_repack':
                step['classpath'] = [resolve(path, context) for path in step.get('classpath', []) if '${env.' not in path]
                step['libraries'] = [dict(item, source=resolve(item['source'], context))
                                     for item in step.get('libraries', []) if '${env.' not in item['source']]
        validate_paths(plan, static)
    return plan


def new_plan(spec, workspace=None):
    plan = copy.deepcopy(spec)
    plan.setdefault("schema_version", "1.0")
    plan.setdefault("scenario", "FRESH_INSTALL")
    plan.setdefault("plan_id", "fresh-" + uuid.uuid4().hex[:12])
    plan.setdefault("created_at", now())
    target = plan.setdefault("target", {})
    target.setdefault("os", "linux")
    target.setdefault("arch", "aarch64")
    if workspace:
        target["workspace"] = absolute(workspace)
    target.setdefault("workspace", task_layout(plan['plan_id'])['work'])
    for item in plan.setdefault("inputs", []):
        item["path"] = absolute(item["path"])
    if any(s.get('type') == 'devkit_install' for c in plan.get('components', []) for s in c.get('steps', [])):
        from packages import devkit_config as config
        settings = config()
        settings.pop('config_file', None)
        plan.setdefault('devkit_config', settings)
    return validate(plan)


def fill_confirmed_scope(spec, receipt):
    """Copy omitted facts and choices. Explicit differences still fail validation."""
    summary = receipt['summary']
    spec.setdefault('inputs', [{key: item[key] for key in ('id', 'path')} for item in summary['inputs']])
    value = spec.setdefault('deployment_contract', {})
    if not isinstance(value, dict):
        return
    value.setdefault('goal', summary['goal'])
    value.setdefault('facts', summary['facts'])
    value.setdefault('materials', [{'input_id': item['id'], 'role': item['role']} for item in summary['inputs']])
    confirmed = {item['id']: item for item in summary['components']}
    if isinstance(spec.get('components'), list):
        for component in spec['components']:
            cid = component.get('id') if isinstance(component, dict) else None
            if isinstance(cid, str) and cid in confirmed:
                component.setdefault('kind', confirmed[cid]['kind'])
                component.setdefault('depends_on', confirmed[cid].get('depends_on', []))
    routes = value.setdefault('routes', [{'component_id': cid} for cid in confirmed])
    if isinstance(routes, list):
        for route in routes:
            cid = route.get('component_id') if isinstance(route, dict) else None
            if isinstance(cid, str) and cid in confirmed:
                route.setdefault('reference_technology', confirmed[cid]['reference_technology'])
                for key in ('mode', 'target_technology', 'target_version', 'basis'):
                    route.setdefault(key, receipt['choices'][cid].get(key))


def context_for(plan, component=None):
    context = {"work": plan["target"]["workspace"]}
    context.update({"input." + item["id"]: item["path"] for item in plan.get("inputs", [])})
    if component:
        context["component"] = str(component_directory(plan, component))
    return context


# Deployment scope, user decision receipt and delivery contract.
def scope_require(value, message):
    if not value:
        raise InstallError('DEPLOYMENT_SCOPE_INCOMPLETE', message)


def access_scope(item):
    if 'scope' in item:
        return item['scope']
    if item['kind'] == 'page':
        return 'client'
    host = urlsplit(item['url']).hostname
    try:
        return 'target' if ipaddress.ip_address(host).is_loopback else 'client'
    except ValueError:
        return 'target' if host in ('localhost', 'localhost.') else 'client'


def contract(plan):
    value = plan.get('deployment_contract')
    scope_require(isinstance(value, dict), 'Summarize collected facts and the requested target before execution')
    scope_require(isinstance(value.get('goal'), str) and value['goal'].strip(), 'deployment_contract.goal is required')
    for key in ('materials', 'facts', 'assumptions', 'routes', 'versions', 'outcomes', 'deviations', 'access', 'pending_questions'):
        scope_require(isinstance(value.get(key), list), 'deployment_contract.' + key + ' must be an array')
    scope_require(not value['pending_questions'], 'Resolve the necessary target/route/version questions first')
    scope_require(not plan.get('pending_decisions'), 'Resolve business decisions before confirming the scope')
    cids = {c['id']: c for c in plan['components']}
    checks = {c['id'] + '/' + check['id']: check for c in plan['components'] for check in c['verify']}
    steps = {c['id'] + '/' + step['id']: step for c in plan['components'] for step in c['steps']}
    materials = value['materials']
    scope_require(all(isinstance(item, dict) and item.get('input_id') and item.get('role') for item in materials),
            'Each material needs its input_id and actual role')
    scope_require({item['input_id'] for item in materials} == {item['id'] for item in plan.get('inputs', [])},
            'The intake summary must account for every declared input, including deployment documents')
    scope_require(bool(value['facts']) and all(isinstance(item, dict) and item.get('name') and
            'value' in item and item.get('source') for item in value['facts']), 'Facts require a value and evidence source')
    route_ids = set()
    replacements = {}
    for route in value['routes']:
        scope_require(isinstance(route, dict) and route.get('component_id') in cids, 'Route component must exist')
        scope_require(route['component_id'] not in route_ids, 'Duplicate route component')
        route_ids.add(route['component_id'])
        scope_require(all(isinstance(route.get(key), str) and route[key].strip()
                          for key in ('reference_technology', 'target_technology', 'basis')),
                'Distinguish the document reference stack from the requested target, with its source')
        version = route.get('target_version')
        scope_require(version is None or (isinstance(version, str) and version.strip()),
                      'Use the exact target version when specified')
        scope_require(route.get('mode') in ('install', 'retain', 'replace'), 'Route mode must be install/retain/replace')
        scope_require(route['mode'] == 'replace' or not replacement_required(
            route['reference_technology'], route['target_technology']),
            route['component_id'] + ': use the confirmed technology names and replace for a technology substitution')
        adaptation = route.get('adaptation')
        if route['mode'] == 'replace':
            replacements[route['component_id']] = route
        if route['mode'] == 'replace' or adaptation is not None:
            scope_require(isinstance(adaptation, dict) and adaptation.get('strategy'),
                    'Replacement routes need an explicit adaptation strategy')
            scope_require(isinstance(adaptation.get('step_refs'), list) and adaptation['step_refs']
                          and all(item in steps for item in adaptation['step_refs']),
                          'Replacement routes must reference actual adaptation steps')
            scope_require(isinstance(adaptation.get('check_refs'), list) and adaptation['check_refs']
                          and all(item in checks for item in adaptation['check_refs']),
                          'Replacement routes must reference actual compatibility and business checks')
    for database, consumers in java_database_dependencies(plan['components'], replacements).items():
        adaptation = replacements[database]['adaptation']
        built = set()
        for ref in adaptation['step_refs']:
            step = steps[ref]
            if (step['type'] in ('java_build', 'java_repack')
                    or (step['type'] == 'command'
                        and any(path.lower().endswith(JAVA_ARCHIVES) for path in step.get('provides_files', [])))):
                built.add(ref.split('/', 1)[0])
        verified = {ref.split('/', 1)[0] for ref in adaptation['check_refs'] if checks[ref]['type'] in ('command', 'http')}
        missing_builds = set(consumers) - built
        missing_checks = set(consumers) - verified
        scope_require(not missing_builds, 'Database replacement must reference the adapted Java build for '
                      + ', '.join(sorted(missing_builds)))
        scope_require(not missing_checks, 'Database replacement must reference a Java business SQL check for '
                      + ', '.join(sorted(missing_checks)))
    scope_require(all(isinstance(item, dict) and item.get('id') and item.get('description') for item in value['deviations']),
            'Deviations need stable ids and an explicit description')
    for item in value['versions']:
        scope_require(isinstance(item, dict) and item.get('component_id') in cids and item.get('source') and item.get('expected'),
                'Version requirements need an expected value, component and source')
        ref = item['component_id'] + '/' + item.get('check_id', '')
        check = checks.get(ref, {})
        scope_require(check.get('type') == 'version' and check.get('expected') == item['expected'],
                'Document version requirements must bind to an exact version probe: ' + ref)
        if item.get('requested', item['expected']) != item['expected']:
            scope_require(item.get('deviation_id') and any(d.get('id') == item['deviation_id'] for d in value['deviations']),
                    'A version substitution must be shown as a deviation for the user decision')
    for cid, component in cids.items():
        if component.get('version'):
            scope_require(any(item['component_id'] == cid and item['expected'] == component['version'] for item in value['versions']),
                    'Bind the component version to a version requirement/probe: ' + cid)
    ids = set()
    scope_require(bool(value['outcomes']), 'Define actual required outcomes before executing')
    for item in value['outcomes']:
        scope_require(isinstance(item, dict) and item.get('id') and item.get('description') and item['id'] not in ids,
                'Acceptance outcomes need unique ids and concrete descriptions')
        ids.add(item['id'])
        scope_require(item.get('status', 'REQUIRED') in ('REQUIRED', 'DEFERRED', 'PENDING_MANUAL'),
                      'Outcome status must be REQUIRED, DEFERRED or PENDING_MANUAL')
        scope_require(isinstance(item.get('checks', []), list) and all(ref in checks for ref in item.get('checks', [])),
                'Outcome probe references must exist')
        if item.get('status') == 'DEFERRED':
            scope_require(item.get('reason') and item.get('decision_ref'), 'A deferred capability needs its reason and actual user decision reference')
        elif item.get('status') == 'PENDING_MANUAL':
            scope_require(isinstance(item.get('reason'), str) and item['reason'].strip(),
                          'State the missing browser or client-network evidence for manual acceptance')
        else:
            scope_require(bool(item.get('checks')), 'Every required outcome must refer to actual probes')
    conditions = value.get('operational_conditions', [])
    scope_require(isinstance(conditions, list), 'operational_conditions must be an array')
    for item in conditions:
        scope_require(isinstance(item, dict) and item.get('id') and item.get('description') and item.get('decision_ref'),
                'Operational limitations, including trial licences, need the real user decision and explicit description')
        if item.get('expires_on'):
            try:
                from datetime import datetime
                datetime.strptime(item['expires_on'], '%Y-%m-%d')
            except (TypeError, ValueError):
                raise InstallError('DEPLOYMENT_SCOPE_INCOMPLETE', 'Condition expiry must use YYYY-MM-DD')
    for item in value['access']:
        scope_require(isinstance(item, dict) and item.get('component_id') in cids and isinstance(item.get('name'), str)
                and item['name'].strip() and
                item.get('kind') in ('page', 'api', 'health') and item.get('method') and
                isinstance(item.get('url'), str) and item['url'].startswith(('http://', 'https://')) and
                item.get('check_ref') in checks, 'Access details need a URL, method, kind and linked probe')
        scope_require(item.get('scope', 'client') in ('client', 'target'),
                      'access.scope must be client or target')
        scope_require('client_confirmation' not in item,
                      'Record client evidence for the actual run with confirm-access')
        try:
            scope_require(bool(urlsplit(item['url']).hostname), 'Access URL must include a host')
        except ValueError:
            raise InstallError('DEPLOYMENT_SCOPE_INCOMPLETE', 'Access URL has an invalid host')
    for cid, component in cids.items():
        if any(check['type'] == 'http' for check in component['verify']):
            scope_require(any(item['component_id'] == cid for item in value['access']),
                    'Online component must include customer access details in the delivery: ' + cid)
    return value


def snapshot(plan):
    value = {key: plan.get(key) for key in ('plan_id', 'analysis_confirmation_id', 'target', 'deployment_contract')}
    value.update(inputs=plan.get('inputs', []), system_changes=plan.get('system_changes', []),
                 external_install_roots=plan.get('external_install_roots', []))
    return copy.deepcopy(value)


def control(plan, name):
    work = Path(plan['target']['workspace'])
    return inside(work / 'control' / name, work)


def saved_execution_state(plan):
    work = Path(plan['target']['workspace'])
    path = inside(work / 'state' / 'execution-state.json', work)
    return read_json(path) if path.is_file() else {}


def reviewed_actions(plan):
    return {key: plan.get(key) for key in ('components', 'devkit_config')}


def confirmation_matches(plan, receipt, resume_state=None):
    resumed_steps = bool(resume_state and (resume_state.get('steps') or resume_state.get('retired_steps')))
    return (receipt.get('scope_snapshot') == snapshot(plan) and receipt.get('facts_confirmed')
            and receipt.get('routes_confirmed')
            and (resumed_steps or receipt.get('reviewed_actions') == reviewed_actions(plan)))


def pending_check_changes(plan, state):
    if not state:
        return None, {}
    from execution import checkpoint_plan
    previous = checkpoint_plan(state)
    checks = {component['id'] + '/' + check['id']: check
              for component in plan['components'] for check in component['verify']}
    changes = {}
    for component in previous['components']:
        for before in component['verify']:
            ref = component['id'] + '/' + before['id']
            after = checks.get(ref)
            if after is not None and before != after:
                changes[ref] = {'before': before, 'after': after}
    return state['run_id'], changes


def review(plan):
    value = contract(plan)
    state = saved_execution_state(plan)
    base_run, changes = pending_check_changes(plan, state)
    scope = snapshot(plan)
    result = {'status': 'REVIEWED', 'intake_and_target_summary': copy.deepcopy(value), 'plan': plan,
              'execution_order': [c['id'] for c in ordered_components(plan)],
              'acceptance_changes': changes,
              'confirmation_required': ['deployment operations and system side effects', 'acceptance checks and scope deviations'],
              'note': ('Use the confirmed input analysis and localization choices. '
                       'Show the actual changes and acceptance checks, and record execution authorization for this plan.')}
    path = control(plan, 'review.json')
    previous = read_json(path) if path.is_file() else {}
    if previous.get('plan_snapshot') != plan or previous.get('acceptance_base_run') != base_run:
        write_json(path, {'reviewed_at': now(), 'plan_snapshot': copy.deepcopy(plan),
                          'scope_snapshot': scope, 'acceptance_base_run': base_run})
    result['review_file'] = str(path)
    receipt_path = control(plan, 'scope-confirmation.json')
    receipt = read_json(receipt_path) if receipt_path.is_file() else {}
    result['scope_confirmation_required'] = not confirmation_matches(plan, receipt, state)
    return result


def confirm(plan, response_file, response_ref, facts_confirmed=False, routes_confirmed=False, acceptance_changes=()):
    contract(plan)
    scope_require(facts_confirmed and routes_confirmed, 'Record both the intake and target decisions, possibly in one user reply')
    path = control(plan, 'review.json')
    reviewed = read_json(path) if path.is_file() else {}
    if reviewed.get('plan_snapshot') != plan:
        raise InstallError('REVIEW_REQUIRED', 'Review and show the current concrete plan before recording a confirmation')
    response_file = inside(response_file, task_layout(plan['plan_id'])['task_root'])
    response = response_file.read_text(encoding='utf-8').strip() if response_file.is_file() else ''
    scope_require(bool(response) and isinstance(response_ref, str) and response_ref.strip(), 'Use a real user reply/request and its reference')
    analysis = match_plan_analysis(plan)
    if response_ref == analysis.get('user_response_ref') or str(response_file) == analysis.get('user_response_file'):
        raise InstallError('SCOPE_CONFIRMATION_REQUIRED', 'Show the concrete plan and record the separate execution reply')
    approval = {}
    if acceptance_changes:
        base_run, changes = pending_check_changes(plan, saved_execution_state(plan))
        if base_run != reviewed.get('acceptance_base_run'):
            raise InstallError('REVIEW_REQUIRED', 'Review the probe changes against the latest execution checkpoint')
        scope_require(len(set(acceptance_changes)) == len(acceptance_changes) and set(acceptance_changes) <= changes.keys(),
                      'Name each actually changed check shown in review as COMPONENT_ID/CHECK_ID')
        approval = {'acceptance_base_run': base_run,
                    'acceptance_changes': {ref: changes[ref] for ref in acceptance_changes}}
    receipt_path = control(plan, 'scope-confirmation.json')
    previous = read_json(receipt_path) if receipt_path.is_file() else {}
    scope = snapshot(plan)
    actions = reviewed_actions(plan)
    if (previous.get('user_response_ref') == response_ref
            and (previous.get('scope_snapshot') != scope
                 or previous.get('reviewed_actions') != actions
                 or any(previous.get(key) != item for key, item in approval.items()))):
        raise InstallError('SCOPE_CONFIRMATION_STALE', 'Obtain a new user decision for the changed plan')
    receipt = {'confirmed_at': now(), 'reviewed_at': reviewed['reviewed_at'], 'scope_snapshot': scope,
               'reviewed_actions': actions,
               'facts_confirmed': True, 'routes_confirmed': True,
               'user_response_ref': response_ref, 'user_response_file': str(response_file),
               'user_response_text': response, **approval}
    write_json(receipt_path, receipt)
    return {'status': 'CONFIRMED', 'plan_id': plan['plan_id'], 'user_response_ref': response_ref,
            'receipt': str(receipt_path), 'acceptance_changes': sorted(approval.get('acceptance_changes', {}))}


def ensure_confirmed(plan, resume_state=None):
    contract(plan)
    path = control(plan, 'scope-confirmation.json')
    if not path.is_file():
        raise InstallError('SCOPE_CONFIRMATION_REQUIRED', 'Show the collected facts and target routes, then record the real user decision')
    receipt = read_json(path)
    if not confirmation_matches(plan, receipt, resume_state):
        raise InstallError('SCOPE_CONFIRMATION_STALE', 'Review the changed plan and record its execution authorization')
    match_plan_analysis(plan)
    return receipt


def complete_delivery(report):
    pending = [item for item in report['outcomes'] if item['status'] != 'SUCCESS']
    for index, item in enumerate(report['access'], 1):
        item.update(entry=index, scope=access_scope(item))
        if item['scope'] == 'target':
            item['client_status'] = 'NOT_REQUIRED'
        elif item.get('client_confirmation') and item.get('probe_status') == 'SUCCESS':
            item['client_status'] = 'SUCCESS'
        else:
            item['client_status'] = 'PENDING_MANUAL'
            pending.append({'id': 'client-access-{}'.format(index), 'access_entry': index,
                            'description': 'Client access to ' + item['name'], 'status': 'PENDING_MANUAL',
                            'reason': 'Verify the reported method and URL from the actual client network'})
    report['pending_acceptance'] = pending
    report['completion'] = ('PARTIAL' if pending else 'COMPLETE') if report['status'] == 'SUCCESS' else 'NOT_COMPLETED'
    return report


def scan_outcomes(plan, state, outcome_ids):
    verifications = state.get('verifications', {})
    recorded = state.get('steps', {})
    for component in ordered_components(plan):
        for step in component['steps']:
            if step['type'] != 'pkg_mig':
                continue
            ref = component['id'] + '/' + step['id']
            evidence = recorded.get(ref, {}).get('evidence', {})
            if evidence.get('status') != 'SUCCESS_WITH_NOTICES':
                continue
            assessment = evidence['assessment']
            findings = [dict(item, category=category) for category in ('pending', 'incompatible')
                        for item in assessment.get(category, [])]
            if not findings:
                continue
            outcome_id = 'pkg-mig/' + ref
            while outcome_id in outcome_ids:
                outcome_id += '-notice'
            outcome_ids.add(outcome_id)
            checks = step.get('notice_checks', [])
            passed = bool(checks) and all(verifications.get(cid, {}).get(check, {}).get('status') == 'SUCCESS'
                                          for cid, check in (link.split('/', 1) for link in checks))
            outcome = {'id': outcome_id, 'description': '软件包迁移评估事项 ' + ref,
                       'status': 'SUCCESS' if passed else 'PENDING_MANUAL',
                       'checks': checks, 'assessment_step': ref, 'assessment_findings': findings}
            if not passed:
                outcome['reason'] = '核实报告中的待确认和不兼容项，提供相关业务验收证据'
            yield outcome


def delivery(plan, state):
    value = contract(plan)
    checks = state.get('verifications', {})
    outcomes = []
    for item in value['outcomes']:
        if item.get('status') in ('DEFERRED', 'PENDING_MANUAL'):
            outcomes.append(copy.deepcopy(item))
            continue
        passed = all(checks.get(ref.split('/', 1)[0], {}).get(ref.split('/', 1)[1], {}).get('status') == 'SUCCESS'
                     for ref in item['checks'])
        outcomes.append(dict(item, status='SUCCESS' if passed else 'NOT_PASSED'))
    outcomes.extend(scan_outcomes(plan, state, {item['id'] for item in outcomes}))
    access = copy.deepcopy(value['access'])
    declared_checks = {c['id'] + '/' + item['id']: item for c in plan['components'] for item in c['verify']}
    for item in access:
        probe = declared_checks[item['check_ref']]
        if probe['type'] == 'http':
            item['server_probe_url'] = probe['url']
        cid, sid = item['check_ref'].split('/', 1)
        item['probe_status'] = checks.get(cid, {}).get(sid, {}).get('status', 'NOT_CHECKED')
    localization = []
    for route in value['routes']:
        cid = route['component_id']
        refs = {ref for ref in declared_checks if ref.split('/', 1)[0] == cid}
        refs.update((route.get('adaptation') or {}).get('check_refs', []))
        passed = all(checks.get(c, {}).get(check, {}).get('status') == 'SUCCESS'
                     for c, check in (ref.split('/', 1) for ref in refs))
        localization.append(dict(route, status='SUCCESS' if passed else 'NOT_PASSED'))
    return complete_delivery({'plan_id': plan['plan_id'], 'run_id': state.get('run_id'), 'previous_run_id': state.get('previous_run_id'),
            'generated_at': now(), 'status': state['status'], 'goal': value['goal'],
            'access': access, 'outcomes': outcomes, 'component_localization': localization,
            'deviations': copy.deepcopy(value['deviations']),
            'operational_conditions': copy.deepcopy(value.get('operational_conditions', [])),
            'acceptance_changes': state.get('acceptance_changes', {}),
            'evidence_scope': 'Server probes and recorded client observations are separate'})


# Target readiness and precheck.
COMPLEX_SHELL = re.compile(r'(?:^|[;&\n])\s*(?:for|while|until|case|select|function)\b|[A-Za-z_]\w*\s*\(\)\s*\{|<<')


def inline_shell(argv):
    shell = Path(argv[0]).name
    if shell not in ('bash', 'sh'):
        return None, None
    options = iter(enumerate(argv[1:], 1))
    for index, option in options:
        if option in ('-', '--', '-s') or not option.startswith(('-', '+')):
            break
        if re.fullmatch(r'-[a-zA-Z]+', option) and 'c' in option:
            if index + 1 == len(argv):
                raise InstallError('SHELL_SYNTAX_INVALID', 'Shell -c requires a command string')
            return shell, argv[index + 1]
        if option in ('--init-file', '--rcfile') or re.fullmatch(r'[-+][a-zA-Z]*[oO]', option):
            next(options, None)
    return None, None


def check_shell_syntax(step, workspace):
    shell, text = None, None
    if step['type'] in ('command', 'version'):
        shell, text = inline_shell(step['argv'])
    elif step['type'] == 'write':
        header = re.match(r'^#![^\n]*[ /\t](bash|sh)(?=\s|$)', step['content'])
        if header or (not step['content'].startswith('#!') and Path(step['path']).suffix == '.sh'):
            shell, text = header[1] if header else 'bash', step['content']
    if shell is None:
        return
    executable = shutil.which(shell, path=os.defpath)
    if not executable:
        raise InstallError('SHELL_CHECK_UNAVAILABLE', 'A system {} is needed for syntax validation'.format(shell))
    test = subprocess.run([executable, '-n'], input=text.encode('utf-8'), stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, cwd=str(workspace), env={'LC_ALL': 'C', 'PATH': os.defpath},
                          timeout=5)
    if test.returncode:
        line = re.search(rb'\bline (\d+):', test.stderr)
        where = ' at line ' + line[1].decode('ascii') if line else ''
        raise InstallError('SHELL_SYNTAX_INVALID', '{} -n rejected the script{}'.format(shell, where))


def shell_requirements(argv, cwd=None):
    """Read obvious shell command positions; declarations cover complex generated scripts."""
    result = []
    if not argv:
        return result
    name = Path(argv[0]).name
    _shell, text = inline_shell(argv)
    if name == 'su' and '-c' in argv:
        text = next(iter(argv[argv.index('-c') + 1:]), None)
    elif name == 'runuser' and '--' in argv:
        return argv[argv.index('--') + 1:argv.index('--') + 2]
    if text is None:
        return result
    if COMPLEX_SHELL.search(text):
        return result
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=';&|()')
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        raise InstallError('SHELL_SYNTAX_INVALID', 'Cannot parse the declared shell command; validate its script with bash -n')
    # A leading literal cd guarded by && is a common source-build command.
    # More elaborate shell must declare its real dependencies.
    command_dir = Path(cwd) if cwd is not None else None
    if command_dir is not None and len(tokens) >= 3 and tokens[0] == 'cd' and tokens[2] == '&&' and not re.search(r'[$~*?\[\]]', tokens[1]):
        command_dir = command_dir / tokens[1]
    expect, assignment_pending, array_depth = True, False, 0
    builtins = {'cd', 'echo', 'printf', 'export', 'unset', 'test', '[', 'true', 'false', 'exit', 'read',
                'source', '.', 'set', 'umask', ':', 'return', 'local', 'declare', 'typeset', 'shift'}
    for token in tokens:
        if array_depth:
            array_depth += token.count('(') - token.count(')')
            if array_depth <= 0:
                array_depth = 0
                expect = any(char in token for char in ';&|')
            continue
        if assignment_pending:
            assignment_pending = False
            if token == '(':
                array_depth = 1
                continue
        if token in (';', '&&', '||', '|', '&', 'then', 'do', '('):
            expect = True
            continue
        if token in ('if', 'while', 'until', '!', 'exec', 'command'):
            continue
        if not expect:
            continue
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', token):
            assignment_pending = True
            continue
        expect = False
        if token not in builtins and token not in ('fi', 'done', 'else', ')') and '$' not in token:
            if command_dir is not None and token.startswith('./'):
                token = str(command_dir / token)
            result.append(token)
    return list(dict.fromkeys(result))


def check(plan, diagnostics=False, state=None):
    validate(plan)
    findings = []

    def add(name, ok, detail, deferred=False):
        findings.append({"name": name, "status": "DEFERRED" if deferred else ("PASS" if ok else "FAIL"), "detail": detail})

    add("target.os", platform.system().lower() == "linux", platform.system())
    add("target.arch", platform.machine().lower() in ("aarch64", "arm64"), platform.machine())
    checkpoint = state is None
    if checkpoint:
        state = saved_execution_state(plan)
    may_probe = not diagnostics
    try:
        ensure_confirmed(plan, state)
        add('intake_and_routes.confirmation', True, 'The reviewed actions or eligible recovery scope have a matching receipt')
    except InstallError as exc:
        may_probe = False
        add('intake_and_routes.confirmation', False, str(exc), deferred=diagnostics)
    if checkpoint and state:
        from execution import compatible_resume
        try:
            compatible_resume(state, plan)
        except InstallError as exc:
            may_probe = False
            add('resume.checkpoint', False, dict(exc.details, code=exc.code, message=str(exc)))
    add('pending_decisions', not plan.get('pending_decisions'),
        'Business constraints and acceptance conflicts must be resolved before execution')
    secrets = secret_values(plan)
    for key in sorted(required_environment(plan)):
        value = os.environ.get(key, '')
        add('env.' + key, bool(value), 'Required environment value must be provided')
        if re.search(r'(PASSWORD|TOKEN|KEY|SECRET)', key, re.I):
            placeholder = bool(re.search(r'(PLACEHOLDER|CHANGE_ME|CHANGEME|YOUR_[A-Z_]+|^TODO$|^<[^>]+>$)', value, re.I))
            add('env.' + key + '.placeholder', not placeholder, 'Required credentials/configuration must not be placeholders')
    for item in plan.get("inputs", []):
        add("input." + item["id"], Path(item["path"]).exists(), item["path"])
    workspace = Path(plan["target"]["workspace"])
    parent = workspace
    while not parent.exists():
        parent = parent.parent
    add("workspace", parent.is_dir() and os.access(str(parent), os.W_OK), str(parent))
    minimum = plan.get("target", {}).get("min_free_mb", 256)
    add("disk", shutil.disk_usage(str(parent)).free >= minimum * 1024 * 1024,
        "Required free space: {} MiB".format(minimum))
    provided, generated, generated_dirs, generated_trees = set(), set(), set(), set()
    recorded_steps = state.get('steps', {})
    successful = {key for key, record in recorded_steps.items() if record.get('status') == 'SUCCESS'}

    def produced(path):
        return str(path) in generated or any(str(parent) in generated_trees for parent in Path(path).parents)

    def availability(executable, cwd, env, in_step=()):
        present = command_available(executable, cwd, env)
        if '/' in executable:
            candidate = Path(executable) if Path(executable).is_absolute() else Path(cwd) / executable
            future = (executable in provided or str(candidate) in provided or produced(candidate)
                      or executable in in_step or str(candidate) in in_step)
        else:
            search = env.get('PATH', os.environ.get('PATH', os.defpath))
            candidates = {str(Path(cwd) / entry / executable) for entry in search.split(os.pathsep)}
            future = (executable in provided or executable in in_step or bool(candidates & provided)
                      or any(path in in_step or produced(path) for path in candidates))
        return present, future

    for component in ordered_components(plan):
        cid = component["id"]
        context = context_for(plan, component)
        if component.get("requires_root"):
            add(cid + ".root", os.geteuid() == 0, "Component requires root")
        try:
            resolved = inherited_environment(resolve(component, context))
            validate_paths(plan, resolved)
        except InstallError as exc:
            add(cid + ".variables", False, str(exc))
            continue
        # Agent explicitly declares tools installed by earlier components.
        for step in resolved["steps"] + resolved["verify"]:
            key = cid + '/' + step['id']
            if key in successful:
                continue
            if step is resolved['verify'][0]:
                provided.update(resolved.get('provides_commands', []))
            syntax_ok = True
            try:
                check_shell_syntax(step, workspace)
            except (InstallError, OSError, subprocess.TimeoutExpired) as exc:
                syntax_ok = False
                add(cid + '.' + step['id'] + '.shell_syntax', False,
                    {'code': getattr(exc, 'code', 'SHELL_CHECK_UNAVAILABLE'), 'message': str(exc)})
            kind = step["type"]
            cwd = workspace if kind == 'download' else step.get('cwd', resolved.get('cwd', context['component']))
            env = step.get('env', {})
            executable = None
            explicit = step.get('requires_commands', [])
            requirements = list(explicit)
            if kind in ('command', 'version'):
                executable = step["argv"][0]
            elif kind == "pkg_mig":
                executable = step["devkit"]
            elif kind == 'package_install':
                executable = 'bash'
                requirements.append(step['manager'])
            elif kind == 'java_repack' and step.get('sources'):
                executable = compiler(step)
            elif kind in ("java_build", "frontend_build"):
                source = Path(step["source"])
                cwd = source
                if kind == "frontend_build":
                    try:
                        executable = configuration(source)['manager']
                    except InstallError as exc:
                        future_source = produced(source / 'package.json')
                        deferred_descriptor = exc.code == 'FRONTEND_DESCRIPTOR_MISSING' and future_source and bool(step.get('package_manager'))
                        executable = step.get('package_manager') if deferred_descriptor else None
                        add(cid + '.' + step['id'] + '.package_manager', False, str(exc), deferred=deferred_descriptor)
                    requirements.append('bash')
                else:
                    manager, wrapper = java_build_tools(step)
                    executable = 'bash'
                    if not (source / wrapper).is_file():
                        if produced(source / wrapper) or str(source) in generated_dirs:
                            present, _ = availability(manager, cwd, env)
                            add(cid + '.' + step['id'] + '.build_launcher', present,
                                'Check staged {} or {} before building'.format(wrapper, manager), deferred=not present)
                        else:
                            requirements.append(manager)
            prerequisites_ready, deferred_reason = True, []
            if executable:
                exists, future = availability(executable, cwd, env)
                deferred = not exists and future
                add(cid + "." + step["id"] + ".command", exists, executable, deferred)
                prerequisites_ready = exists and not future
                if not prerequisites_ready:
                    deferred_reason.append(executable)
            shell_outputs = []
            if syntax_ok and kind in ('command', 'version'):
                argv = step['argv']
                shell = Path(argv[0]).name
                _, script = inline_shell(argv)
                if shell == 'su' and '-c' in argv:
                    script = next(iter(argv[argv.index('-c') + 1:]), None)
                if script is not None:
                    if shell != 'su':
                        shell_outputs = step.get('provides_commands', [])
                    if COMPLEX_SHELL.search(script):
                        add(cid + '.' + step['id'] + '.declared_shell_dependencies', 'requires_commands' in step,
                            'Complex shell requires an explicit requires_commands declaration')
                try:
                    requirements.extend(shell_requirements(argv, cwd))
                except InstallError as exc:
                    if 'requires_commands' not in step:
                        add(cid + '.' + step['id'] + '.declared_shell_dependencies', False, str(exc))
            launchers = {Path(item).name for item in ([executable] if executable else []) + requirements}
            if kind == 'frontend_build' or launchers & {'npm', 'pnpm', 'yarn', 'corepack'}:
                requirements.append('node')
            if kind == 'java_build' or launchers & {'mvn', 'mvnw', 'gradle', 'gradlew'}:
                requirements.append(str(Path(env['JAVA_HOME']) / 'bin' / 'java') if env.get('JAVA_HOME') else 'java')
            for required in dict.fromkeys(requirements):
                present, is_generated = availability(required, cwd, env, () if required in explicit else shell_outputs)
                add(cid + '.' + step['id'] + '.requires.' + required, present, required,
                    deferred=not present and is_generated)
                if not present or is_generated:
                    prerequisites_ready = False
                    deferred_reason.append(required)
            files = step.get('required_files', [])
            if kind == 'java_repack':
                files = files + repack_inputs(step)
            for required_file in dict.fromkeys(files):
                present = Path(required_file).is_file()
                future = produced(required_file)
                add(cid + '.' + step['id'] + '.file', present, required_file, deferred=not present and future)
                if not present or future:
                    prerequisites_ready = False
                    deferred_reason.append(required_file)
            for required_dir in dict.fromkeys(step.get('required_dirs', [])):
                present = Path(required_dir).is_dir()
                future = (required_dir in generated_dirs or required_dir in generated_trees
                          or any(str(parent) in generated_trees for parent in Path(required_dir).parents))
                add(cid + '.' + step['id'] + '.directory', present, required_dir, deferred=not present and future)
                if not present or future:
                    prerequisites_ready = False
                    deferred_reason.append(required_dir)
            for path in step.get('provides_files', []):
                if Path(path).is_dir():
                    add(cid + '.' + step['id'] + '.file_output', False, 'Use provides_dirs for a directory: ' + path)
            after_steps = step.get('after_steps', [])
            pending_producers = [ref for ref in after_steps if ref not in successful]
            if kind == 'version':
                if may_probe and syntax_ok and prerequisites_ready and not pending_producers:
                    try:
                        from verification import once
                        ok, evidence = once(step, cwd, workspace / 'precheck' / (cid + '-' + step['id'] + '-version.log'), secrets)
                        add(cid + '.' + step['id'] + '.exact_version', ok, evidence)
                    except (InstallError, OSError) as exc:
                        if getattr(exc, 'code', '') in INTERRUPTION_CODES:
                            raise
                        add(cid + '.' + step['id'] + '.exact_version', False, str(exc))
                else:
                    add(cid + '.' + step['id'] + '.exact_version', False,
                        {'reason': 'Run the unchanged exact version acceptance after its producers/dependencies exist',
                         'pending_producers': pending_producers, 'dependencies': deferred_reason,
                         'diagnostics_only': not may_probe}, deferred=True)
            generated.update(step.get('provides_files', []))
            generated_dirs.update(step.get('provides_dirs', []))
            if kind == "write":
                generated.add(step["path"])
            elif kind == "copy":
                outputs = generated_trees if Path(step["source"]).is_dir() else generated
                outputs.add(step["destination"])
            elif kind in ('java_build', 'java_repack'):
                generated.add(step["output"])
            elif kind == "frontend_build":
                generated_trees.add(step["output"])
            elif kind == 'devkit_install':
                settings = plan['devkit_config']
                generated.add(str(workspace / 'packages' / 'devkit' / settings['directory'] / settings['executable']))
            provided.update(step.get('provides_commands', []))
            if kind in ('download', 'devkit_install') and not any(
                    step.get(field) for field in ('local_archive', 'local_directory', 'manual_file')):
                shared = None
                if kind == 'devkit_install':
                    filename = plan['devkit_config']['archive_name']
                    shared = shared_tool_package(filename) or cached_download(
                        workspace, step.get('artifact_id', 'devkit-ai-migration'), workspace / 'packages' / filename)
                if shared:
                    add(cid + '.' + step['id'] + '.tool_package', True, str(shared))
                else:
                    present, future = availability('curl', cwd, env)
                    add(cid + '.' + step['id'] + '.curl', present, 'curl required in the effective PATH for bounded downloads',
                        deferred=not present and future)
        for port in resolved.get("required_free_ports", []):
            with socket.socket() as connection:
                try:
                    connection.bind(("0.0.0.0", port))
                    available = True
                except OSError:
                    available = False
            deferred = not available and any(
                owns_listen_port(port, binding['pid_file'],
                                 recorded_steps.get(cid + '/' + step['id'], {}).get('port_owners', {}).get(str(port)))
                for step in resolved['steps'] if cid + '/' + step['id'] in successful
                for binding in step.get('port_bindings', []) if binding['port'] == port)
            add(cid + ".port", available, str(port), deferred)
        provided.update(resolved.get("provides_commands", []))
    passed = all(item['status'] != 'FAIL' for item in findings)
    return {"status": ('READY_FOR_CONFIRMATION' if diagnostics else 'PASS') if passed else 'BLOCKED',
            'diagnostics_only': diagnostics, "checks": findings}
