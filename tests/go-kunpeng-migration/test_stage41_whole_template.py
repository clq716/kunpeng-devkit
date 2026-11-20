"""Generate a reviewed whole-function template through the active queue and run its actual files."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generation_trials import SCRIPTS
from plan9_runtime import capabilities
from plan9_scan import run_scan
from plan9_sve_execution import read_attempt
from plan9_tasks import activate_plan, create_handoff
from plan9_workspace import Workspace, read_json, ref, verify_ref, write_json


class WholeFunctionTemplate(unittest.TestCase):
    @unittest.skipUnless(shutil.which('go') and (shutil.which('clang') or shutil.which('llvm-mc')),
                         'Go and an ARM64 encoder required')
    def test_queue_instantiates_reviewed_sum(self):
        with TemporaryDirectory() as work:
            root = Path(work) / "work"
            root.mkdir()
            repo = root / 'project'
            subprocess.run(['git', 'init', '-q', repo], check=True)
            ws = Workspace(root, repo)
            go = str(Path(shutil.which('go')).resolve())
            asm = repo / 'sum_amd64.s'
            asm.write_text('#include "textflag.h"\nTEXT ·reduce(SB), NOSPLIT, $0-32\n'
                           ' MOVQ a_base+0(FP), SI\n MOVQ a_len+8(FP), CX\n XORQ AX, AX\n'
                           'loop:\n TESTQ CX,CX\n JEQ done\n ADDQ (SI), AX\n ADDQ $8, SI\n DECQ CX\n JMP loop\n'
                           'done:\n MOVQ AX, ret+24(FP)\n RET\n')
            (repo / 'go.mod').write_text('module example.org/sum\n\ngo 1.16\n')
            (repo / 'entry.go').write_text('package sum\nfunc Sum(a []uint64) uint64 {return reduce(a)}\n')
            (repo / 'sum_amd64.go').write_text('package sum\nfunc reduce(a []uint64) (ret uint64)\n')
            ws.git('add', '.')
            ws.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'baseline')
            base = ws.git('rev-parse', 'HEAD')
            template = 'words-sum-u64-sve'
            source = 'amd64:sum_amd64.s:·reduce(SB)'
            context = {'goos':'linux', 'goarches':['amd64','arm64'], 'tags':[], 'evidence':'ARM64 target fixture'}
            routes = root / 'routes.json'
            write_json(routes, {'schema_version': 1, 'files':[{'path':asm.name, 'route':'plan9', 'evidence':'Go ABI0'}]})
            write_json(root/'hints.json', {'build_context':context, 'source_routes':ref(ws, routes)})
            runtime = root/'reports/plan9-runtime.json'
            runtime.parent.mkdir()
            words = [(1 << 1) | (1 << 22), 0]
            write_json(runtime, {'schema_version':1, 'target': {'machine':'aarch64', 'system':'Linux',
                       'hwcap':words, 'sve_vl_bytes':32, **capabilities(words, 32)}, 'parent':{'session':'ses_fixture',
                       'model':{'providerID':'example', 'id':'test'}, 'messages':['msg_fixture']}})
            extractor = os.environ.get('PLAN9_CFG_EXTRACTOR') or shutil.which('plan9-cfg')
            self.assertTrue(extractor, 'Set PLAN9_CFG_EXTRACTOR to the built extractor')
            with (root/'cfg.json').open('wb') as file:
                subprocess.run([extractor, '--root', repo, '--amd64', asm.name], stdout=file, check=True)
            original = Path(work) / "original"
            shutil.copytree(repo, original, ignore=shutil.ignore_patterns(".git"))
            handoff = create_handoff(root, original, 'cfg.json', 'hints.json', 'handoff.json')['handoff']
            scanner = root/'scanner'
            scanner.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
                               "if sys.argv[1:]==['--version']:print('test scanner')\n"
                               "else:(Path(sys.argv[-1])/'report.html').write_text('test report')\n")
            scanner.chmod(0o755)
            scan, _ = run_scan(ws, SimpleNamespace(base_commit=base, tree=ws.git('rev-parse','HEAD^{tree}'),
                               routes=routes, source_types='go', build_system='other', output='scan', devkit=str(scanner), reuse=None))
            semantics = root/'semantics.json'
            write_json(semantics, {'schema_version':1, 'function_id':source, 'source':{'file':asm.name, 'goarch':'amd64',
                       'sha256':hashlib.sha256(asm.read_bytes()).hexdigest()}, 'regions':[], 'contract':{'templates':{
                       template:{'status':'matched','signature':'One []uint64 operand and one uint64 result',
                       'boundary':'Exactly len(a) input words, including length zero','effects':'Wraparound sum without writes'}}}})
            diagnostic = root/'sum_test.go'
            diagnostic.write_text('''package sum
import ("testing"; "os"; "strconv"; "syscall")
func TestSum(t *testing.T) {
 if requested:=os.Getenv("TEST_SVE_BYTES"); requested != "" {
  want,err:=strconv.Atoi(requested)
  vl,_,errno:=syscall.RawSyscall6(syscall.SYS_PRCTL,51,0,0,0,0,0)
  if err!=nil || errno!=0 || int(vl&0xffff)!=want { t.Fatalf("VL=%d requested=%s errno=%d",vl,requested,errno) }
 }
 for _, n := range []int{0,1,2,3,4,5,15,16,17,31,32,33,1025} {
  a:=make([]uint64,n)
  var want uint64
  for i:=range a {a[i]=uint64(i+1)*0xafcad2ef37b619; want+=a[i]}
  if got:=Sum(a);got!=want {t.Fatalf("len=%d got=%d want=%d",n,got,want)}
 }
}
''')
            test_ref = ref(ws, diagnostic)
            pilot = {'entry':'Sum', 'package':'sum', 'function_id':source, 'inputs':[test_ref], 'first_entry':{
                     'file':'entry.go', 'symbol':'Sum','implementation':{'file':'sum_arm64.s','symbol':'reduce'},
                     'test':'TestSum','overlays':[{'source':test_ref,'target':'sum_test.go'}]}}
            spec = {'schema_version':2,'base_commit':base,'scan':scan, 'handoff':handoff,
                    'build_context':{**context,'go':go},'tasks':[{'id':'reduction','functions':[source],
                    'business_entries':[{'entry':'Sum','file':'entry.go','symbol':'Sum','functions':[source]}],
                    'write_paths':['sum_arm64.go','sum_arm64.s'],'entry_trials':[pilot],'function_semantics':{source:ref(ws,semantics)}}]}
            execution = {}
            with patch.dict(os.environ, {'PLAN9_SVE_OPENCODE':str(root/'offline-do-not-call-provider')}):
                _, plan = activate_plan(ws,spec,execution=execution)
            jobs = [j for j in execution['jobs'] if j['scope']=='whole_function' and j['template_id']==template]
            self.assertEqual(len(jobs), 1, execution)
            job, = jobs
            receipt = read_attempt(ws,job['receipt'])
            self.assertEqual(job['status'],'generated',receipt.get('error'))
            self.assertEqual(receipt['sve_specialist'], plan['sve_specialist'])
            self.assertEqual([c['name'] for c in receipt['commands']], ['generate'])
            resource = read_json(verify_ref(ws,job['resource_plan']))
            self.assertEqual(resource['generation']['mode'],'instantiate')
            manifest = read_json(verify_ref(ws,receipt['manifest']))
            self.assertEqual(manifest['template_id'],template)
            files = {p.suffix:p for r in receipt['outputs'] if (p:=verify_ref(ws,r)).suffix in ('.s','.go')}
            self.assertEqual(set(files),{'.s','.go'})
            for ext, path in files.items():
                shutil.copyfile(path,repo/f'generated_arm64{ext}')
            symbol = resource['generation']['function']
            (repo/'sum_arm64.go').write_text(f'package sum\nfunc reduce(a []uint64) uint64 {{ return {symbol}(a) }}\n')
            shutil.copyfile(diagnostic, repo/'sum_test.go')
            elf = root/'sum.test'
            env = {**os.environ,'GOARCH':'arm64','GOOS':'linux','CGO_ENABLED':'0','GOTOOLCHAIN':'local'}
            subprocess.run([go,'test','-c','-o',elf,'.'],cwd=repo,env=env,check=True)
            obj = subprocess.check_output([go,'tool','nm',elf],text=True)
            self.assertIn('example.org/sum.' + symbol,obj)
            qemu = os.environ.get('PLAN9_TEST_QEMU') or shutil.which('qemu-aarch64')
            if qemu:
                for vq in (1,2):
                    with self.subTest(vector_bytes=vq*16):
                        subprocess.run([qemu,'-cpu',f'max,sve-max-vq={vq}',elf,'-test.run=^TestSum$'],
                                       env={**os.environ, "TEST_SVE_BYTES":str(vq*16)}, check=True)
