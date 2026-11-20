"""Archived measurements remain auditable after a checkpoint is disproved."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))
from plan9_comparison_withdrawal import withdraw
from plan9_loop_compare import load
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


class ComparisonWithdrawal(unittest.TestCase):
    def test_withdrawal_invalidates_same_spec_and_preserves_original_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            ws = Workspace(root, repo)
            folder = root / "reports/plan9-candidates/r/1/loop-comparisons/job"
            pinned = folder / ".specs/pin.json"
            pinned.parent.mkdir(parents=True)
            write_json(pinned, {"result_tree": "0132", "region_id": "some-loop"})
            spec = ref(ws, pinned)
            active = folder / "spec.json"
            active.write_bytes(pinned.read_bytes())
            output = folder / "abcd"
            output.mkdir()
            binary = output / "entry.test"
            binary.write_bytes(b"archived binary")
            receipt = output / "receipt.json"
            write_json(receipt, {"kind": "complete_loop_comparison", "spec": spec, "binary": ref(ws, binary)})
            old = receipt.read_bytes()
            evidence = root / "recount.log"
            evidence.write_text("Native original ran one load and committed two input bytes")
            reason = "The submitted iterations duplicated the byte count."
            record = withdraw(ws, receipt, evidence, reason)
            self.assertEqual(read_json(record)["status"], "withdrawn")
            self.assertEqual(list(folder.glob("*/receipt.json")), [])
            self.assertEqual((output / "withdrawn-receipt.json").read_bytes(), old)
            self.assertEqual(withdraw(ws, receipt, evidence, reason), record)
            self.assertEqual(read_json(active)["trial_kind"], "withdrawn")
            self.assertEqual(ref(ws, pinned), spec)
            other = folder / "alternate.json"
            other.write_bytes(pinned.read_bytes())
            with self.assertRaisesRegex(WorkspaceError, "Withdrawn comparison"):
                load(ws, ref(ws, other))
            evidence.write_text("altered")
            with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
                load(ws, spec)
