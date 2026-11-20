"""The submitted binding must exist at the model's actual target instruction site."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest

from test_complete_loop import SCRIPTS
from plan9_model_slots import bind_slots, plan_slots, verify_sites
from plan9_templates import assembler_context, final_assembly, Plan9Error
from plan9_workspace import WorkspaceError


class ModelSlots(unittest.TestCase):
    def setUp(self):
        asset = {'id':'crc32c-word','parameters':{'data':{'type':'gpr'},'crc':{'type':'gpr'}},
                 'inputs':['crc','data'],'outputs':['crc'],'clobbers':[],'flags':'preserve',
                 'conditions':{'crc32_available':'feature guard','crc_contract':'operand width'}}
        rows = [{'status':'use','block_id':asset['id'],'id':'rule','source_lines':[n],
                 'source_forms':[{'line':n,'text':'CRC32L AX, DX'}]} for n in [20,31]]
        self.plan = plan_slots({'resources':{'blocks':[], 'mappings':rows}}, [asset['id']]*2, {'reusable_blocks':[asset]})
        self.binding = {'bindings':{'data':'R1','crc':'R2'}, 'live_registers':['R3'],'live_flags':True,
                        'conditions_checked':{'crc32_available':'@cpu','crc_contract':'low-word Castagnoli input'}}
        self.proofs = {'cpu':'the target HWCAP_CRC32 guard precedes this reachable loop'}

    def test_each_target_site_and_only_model_owned_fields(self):
        a,b = [i['id'] for i in self.plan]
        # The instruction layout need not follow the inventory's grouping.
        asm = 'TEXT ·run(SB), NOSPLIT, $0-0\n// BLOCK: '+b+' '+json.dumps(self.binding)+'\n// BLOCK: '+a+'\nRET\n'
        code, rows = bind_slots({'asm':asm,'slot_bindings':{a:self.binding},'shared_conditions':self.proofs},self.plan)
        self.assertEqual([row['id'] for row in rows],[a,b])
        self.assertEqual([row['source']['source_lines'] for row in rows], [[20],[31]])
        self.assertEqual(rows[0]['conditions_checked']['crc32_available'], self.proofs['cpu'])
        self.assertLess(code.index(b),code.index(a))

    def test_reject_model_preamble_missing_liveness_or_binding_wrong_instance_and_dead_site(self):
        a,b = [i['id'] for i in self.plan]
        asm = 'TEXT ·run(SB), NOSPLIT, $0-0\n// BLOCK: '+a+'\n// BLOCK: '+b+'\nRET\n'
        args={'asm':asm,'slot_bindings':{a:self.binding,b:self.binding},'shared_conditions':self.proofs}
        for bad in [dict(args,asm='// BLOCK: crc32c-word\n'+asm),
                    dict(args,asm=asm.replace('// BLOCK: '+b,'// BLOCK: '+a)),
                    dict(args,slot_bindings={a:self.binding}),
                    dict(args,slot_bindings={a:{k:v for k,v in self.binding.items() if k!='live_flags'},b:self.binding}),
                    dict(args,slot_bindings={a:{**self.binding,'source':{'source_lines':[31]}},b:self.binding}),
                    dict(args,shared_conditions={})]:
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                bind_slots(bad,self.plan)
        lines=['TEXT ·run(SB), NOSPLIT, $0-0','B end','CRC32CW R1, R2','end:', 'RET']
        with self.assertRaisesRegex(WorkspaceError,'unreachable'):
            verify_sites(lines,[{'id':a,'emitted':{'first_line':3,'last_line':3}}])

    def test_preprocessor_cannot_hide_the_emitted_slot_from_the_object(self):
        go=shutil.which('go')
        args=SimpleNamespace(go=go,go_version=None,build_cwd=str(Path.cwd()),asmflag=[])
        ctx=assembler_context(args)
        src='#include "textflag.h"\nTEXT ·run(SB), NOSPLIT, $0-0\n#ifdef HIDDEN\nCRC32CW R1, R2\n#endif\n    RET\n'
        with self.assertRaisesRegex(Plan9Error, 'no instruction for bound slot'):
            final_assembly(src,{'min_go':'1.16'},args,ctx,None,callable_name='run',slot_spans={'bind':(4,4)})
        output=final_assembly(src.replace('#ifdef HIDDEN','#ifndef HIDDEN'),{'min_go':'1.16'},args,ctx,None,
                              callable_name='run',slot_spans={'bind':(4,4)})
        self.assertTrue(output.endswith('.run'))

    def test_real_composer_retains_distinct_instances_and_links_to_the_planned_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a,b = [i['id'] for i in self.plan]
            asm = '#include "textflag.h"\nTEXT ·original(SB), NOSPLIT, $0-0\n'
            asm += '// BLOCK: '+b+'\n// BLOCK: '+a+'\nRET\n'
            bound, rows = bind_slots({'asm':asm, 'shared_conditions':self.proofs,
                                      'slot_bindings':{a:self.binding,b:self.binding}},self.plan)
            (root/'asm.in').write_text(bound)
            (root/'go.in').write_text('package codec\nfunc original()\n')
            (root/'recipe.json').write_text(json.dumps({'schema_version':1,'route':'plan9','blocks':rows,
                         'model_callable':{'source_symbol':'original'},'asm_source':'asm.in','go_source':'go.in'}))
            out=root/'output'
            proc=subprocess.run([sys.executable,'-B',str(SCRIPTS/'plan9_blocks.py'),'compose',
                '--recipe',str(root/'recipe.json'),'--package','codec','--function','candidate','--phase','4',
                '--go',shutil.which('go'),'--feature','crc32','--output',str(out)],
                capture_output=True,text=True)
            self.assertEqual(proc.returncode,0,proc.stderr)
            manifest=json.loads(next(out.glob('*manifest.json')).read_text())
            self.assertTrue(manifest['callable']['object_text'].endswith('.candidate'))
            code=next(out.glob('*.s')).read_text().splitlines()
            verify_sites(code,manifest['blocks'])
            self.assertEqual([r['source']['source_lines'] for r in manifest['blocks']],[[20],[31]])


if __name__=='__main__':
    unittest.main()
