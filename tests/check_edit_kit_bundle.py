"""Execute the shipped sandbox bundle in real child processes, without cloud calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.real_machine_hooks import DirectToolEvidence
from shared import edit_runtime
from shared.settings import DATA, ROOT


# Observe the actual module loaded in the separate interpreter. No source, input
# text, or absolute path is included in the acceptance stream.
CHILD = r"""
import json,os,pathlib,sys
root = pathlib.Path(os.environ['PYTHONPATH']).resolve()
events = []
def observe(frame, event, arg):
    if event != 'call':
        return
    code = frame.f_code
    if code.co_name not in ('require_input','render_text_batch','run_ffmpeg','capabilities','measure_mask'):
        return
    if code.co_filename.endswith(('/edit_kit.py','/remote_worker.py')):
        assert pathlib.Path(code.co_filename).resolve().parent == root
        events.append(code.co_name)
def audit(name,args):
    if name == 'os.rename' and pathlib.Path(args[0]).name.startswith('card-'):
        target = pathlib.Path(args[1])
        if target.name != 'letters.png':
            assert target.resolve().is_relative_to(pathlib.Path.cwd())
            events.append('publish_png')
sys.addaudithook(audit)
sys.setprofile(observe)
exec(compile(sys.argv[1], '<bundle case>', 'exec'), {'__name__':'__main__'})
sys.setprofile(None)
pathlib.Path('observations.json').write_text(json.dumps(events))
"""


class EditKitBundle(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='edit-kit-')
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.kit = self.root / 'kit'; self.kit.mkdir()
        files, self.version = edit_runtime.bundle()
        for name, content in files.items(): (self.kit / name).write_bytes(content)

        self.evidence = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':self.root.name}))
        self.events = []
        self.loaded = []

    def execute(self, code, context, *, kit=None, environment=None):
        path = self.root / 'context.json'
        path.write_text(json.dumps(context))
        trace = self.root / 'observations.json'
        trace.unlink(missing_ok=True)
        def invoke():
            result = subprocess.run([sys.executable, '-c', CHILD, code], cwd=self.root,
                env={**os.environ, 'PYTHONPATH': str(kit or self.kit), 'EDIT_CONTEXT_JSON': str(path),
                     **(environment or {})}, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            events = json.loads(trace.read_bytes())
            self.assertTrue(events)
            self.events.extend(events)
            self.loaded.append({name:(kit or self.kit).joinpath(name).read_bytes()
                                for name in edit_runtime.RUNNER_FILES})
            return result.stdout
        raw = self.evidence.call('sandbox.bundle',invoke,lambda data:{
            'result_category':'child_completed','response_bytes':len(data.encode())})
        return json.loads(raw) if raw.strip() else None

    def tearDown(self):
        expected, outputs = {
            'test_measure_mask_on_decoded_non_square_frame': (['measure_mask'] * 2, 0),
            'test_agent_kit_selects_arbitrary_authorized_bytes': (['require_input'] * 6, 0),
            'test_exact_refs_distinguish_identical_names_and_preserve_arbitrary_bytes': (['require_input'] * 4, 0),
            'test_dynamic_unbound_roles_surface_selector_evidence_without_searching': (['require_input'], 0),
            'test_missing_ambiguous_and_unlisted_inputs_fail_closed': (['require_input'] * 3, 0),
            'test_width_aware_wrap_keeps_short_latin_lines_and_splits_long_tokens':
                (['render_text_batch'], 3),
            'test_linux_cards_are_transparent_and_keep_literal_multilingual_text': (['render_text_batch'], 4),
            'test_card_batch_rejects_invalid_bounds_before_writing': (['render_text_batch'] * 5, 0),
            'test_agent_helpers_overlay_five_cards_and_preserve_audio_and_canvas':
                (['render_text_batch','require_input','run_ffmpeg','capabilities'], 5),
            'test_missing_cjk_font_is_reported_without_delivering_a_blank_card':
                (['capabilities','render_text_batch'], 0),
            'test_center_middle_and_one_rounded_plate_for_multilingual_lines': (['render_text_batch'], 3),
            'test_latin_only_font_allows_latin_and_rejects_missing_glyphs_before_any_output':
                (['render_text_batch'] * 4, 1),
        }[self._testMethodName]
        def route():
            calls = [event for event in self.events if event != 'publish_png']
            self.assertEqual(calls, expected)
            return {'matched_count':len(calls),'expected_count':len(expected)}

        def published():
            count = self.events.count('publish_png')
            self.assertEqual(count, outputs)
            self.assertEqual(len(list(self.root.rglob('*.png'))), outputs +
                             int(self._testMethodName == 'test_agent_kit_selects_arbitrary_authorized_bytes'))
            return {'submit_count':count,'expected_count':outputs}

        def identity():
            files, version = edit_runtime.bundle()
            self.assertEqual(version, self.version)
            count = 2 if 'overlay_five' in self._testMethodName else 1
            self.assertEqual(self.loaded, [files] * count)
            return {'matched_count':len(self.loaded),'expected_count':count}

        self.evidence.assertion('dedicated_tools_first', route)
        self.evidence.assertion('no_duplicate_side_effects', published)
        self.evidence.assertion('original_identity_preserved', identity)

    def test_agent_kit_selects_arbitrary_authorized_bytes(self):
        contents = {'note.txt': b'hello', 'sample.bin': bytes(range(256)),
                    'archive.zip': b'PK\x03\x04', 'picture.png': b'\x89PNG',
                    'no-extension': b'raw', 'empty': b''}
        rows = []
        for index, (name, raw) in enumerate(contents.items()):
            path = self.root / name; path.write_bytes(raw)
            rows.append({'local_path': str(path), 'roles': [str(index)], 'path': name})
        context = {'inputs': rows, 'uploads': rows[:1], 'workspace_inputs': rows[1:2]}
        code = ("import edit_kit,json\n"
                "rows=edit_kit.input_files()\n"
                "print(json.dumps({r['path']:edit_kit.require_input(role=r['roles'][0]).read_bytes().hex() for r in rows}))")
        for kit in (self.kit,):
            with self.subTest(kit=kit.name):
                self.assertEqual(self.execute(code, context, kit=kit),
                                 {name: raw.hex() for name, raw in contents.items()})

    def test_missing_ambiguous_and_unlisted_inputs_fail_closed(self):
        paths = [self.root / name for name in ('one.dat', 'two.dat', 'unlisted.secret')]
        for path in paths: path.write_bytes(b'data')
        context = {'inputs': [{'local_path': str(p), 'role': 'source'} for p in paths[:2]]}
        code = ("import edit_kit,json\nresult=[]\n"
                "for query in ({'role':'source'},{'suffix':'.secret'},{'role':'absent'}):\n"
                " try: edit_kit.require_input(**query)\n"
                " except FileNotFoundError: result.append('rejected')\n"
                "print(json.dumps(result))")
        for kit in (self.kit,):
            self.assertEqual(self.execute(code, context, kit=kit), ['rejected'] * 3)

    def test_exact_refs_distinguish_identical_names_and_preserve_arbitrary_bytes(self):
        rows = []
        for index, (ref, data) in enumerate((('workspace:docs/one.pdf', b'%PDF fixture'),
                                            ('workspace:other/one.pdf', b'other bytes'),
                                            ('asset:' + 'a' * 32, b''),
                                            ('workspace:' + 'dir/'*249 + 'file', b'long ref'))):
            path = self.root / str(index); path.write_bytes(data)
            rows.append({'ref': ref, 'local_path': str(path), 'filename': 'one.pdf'})
        code = ("import edit_kit,json\n"
                "print(json.dumps([edit_kit.require_input(ref=r['ref']).read_bytes().hex() "
                "for r in edit_kit.input_files()]))")
        for kit in (self.kit,):
            self.assertEqual(self.execute(code, {'inputs': rows}, kit=kit),
                             [b'%PDF fixture'.hex(), b'other bytes'.hex(), '', b'long ref'.hex()])

    def test_dynamic_unbound_roles_surface_selector_evidence_without_searching(self):
        path = self.root / 'mounted.bin'; path.write_bytes(b'input')
        context = {'workspace_inputs': [{'path': 'data/mounted.bin', 'local_path': str(path)}]}
        code = ("import edit_kit,json\nlabel='background_audio'\n"
                "try: edit_kit.require_input(role=label)\n"
                "except FileNotFoundError as e: print(json.dumps(str(e)))")
        for kit in (self.kit,):
            detail = self.execute(code, context, kit=kit)
            self.assertIn('edit_input_selector: matched 0', detail)
            self.assertIn('background_audio', detail)
            self.assertNotIn(str(self.root), detail)


    def test_linux_cards_are_transparent_and_keep_literal_multilingual_text(self):
        examples = [('山海与城市 100%: [春]', 'upper_mid'),
                    ('Winter café\n第二行', 'bottom_banner'), ("Literal %{x} ' \\", 'top'),
                    ('口口口\n口', 'upper_mid')]
        code = f"examples={examples!r}\n" + """import edit_kit,json,os
from pathlib import Path
os.environ['WORK_DIR']=str(Path.cwd())
os.environ.pop('RENDER_TEXT_BIN',None)
specs=[{'output':str(Path.cwd()/('card'+str(i)+'.png')),'width':320,'height':240,
        'text':text,'fontSize':24,'strokeWidth':2,'yPosition':position,
        'boxBgHex':'#902020' if i in (1,2) else None}
       for i,(text,position) in enumerate(examples)]
print(json.dumps([str(p) for p in edit_kit.render_text_batch(specs)]))
"""
        paths = self.execute(code, {})
        pixels = []
        for path in paths:
            raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-threads', '1',
                '-pix_fmt', 'rgba', '-f', 'rawvideo', '-'], capture_output=True, timeout=10, check=True).stdout
            self.assertEqual(len(raw), 320 * 240 * 4)
            alpha = raw[3::4]
            self.assertEqual(alpha[0], 0)
            self.assertGreater(max(alpha), 200)
            self.assertLess(sum(value > 0 for value in alpha), len(alpha) // 2)
            pixels.append(raw)
        self.assertEqual(len(set(pixels)), 4)
        alpha = pixels[-1][3::4]
        bands = []
        for y in range(240):
            xs = [x for x in range(320) if alpha[y * 320 + x]]
            if xs:
                if not bands or y > bands[-1][0] + 1: bands.append([y, min(xs), max(xs)])
                else: bands[-1] = [y, min(bands[-1][1], min(xs)), max(bands[-1][2], max(xs))]
        self.assertEqual(len(bands), 2)
        self.assertLessEqual(abs(sum(bands[0][1:]) - sum(bands[1][1:])), 2)

    def test_card_batch_rejects_invalid_bounds_before_writing(self):
        code = """import edit_kit,json,os
from pathlib import Path
os.environ['WORK_DIR']=str(Path.cwd())
base={'output':str(Path.cwd()/'valid.png'),'width':160,'height':120,'text':'边界','fontSize':16}
bad=[{**base,'output':str(Path.cwd().parent/'escape.png')},
     {**base,'width':100000},{**base,'fontSize':float('nan')},
     {**base,'text':'a'*10000},{**base,'primaryHex':'red:evil=1'}]
results=[]
for spec in bad:
 try: edit_kit.render_text_batch([base,spec])
 except (ValueError,PermissionError): results.append('rejected')
assert not (Path.cwd()/'valid.png').exists()
print(json.dumps(results))
"""
        self.assertEqual(self.execute(code, {}), ['rejected'] * 5)

    def test_agent_helpers_overlay_five_cards_and_preserve_audio_and_canvas(self):
        source = self.root / 'source.mkv'
        subprocess.run(['ffmpeg', '-v', 'error', '-filter_threads', '1', '-f', 'lavfi',
            '-i', 'color=c=green:s=180x320:r=10:d=1,format=bgra', '-f', 'lavfi',
            '-i', 'sine=frequency=440:duration=1', '-c:v', 'ffv1', '-pix_fmt', 'bgra',
            '-c:a', 'pcm_s16le', '-threads', '1', str(source)], capture_output=True, timeout=10, check=True)
        (self.root / 'context.json').write_text(json.dumps({'inputs': [{'local_path': str(source)}]}))
        (self.root / 'job.json').write_text(json.dumps({'language': 'python', 'timeout': 15,
                                                      'output_name': 'result.mkv', 'has_run': False}))
        (self.root / 'script').write_text('''import edit_kit,os
cards=edit_kit.render_text_batch([{'output':str(edit_kit.work_dir()/f'card{i}.png'),
    'width':180,'height':320,'fontSize':14,'strokeWidth':1,'text':f'独立字幕 {i}',
    'yPosition':'upper_mid'} for i in range(5)])
args=['-v','error','-filter_complex_threads','1','-i',edit_kit.require_input()]
for card in cards: args.extend(['-i',card])
graph=[]
for i in range(5):
    src='0:v' if i == 0 else f'v{i-1}'
    graph.append(f"[{src}][{i+1}:v]overlay=format=rgb:enable='gte(t,{i/5})*lt(t,{(i+1)/5})'[v{i}]")
edit_kit.run_ffmpeg(args+['-filter_complex',';'.join(graph),'-map','[v4]','-map','0:a',
    '-c:v','ffv1','-pix_fmt','bgra','-c:a','copy','-threads','1',edit_kit.artifact_path('result.mkv')],timeout=10)
''')
        delivery = self.root / 'delivery'; delivery.mkdir()
        work = self.root / 'work'; work.mkdir()
        self.execute((self.root/'script').read_text(), json.loads((self.root/'context.json').read_bytes()),
                     environment={'WORK_DIR':str(work),'EDIT_ARTIFACT_DIR':str(delivery)})
        output = delivery / 'result.mkv'
        self.assertGreater(output.stat().st_size, 0)
        audio, frames = [], []
        for path in (source, output):
            audio.append(subprocess.run(['ffmpeg','-v','error','-i',str(path),'-map','0:a',
                '-f','s16le','-'], capture_output=True, timeout=10, check=True).stdout)
            frames.append(subprocess.run(['ffmpeg','-v','error','-i',str(path),'-map','0:v',
                '-threads','1','-pix_fmt','bgra','-f','rawvideo','-'],
                capture_output=True, timeout=10, check=True).stdout)
        self.assertEqual(audio[0], audio[1])
        self.assertEqual(len(frames[0]), 180 * 320 * 4 * 10)
        self.assertEqual(len(frames[0]), len(frames[1]))
        for index in range(10):
            start = index * 180 * 320 * 4
            self.assertEqual(frames[0][start:start+180*4*40], frames[1][start:start+180*4*40])
            self.assertNotEqual(frames[0][start:start+180*320*4], frames[1][start:start+180*320*4])
        profile = self.execute('import json,remote_worker; print(json.dumps(remote_worker.capabilities()))', {})
        self.assertEqual(profile['text_renderer'], 'ffmpeg_drawtext')
        self.assertTrue(profile['cjk_font'])

    def test_missing_cjk_font_is_reported_without_delivering_a_blank_card(self):
        (self.root / 'no-fonts.conf').write_text('<fontconfig><dir>/nonexistent-fonts</dir></fontconfig>')
        code = '''import edit_kit,remote_worker,os,json
from pathlib import Path
os.environ['WORK_DIR']=str(Path.cwd())
os.environ['FONTCONFIG_FILE']=str(Path.cwd()/'no-fonts.conf')
profile=remote_worker.capabilities()
assert profile['text_renderer'] is None and profile['cjk_font'] is None
try:
 edit_kit.render_text_png(Path.cwd()/'missing.png',320,240,'中文字体',font_size=24)
except RuntimeError as error:
 assert 'CJK font' in str(error)
else:
 raise AssertionError('Missing CJK font was not rejected')
assert not (Path.cwd()/'missing.png').exists()
print(json.dumps({'missing_font_reported':True}))
'''
        self.assertEqual(self.execute(code, {}), {'missing_font_reported': True})

    def test_center_middle_and_one_rounded_plate_for_multilingual_lines(self):
        paths = self.execute(r"""import edit_kit,json,os
from pathlib import Path
os.environ['WORK_DIR']=str(Path.cwd())
specs=[dict(output=Path.cwd()/f'center-{i}.png',width=320,height=240,fontSize=24,
            text=text,yPosition=pos,boxBgHex='#902020',strokeWidth=1)
       for i,(text,pos) in enumerate([('中文かな\r\n서울','center'),('中文かな\n서울','middle'),
                                      ('中文カナ\n한국','center')])]
print(json.dumps(list(map(str,edit_kit.render_text_batch(specs)))))
""", {})
        self.assertEqual(Path(paths[0]).read_bytes(), Path(paths[1]).read_bytes())
        self.assertNotEqual(Path(paths[0]).read_bytes(), Path(paths[2]).read_bytes())
        alpha = subprocess.run(['ffmpeg','-v','error','-i',paths[0],'-vf','alphaextract','-threads','1',
                                '-f','rawvideo','-'], capture_output=True, timeout=10, check=True).stdout
        self.assertEqual(len(alpha), 320 * 240)
        xs = [i % 320 for i, a in enumerate(alpha) if a]
        ys = [i // 320 for i, a in enumerate(alpha) if a]
        self.assertLessEqual(abs(min(ys) + max(ys) - 239), 5)
        self.assertLessEqual(abs(min(xs) + max(xs) - 319), 5)
        self.assertEqual(alpha[min(ys) * 320 + min(xs)], 0)
        self.assertEqual(alpha[min(ys) * 320 + 160], 143)
        self.assertEqual(alpha[120 * 320 + 160], 143)
        self.assertGreater(max(alpha), 200)

    def test_latin_only_font_allows_latin_and_rejects_missing_glyphs_before_any_output(self):
        font = subprocess.run(['fc-match','-f','%{file}','DejaVu Sans'],capture_output=True,
                              text=True,check=True,timeout=5).stdout
        fonts = self.root / 'latin'
        fonts.mkdir()
        (fonts/'font.ttf').symlink_to(font)
        (self.root/'latin.conf').write_text(f'<fontconfig><dir>{fonts}</dir><cachedir>{self.root}/cache</cachedir></fontconfig>')
        code = """import edit_kit,json,os
from pathlib import Path
os.environ['WORK_DIR']=str(Path.cwd())
os.environ['FONTCONFIG_FILE']=str(Path.cwd()/'latin.conf')
base=dict(output=Path.cwd()/'latin.png',width=320,height=240,fontSize=24,text='café')
for missing in ['中文','カナ','한국']:
 try:
  edit_kit.render_text_batch([base,dict(base,output=Path.cwd()/'bad.png',text=missing)])
 except RuntimeError as error:
  assert 'CJK font' in str(error)
 else:
  raise AssertionError('Missing glyphs accepted')
 assert not list(Path.cwd().glob('*.png'))
print(json.dumps(edit_kit.render_text_batch([base])[0].is_file()))
"""
        self.assertTrue(self.execute(code, {}))

    def test_width_aware_wrap_keeps_short_latin_lines_and_splits_long_tokens(self):
        paths = self.execute(r"""import edit_kit,json,os
from pathlib import Path
os.environ['WORK_DIR']=str(Path.cwd())
specs=[dict(output=Path.cwd()/f'layout-{i}.png',width=200,height=240,fontSize=24,
            text=text,yPosition='center',strokeWidth=0)
       for i,text in enumerate(['iiiiiiiiii','WWWWWWWWWWWW','中文\nLatin'])]
print(json.dumps(list(map(str,edit_kit.render_text_batch(specs)))))
""", {})
        for path, expected in zip(paths, [1,2,2], strict=True):
            raw = subprocess.run(['ffmpeg','-v','error','-i',path,'-vf','alphaextract','-threads','1',
                                  '-f','rawvideo','-'], capture_output=True, timeout=10, check=True).stdout
            self.assertEqual(len(raw), 200 * 240)
            visible = [i for i, a in enumerate(raw) if a]
            self.assertTrue(all(6 <= i % 200 < 194 for i in visible))
            ys = sorted({i // 200 for i in visible})
            self.assertEqual(1 + sum(b-a > 9 for a,b in zip(ys,ys[1:])), expected)

    def test_measure_mask_on_decoded_non_square_frame(self):
        code = """import json, subprocess
import numpy as np
import edit_kit
raw = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
    'color=black:s=64x48,format=rgb24,drawbox=x=3:y=5:w=26:h=12:color=white:t=fill',
    '-frames:v', '1', '-threads', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'],
    timeout=8, capture_output=True, check=True).stdout
frame = np.frombuffer(raw, dtype=np.uint8).reshape(48, 64, 3)
mask = frame.min(axis=2) >= 220
counts = [edit_kit.measure_mask(mask, box=(3, 5, 29, 17))]
mask[6, 8] = False
mask[4, 2] = mask[45, 60] = True
counts.append(edit_kit.measure_mask(mask, box=(3, 5, 29, 17)))
print(json.dumps(counts))
"""
        self.assertEqual(self.execute(code, {}), [
            dict(inside=312, missing_inside=0, outside=0, adjacent=0),
            dict(inside=311, missing_inside=1, outside=2, adjacent=1),
        ])


if __name__ == '__main__': unittest.main(verbosity=2)
