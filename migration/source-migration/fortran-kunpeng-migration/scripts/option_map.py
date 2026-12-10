#!/usr/bin/env python3
"""Map Intel ifort/ifx compiler flags, config-isolated .vfproj files, and .sln solutions to gfortran/Bisheng + CMake."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fortran-arm64" / "option-maps"

VFPROJ_ATTR_FLAG_MAP: Dict[str, Dict[str, str]] = {
    "Optimization": {
        "optimizeDisabled": "-O0",
        "optimizeMinSpace": "-Os",
        "optimizeMaxSpeed": "-O2",
        "optimizeFull": "-O3",
    },
    "FixedFormLineLength": {
        "fixedLength80": "-ffixed-line-length-80",
        "fixedLength132": "-ffixed-line-length-132",
        "fixedLengthNone": "-ffixed-line-length-none",
    },
    "RealKIND": {
        "realKIND8": "-r8",
    },
    "IntegerKIND": {
        "integerKIND8": "-i8",
    },
    "Preprocess": {
        "preprocessYes": "/fpp",
    },
    "OpenMP": {
        "OpenMPParallelCode": "/Qopenmp",
    },
    "FloatingPointExceptionHandling": {
        "fpe0": "/fpe:0",
        "fpe3": "/fpe:3",
    },
    "Traceback": {
        "true": "/traceback",
    },
    "BoundsCheck": {
        "true": "/check:bounds",
    },
    "LocalVariableStorage": {
        "localStorageSave": "/Qsave",
    },
    "HeapArrays": {
        "0": "/heap-arrays",
        "true": "/heap-arrays",
    },
}


def _load_map(target: str) -> Dict[str, Any]:
    fname = "ifort_to_bisheng.json" if target == "bisheng_flang" else "ifort_to_gfortran.json"
    return json.loads((ASSETS_DIR / fname).read_text(encoding="utf-8"))


def map_tokens(tokens: List[str], target: str = "gfortran", strict_fp: bool = True) -> Dict[str, Any]:
    cfg = _load_map(target)
    direct = cfg.get("direct_map") or {}
    strip_prefixes = tuple(cfg.get("strip_x86_prefixes") or [])
    manual_map = cfg.get("requires_decision_or_manual") or {}
    waiver_set = set(cfg.get("waiver_required_flags") or [])

    mapped: List[str] = []
    stripped_x86: List[str] = []
    manual_items: List[Dict[str, str]] = []
    waivers_needed: List[str] = []
    unmapped: List[str] = []

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        pair = f"{tok} {tokens[i + 1]}" if i + 1 < len(tokens) else ""
        if pair and pair in direct:
            val = direct[pair]
            if val:
                mapped.extend(val.split())
            i += 2
            continue
        if tok in direct:
            val = direct[tok]
            if val:
                mapped.extend(val.split())
            i += 1
            continue
        if tok.startswith(("/I", "/D")):
            mapped.append("-" + tok[1:])
            i += 1
            continue
        if tok.startswith("/module:"):
            mapped.extend(["-J", tok.split(":", 1)[1]])
            i += 1
            continue
        if any(tok.lower().startswith(p.lower()) for p in strip_prefixes) or re.match(
            r"^-march=(?:native|core|skylake|cascadelake|icelake|sapphirerapids|znver)", tok, re.IGNORECASE
        ):
            stripped_x86.append(tok)
            i += 1
            continue
        if tok in manual_map:
            manual_items.append({"flag": tok, "guidance": manual_map[tok]})
            i += 1
            continue
        if tok in waiver_set:
            waivers_needed.append(tok)
            mapped.append(tok)
            i += 1
            continue
        if tok.startswith(("-I", "-D", "-L", "-l", "-W", "-f", "-std=", "-O", "-g")):
            mapped.append(tok)
        else:
            unmapped.append(tok)
            mapped.append(tok)
        i += 1

    deduped: List[str] = []
    for item in mapped:
        if item not in deduped:
            deduped.append(item)

    if strict_fp and "-ffast-math" not in deduped and "-Ofast" not in deduped:
        if "-ffp-contract=off" not in deduped:
            deduped.append("-ffp-contract=off")

    return {
        "schema_version": 1,
        "target_compiler": target,
        "input_tokens": tokens,
        "mapped_flags": deduped,
        "stripped_x86": stripped_x86,
        "manual_items": manual_items,
        "waivers_needed": sorted(set(waivers_needed)),
        "unmapped": unmapped,
    }


def _select_configuration(root: ET.Element, config_name: str) -> Optional[ET.Element]:
    cfgs = list(root.iter("Configuration"))
    if not cfgs:
        return None
    want = config_name.lower()
    # Prefer matching config + x64, then matching config name, then first available
    for c in cfgs:
        name = c.attrib.get("Name", "").lower()
        if want in name and "x64" in name:
            return c
    for c in cfgs:
        if want in c.attrib.get("Name", "").lower():
            return c
    return cfgs[0]


def extract_vfproj_model(vfproj_path: Path, config_name: str = "Release") -> Dict[str, Any]:
    tree = ET.parse(vfproj_path)
    root = tree.getroot()
    target_name = root.attrib.get("Name") or vfproj_path.stem
    tokens: List[str] = []
    sources: List[str] = []
    link_libs: List[str] = []
    signals: Dict[str, Any] = {"use_mkl": None, "calling_convention": None}
    config_type = "executable"
    selected_cfg_name = "default"

    cfg_node = _select_configuration(root, config_name)
    scope = cfg_node if cfg_node is not None else root
    if cfg_node is not None:
        selected_cfg_name = cfg_node.attrib.get("Name", "default")
        ct = cfg_node.attrib.get("ConfigurationType", "")
        if ct == "typeStaticLibrary":
            config_type = "static_library"
        elif ct == "typeDynamicLibrary":
            config_type = "shared_library"

    for tool in scope.iter("Tool"):
        tname = tool.attrib.get("Name", "")
        if tname == "VFFortranCompilerTool":
            for attr, val_map in VFPROJ_ATTR_FLAG_MAP.items():
                raw_val = tool.attrib.get(attr)
                if raw_val in val_map:
                    tokens.append(val_map[raw_val])
            if tool.attrib.get("UseMKL"):
                signals["use_mkl"] = tool.attrib["UseMKL"]
            if tool.attrib.get("CallingConvention"):
                signals["calling_convention"] = tool.attrib["CallingConvention"]
            add_opts = tool.attrib.get("AdditionalOptions", "")
            if add_opts:
                tokens.extend(shlex.split(add_opts))
            if tool.attrib.get("PreprocessorDefinitions"):
                for d in tool.attrib["PreprocessorDefinitions"].split(";"):
                    if d.strip():
                        tokens.append(f"/D{d.strip()}")
            if tool.attrib.get("AdditionalIncludeDirectories"):
                for inc in tool.attrib["AdditionalIncludeDirectories"].split(";"):
                    if inc.strip():
                        tokens.append(f"/I{inc.strip().replace(chr(92), '/')}")
        elif tname == "VFLinkerTool":
            deps = tool.attrib.get("AdditionalDependencies", "")
            for tok in re.split(r"[;\s]+", deps):
                if tok.strip():
                    link_libs.append(tok.strip())

    for fnode in root.iter("File"):
        rel = fnode.attrib.get("RelativePath", "").strip().replace("\\", "/")
        if rel.startswith("./"):
            rel = rel[2:]
        if rel and rel not in sources:
            sources.append(rel)

    return {
        "target_name": target_name,
        "selected_config": selected_cfg_name,
        "config_type": config_type,
        "sources": sources,
        "link_libs": list(dict.fromkeys(link_libs)),
        "signals": signals,
        "flags": tokens,
    }


def parse_sln(sln_path: Path, config_name: str = "Release") -> Dict[str, Any]:
    text = sln_path.read_text(encoding="utf-8", errors="ignore")
    proj_re = re.compile(r'Project\("\{[^}]+\}"\)\s*=\s*"([^"]+)",\s*"([^"]+)",\s*"(\{[^}]+\})"')
    dep_re = re.compile(r"^\s*(\{[^}]+\})\s*=\s*(\{[^}]+\})\s*$")

    projects: Dict[str, Dict[str, Any]] = {}
    current_guid: Optional[str] = None
    in_deps = False

    for line in text.splitlines():
        pm = proj_re.match(line.strip())
        if pm:
            name, rel_path, guid = pm.group(1), pm.group(2).replace("\\", "/"), pm.group(3).upper()
            ext = Path(rel_path).suffix.lower()
            kind = "fortran_vfproj" if ext == ".vfproj" else ("cpp_vcxproj" if ext == ".vcxproj" else "other")
            projects[guid] = {"name": name, "path": rel_path, "guid": guid, "kind": kind, "depends_on_guids": []}
            current_guid = guid
            in_deps = False
            continue
        if "ProjectSection(ProjectDependencies)" in line:
            in_deps = True
            continue
        if "EndProjectSection" in line or line.strip() == "EndProject":
            in_deps = False
            if line.strip() == "EndProject":
                current_guid = None
            continue
        if in_deps and current_guid:
            dm = dep_re.match(line)
            if dm:
                projects[current_guid]["depends_on_guids"].append(dm.group(1).upper())

    fortran_models: List[Dict[str, Any]] = []
    cpp_delegation_projects: List[Dict[str, Any]] = []
    for guid, p in projects.items():
        p["depends_on"] = [projects[g]["name"] for g in p["depends_on_guids"] if g in projects]
        full = (sln_path.parent / p["path"]).resolve()
        if p["kind"] == "fortran_vfproj":
            model = extract_vfproj_model(full, config_name=config_name) if full.is_file() else {"target_name": p["name"], "sources": [], "flags": [], "config_type": "executable", "link_libs": [], "signals": {}}
            model["project_file"] = p["path"]
            model["depends_on"] = p["depends_on"]
            fortran_models.append(model)
        elif p["kind"] == "cpp_vcxproj":
            cpp_delegation_projects.append({"name": p["name"], "path": p["path"], "depends_on": p["depends_on"]})

    return {
        "schema_version": 1,
        "solution": str(sln_path),
        "config": config_name,
        "fortran_projects": fortran_models,
        "cpp_delegation_projects": cpp_delegation_projects,
    }


def render_cmake_skeleton(model: Dict[str, Any], mapped_flags: List[str]) -> str:
    tname = re.sub(r"[^A-Za-z0-9_]+", "_", model["target_name"])
    srcs = "\n  ".join(model["sources"]) or "# add Fortran source files"
    defs = [f[2:] for f in mapped_flags if f.startswith("-D")]
    incs = [f[2:] for f in mapped_flags if f.startswith("-I")]
    opts = [f for f in mapped_flags if not f.startswith(("-D", "-I"))]

    lines = [
        "cmake_minimum_required(VERSION 3.18)",
        f"project({tname} LANGUAGES Fortran)",
        "",
    ]
    if model["config_type"] == "static_library":
        lines.append(f"add_library({tname} STATIC\n  {srcs}\n)")
    elif model["config_type"] == "shared_library":
        lines.append(f"add_library({tname} SHARED\n  {srcs}\n)")
    else:
        lines.append(f"add_executable({tname}\n  {srcs}\n)")
    if opts:
        lines.append(f"target_compile_options({tname} PRIVATE {' '.join(opts)})")
    if defs:
        lines.append(f"target_compile_definitions({tname} PRIVATE {' '.join(defs)})")
    if incs:
        lines.append(f"target_include_directories({tname} PRIVATE {' '.join(incs)})")
    deps = [re.sub(r"[^A-Za-z0-9_]+", "_", d) for d in (model.get("depends_on") or [])]
    if deps:
        lines.append(f"target_link_libraries({tname} PRIVATE {' '.join(deps)})")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("gfortran", "bisheng_flang"), default="gfortran")
    parser.add_argument("--flags", default="", help="Compiler flag string to map")
    parser.add_argument("--vfproj", type=Path, help="Optional Windows .vfproj file to extract build model and flags")
    parser.add_argument("--sln", type=Path, help="Optional Visual Studio .sln file to extract multi-project graph")
    parser.add_argument("--config", default="Release", help="Visual Studio configuration to select (default: Release)")
    parser.add_argument("--emit-cmake", type=Path, help="Optional path to emit starter CMakeLists.txt from --vfproj")
    parser.add_argument("--no-strict-fp", action="store_true", help="Do not auto-inject -ffp-contract=off")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    norm_argv: List[str] = []
    idx = 0
    while idx < len(raw_argv):
        if raw_argv[idx] == "--flags" and idx + 1 < len(raw_argv):
            norm_argv.append(f"--flags={raw_argv[idx + 1]}")
            idx += 2
            continue
        norm_argv.append(raw_argv[idx])
        idx += 1
    args = parser.parse_args(norm_argv)

    if args.sln:
        sln_doc = parse_sln(args.sln.resolve(), config_name=args.config)
        for fp in sln_doc["fortran_projects"]:
            fp["mapped"] = map_tokens(fp.get("flags") or [], target=args.target, strict_fp=not args.no_strict_fp)
        print(json.dumps(sln_doc, ensure_ascii=False, indent=2))
        return 0

    tokens: List[str] = []
    vf_model: Optional[Dict[str, Any]] = None
    if args.vfproj:
        vf_model = extract_vfproj_model(args.vfproj.resolve(), config_name=args.config)
        tokens.extend(vf_model["flags"])
    if args.flags:
        tokens.extend(shlex.split(args.flags))

    res = map_tokens(tokens, target=args.target, strict_fp=not args.no_strict_fp)
    if vf_model is not None:
        res["vfproj_model"] = vf_model
        if args.emit_cmake:
            args.emit_cmake.write_text(render_cmake_skeleton(vf_model, res["mapped_flags"]), encoding="utf-8")
            res["cmake_emitted"] = str(args.emit_cmake)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
