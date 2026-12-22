"""Observe independent writer transactions; keep the two racing MySQL calls concurrent."""
from contextlib import ExitStack
from functools import wraps
from unittest.mock import patch

from todos_shared_evidence import ConcurrentEvidence
from shared import db, scriptwriters
from v6_generation_process_evidence import failure


def writer_failure(error):
    if type(error) is RuntimeError and str(error) == 'injected rollback':
        return {'error_code':'writer_event_rollback', 'error_phase':'event_publication',
                'side_effect_state':'none', 'reason':'owned_rollback', 'data':{'result_count':0}}
    return failure(error)


def writer_case(*, tasks, actions, started, published, recovered=0):
    def decorate(method):
        @wraps(method)
        def run(case):
            accepted, requests = {}, {}
            with ConcurrentEvidence(case._testMethodName, {'execution_id': case.name}) as evidence, ExitStack() as stack:
                def observe(name):
                    actual = getattr(scriptwriters, name)

                    def call(*args, **kwargs):
                        def summarize(value):
                            if name == 'reserve' and 'prior' not in value:
                                key = (value['task_id'], value['revision'])
                                case.assertNotIn(key, accepted)
                                accepted[key] = (args[0], args[1], args[2], args[3]['action'],
                                                 db.fingerprint(args[3]), args[5])
                            if name == 'started':
                                key = (args[0]['task_id'], args[0]['revision'])
                                case.assertNotIn(key, requests)
                                requests[key] = args[1]
                            prior = isinstance(value, dict) and 'prior' in value
                            return {'result_category': 'original_receipt' if prior else 'completed',
                                    'result_count':int(not prior)}
                        return evidence.call('writer.' + name, lambda: actual(*args, **kwargs), summarize,
                                             failure=writer_failure, injection_point=evidence.selector)
                    stack.enter_context(patch.object(scriptwriters, name, call))

                for name in ('prepare', 'reserve', 'started', 'publish', 'receipt', 'response_receipt',
                             'recover_result', 'fail'):
                    observe(name)
                method(case)
                with db.tx() as cur:
                    cur.execute('SELECT task_id,revision,request_count FROM scriptwriter_tasks LIMIT 4')
                    originals = cur.fetchall()
                    cur.execute('SELECT task_id,revision,conversation_id,input_id,lease_token,action,call_key,'
                                'input_ref,model_request_id FROM scriptwriter_operations LIMIT 5')
                    rows = cur.fetchall()

                def route():
                    names = [c['name'] for c in evidence.calls if c['outcome'] == 'completed']
                    case.assertEqual(names[0], 'writer.prepare')
                    case.assertEqual(names.count('writer.started'), started)
                    case.assertEqual(names.count('writer.publish'), published)
                    case.assertEqual(names.count('writer.recover_result'), recovered)
                    return {'matched_count': started + published + recovered,
                            'expected_count': started + published + recovered}

                def duplicates():
                    case.assertEqual(len(originals), tasks)
                    case.assertCountEqual([row['action'] for row in rows], actions)
                    case.assertEqual(len(accepted), len(rows))
                    case.assertEqual(len(set(requests.values())), started)
                    for task in originals:
                        own = [r for r in rows if r['task_id'] == task['task_id']]
                        case.assertEqual(task['revision'], len(own))
                        case.assertEqual(task['request_count'],
                                         sum(r['action'] in scriptwriters.MODEL_ACTIONS for r in own))
                    return {'submit_count':len(rows), 'expected_count':len(actions)}

                def identities():
                    for row in rows:
                        key = (row['task_id'], row['revision'])
                        case.assertEqual(accepted[key], (row['conversation_id'], row['input_id'], row['lease_token'],
                                                        row['action'], row['call_key'], db.decode(row['input_ref'])))
                        case.assertEqual(row['model_request_id'], requests.get(key))
                    return {'matched_count':len(rows), 'expected_count':len(accepted)}

                evidence.assertion('dedicated_tools_first', route)
                evidence.assertion('no_duplicate_side_effects', duplicates)
                evidence.assertion('original_identity_preserved', identities)
        return run
    return decorate


def writer_tools(actions, operations, sends, *, initializes=1):
    """Compare observed DSH and CLI calls to both ledgers on the original turn."""
    def decorate(method):
        @wraps(method)
        def run(case):
            from tools import Tools
            invoke, cli = Tools.call, Tools.cli
            calls, commands = [], []
            identity = {'conversation_id':case.cid, 'turn_id':case.tid}
            with ConcurrentEvidence(case._testMethodName, identity) as evidence:
                def observe(instance, name, args, **options):
                    case.assertEqual(name, 'script_writer_a2a')
                    calls.append(args['action'])
                    def summarize(value):
                        return {'result_category':value['a2a_state'], 'result_count':1}
                    def classify(error):
                        if isinstance(error, ValueError):
                            return {'error_code':'invalid_input', 'error_phase':'input_validation',
                                    'side_effect_state':'none', 'reason':'invalid_writer_input',
                                    'data':{'result_count':0}}
                        return failure(error)
                    return evidence.call(name, lambda: invoke(instance, name, args, **options),
                                         summarize, failure=classify, injection_point=evidence.selector)

                def protocol(instance, command, root, **options):
                    case.assertEqual(command[:2], ['scriptwriter-protocol', '--action'])
                    commands.append(command[2])
                    return cli(instance, command, root, **options)

                with patch.object(Tools, 'call', observe), patch.object(Tools, 'cli', protocol):
                    method(case)
                with db.tx() as cur:
                    cur.execute('SELECT task_id,revision,conversation_id,lease_token,action,model_request_id '
                                'FROM scriptwriter_operations WHERE input_id=%s ORDER BY id LIMIT 5', (case.tid,))
                    rows = cur.fetchall()
                    cur.execute('SELECT request_id,conversation_id,lease_token,state FROM director_model_requests '
                                'WHERE input_id=%s ORDER BY id LIMIT 5', (case.tid,))
                    requests = cur.fetchall()

                def route():
                    case.assertEqual(calls, actions.split())
                    case.assertEqual(commands[0], 'initialize')
                    case.assertEqual(commands.count('initialize'), initializes)
                    case.assertEqual(commands.count('prepare'), sum(a in scriptwriters.MODEL_ACTIONS
                                                                    for a in operations.split()))
                    case.assertEqual(commands.count('edit'), sum(a in ('edit','to_video') for a in operations.split()))
                    return {'matched_count':len(calls), 'expected_count':len(actions.split())}

                def duplicates():
                    case.assertEqual([r['action'] for r in rows], operations.split())
                    case.assertEqual(len(case.sent_requests), sends)
                    case.assertEqual(len(set(case.sent_requests)), sends)
                    case.assertEqual(len(requests), sends)
                    return {'submit_count':len(requests), 'expected_count':sends}

                def identities():
                    case.assertEqual(len({r['task_id'] for r in rows}), 1)
                    case.assertEqual([r['revision'] for r in rows], list(range(1,len(rows)+1)))
                    for row in [*rows, *requests]:
                        case.assertEqual((row['conversation_id'], row['lease_token']), (case.cid,case.lease))
                    case.assertEqual([r['request_id'] for r in requests], case.sent_requests)
                    case.assertEqual([r['state'] for r in requests], ['completed'] * sends)
                    case.assertEqual([r['model_request_id'] for r in rows if r['model_request_id']], case.sent_requests)
                    return {'matched_count':len(rows), 'expected_count':len(operations.split())}

                evidence.assertion('dedicated_tools_first', route)
                evidence.assertion('no_duplicate_side_effects', duplicates)
                evidence.assertion('original_identity_preserved', identities)
        return run
    return decorate


def handoff(path, *, edits=0, confirmed=True):
    """Follow the actual DSH calls, including a new input after an inline edit."""
    revisions = path.split().count('revise')
    changes = edits + revisions
    def decorate(method):
        @wraps(method)
        def run(case):
            from tools import Tools
            from shared import interactions
            first_turn = case.tid
            identity = {'conversation_id':case.cid, 'turn_id':first_turn}
            observed, writers, boards, receipts = [], [], [], set()
            invoke, respond = Tools.call, interactions.respond
            with ConcurrentEvidence(case._testMethodName, identity) as evidence:
                def classify(error):
                    if isinstance(error, ValueError):
                        return {'error_code':'invalid_input','error_phase':'input_validation',
                                'reason':'original_input_rejected','side_effect_state':'none','data':{'result_count':0}}
                    if type(error) is RuntimeError and str(error) == 'injected queue failure':
                        return {'error_code':'queue_rollback','error_phase':'continuation',
                                'reason':'injected_queue_failure','side_effect_state':'none','data':{'result_count':0}}
                    return failure(error)

                def observe(instance, name, args, **options):
                    action = args['action'] if name == 'script_writer_a2a' else name
                    observed.append(action)
                    def summarize(value):
                        if name == 'script_writer_a2a':
                            writers.append(value['task_id'])
                        if name == 'director_storyboard_a2a':
                            case.assertEqual(args['script_task_id'], writers[0])
                            boards.append(value['task_id'])
                        if (name == 'plan_init' and boards) or (name == 'plan_patch' and 'storyboard_task_id' in args):
                            case.assertEqual(args['storyboard_task_id'], boards[0])
                        return {'result_category':action,'result_count':1}
                    return evidence.call(name, lambda: invoke(instance,name,args,**options), summarize,
                                         failure=classify, injection_point=evidence.selector)

                def reply(cur, cid, owner, gate, request):
                    observed.append('reply')
                    def summarize(value):
                        receipts.add((gate,request['request_id']))
                        return {'result_category':value['status'],'result_count':1}
                    return evidence.call('interaction.respond', lambda: respond(cur,cid,owner,gate,request),
                                         summarize, failure=classify, injection_point=evidence.selector)

                with patch.object(Tools, 'call', observe), patch.object(interactions, 'respond', reply):
                    method(case)
                with db.tx() as cur:
                    cur.execute('SELECT task_id,revision,input_id,action,model_request_id FROM scriptwriter_operations '
                                'WHERE conversation_id=%s ORDER BY id LIMIT 5', (case.cid,))
                    ops = cur.fetchall()
                    cur.execute('SELECT task_id,input_id,model_request_id FROM storyboard_operations '
                                'WHERE conversation_id=%s ORDER BY id LIMIT 3', (case.cid,))
                    board_ops = cur.fetchall()
                    cur.execute('SELECT request_id FROM director_model_requests WHERE conversation_id=%s '
                                'ORDER BY id LIMIT 5', (case.cid,))
                    models = [row['request_id'] for row in cur.fetchall()]
                    cur.execute('SELECT gate_id,request_id FROM interaction_receipts WHERE conversation_id=%s '
                                'ORDER BY id LIMIT 4', (case.cid,))
                    saved = [(row['gate_id'],row['request_id']) for row in cur.fetchall()]
                    cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (case.cid,))
                    case.assertIsNone(cur.fetchone())

                def route():
                    case.assertEqual(observed, path.split())
                    case.assertEqual([r['action'] for r in ops], ['create'] + ['edit'] * edits + ['revise'] * revisions)
                    return {'matched_count':len(observed), 'expected_count':len(path.split())}

                def duplicates():
                    case.assertEqual(len(receipts), int(confirmed))
                    case.assertCountEqual(saved, receipts)
                    case.assertEqual(len(models), 1 + revisions + int('director_storyboard_a2a' in observed))
                    case.assertEqual(len(set(models)), len(models))
                    return {'submit_count':len(models), 'expected_count':1 + revisions + len(boards)}

                def identities():
                    case.assertEqual(set(writers), {ops[0]['task_id']})
                    case.assertEqual([row['task_id'] for row in ops], [writers[0]] * (1+changes))
                    case.assertEqual([row['revision'] for row in ops], list(range(1,2+changes)))
                    case.assertEqual([row['input_id'] for row in ops], [first_turn] + [case.tid] * changes)
                    case.assertEqual([row['task_id'] for row in board_ops], boards)
                    case.assertEqual([row['input_id'] for row in board_ops], [first_turn] * len(boards))
                    case.assertEqual(case.sent_requests, models)
                    requests = iter(row['model_request_id'] for row in ops if row['model_request_id'])
                    storyboard_requests = iter(row['model_request_id'] for row in board_ops if row['model_request_id'])
                    case.assertEqual([next(storyboard_requests if action=='director_storyboard_a2a' else requests)
                                      for action in observed if action in ('create','revise','director_storyboard_a2a')], models)
                    return {'matched_count':len(ops) + len(board_ops), 'expected_count':1 + changes + len(boards)}

                evidence.assertion('dedicated_tools_first', route)
                evidence.assertion('no_duplicate_side_effects', duplicates)
                evidence.assertion('original_identity_preserved', identities)
        return run
    return decorate
