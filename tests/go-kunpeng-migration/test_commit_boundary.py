import copy
import hashlib
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))
from plan9_commit_boundary import checked_effects, frozen_contract
from plan9_loop_compare import check_trials
from plan9_workspace import Workspace, WorkspaceError, ref, write_json


def digest(data):
    return hashlib.sha256(data).hexdigest()


class CommitBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root / "repo")], check=True)
        self.ws = Workspace(self.root, "repo")
        self.input = self.root/"input"
        self.input.write_bytes(b"abc")
        self.golden = self.root/"expected"
        self.golden.write_bytes(b"012345")
        self.effect = "outer:42:write"
        self.spec = dict(entry="Read", function_id="decoder", region_id="outer", input=ref(self.ws, self.input),
                         test="TestRead", trial_kind="complete_loop", local_region_ids=["inner"],
                         effects=[self.effect, "outer:43:progress"], outer_effects=[self.effect])
        self.resource = dict(inputs=[self.spec["input"], ref(self.ws,self.golden)], first_entry={"overlays": []})

    def descriptor(self, unit="bytes", stride=1, version=1, effect=None):
        path = self.root/"boundary.json"
        write_json(path, {**{k:self.spec[k] for k in ("entry","function_id","region_id","input")},
                         "schema_version":version, "unit":unit, "bytes_per_unit":stride, "effect":effect or self.effect,
                         "expected_output":ref(self.ws,self.golden)})
        key = ref(self.ws,path)
        self.resource["inputs"].append(key)
        self.resource["first_entry"]["overlays"] = [{"source":key,"target":"testdata/plan9-loop-boundary.json"}]
        self.spec["boundary_contract"] = frozen_contract(self.ws, self.resource, self.spec)

    def logs(self, mutation=None, stride=1):
        paths = {}
        for mode, trips in (("original",2),("local",3),("whole",3)):
            data = self.golden.read_bytes()
            progress = 4//stride
            checkpoint = {"iterations":trips, "progress":progress,
                          "before":{self.effect:digest(b"\0"*4),"outer:43:progress":digest(b"A")},
                          "after":{self.effect:digest(b"2345"),"outer:43:progress":digest(b"B")},
                          "commit":{"unit":"bytes" if stride==1 else "records", "start":2//stride,
                                    "end":6//stride, "before":"00"*4,"after":b"2345".hex()}}
            row = dict(entry="Read", mode=mode, input_sha256=self.spec["input"]["sha256"], output_sha256=digest(data),
                       state_sha256=digest(b"state"), raw_size=len(data), raw_sha256=digest(data), consumed=3,
                       vector_units=0, local_units=int(mode=="local"), local_region_ids=["inner"] if mode=="local" else [],
                       checkpoint=checkpoint)
            if mutation:
                data = mutation(row,data) or data
            f=self.root/(mode+".jsonl")
            f.with_suffix(".raw").write_bytes(data)
            out = {"Action":"output","Package":".","Test":"TestRead","Output":"PLAN9_LOOP_TRIAL "+json.dumps(row)+"\n"}
            events = [{"Action":"run","Test":"TestRead"}, out, {"Action":"pass","Test":"TestRead"}, {"Action":"pass"}]
            f.write_text("\n".join(map(json.dumps, events))+"\n")
            paths[mode]=ref(self.ws,f)
        return paths

    def test_bytes_keep_physical_activity_separate(self):
        self.descriptor()
        rows = check_trials(self.ws, self.spec, self.logs())
        self.assertEqual([rows[m]["checkpoint"]["iterations"] for m in rows], [2,3,3])

    def test_single_original_operation_can_commit_multiple_input_bytes(self):
        self.spec["outer_effects"].append("outer:43:progress")
        self.descriptor("input_bytes", version=2, effect="outer:43:progress")
        def observed(row, data):
            snap = row["checkpoint"]
            snap.update(iterations=2 if row["mode"] == "whole" else 1, progress=2,
                        commit={"unit":"input_bytes", "start":0, "end":2, "data":b"ab".hex()})
        self.assertEqual(check_trials(self.ws,self.spec,self.logs(observed))["original"]["checkpoint"]["iterations"],1)
        for case in ("one whole trip", "no original operation", "no local operation", "wrong input",
                     "wrong position", "wrong progress state", "wrong local effect", "changed public output"):
            def damaged(row, data):
                observed(row, data)
                snap = row["checkpoint"]
                if case=="one whole trip" and row["mode"]=="whole": snap["iterations"]=1
                if case=="no original operation" and row["mode"]=="original": snap["iterations"]=0
                if case=="no local operation" and row["mode"]=="local": snap["iterations"]=0
                if case=="wrong input": snap["commit"]["data"]=b"ac".hex()
                if case=="wrong position": snap["commit"].update(start=1,end=3)
                if case=="wrong progress state": snap["after"]["outer:43:progress"]=snap["before"]["outer:43:progress"]
                if case=="wrong local effect" and row["mode"]=="local": snap["before"][self.effect]=digest(b"other")
                if case=="changed public output": return b"!" + data[1:]
            with self.subTest(case=case), self.assertRaises(WorkspaceError):
                check_trials(self.ws, self.spec, self.logs(damaged))

    def test_one_wide_original_store_is_valid_for_an_output_interval(self):
        self.descriptor()
        def adjust(row, data):
            if row["mode"]=="original": row["checkpoint"]["iterations"]=1
        rows = check_trials(self.ws, self.spec, self.logs(adjust))
        self.assertEqual(rows["original"]["checkpoint"]["iterations"], 1)

    def test_fixed_width_records_are_measured_in_records(self):
        self.descriptor("records",2)
        self.assertEqual(check_trials(self.ws,self.spec,self.logs(stride=2))["whole"]["checkpoint"]["progress"],2)

    def test_old_contract_still_requires_identical_trips(self):
        self.assertIsNone(frozen_contract(self.ws,self.resource,self.spec))
        with self.assertRaisesRegex(WorkspaceError,"differs from the original"):
            check_trials(self.ws,self.spec,self.logs())

    def test_cannot_drop_a_source_side_effect_from_the_spec(self):
        job = self.root / "job.json"
        write_json(job, {"region":{"function_id":"decoder","region_id":"outer",
            "children":[{"region_id":"inner","source_lines":[43]}],
            "effects":[{"block":"outer","line":42,"kind":"write"},{"block":"outer","line":43,"kind":"progress"}]}})
        attempt = self.root / "attempt.json"
        write_json(attempt, {"job":ref(self.ws,job)})
        archive = {"resources":{"generation_attempt":ref(self.ws,attempt)}}
        checked_effects(self.ws, archive, self.spec)
        with self.assertRaisesRegex(WorkspaceError, "every original effect"):
            checked_effects(self.ws, archive, {**self.spec,"effects":[self.effect]})

    def test_zero_incomplete_tampered_and_unfrozen_commits_fail(self):
        self.descriptor()
        def adjust(row, data, case):
            if row["mode"]!="local":return
            s=row["checkpoint"]
            if case=="activity":s["iterations"]=0
            if case=="consumed":row["consumed"]=0
            if case=="empty":s["commit"]["end"]=s["commit"]["start"]
            if case=="offset":s["commit"]["start"]-=1;s["commit"]["end"]-=1
            if case=="raw":return b"x"+data[1:]
            if case=="effect":s["after"]["outer:43:progress"]=digest(b"wrong")
            if case=="unchanged":s["commit"]["before"]=s["commit"]["after"];s["before"][self.effect]=s["after"][self.effect]
            if case=="units":s["commit"]["unit"]="records"
        for case in ("activity","consumed","empty","offset","raw","effect","unchanged","units"):
            with self.subTest(case=case), self.assertRaises(WorkspaceError):
                check_trials(self.ws,self.spec,self.logs(lambda row,data:adjust(row,data,case)))
        bad = copy.deepcopy(self.resource)
        bad["inputs"].remove(self.spec["boundary_contract"])
        with self.assertRaises(WorkspaceError):
            frozen_contract(self.ws,bad,self.spec)
        with self.assertRaises(WorkspaceError):
            frozen_contract(self.ws,self.resource,{**self.spec,"region_id":"another"})


if __name__=="__main__":
    unittest.main()
