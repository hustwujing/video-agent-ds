"""Execute the shipped sandbox bundle in real child processes, without cloud calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from shared import edit_runtime
from shared.settings import DATA, ROOT


class EditKitBundle(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='edit-kit-')
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.kit = self.root / 'kit'; self.kit.mkdir()
        files, self.version = edit_runtime.bundle()
        for name, content in files.items(): (self.kit / name).write_bytes(content)

    def execute(self, code, context, *, kit=None):
        path = self.root / 'context.json'; path.write_text(json.dumps(context))
        result = subprocess.run([sys.executable, '-c', code], cwd=self.root,
            env={**os.environ, 'PYTHONPATH': str(kit or self.kit), 'EDIT_CONTEXT_JSON': str(path)},
            capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_both_kits_select_arbitrary_authorized_bytes(self):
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
        for kit in (self.kit, ROOT / 'experiments/video-agent/core/sandbox_kit'):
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
        for kit in (self.kit, ROOT / 'experiments/video-agent/core/sandbox_kit'):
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
        for kit in (self.kit, ROOT / 'experiments/video-agent/core/sandbox_kit'):
            self.assertEqual(self.execute(code, {'inputs': rows}, kit=kit),
                             [b'%PDF fixture'.hex(), b'other bytes'.hex(), '', b'long ref'.hex()])

    def test_dynamic_unbound_roles_surface_selector_evidence_without_searching(self):
        path = self.root / 'mounted.bin'; path.write_bytes(b'input')
        context = {'workspace_inputs': [{'path': 'data/mounted.bin', 'local_path': str(path)}]}
        code = ("import edit_kit,json\nlabel='background_audio'\n"
                "try: edit_kit.require_input(role=label)\n"
                "except FileNotFoundError as e: print(json.dumps(str(e)))")
        for kit in (self.kit, ROOT / 'experiments/video-agent/core/sandbox_kit'):
            detail = self.execute(code, context, kit=kit)
            self.assertIn('edit_input_selector: matched 0', detail)
            self.assertIn('background_audio', detail)
            self.assertNotIn(str(self.root), detail)

    def test_remote_manifest_keeps_workspace_and_attachment_references(self):
        code = '''import json,os,shutil
from pathlib import Path
from core.loader import WORKSPACE_ROOT
from core.remote_edit import remote_context
import edit_kit
WORKSPACE_ROOT.mkdir(parents=True)
document=WORKSPACE_ROOT/'document';document.write_bytes(b'document bytes')
upload=WORKSPACE_ROOT/'upload';upload.write_bytes(b'')
ctx,files=remote_context({'uploads':[],'audit_refs':[],'active_shots':[]},None,set(),
    ['document'],[{'upload_id':'b'*32,'filename':'document','local_path':str(upload)}])
raw=json.dumps(ctx)
for i,(remote,source) in enumerate(files.items()):
    staged=Path.cwd()/('staged-'+str(i));shutil.copyfile(source,staged)
    raw=raw.replace(remote,str(staged))
manifest=Path.cwd()/'staged.json';manifest.write_text(raw)
os.environ['EDIT_CONTEXT_JSON']=str(manifest)
print(json.dumps({r['ref']:edit_kit.require_input(ref=r['ref']).read_bytes().hex() for r in ctx['inputs']}))
'''
        run = subprocess.run([sys.executable, '-c', code], cwd=self.root,
            env={**os.environ, 'PYTHONPATH': os.pathsep.join((str(ROOT), str(ROOT/'experiments/video-agent'), str(self.kit))),
                 'VIDEO_AGENT_OWNER_ID': 'c'*32, 'VIDEO_AGENT_WORKSPACES_DIR': str(self.root/'owned')},
            capture_output=True, text=True, timeout=20, check=True)
        self.assertEqual(json.loads(run.stdout), {'workspace:document': b'document bytes'.hex(), 'asset:'+'b'*32: ''})

    def test_shipped_runner_executes_original_report_contract(self):
        source = self.root / 'different-topic.mp4'
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
            '-i', 'color=c=green:s=64x48:d=0.2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(source)],
            capture_output=True, timeout=20, check=True)
        (self.root / 'context.json').write_text(json.dumps({'workspace_inputs': [
            {'local_path': str(source), 'path': 'outputs/different-topic.mp4'}]}))
        (self.root / 'job.json').write_text(json.dumps({'language': 'python', 'timeout': 10,
                                                      'output_name': None, 'has_run': False}))
        (self.root / 'script').write_text("import edit_kit\n"
            "source=edit_kit.require_input(suffix='different-topic.mp4')\n"
            "info=edit_kit.probe(source)\n"
            "edit_kit.progress(0.5,'checking authorized input')\n"
            "edit_kit.report({'input_bytes':info['size_bytes'],'width':info['width']})\n")
        run = subprocess.run([sys.executable, '-c',
            "from pathlib import Path; import remote_worker; remote_worker.WORK_DIR=Path.cwd(); remote_worker.main()"],
            cwd=self.root, env={**os.environ, 'PYTHONPATH': str(self.kit)},
            capture_output=True, text=True, timeout=20, check=True)
        receipt = json.loads(run.stdout)
        self.assertEqual(receipt['exit_code'], 0, receipt['stderr'])
        self.assertEqual(receipt['report'], {'input_bytes': source.stat().st_size, 'width': 64})
        self.assertEqual(receipt['artifacts'], [])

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

    def test_shipped_runner_overlays_five_cards_and_preserves_audio_and_canvas(self):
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
    '-c:v','ffv1','-pix_fmt','bgra','-c:a','copy','-threads','1',os.environ['OUTPUT_PATH']],timeout=10)
''')
        run = subprocess.run([sys.executable, '-c',
            'from pathlib import Path; import remote_worker; remote_worker.WORK_DIR=Path.cwd(); remote_worker.main()'],
            cwd=self.root, env={**os.environ, 'PYTHONPATH': str(self.kit)},
            capture_output=True, text=True, timeout=20, check=True)
        receipt = json.loads(run.stdout)
        self.assertEqual(receipt['exit_code'], 0, receipt['stderr'])
        output = self.root / 'result.mkv'
        self.assertEqual(receipt['output']['size'], output.stat().st_size)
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


if __name__ == '__main__': unittest.main(verbosity=2)
