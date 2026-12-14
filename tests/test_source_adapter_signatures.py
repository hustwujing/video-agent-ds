import importlib
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT=Path(__file__).resolve().parents[1]
BUSINESS=ROOT/'experiments/video-agent'
sys.path.insert(0,str(BUSINESS));sys.path.insert(0,str(ROOT))


def resolve(name):
    parts=name.split('.');module=None;used=0
    for index in range(len(parts),0,-1):
        try:module=importlib.import_module('.'.join(parts[:index]));used=index;break
        except ModuleNotFoundError:continue
    if module is None:raise ImportError(name)
    value=module
    for part in parts[used:]:value=getattr(value,part)
    return value


class SourceAdapterSignatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract=json.loads((BUSINESS/'overlays/xiaobai_adapter_contracts.json').read_text())

    def test_python_signatures_match_xiaobai_adapter(self):
        for name,expected in self.contract['python_signatures'].items():
            self.assertEqual(list(inspect.signature(resolve(name)).parameters),expected,name)

    def test_required_source_symbols_still_exist(self):
        for module,names in self.contract['required_symbols'].items():
            value=importlib.import_module(module)
            for name in names:self.assertTrue(hasattr(value,name),module+'.'+name)

    def test_cli_subcommands_expose_every_worker_option(self):
        env={**os.environ,'PYTHONPATH':os.pathsep.join((str(BUSINESS),str(ROOT)))}
        for command,options in self.contract['cli_options'].items():
            run=subprocess.run([sys.executable,'-m','core.cli',command,'--help'],cwd=ROOT,env=env,text=True,capture_output=True,timeout=20)
            self.assertEqual(run.returncode,0,(command,run.stderr[-1000:]))
            for option in options:self.assertIn(option,run.stdout,(command,option))
        for command in self.contract.get('retired_cli_commands', []):
            run=subprocess.run([sys.executable,'-m','core.cli',command,'--help'],cwd=ROOT,env=env,text=True,capture_output=True,timeout=20)
            self.assertEqual(run.returncode, 2, command)
            self.assertIn('invalid choice', run.stderr, command)


if __name__=='__main__':unittest.main()
