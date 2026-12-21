"""Compare the checked-in browser audit to registered routes, without starting services."""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def gateway_routes():
    # Do not import the gateway's process-level clients into the API process.
    tree = ast.parse((ROOT / 'model-gateway/main.py').read_text())
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in node.decorator_list:
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if not isinstance(call.func.value, ast.Name) or call.func.value.id != 'app':
                continue
            verb = call.func.attr
            if verb == 'on_event':
                continue
            params = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords
                      if kw.arg in ('methods', 'status_code')}
            methods = params.get('methods', [verb.upper()])
            yield 'gateway', ','.join(sorted(methods)), ast.literal_eval(call.args[0]), str(params.get('status_code', 200))


class ReceiptInventory(unittest.TestCase):
    def test_all_routes_have_a_reviewed_consumer_or_explicit_exclusion(self):
        from api.main import app
        expected = [('api', ','.join(sorted(r.methods)), r.path, str(r.status_code or 200))
                    for r in app.routes if hasattr(r, 'methods')]
        expected.extend(gateway_routes())
        actual = []
        for line in (ROOT / 'docs/API_RECEIPTS.md').read_text().splitlines():
            if not line.startswith(('| api |', '| gateway |')):
                continue
            service, methods, path, status, consumer, contract = (s.strip() for s in line.strip('|').split('|'))
            actual.append((service, methods, path.strip('`'), status))
            self.assertTrue(contract, line)
            if consumer == '-':
                self.assertTrue(service == 'gateway' or methods == 'GET', line)
                continue
            filename, anchor = consumer.split('.', 1)
            self.assertTrue(anchor, line)
            self.assertIn(anchor, (ROOT / 'frontend' / (filename + '.js')).read_text(), line)
        self.assertCountEqual(actual, expected)
