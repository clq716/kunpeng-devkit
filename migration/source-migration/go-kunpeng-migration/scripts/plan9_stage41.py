"""Pin the SVE specialist used by one Stage 4 plan and its source-producing workers."""
import hashlib
import json
import re
from pathlib import Path

from plan9_workspace import WorkspaceError, read_json, ref, verify_ref, write_json

SKILL_PATH = "simd-sve-migration/SKILL.md"
INSTRUCTIONS = Path(__file__).resolve().parent.parent / SKILL_PATH
DIRECTORY = Path("asm_graph/stage4-1")
BEGIN = "<!-- sve-guidance: stage-4-1-generation -->"
END = "<!-- /sve-guidance -->"
METHOD_BEGIN = "<!-- stage41-method -->"
METHOD_END = "<!-- /stage41-method -->"


def generation_instructions(text, begin=BEGIN, end=END, purpose="generation contract"):
    head, marker, tail = text.partition(begin)
    body, closing, rest = tail.partition(end)
    if not marker or not closing or begin in tail or end in head or end in rest or not body.strip():
        raise WorkspaceError(f"The Stage 4.1 SVE specialist needs exactly one marked {purpose}")
    return body.strip()


def method_paths(instructions):
    # Only local method guides linked by the generation contract belong in an isolated worker.
    return re.findall(r"\]\((references/[a-z0-9-]+\.md)\)", instructions)


def snapshot_digest(snapshot):
    if "methods" not in snapshot:  # Original plans pinned SKILL.md alone.
        return hashlib.sha256(snapshot["source"].encode()).hexdigest()
    content = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()


def freeze_specialist(ws):
    text = INSTRUCTIONS.read_bytes().decode("utf-8")
    instructions = generation_instructions(text)
    snapshot = {"phase": "4.1", "path": SKILL_PATH, "source": text}
    methods = {}
    for name in method_paths(instructions):
        path = (INSTRUCTIONS.parent / name).resolve(strict=True)
        if not path.is_relative_to(INSTRUCTIONS.parent.resolve()):
            raise WorkspaceError(f"Stage 4.1 method guide outside the specialist directory: {name}")
        source = path.read_text(encoding="utf-8")
        methods[name] = generation_instructions(source, METHOD_BEGIN, METHOD_END, name)
    if methods:
        snapshot["methods"] = methods
    path = ws.path(DIRECTORY / (snapshot_digest(snapshot) + ".json"))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        write_json(path, snapshot)
    except FileExistsError:
        if read_json(path) != snapshot:
            raise WorkspaceError("The archived Stage 4.1 specialist differs from the installed contract")
    return ref(ws, path)


def specialist_contract(ws, reference):
    path = verify_ref(ws, reference)
    snapshot = read_json(path)
    required = {"phase", "path", "source"}
    if (not isinstance(snapshot, dict) or set(snapshot) not in (required, required | {"methods"})
            or snapshot["phase"] != "4.1" or snapshot["path"] != SKILL_PATH
            or not isinstance(snapshot["source"], str)):
        raise WorkspaceError("Invalid Stage 4.1 SVE specialist snapshot")
    if path != ws.path(DIRECTORY / (snapshot_digest(snapshot) + ".json")):
        raise WorkspaceError("The archived Stage 4.1 specialist source differs from the frozen digest")
    instructions = generation_instructions(snapshot["source"])
    names = method_paths(instructions)
    methods = snapshot.get("methods", {})
    if (not isinstance(methods, dict) or set(names) != set(methods)
            or any(not isinstance(body, str) or not body.strip() for body in methods.values())):
        raise WorkspaceError("The archived Stage 4.1 method guides differ from the generation contract")
    for name in names:
        instructions += f"\n\n{name}\n{methods[name]}"
    skill_sha = hashlib.sha256(snapshot["source"].encode()).hexdigest()
    return {"phase": "4.1", "path": SKILL_PATH, "skill_sha256": skill_sha, "instructions": instructions}
