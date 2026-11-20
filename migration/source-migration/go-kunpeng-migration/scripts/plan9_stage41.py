"""Pin the SVE specialist used by one Stage 4 plan and its source-producing workers."""
import hashlib
from pathlib import Path

from plan9_workspace import WorkspaceError, read_json, ref, verify_ref, write_json

SKILL_PATH = "simd-sve-migration/SKILL.md"
INSTRUCTIONS = Path(__file__).resolve().parent.parent / SKILL_PATH
DIRECTORY = Path("asm_graph/stage4-1")
BEGIN = "<!-- sve-guidance: stage-4-1-generation -->"
END = "<!-- /sve-guidance -->"


def generation_instructions(text):
    prefix, marker, tail = text.partition(BEGIN)
    instructions, end, suffix = tail.partition(END)
    if not marker or not end or BEGIN in tail or END in prefix or END in suffix or not instructions.strip():
        raise WorkspaceError("The Stage 4.1 SVE specialist needs exactly one marked generation contract")
    return instructions.strip()


def freeze_specialist(ws):
    source = INSTRUCTIONS.read_bytes()
    text = source.decode("utf-8")
    generation_instructions(text)
    path = ws.path(DIRECTORY / (hashlib.sha256(source).hexdigest() + ".json"))
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = {"phase": "4.1", "path": SKILL_PATH, "source": text}
    try:
        write_json(path, snapshot)
    except FileExistsError:
        if read_json(path) != snapshot:
            raise WorkspaceError("The archived Stage 4.1 specialist differs from the installed contract")
    return ref(ws, path)


def specialist_contract(ws, reference):
    path = verify_ref(ws, reference)
    snapshot = read_json(path)
    if (not isinstance(snapshot, dict) or set(snapshot) != {"phase", "path", "source"}
            or snapshot["phase"] != "4.1" or snapshot["path"] != SKILL_PATH
            or not isinstance(snapshot["source"], str)):
        raise WorkspaceError("Invalid Stage 4.1 SVE specialist snapshot")
    checksum = hashlib.sha256(snapshot["source"].encode("utf-8")).hexdigest()
    if path != ws.path(DIRECTORY / (checksum + ".json")):
        raise WorkspaceError("The archived Stage 4.1 specialist source differs from the frozen digest")
    return {"phase": "4.1", "path": SKILL_PATH, "skill_sha256": checksum,
            "instructions": generation_instructions(snapshot["source"])}
