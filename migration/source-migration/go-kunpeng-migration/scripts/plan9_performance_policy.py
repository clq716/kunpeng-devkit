"""Evaluate a sealed Plan 9 policy using already verified measurement summaries."""

from decimal import Decimal, InvalidOperation
import re

from plan9_workspace import WorkspaceError


ROLES = {"representative", "boundary", "diagnostic"}
BASELINES = {"original_arm64", "arm64_scalar", "absolute"}
EXCEPTIONS = {"mandatory_selection", "critical_regression"}
THRESHOLD = Decimal("0.20")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _text(record, field):
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError("Missing performance policy field: " + field)
    return value


def _array(record, field):
    value = record.get(field)
    if not isinstance(value, list):
        raise WorkspaceError("Expected a list for performance field: " + field)
    return value


def _decimal(value, field, *, positive=False):
    try:
        if type(value) not in (str, int, float, Decimal):
            raise InvalidOperation
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise WorkspaceError("Invalid performance number: " + field) from exc
    if not number.is_finite() or number < 0 or (positive and number == 0):
        raise WorkspaceError("Invalid performance number: " + field)
    return number


def _names(record, field):
    values = _array(record, field)
    if not values or any(not isinstance(value, str) or not value.strip() for value in values):
        raise WorkspaceError("Expected nonempty performance identifiers: " + field)
    if len(values) != len(set(values)):
        raise WorkspaceError("Repeated performance identifier: " + field)
    return set(values)


def _workloads(policy):
    rows = {}
    if not _array(policy, "workloads"):
        raise WorkspaceError("Performance policy needs at least one workload")
    for row in policy["workloads"]:
        if not isinstance(row, dict):
            raise WorkspaceError("Invalid performance workload")
        name = _text(row, "id")
        if name in rows:
            raise WorkspaceError("Repeated performance workload: " + name)
        for key in ("entry", "conditions"):
            _text(row, key)
        if not DIGEST.fullmatch(_text(row, "input_sha256")):
            raise WorkspaceError("Invalid performance workload input digest: " + name)
        role = _text(row, "role")
        if role not in ROLES or type(row.get("critical")) is not bool:
            raise WorkspaceError("Invalid performance workload role or critical flag: " + name)
        best = _text(row, "best_scalar")
        scalars = _names(row, "scalar_variants")
        eligible = _names(row, "eligible_variants")
        if best not in scalars or not scalars <= eligible:
            raise WorkspaceError("Best scalar and scalar peers must belong to eligible variants: " + name)
        if row["critical"] or role == "representative" or "default_check" in row:
            _text(row, "default_check")
            kind = _text(row, "baseline_kind")
            if kind not in BASELINES:
                raise WorkspaceError("Unknown default performance baseline: " + name)
            if kind == "absolute":
                if "default_baseline" in row:
                    raise WorkspaceError("Absolute default performance has no baseline: " + name)
            else:
                _text(row, "default_baseline")
            if "default_entry" in row:
                _text(row, "default_entry")
        if _decimal(row.get("max_regression", 0), "max_regression") > 1:
            raise WorkspaceError("Maximum performance regression must be a fraction from 0 to 1: " + name)
        rows[name] = row
    return rows


def _exceptions(policy, workloads):
    exceptions = {}
    for row in _array(policy, "exceptions") if "exceptions" in policy else []:
        if not isinstance(row, dict):
            raise WorkspaceError("Invalid performance exception")
        name, kind = _text(row, "workload"), _text(row, "kind")
        if name not in workloads or kind not in EXCEPTIONS or (name, kind) in exceptions:
            raise WorkspaceError("Unknown or repeated performance exception: " + name)
        _text(row, "decision")
        _text(row, "reason")
        exceptions[name, kind] = row
    return exceptions


def validate_policy(policy):
    """Check the policy schema. The caller verifies the Stage 3 decision identities."""
    if not isinstance(policy, dict) or type(policy.get("schema_version")) is not int or policy["schema_version"] != 1:
        raise WorkspaceError("Expected a version 1 performance policy")
    workloads = _workloads(policy)
    _exceptions(policy, workloads)
    return policy


def _match(record, workloads, *, default=False):
    if not isinstance(record, dict):
        raise WorkspaceError("Invalid normalized performance evidence")
    name = _text(record, "workload")
    workload = workloads.get(name)
    if workload is None:
        raise WorkspaceError("Performance evidence names an unknown workload: " + name)
    entry = workload.get("default_entry", workload["entry"]) if default else workload["entry"]
    if (record.get("entry") != entry or record.get("input_sha256") != workload["input_sha256"]
            or record.get("conditions") != workload["conditions"]):
        raise WorkspaceError("Performance evidence differs from its sealed workload: " + name)
    return name, workload


def _significance(record):
    if type(record.get("significant")) is not bool:
        raise WorkspaceError("Performance evidence is missing its significance decision")
    return record["significant"]


def _comparisons(records, workloads):
    output = {name: {} for name in workloads}
    for record in records:
        name, workload = _match(record, workloads)
        baseline = _text(record, "baseline_variant")
        candidate = _text(record, "candidate_variant")
        pair = frozenset((baseline, candidate))
        if len(pair) != 2 or not pair <= set(workload["eligible_variants"]) or pair in output[name]:
            raise WorkspaceError("Invalid or repeated performance comparison: " + name)
        output[name][pair] = {
            "times": {
                baseline: _decimal(record.get("baseline_ns"), "baseline_ns", positive=True),
                candidate: _decimal(record.get("candidate_ns"), "candidate_ns", positive=True),
            },
            "significant": _significance(record),
        }
    return output


def _defaults(records, workloads):
    output = {}
    for record in records:
        name, workload = _match(record, workloads, default=True)
        kind = _text(record, "baseline_kind")
        if (name in output or record.get("production_default") is not True or "default_check" not in workload
                or record.get("check_id") != workload["default_check"] or kind != workload["baseline_kind"]):
            raise WorkspaceError("Invalid or repeated production default measurement: " + name)
        variant = _text(record, "variant")
        if variant not in workload["eligible_variants"]:
            raise WorkspaceError("Production default measured an ineligible variant: " + name)
        candidate = _decimal(record.get("candidate_ns"), "candidate_ns", positive=True)
        if kind == "absolute":
            if any(key in record for key in ("baseline_identity", "baseline_ns")):
                raise WorkspaceError("Absolute production measurement cannot declare a baseline: " + name)
            baseline, significant = None, False
        else:
            if record.get("baseline_identity") != workload["default_baseline"]:
                raise WorkspaceError("Production default used a different baseline: " + name)
            baseline = _decimal(record.get("baseline_ns"), "baseline_ns", positive=True)
            significant = _significance(record)
        output[name] = (variant, baseline, candidate, significant)
    return output


def _issue(name, code, status, **details):
    return {"workload": name, "code": code, "status": status, **details}


def _status(issues):
    if any(issue["status"] == "fail" for issue in issues):
        return "fail"
    return "partial" if issues else "pass"


def _entry_selection(workload, comparisons):
    name = workload["id"]
    best = workload["best_scalar"]
    peers = set(workload["scalar_variants"]) - {best}
    issues, required = [], []
    scalar_resolved = True
    for variant in workload["eligible_variants"]:
        if variant == best:
            continue
        comparison = comparisons.get(frozenset((best, variant)))
        if comparison is None:
            if variant in peers:
                scalar_resolved = False
            if variant in peers or workload["role"] != "diagnostic":
                issues.append(_issue(name, "missing_comparison", "partial",
                                     best_scalar=best, variant=variant))
            continue
        times = comparison["times"]
        if variant in peers and comparison["significant"] and times[variant] < times[best]:
            scalar_resolved = False
            issues.append(_issue(name, "inferior_scalar_baseline", "fail",
                                 best_scalar=best, faster_scalar=variant))
        if (workload["role"] == "representative" and comparison["significant"]
                and times[best] - times[variant] > THRESHOLD * times[best]):
            required.append(variant)
    return issues, required if scalar_resolved else []


def _production_selection(workload, measured, required, comparisons, exceptions):
    name = workload["id"]
    if measured is None:
        return (None, [_issue(name, "missing_production_default", "partial", check_id=workload["default_check"])]
                if "default_check" in workload else [])
    variant, baseline, candidate, significant = measured
    issues = []
    if workload["critical"] and baseline is None:
        issues.append(_issue(name, "missing_critical_baseline", "partial", variant=variant,
                             candidate_ns=str(candidate)))
    if workload["critical"] and baseline is not None:
        limit = _decimal(workload.get("max_regression", 0), "max_regression")
        if candidate - baseline > limit * baseline:
            code = "critical_regression" if significant else "critical_regression_inconclusive"
            issues.append(_issue(name, code, "fail" if significant else "partial",
                                 variant=variant, baseline_ns=str(baseline), candidate_ns=str(candidate),
                                 max_regression=str(limit)))
    if required and variant not in required:
        exception = exceptions.get((name, "mandatory_selection"))
        details = {"exception": exception} if exception else {}
        issues.append(_issue(name, "mandatory_route_not_deployed", "partial",
                             variant=variant, required_routes=required, **details))
    if variant in required:
        for alternative in required:
            pair = comparisons.get(frozenset((variant, alternative)))
            if pair and pair["significant"] and pair["times"][alternative] < pair["times"][variant]:
                issues.append(_issue(name, "faster_mandatory_route_not_deployed", "partial",
                                     variant=variant, faster_variant=alternative))
    return variant, issues


def evaluate_policy(policy, comparisons, defaults):
    """Evaluate normalized evidence for each sealed workload and the actual default."""
    validate_policy(policy)
    workloads = {row["id"]: row for row in policy["workloads"]}
    exceptions = _exceptions(policy, workloads)
    entry_data, default_data = _comparisons(comparisons, workloads), _defaults(defaults, workloads)
    report, issues = [], []
    for name, workload in workloads.items():
        row_issues, required = _entry_selection(workload, entry_data[name])
        default, default_issues = _production_selection(
            workload, default_data.get(name), required, entry_data[name], exceptions)
        row_issues.extend(default_issues)
        issues.extend(row_issues)
        report.append({"id": name, "status": _status(row_issues), "default": default,
                       "critical": workload["critical"], "best_scalar": workload["best_scalar"],
                       "required_routes": required, "issues": row_issues})
    return {"status": _status(issues), "workloads": report, "issues": issues}
