"""Real paid-request boundary on owned SQL and storage with a controlled upstream."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import check_provider_deletion
from generation_fixtures import authorize
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, provider, telemetry
from shared.errors import media_failure

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
from core import executor


class VideoModeration(unittest.TestCase):
    setUp = check_provider_deletion.ProviderDeletion.setUp
    close_database = check_provider_deletion.ProviderDeletion.close_database
    fixture = check_provider_deletion.ProviderDeletion.fixture

    def exercise(self, *, accepted=False, unknown=False, legacy=False):
        job, _ = self.fixture(state=None, running=True)
        with db.tx() as cur:
            scope = authorize(cur,job['id'],['one'],domain='video',phase='smoke')
        model = scope['generation_settings']['model']
        item = {'shot_id':'one','shot_state':'generate','duration_sec':5,
                'prompt':'An empty harbour','ref_images':[],
                'adapter_routes':{tier:{'model':model,'params':{'duration':5,'aspect_ratio':'16:9'}}
                                  for tier in ('primary','fallback_1','fallback_2')}}
        sent, polls, wires = [], [], []
        def upstream(command):
            if 'generate' in command:
                sent.append(command[command.index('--idempotency-key')+1])
                wires.append((command[command.index('--prompt')+1],
                              json.loads(Path(command[command.index('--params-json')+1]).read_text())))
                if accepted:
                    return {'ok':True,'data':{'task_id':'owned-task'}}
                if unknown:
                    return {'ok':False,'error':{'code':'UPSTREAM_ERROR','http_status':503,
                        'data':{'backend_code':'CONTENT_POLICY'},'message':'controlled ambiguous refusal'}}
                return {'ok':False,'error':{'code':'CONTENT_POLICY','message':'controlled explicit refusal'}}
            self.assertEqual(command[-3:],['task','get','owned-task'])
            polls.append(command[-1])
            task = {'task_id':'owned-task','status':'running' if len(polls)==1 else 'failed'}
            if len(polls)>1:
                task['error'] = {'code':'UPSTREAM_ERROR','data':{'backend_code':'CONTENT_POLICY'}}
            return {'ok':True,'data':{'task':task}}

        identity = {'job_id':job['id'],'conversation_id':job['conversation_id'],'turn_id':job['turn_id']}
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as folder, \
                patch.object(executor,'default_updream_runner',upstream), \
                patch.dict(os.environ,XIAOBAI_MEDIA_JOB_ID=job['id'],XIAOBAI_MEDIA_JOB_LEASE=job['lease']), \
                DirectToolEvidence(self._testMethodName,identity) as evidence:
            def read():
                with db.tx() as cur:
                    cur.execute('SELECT request_key,task_id,state,receipt,error_code FROM provider_attempts '
                                'WHERE job_id=%s AND is_deleted=0 LIMIT 4',(job['id'],))
                    rows = list(cur.fetchall())
                for row in rows:
                    row['receipt'] = db.decode(row['receipt']) or {}
                return rows
            def run(operation, invoke, phase):
                with telemetry.bind(error_phase=phase,resource_count=len(sent),reason='controlled_video_response'):
                    return evidence.call(operation,invoke,
                        lambda value:{'result_category':value['status'],'result_count':len(value['attempts'])},
                        injection_point=self._testMethodName)
            result = run('generation.video',lambda:executor._execute_single_video_shot(
                'owned',Path(folder),item,{},'owned-project',False,upstream),'submission')
            self.assertEqual(len(sent),1)
            if accepted:
                self.assertEqual(result['error']['code'],'PROVIDER_PENDING')
                originals = read()
                if legacy:
                    with db.tx() as cur:
                        cur.execute("UPDATE provider_attempts SET receipt=JSON_REMOVE(receipt,'$.video_input') "
                                    "WHERE job_id=%s",(job['id'],))
                    originals = read()
                original = originals[0]['receipt'].get('video_input')
                item['prompt'] = 'A completely different scene'
                result = run('generation.recover',lambda:executor._recover_original_generation(
                    Path(folder),item,'video',originals,upstream),'execution')
                self.assertEqual(result['error']['code'],'TASK_CONTENT_POLICY')
                self.assertEqual(result['task_id'],'owned-task')
                self.assertEqual(result['attempts'][0]['model'],model)
                fingerprint = result['attempts'][0]['input_fingerprint']
                if not legacy:
                    self.assertEqual(fingerprint,original['input_fingerprint'])
                from shared.video_policy import fingerprint as digest
                self.assertEqual(fingerprint,digest(*wires[0]))
                self.assertNotEqual(fingerprint,digest(item['prompt'],wires[0][1]))
            elif unknown:
                self.assertEqual(result['error']['code'],'SUBMISSION_UNKNOWN')
                self.assertFalse(result.get('content_policy_blocked'))
            else:
                self.assertTrue(result['content_policy_blocked'])
                self.assertEqual([a['status'] for a in result['attempts']],['failed','skipped','skipped'])
                self.assertEqual(result['error']['code'],'CONTENT_POLICY')
            failure = media_failure({'ok':False,'video_results':[result]},'run_generation')
            self.assertEqual(failure.side_effect_state,'accepted' if accepted else 'unknown' if unknown else 'none')
            rows = read()
            def route():
                self.assertEqual([r['name'] for r in evidence.calls],
                                 ['generation.video']+(['generation.recover'] if accepted else []))
                self.assertEqual(polls,['owned-task']*2 if accepted else [])
                return {'matched_count':len(evidence.calls)}
            def check_original():
                key = provider.request_key(job['id'],'video','one','primary')
                self.assertEqual(sent,[key])
                self.assertEqual(rows[0]['request_key'],key)
                self.assertEqual(rows[0]['task_id'],'owned-task' if accepted else None)
                self.assertEqual(rows[0]['state'],'failed' if accepted else 'unknown' if unknown else 'rejected')
                self.assertEqual(rows[0]['error_code'],result['error']['code'])
                self.assertNotIn('harbour',json.dumps(rows[0]['receipt']))
                return {'matched_count':len(rows)}
            def duplicates():
                self.assertEqual(len(rows),1)
                self.assertEqual(len(sent),1)
                self.assertEqual(sum(r['event']=='provider.submit.start' for r in evidence.collector.observations),1)
                return {'submit_count':len(sent)}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('original_identity_preserved',check_original)
            evidence.assertion('no_duplicate_side_effects',duplicates)

    def test_unchanged_video_blocks_new_intent_but_queries_accepted_sibling(self):
        job,_ = self.fixture(state=None,running=True)
        key = provider.request_key(job['id'],'video','mountain-take','fallback_1')
        with db.tx() as cur:
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,task_id) "
                        "VALUES(%s,%s,'video','mountain-take',%s,'accepted','prior-task')",
                        (job['id'],key,job['conversation_id']))
        calls = []
        def upstream(cmd):
            calls.append(cmd)
            self.assertEqual(cmd[-3:],['task','get','prior-task'])
            return {'ok':True,'data':{'task_id':'prior-task','status':'running'}}
        with patch.dict(os.environ,XIAOBAI_MEDIA_JOB_ID=job['id'],XIAOBAI_MEDIA_JOB_LEASE=job['lease']), \
                DirectToolEvidence(self._testMethodName,{'job_id':job['id']}) as evidence:
            def inspect(tier, duplicate):
                return provider.submit_and_wait(['updream','generate','video','--wait'],'mountain-take',
                                                tier,upstream,unchanged=not duplicate,duplicate=duplicate)
            results = [evidence.call('provider.submit_and_wait',lambda:inspect(tier, duplicate),
                       lambda reply:{'result_category':'skipped' if reply.get('duplicate_video_route') else reply['error']['code'],'result_count':len(calls)})
                       for duplicate in (False,True) for tier in ('primary','fallback_1','fallback_2')]
            def route():
                self.assertEqual([row['error']['code'] for row in results[:3]],
                    ['CONTENT_POLICY_UNCHANGED_INPUT','PROVIDER_PENDING','CONTENT_POLICY_UNCHANGED_INPUT'])
                self.assertEqual(results[3],{'ok':False,'duplicate_video_route':True})
                self.assertEqual(results[4],results[1])
                self.assertEqual(results[5],results[3])
                self.assertEqual([c['name'] for c in evidence.calls],['provider.submit_and_wait']*6)
                return {'matched_count':len(results)}
            def original():
                self.assertEqual(results[1]['error']['data']['task_id'],'prior-task')
                with db.tx() as cur:
                    cur.execute('SELECT request_key,task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 2',
                                (job['id'],))
                    self.assertEqual(list(cur.fetchall()),[{'request_key':key,'task_id':'prior-task','state':'accepted'}])
                return {'matched_count':len(calls)}
            def duplicates():
                self.assertEqual(len(calls),2)
                self.assertTrue(all('generate' not in call for call in calls))
                self.assertFalse(any(r['event']=='provider.submit.start' for r in evidence.collector.observations))
                return {'result_count':len(calls)}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('original_identity_preserved',original)
            evidence.assertion('no_duplicate_side_effects',duplicates)

    def test_reconciliation_keeps_original_video_policy_refusal_and_request_key(self):
        from shared import external_reconciliation as recovery
        job,key = self.fixture(state='unknown')
        with patch.dict(os.environ,XIAOBAI_PROVIDER_ACCOUNT_ID='42'):
            receipt = recovery.lookup_identity('video',key,[])
        tid = receipt['lookup']['task_id']
        with db.tx() as cur:
            cur.execute('UPDATE provider_attempts SET receipt=%s,reconcile_at=NOW(6),'
                        'unconfirmed_until=NOW(6)+INTERVAL 1 HOUR WHERE job_id=%s',
                        (db.encode(receipt),job['id']))
        calls = []
        def query(command):
            calls.append(command)
            self.assertEqual(command[-3:],['task','get',tid])
            return {'ok':True,'data':{'task_id':tid,'status':'failed',
                                       'error':{'details':{'backend_code':'CONTENT_POLICY'}}}}
        with DirectToolEvidence(self._testMethodName,{'job_id':job['id']}) as evidence:
            outcomes = [evidence.call('provider.reconcile',lambda:recovery.reconcile_provider(query),
                        lambda done:{'result_category':'checked','matched_count':int(bool(done))},
                        injection_point=self._testMethodName) for _ in range(2)]
            def route():
                self.assertEqual(outcomes,[True,False])
                self.assertEqual([call['name'] for call in evidence.calls],['provider.reconcile']*2)
                return {'matched_count':len(evidence.calls)}
            def original():
                with db.tx() as cur:
                    cur.execute('SELECT task_id,request_key,state,error_code FROM provider_attempts '
                                'WHERE job_id=%s LIMIT 2',(job['id'],))
                    rows = list(cur.fetchall())
                self.assertEqual(rows,[{'task_id':tid,'request_key':key,'state':'failed',
                                        'error_code':'TASK_CONTENT_POLICY'}])
                return {'matched_count':len(rows)}
            def duplicates():
                self.assertEqual(len(calls),1)
                self.assertNotIn('generate',calls[0])
                return {'result_count':len(calls)}
            evidence.assertion('dedicated_tools_first', route)
            evidence.assertion('original_identity_preserved', original)
            evidence.assertion('no_duplicate_side_effects', duplicates)

    def test_same_video_model_aliases_cannot_repeat_policy_rejection(self):
        self.exercise()

    def test_nested_policy_after_acceptance_uses_original_video_input(self):
        self.exercise(accepted=True)

    def test_legacy_policy_recovery_uses_immutable_video_archive(self):
        self.exercise(accepted=True,legacy=True)

    def test_ambiguous_policy_metadata_never_releases_video_request(self):
        self.exercise(unknown=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
