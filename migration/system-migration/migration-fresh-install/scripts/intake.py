#!/usr/bin/env python3
"""Import and analyze submitted materials, then record the confirmed deployment scope."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import uuid
import zipfile
import xml.etree.ElementTree as ET

from runtime import (GROUPS, TASK_ID, InstallError, absolute, exclusive_lock, inside, now,
                     read_json, runtime_environment, task_layout, task_work, write_json)


def import_inputs(paths, destination):
    """Atomically import submitted trees, rebasing links within imported materials."""
    destination = inside(destination)
    if destination.exists():
        raise InstallError('IMPORT_EXISTS', 'Use a new batch directory for additional materials')
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = inside(destination.parent / ('.import-' + uuid.uuid4().hex))
    staging.mkdir()
    mappings, copied, links = [], {}, []

    def safe_name(name):
        if any(0xD800 <= ord(char) <= 0xDFFF for char in name):
            try:
                return os.fsencode(name).decode('gb18030')
            except UnicodeError:
                return 'bytes-' + os.fsencode(name).hex()
        return name

    def copy_one(source, parent):
        target = inside(parent / safe_name(source.name))
        if os.path.lexists(str(target)):
            raise InstallError('IMPORT_NAME_COLLISION', 'Normalized filenames collide: ' + str(target))
        if source.is_symlink():
            # Reserve the name before processing links, including dangling links.
            target.touch()
            links.append((source, target))
        elif source.is_dir():
            target.mkdir()
            copied[source.resolve()] = target
            for child in sorted(source.iterdir()):
                copy_one(child, target)
        elif source.is_file():
            shutil.copy2(str(source), str(target))
            copied[source.resolve()] = target
        else:
            raise InstallError('INPUT_MISSING', str(source))
        mappings.append({'original_path': str(source), 'path': str(target)})
    try:
        for value in paths:
            source = Path(value).expanduser().absolute()
            if source == Path(source.anchor) or source.is_symlink():
                raise InstallError('INPUT_SCOPE_REQUIRED', 'Submit a concrete file/directory; internal package links are supported')
            if source.resolve() == destination or source.resolve() in destination.parents:
                raise InstallError('OVERLAPPING_COPY', 'Import destination cannot be inside its source')
            copy_one(source, staging)
        for source, target in links:
            try:
                original_target = source.resolve(strict=True)
            except (OSError, RuntimeError):
                raise InstallError('INPUT_SYMLINK', 'Dangling or cyclic material link: ' + str(source))
            imported_target = copied.get(original_target)
            if imported_target is None or original_target == source or original_target in source.parents:
                raise InstallError('INPUT_SYMLINK', 'Link target must be a non-cyclic part of the explicitly imported materials: ' + str(source))
            target.unlink()
            target.symlink_to(os.path.relpath(str(imported_target), str(target.parent)))
            inside(target, staging)
        # Publish only a complete import. Failed imports leave no partial batch.
        staging.rename(destination)
        for item in mappings:
            item['path'] = str(destination / Path(item['path']).relative_to(staging))
        return {'status': 'IMPORTED', 'destination': str(destination), 'materials': mappings,
                'internal_links': len(links)}
    finally:
        if staging.exists():
            shutil.rmtree(str(staging))


def extract_archive(archive, root):
    """Enforce the output boundary, without hashes or additional content scans."""
    root = inside(root)
    members = archive.infolist() if isinstance(archive, zipfile.ZipFile) else archive.getmembers()
    for member in members:
        name = member.filename if isinstance(archive, zipfile.ZipFile) else member.name
        target = inside(root / name, root)
        if isinstance(archive, tarfile.TarFile):
            if member.issym():
                inside(target.parent / member.linkname, root)
            if member.islnk():
                inside(root / member.linkname, root)
            if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise InstallError('ARCHIVE_PATH_INVALID', 'Archive may contain only files, directories and internal links')
    root.mkdir(parents=True, exist_ok=True)
    if isinstance(archive, zipfile.ZipFile):
        archive.extractall(str(root))
        return
    links = []
    for member in members:
        # Recheck after earlier archive members have created links. A preflight-only
        # check cannot see a later symlink changing the meaning of a/../file.
        target = inside(root / member.name, root)
        if member.issym():
            inside(target.parent / member.linkname, root)
        if member.islnk():
            inside(root / member.linkname, root)
        if hasattr(tarfile, 'fully_trusted_filter'):
            archive.extract(member, str(root), filter='fully_trusted')
        else:
            archive.extract(member, str(root))
        if member.issym() or member.islnk():
            link = root / member.name
            inside(link, root)
            links.append(link)
    # Later members can complete a forward link chain. Check the final paths
    # once, while checking each member's actual destination before writing it.
    for link in links:
        inside(link, root)


def guide_text(path):
    path = inside(path)
    suffix = path.suffix.lower()
    if suffix == ".docx" or (suffix == ".doc" and zipfile.is_zipfile(str(path))):
        with zipfile.ZipFile(str(path)) as archive:
            try:
                root = ET.fromstring(archive.read("word/document.xml"))
            except (KeyError, ET.ParseError):
                raise InstallError("GUIDE_INVALID", "Provide a readable Word document, PDF or plain text")
        paragraphs = []
        for paragraph in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
            paragraphs.append("".join(paragraph.itertext()))
        return "\n".join(paragraphs)
    if suffix == ".doc":
        raise InstallError("DOC_READER_REQUIRED", "Provide the Word guide as DOCX, PDF or plain text")
    if suffix == ".pdf":
        if not shutil.which("pdftotext"):
            raise InstallError("PDF_READER_MISSING", "Install pdftotext or provide a TXT/Markdown guide")
        work = task_work(path)
        result = subprocess.run(["pdftotext", "-layout", str(path), "-"],
                                cwd=str(work), env=dict(os.environ, **runtime_environment(work)),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode:
            raise InstallError("PDF_READ_FAILED", result.stderr.decode("utf-8", errors="replace"))
        return result.stdout.decode("utf-8", errors="replace")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeError:
            pass
    raise InstallError("GUIDE_ENCODING", "Cannot decode guide: " + str(path))


def jar_info(path):
    path = inside(path)
    with zipfile.ZipFile(str(path)) as archive:
        names = archive.namelist()
        manifest = ""
        if "META-INF/MANIFEST.MF" in names:
            manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
        # Manifest attributes may continue on the next line.
        manifest = manifest.replace("\r\n ", "").replace("\n ", "")
        attributes = {}
        for line in manifest.splitlines():
            if ": " in line:
                key, value = line.split(": ", 1)
                attributes[key] = value
        return {"path": absolute(path), "format": path.suffix.lower()[1:],
                "main_class": attributes.get("Main-Class"),
                "start_class": attributes.get("Start-Class"),
                "native_libraries": [name for name in names if name.endswith((".so", ".dll", ".dylib"))],
                "deployment": "servlet-container" if path.suffix.lower() == ".war" else
                              ("java-jar" if attributes.get("Main-Class") else "classpath-required")}


def inspect_input(path, unpack_to=None):
    path = inside(path)
    if not path.exists():
        raise InstallError("INPUT_MISSING", "Input does not exist: " + str(path))
    result = {"input": str(path), "candidates": [], "projects": [], "guides": [], "native_libraries": [], "configuration_files": []}
    if path.is_file() and path.suffix.lower() in (".jar", ".war"):
        result["candidates"].append(jar_info(path))
        return result
    if path.is_file():
        archive = None
        if zipfile.is_zipfile(str(path)):
            archive = zipfile.ZipFile(str(path))
        elif tarfile.is_tarfile(str(path)):
            archive = tarfile.open(str(path))
        if archive is None:
            result["file"] = {"path": str(path), "suffix": path.suffix.lower()}
            return result
        with archive:
            if unpack_to is None:
                result["archive_entries"] = archive.namelist() if isinstance(archive, zipfile.ZipFile) else archive.getnames()
                result["next_action"] = "Provide --unpack-to to inspect projects inside this trusted archive"
                return result
            root = inside(unpack_to, task_work(path))
            if root.exists() and any(root.iterdir()):
                raise InstallError("UNPACK_DEST_NOT_EMPTY", "Choose an empty unpack directory: " + str(root))
            extract_archive(archive, root)
            result["unpacked_to"] = str(root)
    else:
        root = path
    files = []
    for current, directories, names in os.walk(str(root), followlinks=False):
        directories[:] = [name for name in directories if name not in IGNORED_DIRECTORIES]
        files.extend(Path(current) / name for name in names)
    for item in sorted(files):
        if not item.is_file() or item.name in IGNORED_DIRECTORIES:
            continue
        if item.suffix.lower() in (".jar", ".war"):
            result["candidates"].append(jar_info(item))
        if item.name in ("pom.xml", "build.gradle", "build.gradle.kts", "package.json"):
            tool = "maven" if item.name == "pom.xml" else ("npm" if item.name == "package.json" else "gradle")
            project = {"path": str(item.parent), "descriptor": str(item), "tool": tool}
            if tool == "npm":
                try:
                    from builds import configuration
                    settings = configuration(item.parent)
                    project['tool'] = settings['manager']
                    project.update({"name": settings['manifest'].get('name'), "scripts": settings['scripts'],
                                    "engines": settings['engines'],
                                    'package_manager_version': settings['version'], 'lockfile': settings['lockfile']})
                except InstallError as exc:
                    project["parse_error"] = str(exc)
            result["projects"].append(project)
        if item.suffix.lower() in DOCUMENT_SUFFIXES:
            result["guides"].append(str(item))
        if item.suffix.lower() in CONFIG_SUFFIXES or item.name == ".env":
            result["configuration_files"].append(str(item))
        if item.suffix.lower() in (".so", ".dll", ".dylib"):
            result["native_libraries"].append(str(item))
    if len(result["candidates"]) > 1:
        result["next_action"] = "Agent must identify and confirm the application artifact; do not choose the first match"
    return result


DOCUMENT_SUFFIXES = {".md", ".txt", ".doc", ".docx", ".pdf", ".rst"}
CONFIG_SUFFIXES = {".json", ".yaml", ".yml", ".ini", ".conf", ".cfg", ".properties", ".toml", ".env"}
IGNORED_DIRECTORIES = {".git", "node_modules", ".gradle", "__pycache__"}
FILE_HINT = re.compile(r"\.(?:tar\.gz|tar\.bz2|tar\.xz|zip|tgz|tar|jar|war|rpm|deb|bin|run|md|txt|docx?|pdf|rst|json|ya?ml|ini|conf|cfg|properties|toml|env|xml|gradle|kts)$", re.I)
URL = re.compile(r"(?<![A-Za-z0-9+.-])[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>\"'`，。；：！？（）()\[\]{}]+")


def path_mentions(text):
    """Extract literal path candidates, not deployment intent or required-input decisions."""
    hints = []
    source = URL.sub(" ", text or "")

    def add(value):
        value = value.strip().rstrip(",;:，。；：、!！?？")
        if not value or "${" in value or "<" in value or ">" in value:
            return
        if value.startswith(("/", "./", "../", "~/")) or FILE_HINT.search(value):
            if value not in hints:
                hints.append(value)

    quoted = re.compile(r"`([^`\r\n]+)`|\"([^\"\r\n]+)\"|'([^'\r\n]+)'")
    def consume(match):
        add(next(value for value in match.groups() if value is not None))
        return " " * len(match.group(0))
    source = quoted.sub(consume, source)
    explicit = re.compile(r"(?<![A-Za-z0-9_./~:-])(?:~/|\.\.?/|/)[^\s<>\"'`，。；：、！？（）()\[\]{}]+")
    def consume_explicit(match):
        add(match.group(0))
        return " " * len(match.group(0))
    source = explicit.sub(consume_explicit, source)
    # Spaces inside paths must be quoted; language interpretation remains the Agent's job.
    tokens = re.findall(r"[^\s<>\"'`，。；：、！？（）()\[\]{}]+", source)
    for token in tokens:
        add(token)
    return hints


def locate_path(hint, roots, relative_to=None):
    """Locate an explicit path or exact basename inside known task input directories."""
    hint = str(hint).strip()
    result = {"hint": hint}
    if not hint or "${" in hint or re.search(r"<[A-Z_]+>", hint):
        return dict(result, status="UNRESOLVED", reason="Not a concrete local path")
    if URL.match(hint):
        return dict(result, status="REMOTE_REFERENCE")
    path = Path(hint).expanduser()

    def found(candidates):
        candidates = sorted({str(inside(candidate)) for candidate in candidates if candidate.exists()})
        if len(candidates) == 1:
            return dict(result, status="FOUND", path=candidates[0])
        if candidates:
            return dict(result, status="AMBIGUOUS", candidates=candidates)
        return None

    if path.is_absolute():
        try:
            inside(path)
        except InstallError:
            return dict(result, status='OUTSIDE_WORKSPACE', reason='Import this explicitly supplied material into task inputs first')
        return found([path]) or dict(result, status="MISSING")
    if relative_to is not None:
        nearby = found([Path(relative_to) / path])
        if nearby:
            return nearby
    declared = [Path(root) for root in roots]
    # A bare attachment filename must not resolve against the Skill's installation
    # directory merely because the Agent launched the command from there.
    if declared:
        exact = found([root / path for root in declared])
    elif hint.startswith(("./", "../")) or "/" in hint:
        exact = found([Path.cwd() / path])
    else:
        exact = None
    if exact:
        return exact
    if path.name != hint or not declared:
        return dict(result, status="MISSING")
    matches = []
    for root in declared:
        if not root.is_dir() or root == Path(root.anchor):
            continue
        for current, directories, files in os.walk(str(root), followlinks=False):
            directories[:] = [name for name in directories if name not in IGNORED_DIRECTORIES]
            if hint in files or hint in directories:
                matches.append(Path(current) / hint)
    return found(matches) or dict(result, status="MISSING")


def analyze_inputs(text="", paths=None, base_dirs=None, unpack_to=None):
    """Aggregate mixed inputs. The Agent decides which missing facts block deployment."""
    paths = [str(path) for path in paths or []]
    if not paths and not (text or "").strip():
        return {
            "status": "WAITING_USER",
            "code": "DEPLOYMENT_INPUT_REQUIRED",
            "next_action": "ASK_FOR_DEPLOYMENT_INPUTS",
            "user_prompt": (
                "请提供已有的部署文档、安装包或源码，可以上传材料或给出路径；"
                "也可以用自然语言描述部署后希望实现的功能。已有信息可以一并提供。"
            ),
        }
    roots, scope_findings = [], []
    remote_references = [value.rstrip(".,;") for value in URL.findall(text or "")]

    def add_root(path):
        path = inside(path)
        if path.is_dir() and path != Path(path.anchor) and str(path) not in roots:
            roots.append(str(path))

    for path in base_dirs or []:
        candidate = inside(path)
        if not candidate.is_dir() or candidate == Path(candidate.anchor):
            scope_findings.append({"path": str(candidate), "status": "INVALID_SCOPE",
                                   "reason": "Provide a concrete task input directory"})
        else:
            add_root(candidate)
    pending = list(dict.fromkeys(paths))
    located = {}
    # A later absolute attachment path can resolve an earlier basename in the same batch.
    while pending:
        progress, remaining = False, []
        for hint in pending:
            record = locate_path(hint, roots)
            located[hint] = record
            if record["status"] == "FOUND":
                path = Path(record["path"])
                add_root(path if path.is_dir() else path.parent)
                progress = True
            else:
                remaining.append(hint)
        pending = remaining
        if not progress:
            break

    materials, by_path, references = [], {}, []
    for hint in paths:
        record = located[hint]
        if record["status"] != "FOUND":
            continue
        path = Path(record["path"])
        if str(path) in by_path:
            item = by_path[str(path)]
            if hint not in item["provided_as"]:
                item["provided_as"].append(hint)
            continue
        item = {"id": "material-{:03d}".format(len(materials) + 1), "path": str(path),
                "provided_as": [hint], "material_types": []}
        materials.append(item)
        by_path[str(path)] = item
        try:
            if path.is_dir() and path == Path(path.anchor):
                item.update({"read_error": "Provide a concrete task input directory, not the filesystem root",
                             "error_code": "INPUT_SCOPE_REQUIRED"})
                continue
            if path.is_file() and path.suffix.lower() in DOCUMENT_SUFFIXES:
                item["material_types"].append("document")
                content = guide_text(path)
                item["text"] = content
                remote_references.extend(value.rstrip(".,;") for value in URL.findall(content))
                if not content.strip():
                    item["read_error"] = "No readable text in the document"
                references.extend((value, str(path), path.parent) for value in path_mentions(content))
            elif path.is_file() and (path.suffix.lower() in CONFIG_SUFFIXES or path.name == ".env"):
                item["material_types"].append("configuration")
            else:
                destination = None
                if path.is_file() and path.suffix.lower() in (".rpm", ".deb", ".bin", ".run"):
                    item["material_types"].append("installation_package")
                if unpack_to is not None and path.is_file() and path.suffix.lower() not in (".jar", ".war"):
                    destination = Path(unpack_to).expanduser().resolve() / (item["id"] + "-" + uuid.uuid4().hex[:8])
                inventory = inspect_input(path, destination)
                item["inventory"] = inventory
                if path.is_dir():
                    item["material_types"].append("directory")
                if inventory.get("unpacked_to"):
                    item["material_types"].append("archive")
                    add_root(inventory["unpacked_to"])
                elif "archive_entries" in inventory:
                    item["material_types"].append("archive")
                if inventory.get("projects"):
                    item["material_types"].append("source")
                if inventory.get("candidates"):
                    item["material_types"].append("java_artifact")
                if inventory.get("guides"):
                    item["material_types"].append("contains_documents")
                if inventory.get("configuration_files"):
                    item["material_types"].append("contains_configuration")
                # Directory submissions must expose their documents too, rather than
                # only returning filenames and forcing the Agent to bypass intake.
                item['documents'] = []
                for document_path in inventory['guides']:
                    if Path(document_path).suffix.lower() not in DOCUMENT_SUFFIXES:
                        continue
                    try:
                        content = guide_text(document_path)
                        item['documents'].append({'path': document_path, 'text': content})
                        references.extend((value, document_path, Path(document_path).parent)
                                          for value in path_mentions(content))
                    except (InstallError, OSError, ValueError) as exc:
                        item['documents'].append({'path': document_path, 'read_error': str(exc)})
                if not item["material_types"]:
                    item["material_types"].append("file")
        except Exception as exc:
            item["read_error"] = str(exc)
            item["error_code"] = getattr(exc, "code", "INPUT_ANALYSIS_FAILED")

    references.extend((value, "request_text", None) for value in path_mentions(text))
    path_records, seen = [], set()
    for hint, origin, relative_to in references:
        key = (hint, origin)
        if key in seen:
            continue
        seen.add(key)
        record = locate_path(hint, roots, relative_to)
        record.update({"origin": origin, "role": "UNCLASSIFIED_REFERENCE"})
        # Mentioned installation directories and runtime paths are not automatically inputs.
        path_records.append(record)
    unresolved = [located[hint] for hint in pending]
    return {"status": "ANALYZED", "request_text": text, "materials": materials,
            "unresolved_materials": unresolved, "path_references": path_records,
            "remote_references": list(dict.fromkeys(remote_references)),
            "search_roots": roots, "scope_findings": scope_findings,
            "next_action": "PREPARE_INPUT_ANALYSIS_WITH_LOCALIZATION_OPTIONS_FOR_USER_REVIEW",
            "reference_policy": "Path mentions have no inferred input/destination role; the Agent must decide from context"}


# Review and confirmation of the material analysis.
def require(condition, message, code='INPUT_ANALYSIS_INVALID'):
    if not condition:
        raise InstallError(code, message)


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def replacement_required(reference, target):
    reference = reference.strip().casefold()
    return reference not in ('none', 'new', '无') and reference != target.strip().casefold()


def identifier(value):
    return isinstance(value, str) and bool(TASK_ID.fullmatch(value))


def control(layout, name):
    return inside(Path(layout['work']) / 'control' / name, layout['work'])


def validate_analysis(summary, layout):
    require(isinstance(summary, dict) and nonblank(summary.get('goal')), 'Summarize the deployment goal')
    for key in ('inputs', 'facts', 'components', 'pending_questions'):
        require(isinstance(summary.get(key), list), 'Analysis ' + key + ' must be an array')
    require(all(nonblank(question) for question in summary['pending_questions']), 'List specific blocking questions')
    require(bool(summary['facts']) and all(
        isinstance(item, dict) and nonblank(item.get('name')) and 'value' in item and nonblank(item.get('source'))
        for item in summary['facts']), 'Record material facts and their actual sources')
    input_ids = set()
    for item in summary['inputs']:
        require(isinstance(item, dict) and identifier(item.get('id')) and nonblank(item.get('path'))
                and nonblank(item.get('role')), 'Each input needs an ID, imported path and role')
        require(item['id'] not in input_ids, 'Duplicate input ID: ' + item['id'])
        input_ids.add(item['id'])
        require(inside(item['path'], layout['inputs']).exists(), 'Missing imported material: ' + item['path'])
    pending = bool(summary['pending_questions'])
    require(summary['components'] or pending, 'Identify components or state the information needed to identify them')
    component_ids = set()
    for index, component in enumerate(summary['components']):
        location = 'components[{}]'.format(index)
        require(isinstance(component, dict) and identifier(component.get('id')), location + '.id is required')
        cid = component['id']
        require(component.get('kind') in tuple(GROUPS), cid + '.kind must be one of ' + ', '.join(sorted(GROUPS)))
        require(nonblank(component.get('reference_technology')),
                cid + '.reference_technology is required; use "none" when there is no reference component')
        require(cid not in component_ids, 'Duplicate component ID: ' + cid)
        component_ids.add(cid)
        require(isinstance(component.get('depends_on', []), list)
                and all(identifier(dep) for dep in component.get('depends_on', [])),
                'Use component IDs for dependencies: ' + cid)
        require(component.get('localization_source') in ('customer', 'agent'),
                'Attribute the localization options to the customer or the Agent: ' + cid)
        options = component.get('options')
        require(isinstance(options, list) and (options or pending), 'Provide localization options for ' + cid)
        option_ids = set()
        for option in options:
            require(isinstance(option, dict) and identifier(option.get('id')) and
                    all(nonblank(option.get(key)) for key in ('target_technology', 'basis', 'changes', 'acceptance')),
                    'Each option needs a target, source, adaptation and acceptance criteria: ' + cid)
            require(option['id'] not in option_ids, 'Duplicate localization option for ' + cid)
            option_ids.add(option['id'])
            require(option.get('mode') in ('install', 'retain', 'replace'), 'Invalid route mode for ' + cid)
            require(option['mode'] == 'replace' or not replacement_required(
                    component['reference_technology'], option['target_technology']),
                    cid + '/' + option['id'] + ': use the same technology name for the same product, '
                    'or specify replace for a technology substitution')
            require(option.get('target_version') is None or nonblank(option['target_version']),
                    'Use an exact target version when known: ' + cid)
    from plan import ordered_components
    ordered_components(summary)


def review_analysis(task_id, analysis_file):
    layout = task_layout(task_id)
    path = inside(analysis_file, layout['work'])
    require(path.is_file(), 'Save the input analysis before reviewing it', 'INPUT_ANALYSIS_REQUIRED')
    record = control(layout, 'analysis-review.json')
    require(path not in (record, control(layout, 'analysis-confirmation.json')),
            'Save the analysis separately from its review and confirmation records')
    with exclusive_lock(layout['work']):
        summary = read_json(path)
        validate_analysis(summary, layout)
        review = read_json(record) if record.is_file() else {}
        if (review.get('task_id'), review.get('analysis_file'), review.get('summary')) != (task_id, str(path), summary):
            review = {'task_id': task_id, 'review_id': 'analysis-' + uuid.uuid4().hex,
                      'reviewed_at': now(), 'analysis_file': str(path), 'summary': summary}
            write_json(record, review)
    return dict(review, status='ANALYSIS_REVIEWED',
                next_action='SHOW_THIS_ANALYSIS_AND_WAIT_FOR_USER_CONFIRMATION_AND_LOCALIZATION_CHOICES')


def current_review(layout):
    path = control(layout, 'analysis-review.json')
    require(path.is_file(), 'Review and show the input analysis first', 'INPUT_ANALYSIS_REQUIRED')
    review = read_json(path)
    source = inside(review['analysis_file'], layout['work'])
    require(review.get('task_id') == layout['task_id'] and source.is_file()
            and read_json(source) == review['summary'],
            'Analysis changed; show the revised analysis and obtain confirmation', 'INPUT_ANALYSIS_STALE')
    return review


def confirm_analysis(task_id, review_id, response_file, response_ref, choices=()):
    layout = task_layout(task_id)
    require(Path(layout['work']).is_dir(), 'Initialize the task and review its analysis first', 'INPUT_ANALYSIS_REQUIRED')
    with exclusive_lock(layout['work']):
        review = current_review(layout)
        require(review_id == review['review_id'], 'Confirm the latest displayed analysis', 'INPUT_ANALYSIS_STALE')
        summary = review['summary']
        require(not summary['pending_questions'], 'Resolve the blocking analysis questions first',
                'INPUT_ANALYSIS_INCOMPLETE')
        response = inside(response_file, layout['task_root'])
        response_text = response.read_text(encoding='utf-8').strip() if response.is_file() else ''
        require(response_text and nonblank(response_ref),
                'Record the actual user reply confirming this analysis', 'INPUT_ANALYSIS_CONFIRMATION_REQUIRED')
        selections = {}
        for choice in choices:
            cid, _, option_id = choice.partition('=')
            require(identifier(cid) and identifier(option_id) and cid not in selections,
                    'Use one explicit COMPONENT_ID=OPTION_ID choice per component', 'LOCALIZATION_SELECTION_INVALID')
            selections[cid] = option_id
        chosen = {}
        for component in summary['components']:
            cid = component['id']
            options = {item['id']: item for item in component['options']}
            option_id = selections.pop(cid, None)
            if option_id is None and component['localization_source'] == 'customer' and len(options) == 1:
                option_id = next(iter(options))
            require(option_id is not None, 'Record the user choice for ' + cid, 'LOCALIZATION_SELECTION_REQUIRED')
            require(option_id in options, 'Choice was not shown for ' + cid, 'LOCALIZATION_SELECTION_INVALID')
            chosen[cid] = options[option_id]
        require(not selections, 'Choices refer to unknown components', 'LOCALIZATION_SELECTION_INVALID')
        decision = {'task_id': task_id, 'review_id': review_id, 'summary': summary, 'choices': chosen,
                    'user_response_ref': response_ref, 'user_response_file': str(response),
                    'user_response_text': response_text}
        path = control(layout, 'analysis-confirmation.json')
        receipt = read_json(path) if path.is_file() else {}
        if receipt.get('user_response_ref') == response_ref:
            require(receipt.get('review_id') == review_id and receipt.get('choices') == chosen,
                    'Record a new user reply for changed analysis or choices', 'INPUT_ANALYSIS_CONFIRMATION_REQUIRED')
        if any(receipt.get(key) != value for key, value in decision.items()):
            receipt = dict(decision, confirmation_id='confirmed-' + uuid.uuid4().hex, confirmed_at=now())
            write_json(path, receipt)
    return {'status': 'ANALYSIS_CONFIRMED', 'task_id': task_id, 'review_id': review_id,
            'confirmation_id': receipt['confirmation_id'], 'choices': chosen, 'receipt': str(path)}


def confirmed_analysis(task_id):
    layout = task_layout(task_id)
    review = current_review(layout)
    path = control(layout, 'analysis-confirmation.json')
    require(path.is_file(), 'Show the analysis and wait for confirmation and route choices',
            'INPUT_ANALYSIS_CONFIRMATION_REQUIRED')
    receipt = read_json(path)
    require(receipt.get('task_id') == task_id and receipt.get('review_id') == review['review_id']
            and receipt.get('summary') == review['summary'],
            'The current analysis requires a fresh user confirmation', 'INPUT_ANALYSIS_STALE')
    return receipt


def match_plan_analysis(plan, receipt=None):
    receipt = receipt or confirmed_analysis(plan['plan_id'])
    require(plan.get('analysis_confirmation_id') == receipt['confirmation_id'],
            'Generate the plan from the current confirmed analysis', 'INPUT_ANALYSIS_STALE')
    summary = receipt['summary']
    value = plan.get('deployment_contract', {})
    layout = task_layout(plan['plan_id'])
    expected_inputs = {item['id']: str(inside(item['path'], layout['inputs'])) for item in summary['inputs']}
    roles = {item['id']: item['role'] for item in summary['inputs']}
    mismatch = 'INPUT_ANALYSIS_PLAN_MISMATCH'
    for key in ('goal', 'facts'):
        require(value.get(key) == summary[key], 'Keep the confirmed deployment_contract.' + key, mismatch)
    require({item['id']: item['path'] for item in plan['inputs']} == expected_inputs,
            'Keep the confirmed inputs and their imported absolute paths', mismatch)
    require({item['input_id']: item['role'] for item in value['materials']} == roles,
            'Keep the confirmed deployment_contract.materials roles', mismatch)
    components = {item['id']: item for item in plan['components']}
    routes = {item['component_id']: item for item in value['routes']}
    require(components.keys() == routes.keys() == receipt['choices'].keys(),
            'Plan components and localization routes must cover the confirmed component set', mismatch)
    for item in summary['components']:
        cid = item['id']
        component, route, option = components[cid], routes[cid], receipt['choices'][cid]
        version = option.get('target_version')
        require(component['kind'] == item['kind']
                and set(component.get('depends_on', [])) == set(item.get('depends_on', []))
                and route['reference_technology'] == item['reference_technology']
                and all(route.get(key) == option.get(key) for key in ('mode', 'target_technology', 'target_version', 'basis')),
                'Plan must implement the selected route and dependencies for ' + cid, mismatch)
        require(not component.get('version') or component['version'] == version,
                'Component version must match the selected target for ' + cid, mismatch)
        if version:
            require(any(entry['component_id'] == cid and entry['expected'] == version for entry in value['versions']),
                    'Add the exact target-version acceptance check for ' + cid, mismatch)
    return receipt
