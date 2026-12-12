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


if __name__ == '__main__': unittest.main(verbosity=2)
