#!/usr/bin/env python3
"""Select and render semantic tests for ordinary Go Plan 9 candidates."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile

if __name__ == "__main__":
    sys.dont_write_bytecode = True

GO_KEYWORDS = set(
    "break default func interface select case defer go map struct chan else goto package switch const fallthrough if range type continue for import return var".split()
)
PLACEHOLDER = re.compile(r"{{\s*([^{}]+?)\s*}}")

IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]*")


def semantic_value(value):
    return type(value) in (bool, int) or isinstance(value, str) and bool(value.strip())


def region_facts(region):
    region_id = region["id"]
    facts = region.get("semantic_facts", {})
    if not isinstance(facts, dict):
        raise ValueError("semantic_facts must be an object: " + region_id)
    values = {}
    for name, fact in facts.items():
        if (
            not IDENTIFIER.fullmatch(name)
            or not isinstance(fact, dict)
            or not semantic_value(fact.get("value"))
        ):
            raise ValueError(f"Invalid semantic fact {name}: {region_id}")
        evidence = fact.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError(f"Missing evidence for semantic fact {name}: {region_id}")
        values[name] = fact["value"]
    return values


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


SKILL = Path(__file__).resolve().parent.parent
_V7_TESTS = SKILL / "assets" / "plan9-arm64" / "tests"
ASSETS = _V7_TESTS if _V7_TESTS.is_dir() else (SKILL / "assets" / "plan9-arm64" / "optimizations" / "tests")
LENGTH_FILTERS = {
    "empty": lambda n: n == 0,
    "single": lambda n: n == 1,
    "nonempty": lambda n: n > 0,
    "at-least-two": lambda n: n >= 2,
    "all": lambda n: True,
}
TEMPLATES = {
    "differential_test.go.tmpl": {
        "PACKAGE",
        "TEST_NAME",
        "CASES",
        "CALLS",
        "STORAGE_IMPORTS",
        "PASS_MARKER",
    },
    "writable_states.go.tmpl": {"ACTUAL", "REFERENCE", "NAN_CLASS"},
    "writable_calls.go.tmpl": {"ACTUAL", "REFERENCE", "NAN_CLASS"},
    "benchmark_test.go.tmpl": {"PACKAGE", "BENCH_NAME", "WORKLOADS", "PREPARE"},
    "guard_page_test.go.tmpl": {"PACKAGE", "TEST_NAME", "CALL_GUARDED"},
}
GO_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
TEST_NAME = re.compile(r"Test[A-Z0-9_][A-Za-z0-9_]*(?:/[^\s/]+)*")
BENCH_NAME = re.compile(r"Benchmark[A-Z0-9_][A-Za-z0-9_]*")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_LENGTH = (1 << 63) - 1


def need(ok, message):
    if not ok:
        raise ValueError(message)


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def objects(data, label):
    need(
        isinstance(data, list) and all(isinstance(item, dict) for item in data),
        f"{label} must be an array of objects",
    )
    return data


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def has_text(value):
    return isinstance(value, str) and bool(value.strip())


def go_name(value):
    return matches(GO_NAME, value) and value not in GO_KEYWORDS and value != "_"


def relative_path(value, *, allow_dot=False):
    need(
        has_text(value) and "\\" not in value and "\0" not in value,
        "Expected a project or work directory relative path",
    )
    path = Path(value)
    need(
        not path.is_absolute()
        and path.as_posix() == value
        and ".." not in path.parts
        and (allow_dot or path.parts),
        f"Invalid relative path: {value}",
    )
    return path


def contained(root, path):
    return path == root or root in path.parents


def local_path(root, path):
    resolved = (root / path).resolve()
    need(contained(root, resolved), f"Path escapes its root: {path}")
    return resolved


def valid_requirements(required):
    return isinstance(required, dict) and all(
        matches(IDENTIFIER, key)
        and isinstance(values, list)
        and values
        and all(semantic_value(value) for value in values)
        for key, values in required.items()
    )


def load_assets():
    catalog = read_json(ASSETS / "cases.json")
    need(catalog.get("schema_version") == 1, "Expected test case catalog schema_version=1")
    families = set()
    selectors = set()
    for suite in objects(catalog.get("suites"), "suites"):
        family = suite.get("family")
        selector = suite.get("selectors")
        need(matches(IDENTIFIER, family) and family not in families, "Expected a unique semantic test family")
        need(
            isinstance(selector, dict)
            and set(selector) == {"operation", "element_bits"}
            and matches(IDENTIFIER, selector["operation"])
            and type(selector["element_bits"]) is int
            and selector["element_bits"] in (8, 16, 32, 64),
            f"Invalid selectors for {family}",
        )
        need(type(suite.get("writable_slices")) is bool, f"Declare writable slice behavior for {family}")
        lane_bits = suite.get("lane_bits", selector["element_bits"])
        need(type(lane_bits) is int and lane_bits in (8, 16, 32, 64), f"Invalid lane width for {family}")
        if "batch_elements" in suite:
            need(type(suite["batch_elements"]) is int and 0 < suite["batch_elements"] <= MAX_LENGTH,
                 f"Invalid batch size for {family}")
        key = (selector["operation"], selector["element_bits"])
        need(key not in selectors, "Duplicate semantic test family selector")
        families.add(family)
        selectors.add(key)
        case_ids = set()
        shared = suite.get("requires", {})
        need(valid_requirements(shared), f"Invalid shared semantic requirements for {family}")
        cases = objects(suite.get("cases"), f"{family}.cases")
        need(cases, f"No cases for {family}")
        for case in cases:
            identifier = case.get("id")
            need(
                matches(IDENTIFIER, identifier)
                and identifier not in case_ids
                and matches(IDENTIFIER, case.get("scenario")),
                f"Invalid or duplicate case: {identifier}",
            )
            need(
                case.get("scope", "both") in ("both", "function", "region")
                and case.get("lengths") in LENGTH_FILTERS,
                f"Invalid scope or lengths for {identifier}",
            )
            required = case.get("requires", {})
            need(
                valid_requirements(required) and not shared.keys() & required.keys(),
                f"Invalid semantic requirements for {identifier}",
            )
            case_ids.add(identifier)
    need(families, "Expected at least one test family")

    templates = {}
    for name, fields in TEMPLATES.items():
        source = (ASSETS / name).read_text(encoding="utf-8")
        need(set(PLACEHOLDER.findall(source)) == fields, f"Invalid placeholders in {name}")
        templates[name] = source
    return catalog, templates, digest(json_bytes({"cases": catalog, "templates": templates}))


def semantic_scope(doc, region_id):
    function = doc.get("function_id")
    need(
        doc.get("schema_version") == 1 and has_text(function),
        "Expected a schema_version=1 semantics record with function_id",
    )
    if region_id is None:
        contract = doc.get("contract", {})
        need(isinstance(contract, dict), "contract must be an object")
        source = {"id": "function", "semantic_facts": contract.get("semantic_facts", {})}
    else:
        found = [row for row in objects(doc.get("regions"), "regions") if row.get("id") == region_id]
        need(len(found) == 1, f"Expected one region with ID {region_id}")
        source = found[0]
    return function, region_facts(source)


def reuse_records(doc):
    tests = objects(doc.get("tests"), "tests")
    seen = set()
    for test in tests:
        identity = (relative_path(test.get("package"), allow_dot=True), test.get("name"))
        need(
            matches(TEST_NAME, identity[1]) and identity not in seen,
            f"Invalid or duplicate existing test: {identity[1]}",
        )
        case_ids = test.get("case_ids")
        need(
            has_text(test.get("evidence"))
            and isinstance(case_ids, list)
            and case_ids
            and all(matches(IDENTIFIER, case) for case in case_ids)
            and len(case_ids) == len(set(case_ids)),
            f"Record covered case IDs and assertion evidence for {identity[1]}",
        )
        inputs = objects(test.get("inputs"), f"{identity[1]}.inputs")
        need(inputs, f"Record real test inputs for {identity[1]}")
        for item in inputs:
            relative_path(item.get("path"))
            need(matches(DIGEST, item.get("sha256")), f"Record SHA-256 for {item.get('path')}")
        seen.add(identity)
    return tests


def eligible_lengths(bits, vls, limit, facts, *, batch=None):
    minimum = facts.get("min_elements", 0)
    maximum = facts.get("max_elements", MAX_LENGTH)
    multiple = facts.get("length_multiple", 1)
    need(
        all(type(value) is int for value in (minimum, maximum, multiple))
        and 0 <= minimum <= maximum <= MAX_LENGTH
        and 1 <= multiple <= MAX_LENGTH,
        "Invalid semantic element-count constraints",
    )
    if limit is not None:
        maximum = min(maximum, limit)
    first_allowed = (minimum + multiple - 1) // multiple * multiple
    lengths = {0, 1, 2, 3, first_allowed}
    for size in {16, *vls}:
        lanes = size * 8 // bits
        lengths.update((lanes - 1, lanes, lanes + 1, 2 * lanes + 1))
    if batch is not None:
        lengths.update((batch - 1, batch, batch + 1))
    return sorted(length for length in lengths if minimum <= length <= maximum and length % multiple == 0)


def case_values(suite, case, facts, scope):
    missing = []
    mismatches = {}
    required = {**suite.get("requires", {}), **case.get("requires", {})}
    for field, allowed in required.items():
        if field not in facts:
            missing.append(field)
        elif not any(type(facts[field]) is type(value) and facts[field] == value for value in allowed):
            mismatches[field] = {"expected": allowed, "actual": facts[field]}
    if case.get("scope", "both") not in ("both", scope):
        mismatches["scope"] = {"expected": [case["scope"]], "actual": scope}
    return missing, mismatches


def previous_cases(manifest, selection):
    if manifest is None:
        return set()
    keys = ("schema_version", "function_id", "region_id", "family", "assets_sha256", "writable_slices")
    need(
        all(manifest.get(key) == selection[key] for key in keys),
        "Previous manifest belongs to a different test subject or asset version",
    )
    case_ids = manifest.get("case_ids")
    need(
        isinstance(case_ids, list) and all(matches(IDENTIFIER, case) for case in case_ids),
        "Previous manifest has no valid case IDs",
    )
    return set(case_ids)


def select(doc, region_id, tests, vls, limit, catalog, asset_sha, previous=None):
    function_id, facts = semantic_scope(doc, region_id)
    need(
        all(16 <= vl <= 256 and vl % 16 == 0 for vl in vls),
        "SVE VL must be 16–256 bytes in multiples of 16",
    )
    need(limit is None or 0 <= limit <= MAX_LENGTH, "max-elements must be a nonnegative Go int")
    suite = next(
        (
            item
            for item in catalog["suites"]
            if all(
                type(facts.get(key)) is type(value) and facts[key] == value
                for key, value in item["selectors"].items()
            )
        ),
        None,
    )
    missing = sorted({"operation", "element_bits"} - facts.keys())
    result = {
        "schema_version": 1,
        "status": "selected" if suite else "pending" if missing else "no_applicable_suite",
        "function_id": function_id,
        "region_id": region_id,
        "family": suite["family"] if suite else None,
        "assets_sha256": asset_sha,
        "semantic_sha256": digest(json_bytes(doc)),
        "missing": missing,
        "cases": [],
        "reused_tests": [],
    }
    result["writable_slices"] = (
        bool(suite and suite["writable_slices"])
        or facts.get("effects") not in (None, "read-only", "pure")
        or (previous or {}).get("writable_slices") is True
    )
    covered = previous_cases(previous, result)
    result["prior_case_ids"] = sorted(covered)
    if not suite:
        return result
    stable_lengths = eligible_lengths(
        suite.get("lane_bits", suite["selectors"]["element_bits"]), vls, limit, facts,
        batch=suite.get("batch_elements"),
    )
    if result["writable_slices"]:
        tests = [test for test in tests if has_text(test.get("independent_storage_evidence"))]
    reused = {case for test in tests for case in test["case_ids"]}
    for case in suite["cases"]:
        case_missing, mismatches = case_values(
            suite, case, facts, "function" if region_id is None else "region"
        )
        for length in filter(LENGTH_FILTERS[case["lengths"]], stable_lengths):
            case_id = f"{case['id']}-n{length}"
            if case_id in covered:
                continue
            status = (
                "inapplicable"
                if mismatches
                else "pending"
                if case_missing
                else "reuse"
                if case_id in reused
                else "generate"
            )
            result["cases"].append(
                {
                    "id": case_id,
                    "scenario": case["scenario"],
                    "length": length,
                    "seed": 1,
                    "status": status,
                    "missing": case_missing,
                    "mismatches": mismatches,
                }
            )
    used = {case["id"] for case in result["cases"] if case["status"] == "reuse"}
    result["reused_tests"] = [test for test in tests if used.intersection(test["case_ids"])]
    return result


def selected_cases(selection, asset_sha):
    need(
        selection.get("schema_version") == 1 and selection.get("assets_sha256") == asset_sha,
        "Expected current schema_version=1 selection and matching test assets; run select again",
    )
    need(has_text(selection.get("function_id")), "Selection has no function identity")
    cases = objects(selection.get("cases"), "selection.cases")
    ids = set()
    for case in cases:
        identifier = case.get("id")
        need(
            matches(IDENTIFIER, identifier)
            and identifier not in ids
            and matches(IDENTIFIER, case.get("scenario"))
            and type(case.get("length")) is int
            and 0 <= case["length"] <= MAX_LENGTH
            and type(case.get("seed")) is int
            and -MAX_LENGTH - 1 <= case["seed"] <= MAX_LENGTH
            and case.get("status") in ("generate", "reuse", "pending", "inapplicable"),
            "Invalid or duplicate selected case",
        )
        ids.add(identifier)
    return cases


def render_text(source, values):
    return PLACEHOLDER.sub(lambda match: values[match[1]], source)


def case_literals(rows, *, differential=False):
    lines = []
    for row in rows:
        scenario = f", scenario: {json.dumps(row['scenario'])}" if differential else ""
        lines.append(
            f"\t\t{{name: {json.dumps(row['id'])}{scenario}, length: {row['length']}, seed: {row['seed']}}},"
        )
    return "\n".join(lines)


def add_input(files, target, data, overlay):
    earlier = files.setdefault(target.as_posix(), (data, overlay))
    need(earlier == (data, overlay), f"Conflicting test inputs for {target}")


def add_new_input(files, project, target, data):
    destination = local_path(project, target)
    need(
        not destination.exists() and not (project / target).is_symlink() and target.as_posix() not in files,
        f"New test target already exists: {target}",
    )
    add_input(files, target, data, True)


def use_existing(files, project, package_dir, tests):
    names = []
    for test in tests:
        need(Path(test["package"]) == package_dir, "Reused tests must belong to the selected Go package")
        for item in test["inputs"]:
            target = relative_path(item["path"])
            data = local_path(project, target).read_bytes()
            need(digest(data) == item["sha256"], f"Reused test input changed: {target}")
            add_input(files, target, data, False)
        names.append(test["name"])
    return sorted(names)


def benchmark_rows(benchmark):
    need(
        isinstance(benchmark, dict)
        and matches(BENCH_NAME, benchmark.get("name"))
        and go_name(benchmark.get("prepare")),
        "Benchmark requires a Go benchmark name and prepare function",
    )
    rows = objects(benchmark.get("workloads"), "benchmark.workloads")
    ids = set()
    for row in rows:
        identifier = row.get("id")
        need(
            matches(IDENTIFIER, identifier)
            and identifier not in ids
            and type(row.get("length")) is int
            and 0 <= row["length"] <= MAX_LENGTH
            and type(row.get("seed")) is int
            and -MAX_LENGTH - 1 <= row["seed"] <= MAX_LENGTH,
            "Invalid or duplicate benchmark workload",
        )
        ids.add(identifier)
    need(rows, "Benchmark requires an explicit workload")
    return rows


def differential_source(templates, fixture, writable, nan_class):
    package, name, actual, reference = (
        fixture[key] for key in ("package", "test_name", "actual", "reference")
    )
    need(
        go_name(package)
        and matches(TEST_NAME, name)
        and "/" not in name
        and name != "TestMain"
        and go_name(actual)
        and go_name(reference)
        and actual != reference,
        "Expected a package, a test function and distinct actual/reference adapters",
    )
    calls = (
        templates[
            "writable_states.go.tmpl" if fixture.get("storage") == "states" else "writable_calls.go.tmpl"
        ].rstrip()
        if writable
        else "\t\t\twant := {{REFERENCE}}(tt.length, tt.scenario, tt.seed)\n"
        "\t\t\tgot := {{ACTUAL}}(tt.length, tt.scenario, tt.seed)"
    )
    values = {
        "PACKAGE": package,
        "TEST_NAME": name,
        "CASES": case_literals(fixture["cases"], differential=True),
        "STORAGE_IMPORTS": '\t"math"\n' if writable else "",
        "PASS_MARKER": (
            '\t\t\tif len(actualSpans) > 0 {\n\t\t\t\tt.Log("PLAN9_WRITABLE_OK")\n\t\t\t}\n'
            if writable
            else ""
        ),
        "CALLS": render_text(
            calls, {"ACTUAL": actual, "REFERENCE": reference, "NAN_CLASS": str(nan_class).lower()}
        ),
    }
    return render_text(templates["differential_test.go.tmpl"], values).encode("utf-8")


def generated_tests(files, project, package_dir, selection, cases, bindings, templates, writable, nan_class):
    subject = [selection["function_id"], selection.get("region_id")]
    names = []
    benchmarks = []
    pending = [case["id"] for case in cases if case["status"] == "pending"]
    missing = list(selection.get("missing", []))
    fixture = None
    requested = [case for case in cases if case["status"] == "generate"]
    package = bindings.get("package")
    if requested:
        fields = ("package", "test_name", "actual", "reference", "reference_evidence")
        absent = [field for field in fields if not has_text(bindings.get(field))]
        if absent:
            missing.extend(absent)
            pending.extend(case["id"] for case in requested)
        else:
            name = bindings["test_name"]
            fixture = {key: bindings[key] for key in ("package", "test_name", "actual", "reference")}
            storage = bindings.get("storage", "slices")
            need(storage in ("states", "slices"), "storage must identify slices or nested writable states")
            fixture["storage"] = storage
            fixture["cases"] = [
                {key: case[key] for key in ("id", "scenario", "length", "seed")} for case in requested
            ]
            key = digest(json_bytes([*subject, name]))[:12]
            target = package_dir / f"plan9_semantic_{key}_arm64_test.go"
            fixture["target"] = target.as_posix()
            add_new_input(
                files, project, target, differential_source(templates, fixture, writable, nan_class)
            )
            names = [f"{name}/{case['id']}" for case in requested]
    if "benchmark" in bindings:
        bench = bindings["benchmark"]
        rows = benchmark_rows(bench)
        need(go_name(package), "Benchmark requires the project Go package name")
        values = {
            "PACKAGE": package,
            "BENCH_NAME": bench["name"],
            "WORKLOADS": case_literals(rows),
            "PREPARE": bench["prepare"],
        }
        key = digest(json_bytes([*subject, bench["name"]]))[:12]
        target = package_dir / f"plan9_bench_{key}_arm64_test.go"
        add_new_input(
            files, project, target, render_text(templates["benchmark_test.go.tmpl"], values).encode("utf-8")
        )
        benchmarks = [f"{bench['name']}/{item['id']}" for item in rows]
    return names, benchmarks, sorted(pending), sorted(set(missing)), fixture if writable else None


def add_adapters(files, project, work, package_dir, bindings):
    for adapter in objects(bindings.get("adapters", []), "adapters"):
        target = relative_path(adapter.get("target"))
        is_test = target.parent == package_dir and target.name.endswith("_test.go")
        is_fixture = package_dir / "testdata" in target.parents
        need(
            is_test or is_fixture,
            f"Adapter must add a Go test or testdata in the selected package: {target}",
        )
        source = local_path(work, relative_path(adapter.get("path")))
        add_new_input(files, project, target, source.read_bytes())


def publish(output, artifacts):
    need(not output.is_symlink(), f"Test output is a symlink: {output}")
    if output.exists():
        need(output.is_dir(), f"Test output already exists: {output}")
        for name, content in artifacts.items():
            target = output / name
            need(
                target.resolve() == target and target.is_file() and target.read_bytes() == content,
                f"Existing test output differs: {target}",
            )
        return
    output.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".render-", dir=output.parent) as temp:
        stage = Path(temp) / "files"
        for name, content in artifacts.items():
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        try:
            stage.rename(output)
        except OSError:
            if not output.exists():
                raise
            publish(output, artifacts)


def render(selection, bindings, work, project, catalog, templates, asset_sha):
    extra = objects(bindings.get("writable_cases", []), "writable_cases")
    manual = [{**case, "status": "generate"} for case in extra]
    cases = selected_cases({**selection, "cases": [*selection["cases"], *manual]}, asset_sha)
    need(
        work.is_dir() and project.is_dir() and not contained(project, work) and not contained(SKILL, work),
        "Render requires an existing work directory outside the project and Skill",
    )
    package_dir = relative_path(bindings.get("package_dir"), allow_dot=True)
    need(local_path(project, package_dir).is_dir(), "Selected project package directory does not exist")
    suite = next((row for row in catalog["suites"] if row["family"] == selection.get("family")), {})
    required = selection.get("writable_slices")
    need(
        type(required) is bool and (not suite.get("writable_slices") or required),
        "Writable family needs independent storage; rerun select",
    )
    required = required or bool(extra)
    writable = bindings.get("writable_slices", required)
    need(
        type(writable) is bool and (not required or writable),
        "Cannot disable required writable_slices isolation",
    )
    nan_class = suite.get("requires", {}).get("rounding") == ["default-binary64-nan-class"]
    files = {}
    reused = reuse_records({"tests": selection.get("reused_tests")})
    reused_ids = {case["id"] for case in cases if case["status"] == "reuse"}
    need(
        reused_ids <= {case for test in reused for case in test["case_ids"]}
        and all(reused_ids.intersection(test["case_ids"]) for test in reused),
        "Reuse evidence disagrees with selected cases",
    )
    need(
        not writable or all(has_text(test.get("independent_storage_evidence")) for test in reused),
        "Reused writable tests must identify independent starting storage",
    )
    names = use_existing(files, project, package_dir, reused)
    generated, benchmarks, pending, missing, fixture = generated_tests(
        files, project, package_dir, selection, cases, bindings, templates, writable, nan_class
    )
    if generated or benchmarks:
        add_adapters(files, project, work, package_dir, bindings)
    need(
        not {name.split("/")[0] for name in names}.intersection(name.split("/")[0] for name in generated),
        "Generated and reused Go test names collide",
    )
    prior = selection.get("prior_case_ids", [])
    need(
        isinstance(prior, list)
        and all(matches(IDENTIFIER, case) for case in prior)
        and not set(prior).intersection(case["id"] for case in cases),
        "Invalid prior case IDs",
    )
    covered = set(prior)
    covered.update(
        case["id"]
        for case in cases
        if case["status"] == "reuse" or (generated and case["status"] == "generate")
    )

    fingerprint = digest(
        json_bytes(
            {
                "selection": selection,
                "bindings": bindings,
                "files": [
                    [target, digest(data), overlay] for target, (data, overlay) in sorted(files.items())
                ],
            }
        )
    )
    relative = Path("semantic-tests") / fingerprint
    output = local_path(work, relative)
    need(
        output == work / relative
        and not contained(project, output)
        and not contained(output.parent, project),
        "Test output must stay outside the project",
    )
    inputs = []
    overlays = []
    artifacts = {}
    for target, (data, overlay) in sorted(files.items()):
        name = f"inputs/{target}"
        path = (relative / name).as_posix()
        inputs.append({"path": path, "target": target})
        if overlay:
            overlays.append({"target": target, "source": {"path": path, "sha256": digest(data)}})
        artifacts[name] = data
    manifest = {
        "schema_version": 1,
        "status": "pending" if pending or missing or not (names or generated) else "rendered",
        "manifest": (relative / "manifest.json").as_posix(),
        "selection_sha256": digest(json_bytes(selection)),
        "assets_sha256": asset_sha,
        "function_id": selection["function_id"],
        "region_id": selection.get("region_id"),
        "family": selection.get("family"),
        "writable_slices": writable,
        "package": package_dir.as_posix(),
        "go_test_package": "." if package_dir == Path(".") else "./" + package_dir.as_posix(),
        "differential_tests": sorted(names + generated),
        "case_ids": sorted(covered),
        "reference_evidence": bindings["reference_evidence"] if generated else None,
        "benchmark_tests": benchmarks,
        "pending_cases": pending,
        "missing": missing,
        "inputs": inputs,
        "overlays": overlays,
    }
    if fixture:
        manifest["writable_fixture"] = fixture
    artifacts["manifest.json"] = json_bytes(manifest)
    publish(output, artifacts)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    choose = commands.add_parser("select")
    choose.add_argument("--semantics", type=Path, required=True)
    choose.add_argument("--region")
    choose.add_argument("--reuse", type=Path)
    choose.add_argument("--append-to", type=Path, help="Add cases absent from a previous render manifest")
    choose.add_argument("--vl-bytes", type=int, action="append", default=[])
    choose.add_argument("--max-elements", type=int)
    generate = commands.add_parser("render")
    for name in ("selection", "bindings", "work-dir", "project-root"):
        generate.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        catalog, templates, asset_sha = load_assets()
        if args.command == "select":
            reuse = reuse_records(read_json(args.reuse)) if args.reuse else []
            previous = read_json(args.append_to) if args.append_to else None
            result = select(
                read_json(args.semantics),
                args.region,
                reuse,
                args.vl_bytes,
                args.max_elements,
                catalog,
                asset_sha,
                previous,
            )
        else:
            result = render(
                read_json(args.selection),
                read_json(args.bindings),
                args.work_dir.resolve(),
                args.project_root.resolve(),
                catalog,
                templates,
                asset_sha,
            )
        sys.stdout.buffer.write(json_bytes(result))
        return 0
    except (ValueError, OSError, TypeError, KeyError) as error:
        print(f"Plan 9 semantic tests: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
