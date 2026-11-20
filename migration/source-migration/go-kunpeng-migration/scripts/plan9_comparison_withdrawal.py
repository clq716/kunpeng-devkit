#!/usr/bin/env python3
"""Withdraw an audited Stage 4 comparison while retaining its original measurement."""
import argparse
import fcntl
import os
from pathlib import Path

from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


def record_path(ws, spec_sha):
    return ws.path(Path("reports/plan9-comparison-withdrawals") / (spec_sha + ".json"))


def check_withdrawal(ws, spec_ref):
    path = record_path(ws, spec_ref["sha256"])
    if path.exists():
        notice = read_json(path)
        if notice.get("spec", {}).get("sha256") != spec_ref["sha256"] or notice.get("status") != "withdrawn":
            raise WorkspaceError("Invalid comparison withdrawal: " + str(path))
        verify_ref(ws, notice["evidence"])
        verify_ref(ws, notice["preserved_receipt"])
        raise WorkspaceError("Withdrawn comparison requires a corrected result tree and specification: " + str(path))


def withdraw(ws, receipt_path, evidence_path, reason):
    path = ws.path(receipt_path)
    folder = path.parent.parent
    if (path.name != "receipt.json" or folder.parent.name != "loop-comparisons"
            or not folder.is_relative_to(ws.path("reports/plan9-candidates")) or not reason.strip()):
        raise WorkspaceError("Select an archived comparison and give its verified reason for withdrawal")
    evidence = ref(ws, evidence_path)
    with (folder / ".comparison.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        kept = path.with_name("withdrawn-receipt.json")
        source = path if path.exists() else kept
        old = read_json(source)
        spec_ref = old["spec"]
        spec = read_json(verify_ref(ws, spec_ref))
        if old.get("kind") != "complete_loop_comparison" or old["binary"]["path"] != ws.relative(path.with_name("entry.test")):
            raise WorkspaceError("The measurement identifies another archive directory")
        verify_ref(ws, old["binary"])
        if not kept.exists():
            os.link(source, kept)
        elif ref(ws, kept)["sha256"] != ref(ws, source)["sha256"]:
            raise WorkspaceError("The preserved measurement differs from the discovered receipt")
        notice = dict(schema_version=1, status="withdrawn", spec=spec_ref, result_tree=spec["result_tree"],
                      preserved_receipt=ref(ws, kept), evidence=evidence, reason=reason)
        record = record_path(ws, spec_ref["sha256"])
        record.parent.mkdir(parents=True, exist_ok=True)
        if record.exists():
            if read_json(record) != notice:
                raise WorkspaceError("The comparison already has a distinct withdrawal")
        else:
            write_json(record, notice)
        failure = path.with_name("failure.json")
        status = dict(spec=spec_ref, error=reason, status="withdrawn", withdrawal=ref(ws, record))
        if failure.exists():
            if read_json(failure) != status:
                raise WorkspaceError("Preserve the existing failure before withdrawing another measurement")
        else:
            write_json(failure, status)
        # Older collectors discover */receipt.json. Keep the exact bytes and
        # all raw runs in place under the separate audit name.
        path.unlink(missing_ok=True)
        # The ordinary scheduler's spec.json is replaceable. Its exact
        # original is already pinned separately under .specs. Deactivate the
        # active selection as well, so older controllers refuse explicit retry.
        active = folder / "spec.json"
        if active.is_file() and ref(ws, active)["sha256"] == spec_ref["sha256"]:
            pinned = verify_ref(ws, spec_ref)
            if pinned == active or pinned.parent != folder / ".specs":
                raise WorkspaceError("Preserve a separately pinned spec before deactivating it")
            inactive = {**spec, "trial_kind": "withdrawn", "withdrawal": ref(ws, record)}
            pointer = folder / (".withdrawn-" + spec_ref["sha256"] + ".json")
            if not pointer.exists():
                write_json(pointer, inactive)
            elif read_json(pointer) != inactive:
                raise WorkspaceError("Different withdrawal marker for this specification")
            # os.replace is atomic; the original spec remains at pinned.
            os.replace(pointer, active)
        return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("work-dir", "repo", "receipt", "evidence"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--reason", required=True)
    args = parser.parse_args()
    print(withdraw(Workspace(args.work_dir, args.repo), args.receipt, args.evidence, args.reason))
