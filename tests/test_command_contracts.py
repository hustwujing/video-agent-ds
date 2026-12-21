"""Keep command steps, callers and public labels in sync."""
import ast
from pathlib import Path
import unittest


class CommandContracts(unittest.TestCase):
    def test_steps(self):
        root = Path(__file__).resolve().parents[1]
        worker = root / 'edit-worker'
        module = ast.parse((worker / 'sandbox_commands.py').read_text())
        labels = ast.literal_eval(next(node.value for node in module.body if isinstance(node, ast.Assign)
                                       and getattr(node.targets[0], 'id', None) == 'STEPS'))
        actual = []
        for path in worker.glob('*.py'):
            for fn in ast.walk(ast.parse(path.read_text())):
                if not isinstance(fn, ast.FunctionDef):
                    continue
                for call in ast.walk(fn):
                    if not isinstance(call, ast.Call) or ast.unparse(call.func) != 'commands.run':
                        continue
                    args = {kw.arg: kw.value for kw in call.keywords}
                    step = ast.literal_eval(args['step'])
                    self.assertEqual(step == 'launch', ast.literal_eval(args.get('background', 'False')))
                    actual.append(f'| {step} | {path.stem}.{fn.name} | {labels[step]} |')
        inventory = (root / 'docs/ERROR_CONTRACTS.md').read_text().splitlines()
        self.assertCountEqual(actual, [line for line in inventory if line.startswith('| ') and
                                       line.split('|')[1].strip() in labels])
        self.assertEqual(len(actual), len(labels))

    def test_ambiguous_launch_preserves_original_and_only_safe_diagnostics(self):
        import importlib.util
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from shared.errors import OperationError
        from shared.settings import DATA
        path = Path(__file__).resolve().parents[1] / 'edit-worker/sandbox_commands.py'
        spec = importlib.util.spec_from_file_location('sandbox_commands', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        (DATA / 'tmp').mkdir(parents=True, exist_ok=True)
        box = SimpleNamespace(envd_api_url='local', _envd_version='0.3.0',
                              connection_config=SimpleNamespace(sandbox_headers={}))
        for raw, expected in [(b'{"ok":false,"sdk_error":"SandboxException"}', 'SandboxException'),
                              (b'{"ok":false,"sdk_error":"secret=fixture"}', None),
                              (b'{"ok":"true"}', None), (b'{}', None), (b'', None)]:
            with self.subTest(raw=raw), patch('shared.process.run') as run, patch('shared.telemetry.event') as event:
                run.return_value = SimpleNamespace(returncode=0, stdout=raw)
                with self.assertRaises(OperationError) as caught:
                    module.Commands(box, time.time() + 30).run('true', user='user', timeout=20,
                                                               background=True, step='launch')
                self.assertEqual(caught.exception.failure.side_effect_state, 'unknown')
                self.assertEqual(event.call_args.kwargs['sdk_error'], expected)
                self.assertNotIn('secret', str(event.call_args))
                run.assert_called_once()
