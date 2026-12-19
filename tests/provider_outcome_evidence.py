"""Observe real submission, CLI, reconciliation and SQL readback in owned fixtures."""
from contextlib import ExitStack
from functools import wraps
import os
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, generation_progress, provider, telemetry
from shared import external_reconciliation as recovery
from shared.errors import OperationError
from v6_generation_process_evidence import failure


class ProviderEvidence(DirectToolEvidence):
    def cli_receipt(self, identity, receipt):
        self._emit('fixture.provider_cli.receipt', injection_point=self.selector, **identity, **receipt)


def validation_error(error):
    if isinstance(error, OperationError):
        return failure(error)
    if not isinstance(error, ValueError):
        raise error
    return {'error_code': 'invalid_input', 'error_phase': 'input_validation',
            'side_effect_state': 'none', 'reason': 'owned_invalid_input',
            'data': {'result_count': 0}}


def provider_evidence(*, calls, submits=0, polls=0, jobs=1, operation='submit', rows=None):
    """Check each observed argv against its original job, key, item and tier."""
    def decorate(method):
        @wraps(method)
        def run(case):
            fixtures, sent, queried = {}, {}, []
            original_fixture = case.fixture
            submit = provider.submit_and_wait
            targets = {'counts': (generation_progress, 'counts'),
                       'remember': (provider, 'remember'), 'finish': (recovery, 'finish_provider')}
            with ExitStack() as stack:
                e = stack.enter_context(ProviderEvidence(case._testMethodName, {'execution_id': db.ident()}))

                def fixture(**kwargs):
                    job, key = original_fixture(**kwargs)
                    case.assertNotIn(job['id'], fixtures)
                    fixtures[job['id']] = (job, key)
                    return job, key

                def observe(name, job_id, invoke):
                    job, _ = fixtures[job_id]
                    def summary(result):
                        return {'result_category': name + '_returned',
                                'result_count': len(result) if isinstance(result, dict) else int(bool(result))}
                    with telemetry.bind(job_id=job_id, conversation_id=job['conversation_id'],
                                        turn_id=job['turn_id'], error_phase='submission', result_count=0):
                        return e.call(name, invoke, summary, failure=validation_error,
                                      injection_point=e.selector)

                def observed_submit(cmd, item_id, tier, runner, **kwargs):
                    jid = os.environ['XIAOBAI_MEDIA_JOB_ID']
                    case.assertEqual(os.environ['XIAOBAI_MEDIA_JOB_LEASE'], fixtures[jid][0]['lease'])
                    kind = cmd[cmd.index('generate') + 1]
                    key = provider.request_key(jid, kind, item_id, tier)
                    def wire(argv):
                        if 'generate' in argv:
                            case.assertEqual(argv[argv.index('--idempotency-key') + 1], key)
                            case.assertNotIn((jid, key), sent)
                            sent[jid, key] = (kind, item_id)
                        else:
                            case.assertEqual(argv[-3:-1], ['task', 'get'])
                            queried.append((jid, key, argv[-1]))
                        return runner(argv)
                    return observe('submit_and_wait', jid, lambda: submit(cmd, item_id, tier, wire, **kwargs))

                def watch(name):
                    module, attr = targets[name]
                    actual = getattr(module, attr)
                    def invoke(*args, **kwargs):
                        if name == 'counts':
                            jid = args[1]
                        elif name == 'remember':
                            jid = args[0]['id']
                            case.assertEqual(args[1], fixtures[jid][1])
                        else:
                            jid = args[0]['job_id']
                            case.assertEqual(args[0]['request_key'], fixtures[jid][1])
                        return observe(attr, jid, lambda: actual(*args, **kwargs))
                    stack.enter_context(patch.object(module, attr, invoke))

                stack.enter_context(patch.object(case, 'fixture', fixture))
                stack.enter_context(patch.object(provider, 'submit_and_wait', observed_submit))
                if operation != 'submit':
                    watch(operation)
                    if operation == 'finish':
                        watch('remember')
                stack.enter_context(patch.object(case, 'cli_receipt', e.cli_receipt, create=True))
                method(case)
                records = {}
                with db.tx() as cur:
                    for jid, (job, key) in fixtures.items():
                        cur.execute('SELECT id,conversation_id,turn_id,owner_id FROM media_jobs WHERE id=%s', (jid,))
                        case.assertEqual(cur.fetchone(), {k: job[k] for k in ('id','conversation_id','turn_id','owner_id')})
                        cur.execute('SELECT request_key,conversation_id,media_kind,item_id,task_id FROM provider_attempts '
                                    'WHERE job_id=%s ORDER BY request_key LIMIT 302', (jid,))
                        for row in cur.fetchall():
                            case.assertEqual(row['conversation_id'], job['conversation_id'])
                            ref = jid, row['request_key']
                            case.assertNotIn(ref, records)
                            records[ref] = row

                def routing():
                    expected = (['remember','finish_provider'] if operation == 'finish' else
                                ['submit_and_wait' if operation == 'submit' else targets[operation][1]] * calls)
                    case.assertEqual([c['name'] for c in e.calls], expected)
                    case.assertEqual(len(e.calls), calls)
                    case.assertEqual(len(queried), polls)
                    return {'result_count': len(e.calls), 'expected_count': calls}
                e.assertion('dedicated_tools_first', routing)

                def duplicates():
                    case.assertEqual(len(sent), submits)
                    case.assertEqual(len(records), submits if rows is None else rows)
                    if operation == 'submit':
                        case.assertEqual(set(records), set(sent))
                    return {'submit_count': len(sent), 'resource_count': len(records)}
                e.assertion('no_duplicate_side_effects', duplicates)

                def identities():
                    case.assertEqual(len(fixtures), jobs)
                    for ref, target in sent.items():
                        row = records[ref]
                        case.assertEqual((row['media_kind'], row['item_id']), target)
                    for jid, key, task in queried:
                        case.assertEqual(records[jid, key]['task_id'], task)
                    if operation in ('remember', 'finish'):
                        case.assertEqual(set(records), {(jid, pair[1]) for jid, pair in fixtures.items()})
                    return {'matched_count': len(fixtures), 'expected_count': jobs}
                e.assertion('original_identity_preserved', identities)
        return run
    return decorate
