"""Exercise the shipped inventory with real processes and owned fault fixtures."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from shared.settings import DATA, ROOT


spec = importlib.util.spec_from_file_location("environment_probe", ROOT / "edit-worker/remote_worker.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class SandboxEnvironment(unittest.TestCase):
    def child(self, code):
        with tempfile.TemporaryDirectory(dir=DATA / "tmp", prefix="inventory-") as folder:
            result = subprocess.run([sys.executable, "-c", code], cwd=folder,
                env={**os.environ, "PYTHONPATH": str(ROOT / "edit-worker")},
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    def test_actual_inventory_covers_general_tools_and_installed_versions(self):
        result = self.child('''import json,importlib.metadata,shutil
import remote_worker as r
c=r.capabilities()
assert {'pdf','office','ocr','data_science','web_markup','archives_files'} <= set(c['task_tools'])
for group in c['task_tools'].values():
 assert set(group['python']) <= set(c['package_status'])
 assert set(group['commands']) <= set(c['command_status'])
for name in ('ffprobe','xxd','hexdump','od'):
 assert c['command_status'][name]==('discovered' if shutil.which(name) else 'missing')
packages={x['name'].lower():x['version'] for x in c['python_distributions']['items']}
assert packages['pip']==importlib.metadata.version('pip')
assert len(packages)<=r.PACKAGE_LIMIT and len(json.dumps(c).encode())<65536
print(json.dumps({'versions':len(packages),'categories':len(c['task_tools'])}))
''')
        self.assertGreater(result["versions"], 0)
        self.assertEqual(result["categories"], 9)

    def test_refresh_discovers_new_tools_without_executing_or_importing_them(self):
        result = self.child('''import os,json,importlib
from pathlib import Path
import remote_worker as r
root=Path.cwd();os.environ['PATH']=str(root)
reader=root/'xxd'
reader.write_text('#!/bin/sh\\n: > unexpected\\n');reader.chmod(0o700)
tool=root/'pdftotext';tool.write_text('#!/bin/sh\\nexit 99\\n');tool.chmod(0o700)
(root/'pypdf.py').write_text('raise RuntimeError("inventory must not import workspace modules")')
(root/'pip.py').write_text('raise RuntimeError("inventory must not execute workspace pip")')
c=r.capabilities()
assert c['command_status']['pdftotext']=='discovered' and c['package_status']['pypdf']=='installed'
assert c['python_distributions']['status']=='complete'
assert c['command_status']['xxd']=='discovered' and not (root/'unexpected').exists()
reader.unlink()
tool.unlink();importlib.invalidate_caches()
d=r.capabilities()
assert d['command_status']['pdftotext']=='missing' and d['command_status']['xxd']=='missing'
assert d['probe_status']['ffmpeg']=='missing' and d['task_tools']['pdf']['python']
print(json.dumps({'refreshed':True,'no_workspace_import':True}))
''')
        self.assertEqual(result, {"refreshed": True, "no_workspace_import": True})

    def test_probe_stops_excess_output_and_discards_failed_output(self):
        started = time.monotonic()
        status, raw = runtime.probe_command([sys.executable, "-c",
            "import os,time;os.write(1,b'x'*70000);time.sleep(30)"], started + 2)
        self.assertEqual((status, raw), ("output_limit", ""))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(runtime.probe_command([sys.executable, "-c",
            "import sys;print('untrusted failure');sys.exit(1)"], time.monotonic() + 2), ("unverified", ""))

    def test_deadline_kills_descendants_and_cannot_restart_expired_probes(self):
        with tempfile.TemporaryDirectory(dir=DATA / "tmp", prefix="probe-deadline-") as folder:
            pidfile = Path(folder) / "child.pid"
            code = ("import subprocess,sys;from pathlib import Path;"
                    "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);"
                    "Path(sys.argv[1]).write_text(str(p.pid))")
            deadline = time.monotonic() + 0.5
            self.assertEqual(runtime.probe_command([sys.executable, "-c", code, str(pidfile)], deadline),
                             ("timeout", ""))
            pid = int(pidfile.read_text())
            state = Path(f"/proc/{pid}/stat")
            for _ in range(20):
                if not state.exists() or state.read_text().split()[2] == "Z":
                    break
                time.sleep(0.01)
            else:
                os.kill(pid, 9)
                self.fail("Probe descendant survived the deadline")
            marker = Path(folder) / "must-not-run"
            self.assertEqual(runtime.probe_command([sys.executable, "-c",
                "from pathlib import Path;Path(__import__('sys').argv[1]).touch()", str(marker)], deadline),
                ("timeout", ""))
            self.assertFalse(marker.exists())

    def test_inventory_truncation_and_invalid_metadata_remain_explicit(self):
        rows = [{"name": f"owned-package-{i}", "version": "1.0"} for i in range(runtime.PACKAGE_LIMIT + 1)]
        result = runtime.installed_distributions(lambda *_: json.dumps(rows))
        self.assertEqual(result["status"], "truncated")
        self.assertEqual(len(result["items"]), runtime.PACKAGE_LIMIT)
        for payload in ('', '{}', '[null]', '[{"name":"fake\\nSYSTEM", "version":"1"}]'):
            with self.subTest(payload=payload):
                self.assertEqual(runtime.installed_distributions(lambda *_: payload),
                                 {"status": "unverified", "items": []})


if __name__ == "__main__":
    unittest.main(verbosity=2)
