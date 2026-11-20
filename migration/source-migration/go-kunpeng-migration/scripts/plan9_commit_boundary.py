"""Validate a frozen input or output interval independently of each implementation's trip count."""

import hashlib
import re
from pathlib import Path

from plan9_workspace import WorkspaceError, read_json, sha256_file, verify_ref


def frozen_contract(ws, resource, spec):
    overlays = resource.get("first_entry", {}).get("overlays", [])
    found = [item["source"] for item in overlays
             if Path(item["target"]).name == "plan9-loop-boundary.json"]
    if not found:
        return None
    if len(found) != 1 or found[0] not in resource["inputs"] or spec["trial_kind"] != "complete_loop":
        raise WorkspaceError("Freeze one complete-loop boundary contract with its test inputs")
    rule = read_json(verify_ref(ws, found[0]))
    if (set(rule) != {"schema_version", "function_id", "entry", "region_id", "input", "expected_output",
                      "unit", "bytes_per_unit", "effect"}
            or type(rule["schema_version"]) is not int or rule["schema_version"] not in (1, 2)
            or any(rule[key] != spec[key] for key in ("function_id", "entry", "region_id", "input"))
            or rule["expected_output"] not in resource["inputs"] or rule["input"] not in resource["inputs"]
            or rule["unit"] not in (("bytes", "records") if rule["schema_version"] == 1 else ("input_bytes", "input_records")) or type(rule["bytes_per_unit"]) is not int
            or rule["bytes_per_unit"] < 1 or rule["unit"] in ("bytes", "input_bytes") and rule["bytes_per_unit"] != 1
            or rule["effect"] not in spec["outer_effects"] or not rule["effect"].endswith(":write" if rule["schema_version"] == 1 else ":progress")):
        raise WorkspaceError("Bind the commit unit to this input, expected output and its parent effect")
    output_size = verify_ref(ws, rule["expected_output"]).stat().st_size
    unit_size = output_size if rule["schema_version"] == 1 else verify_ref(ws, rule["input"]).stat().st_size
    if not output_size or not unit_size or unit_size % rule["bytes_per_unit"]:
        raise WorkspaceError("Expected a nonempty reference containing complete units")
    return found[0]


def checked_effects(ws, archive, spec):
    attempt = read_json(verify_ref(ws, archive["resources"]["generation_attempt"]))
    region = read_json(verify_ref(ws, attempt["job"]))["region"]
    children = {row["region_id"]: row["source_lines"] for row in region["children"]}
    if (region["function_id"] != spec["function_id"] or region["region_id"] != spec["region_id"]
            or not set(spec["local_region_ids"]) <= set(children)):
        raise WorkspaceError("The explicit commit comparison selected a different generated region")
    inner = {line for name in spec["local_region_ids"] for line in children[name]}
    effects = {f"{r['block']}:{r['line']}:{r['kind']}": r["line"] for r in region["effects"]}
    if (set(spec["effects"]) != set(effects)
            or set(spec["outer_effects"]) != {name for name, line in effects.items() if line not in inner}):
        raise WorkspaceError("Compare every original effect of the generated loop and its parent writes")


def checked_commits(ws, spec, rows, trial_files):
    rule = read_json(verify_ref(ws, spec["boundary_contract"]))
    expected = verify_ref(ws, rule["expected_output"])
    size = expected.stat().st_size
    input_interval = rule["schema_version"] == 2
    unit_source = verify_ref(ws, rule["input"]) if input_interval else expected
    effect = rule["effect"]
    agreed = None
    for mode, row in rows.items():
        raw = verify_ref(ws, trial_files[mode]).with_suffix(".raw")
        if (not raw.is_file() or type(row.get("raw_size")) is not int or row["raw_size"] != size
                or raw.stat().st_size != size or sha256_file(raw) != rule["expected_output"]["sha256"]
                or row.get("raw_sha256") != rule["expected_output"]["sha256"]
                or row["output_sha256"] != row["raw_sha256"] or row["consumed"] <= 0):
            raise WorkspaceError("The observed whole public output must equal the frozen reference on " + mode)
        snap = row.get("checkpoint")
        if not isinstance(snap, dict):
            raise WorkspaceError("Missing the observed commit boundary on " + mode)
        part = snap.get("commit")
        if (not isinstance(part, dict) or part.get("unit") != rule["unit"]
                or type(part.get("start")) is not int or type(part.get("end")) is not int
                or type(snap.get("progress")) is not int or not 0 <= part["start"] < part["end"]
                or part["end"] - part["start"] != snap["progress"]
                or part["end"] * rule["bytes_per_unit"] > unit_source.stat().st_size
                or input_interval and part["end"] * rule["bytes_per_unit"] > row["consumed"]
                or type(snap.get("iterations")) is not int or snap["iterations"] < (2 if mode == "whole" else 1)):
            raise WorkspaceError("Expected positive physical activity and a nonempty committed unit range on " + mode)
        byte_count = snap["progress"] * rule["bytes_per_unit"]
        with unit_source.open("rb") as stream:
            stream.seek(part["start"] * rule["bytes_per_unit"])
            committed = stream.read(byte_count)
        if input_interval:
            if part.get("data") != committed.hex():
                raise WorkspaceError("Observed consumed bytes differ from the frozen input interval on " + mode)
            if (any(not isinstance(snap.get(moment), dict) or set(snap[moment]) != set(spec["effects"])
                    or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                               for value in snap[moment].values())
                    for moment in ("before", "after")) or snap["before"][effect] == snap["after"][effect]):
                raise WorkspaceError("Observe the changed parent progress state and all effects on " + mode)
        for moment in (() if input_interval else ("before", "after")):
            word = part.get(moment)
            if not isinstance(word, str) or len(word) != 2 * byte_count:
                raise WorkspaceError("Capture all raw bytes at the loop boundary on " + mode)
            try:
                data = bytes.fromhex(word)
            except ValueError as exc:
                raise WorkspaceError("Invalid raw commit bytes on " + mode) from exc
            values = snap.get(moment)
            if (data.hex() != word or not isinstance(values, dict) or set(values) != set(spec["effects"])
                    or hashlib.sha256(data).hexdigest() != values.get(effect)
                    or moment == "after" and data != committed):
                raise WorkspaceError("Raw observed interval differs from the effect or public output on " + mode)
        if not input_interval and part["before"] == part["after"]:
            raise WorkspaceError("The nominated parent write must change the committed interval")
        semantic = (part["start"], part["end"], snap["before"], snap["after"])
        if agreed is not None and semantic != agreed:
            raise WorkspaceError("Committed interval or an observed side effect differs across routes")
        agreed = semantic
