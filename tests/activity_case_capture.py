"""Bounded call and result observations of owned public progress fixtures."""
from collections import Counter
import sys
import threading
import uuid

from scripts.real_machine_hooks import DirectToolEvidence


def exercise(test, run, *, expected, expected_records, expected_messages):
    """Require exact Python entry points; never retain report text or tool arguments."""
    targets = {fn.__code__: name for name, (fn, _) in expected.items()}
    calls = Counter()
    results = Counter()
    external = Counter()

    def observe(frame, event, arg):
        if event != 'call':
            return
        code = frame.f_code
        if code in targets:
            calls[targets[code]] += 1
        if code.co_name == '_execute_child' and frame.f_globals.get('__name__') == 'subprocess':
            external['process'] += 1
        if code.co_name in ('connect', 'request') and frame.f_globals.get('__name__') in (
                'socket', 'http.client', 'httpx._client', 'requests.sessions'):
            external['network'] += 1

    def invoke():
        test.assertIsNone(sys.getprofile())
        test.assertIsNone(threading.getprofile())
        try:
            threading.setprofile(observe)
            sys.setprofile(observe)
            results['records'], results['matches'] = run()
            test.assertIs(sys.getprofile(), observe)
            test.assertIs(threading.getprofile(), observe)
        finally:
            sys.setprofile(None)
            threading.setprofile(None)
        return sum(calls.values())

    def route():
        test.assertEqual(calls, Counter({name: count for name, (_, count) in expected.items()}))
        test.assertEqual(external['network'], 0)
        return {'matched_count': sum(calls.values())}

    def unique():
        test.assertEqual(external['process'], int('code_tool.execute' in calls))
        test.assertEqual(results['records'], expected_records)
        return {'resource_count': external['process'], 'result_count': results['records']}

    def identity():
        test.assertEqual(results['matches'], expected_messages)
        return {'matched_count': results['matches']}

    with DirectToolEvidence(test._testMethodName, {'execution_id': uuid.uuid4().hex}) as trace:
        trace.call(next(iter(expected)), invoke, lambda n: dict(result_category='public_reports', result_count=n))
        trace.assertion('dedicated_tools_first', route)
        trace.assertion('no_duplicate_side_effects', unique)
        trace.assertion('original_identity_preserved', identity)
