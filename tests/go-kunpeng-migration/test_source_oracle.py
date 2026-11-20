"""An alternate wire encoding cannot waive the observable result or a single returned source state."""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import unittest

from test_complete_loop import SCRIPTS
from plan9_loop_compare import check_trials
from plan9_source_oracle import capture, read_oracle
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


GO_TEST = r'''package transform
import ("crypto/sha256"; "encoding/json"; "fmt"; "io/ioutil"; "os"; "testing")
func hash(data []byte) string {return fmt.Sprintf("%x",sha256.Sum256(data))}
func actual() ([]byte, []interface{}) {
 input,err:=ioutil.ReadFile(os.Getenv("PLAN9_ENTRY_INPUT"));if err!=nil{panic(err)}
 out:=[]byte{}; frames:=[]interface{}{}
 for i,b:=range input{
   before:=hash(out); out=append(out,byte(advance(uint64(b))))
   frames=append(frames,map[string]interface{}{"before":map[string]string{"output":before},
       "after":map[string]string{"output":hash(out)},"iterations":i+1,"progress":i+1})
 }; return out,frames
}
func TestOriginal(t *testing.T){
 input,_:=ioutil.ReadFile(os.Getenv("PLAN9_ENTRY_INPUT"));out,frames:=actual()
 row:=map[string]interface{}{"input_sha256":hash(input),"consumed":len(input),"raw_sha256":hash(out),
     "raw_size":len(out),"logical_sha256":hash(out),"state_sha256":hash([]byte("finished")),"boundaries":frames}
 data,_:=json.Marshal(row);fmt.Printf("PLAN9_SOURCE_ORACLE %s\n",data)
}
func TestTarget(t *testing.T){
 in,err:=ioutil.ReadFile(os.Getenv("PLAN9_ENTRY_INPUT"));if err!=nil{t.Fatal(err)}
 mode:=os.Getenv("TRIAL_MODE"); out,frames:=actual()
 raw:=append([]byte{},out...)
 if mode=="original"{raw=append([]byte("!"),raw...)} // A different legal transmission form.
 if err=ioutil.WriteFile(os.Getenv("PLAN9_ENTRY_RAW_OUTPUT"),raw,0600);err!=nil{t.Fatal(err)}
 decoded:=raw;if raw[0]=='!'{decoded=raw[1:]};if hash(decoded)!=hash(out){t.Fatal("wire failed to decode")}
 ids:=[]string{};local:=0;if mode=="local"{ids=[]string{"block"};local=len(out)}
 row:=map[string]interface{}{"entry":"Process","mode":mode,"input_sha256":hash(in),"output_sha256":hash(decoded),
     "state_sha256":hash([]byte("finished")),"raw_sha256":hash(raw),"raw_size":len(raw),"consumed":len(in),
     "vector_units":0,"local_units":local,"local_region_ids":ids,"source_boundaries":frames}
 if mode=="whole"{
   end:=frames[len(frames)-1].(map[string]interface{})
   row["checkpoint"]=map[string]interface{}{"iterations":end["iterations"],"progress":end["progress"],
      "source_fields":map[string]string{"loop:7:write":"output"},"before":map[string]string{"loop:7:write":end["before"].(map[string]string)["output"]},
      "after":map[string]string{"loop:7:write":end["after"].(map[string]string)["output"]}}
 }
 data,_:=json.Marshal(row);fmt.Printf("PLAN9_LOOP_TRIAL %s\n",data)
}
'''


@unittest.skipUnless(platform.system()=="Linux" and platform.machine()=="x86_64" and shutil.which("go"),
                     "The external source reference test uses native x86 Go assembly")
class SourceComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp=tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root=Path(tmp.name)
        repo=cls.root/"source"
        subprocess.run(["git","init","-q",str(repo)],check=True)
        cls.ws=Workspace(cls.root,repo)
        (repo/"go.mod").write_text("module example.org/transform\n\ngo 1.16\n")
        (repo/"advance.go").write_text("package transform\nfunc advance(value uint64) uint64\n")
        asm=repo/"advance_amd64.s"
        asm.write_text("TEXT ·advance(SB), 4, $0-16\n MOVQ value+0(FP), AX\n INCQ AX\n MOVQ AX, ret+8(FP)\n RET\n")
        driver=repo/"transform_test.go"
        driver.write_text(GO_TEST)
        binary=cls.root/"source.test"
        go=Path(shutil.which("go"))
        subprocess.run([go,"test","-c","-o",binary,"."],cwd=repo,check=True)
        src=cls.root/"data"
        src.write_bytes(b"abc")
        cls.payload=ref(cls.ws,src)
        cls.function="amd64:advance_amd64.s:·advance(SB)"
        # Use an independently executed source process. No target observations are inputs to capture().
        spec={"function_id":cls.function,"source_file":asm.name,"source":ref(cls.ws,asm),"goarch":"amd64",
              "binary":ref(cls.ws,binary),"linked_symbol":"example.org/transform.advance","test":"TestOriginal",
              "entry":"Process","input":cls.payload,"provenance":[ref(cls.ws,driver)],"overlays":[]}
        write_json(cls.root/"spec.json",spec)
        cls.go,cls.binary = go,binary
        cls.oracle=capture(cls.ws,"spec.json","oracle",go)
        _,cls.expected=read_oracle(cls.ws,cls.oracle,cls.function,"Process",cls.payload)
        cls.fields={"loop:7:write":"output"}
        write_json(cls.root/"effects.json",cls.fields)
        cls.spec={"function_id":cls.function,"entry":"Process","input":cls.payload,"test":"TestTarget",
                  "effects":list(cls.fields),"source_effect_fields":ref(cls.ws,"effects.json"),
                  "source_oracle":cls.oracle,"local_region_ids":["block"]}

    def rows(self, directory, mutator=None):
        result={}
        source=self.expected
        for mode in ("original","local","whole"):
            # These target records exercise the comparator, with separate actual physical attachments.
            raw=b"alternate wire" if mode=="original" else b"bcd"
            row={"mode":mode,"entry":"Process","input_sha256":self.payload["sha256"],"output_sha256":source["logical_sha256"],
                 "state_sha256":source["state_sha256"],"consumed":3,"vector_units":0,"local_units":int(mode=="local"),
                 "local_region_ids":["block"] if mode=="local" else [],"raw_size":len(raw),
                 "raw_sha256":hashlib.sha256(raw).hexdigest(),"source_boundaries":json.loads(json.dumps(source["boundaries"]))}
            if mode=="whole":
                frame=row["source_boundaries"][-1]
                row["checkpoint"]={"before":{"loop:7:write":frame["before"]["output"]},
                                   "after":{"loop:7:write":frame["after"]["output"]},
                                   "source_fields":self.fields,"progress":frame["progress"],"iterations":frame["iterations"]}
            if mutator:
                mutator(mode,row)
            path=directory/(mode+".jsonl"); path.with_suffix(".raw").write_bytes(raw)
            marker="PLAN9_LOOP_TRIAL "+json.dumps(row)+"\n"
            # Go's test2json splits large Output events at its buffer limit.
            e=lambda action, **extra:json.dumps({"Action":action,"Test":"TestTarget",**extra})
            path.write_text("\n".join([e("run"),e("output",Output=marker[:128]),e("output",Output=marker[128:]),e("pass"),json.dumps({"Action":"pass"})])+"\n")
            result[mode]=ref(self.ws,path)
        return result

    def test_equivalence_requires_separate_raw_output_and_full_source_state(self):
        directory=self.root/"positive";directory.mkdir()
        rows=self.rows(directory)
        measured=check_trials(self.ws,self.spec,rows)
        self.assertNotEqual(measured["whole"]["raw_sha256"],measured["original"]["raw_sha256"])
        for failure in ("stale-raw","missing-first-boundary","wrong-local-state","invented-commit","wrong-logical"):
            with self.subTest(failure=failure):
                d=self.root/failure;d.mkdir()
                def change(mode,row):
                    if failure=="stale-raw" and mode=="whole":row["raw_size"]+=1
                    if failure=="missing-first-boundary" and mode=="whole":row["source_boundaries"].pop(0)
                    if failure=="wrong-local-state" and mode=="local":row["source_boundaries"][0]["after"]["output"]="7"*64
                    if failure=="invented-commit" and mode=="whole":row["checkpoint"]["source_fields"]={"loop:7:write":"other"}
                    if failure=="wrong-logical" and mode=="original":row["output_sha256"]="9"*64
                with self.assertRaises(WorkspaceError):
                    check_trials(self.ws,self.spec,self.rows(d,change))

    def test_physical_native_target_reports_equivalent_distinct_wires(self):
        trials = {}
        for mode in ("original", "local", "whole"):
            log = self.root / ("real-" + mode + ".jsonl")
            env = {**os.environ, "PLAN9_ENTRY_INPUT": str(self.root / "data"), "TRIAL_MODE": mode,
                   "PLAN9_ENTRY_RAW_OUTPUT": str(log.with_suffix(".raw"))}
            with log.open("wb") as output:
                subprocess.run([self.go, "tool", "test2json", "-p", "target", self.binary, "-test.v",
                                "-test.run=^TestTarget$", "-test.count=1"], env=env, stdout=output, check=True)
            trials[mode] = ref(self.ws, log)
        measured = check_trials(self.ws, self.spec, trials)
        self.assertEqual([measured[k]["raw_size"] for k in ("original", "local", "whole")], [4, 3, 3])

    def test_wrong_source_workload_and_edited_oracle_cannot_pass(self):
        with self.assertRaisesRegex(WorkspaceError,"another function"):
            read_oracle(self.ws,self.oracle,"other","Process",self.payload)
        altered=read_json(self.root/self.oracle["path"])
        altered["measured"]["boundaries"].pop()
        forged=self.root/"edited.json";write_json(forged,altered)
        with self.assertRaisesRegex(WorkspaceError,"changed"):
            read_oracle(self.ws,ref(self.ws,forged),self.function,"Process",self.payload)
