"""Observe actual research operations and SQL facts; never substitute results."""
from collections import Counter
from contextlib import ExitStack
from functools import wraps
import os
import socket
import subprocess
import time
from unittest.mock import patch

import redis
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, interactions, media, research_selection as research
from shared.errors import Cancelled, OperationError, safe_reason, from_exception


class OwnedRedis:
    @classmethod
    def setUpClass(cls):
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        cls.redis_process=subprocess.Popen(['redis-server','--bind','127.0.0.1','--port',str(port),'--save','','--appendonly','no'],
                                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        cls.redis_url=f'redis://127.0.0.1:{port}/0'
        client=redis.Redis.from_url(cls.redis_url,socket_connect_timeout=1,socket_timeout=1)
        try:
            for _ in range(100):
                if cls.redis_process.poll() is not None:
                    raise RuntimeError('Owned Redis exited during startup')
                try:
                    if client.ping():
                        if client.info('server').get('process_id') != cls.redis_process.pid:
                            raise RuntimeError('Redis port belongs to another process')
                        break
                except redis.RedisError:time.sleep(.02)
            else:raise RuntimeError('Owned Redis failed to start')
        except BaseException:
            cls.redis_process.terminate();cls.redis_process.wait(5);raise
        finally:client.close()

    @classmethod
    def tearDownClass(cls):
        cls.redis_process.terminate();cls.redis_process.wait(5)


def research_evidence(expected):
    def decorate(method):
        @wraps(method)
        def run(case):
            calls=[];jobs={};gates={}
            with DirectToolEvidence(case._testMethodName,{'execution_id':db.ident()}) as evidence, ExitStack() as stack:
                def wrapper(name,actual):
                    def invoke(*args,**kwargs):
                        calls.append(name)
                        if name=='media.finish':
                            original=args[0];jobs[original['id']]=(original['conversation_id'],original['turn_id'])
                        if name=='interactions.respond':gates[args[3]]=args[1]
                        def failure(error):
                            if isinstance(error,OperationError):code,phase=error.failure.code,error.failure.phase
                            elif isinstance(error,Cancelled):code,phase='cancelled','cancellation'
                            elif isinstance(error,ValueError):
                                failure = from_exception(error)
                                code,phase = failure.code,failure.phase
                            elif isinstance(error,db.LeaseLost):code,phase='lease_lost','ownership'
                            elif isinstance(error,RuntimeError) and 'owned_finish_rollback' in str(error):code,phase='injected_finish_rollback','persistence'
                            elif isinstance(error,RuntimeError) and 'preservation failed' in str(error):code,phase='migration_preservation_failed','migration_verification'
                            elif isinstance(error,RuntimeError) and 'verification storage failed' in str(error):code,phase='migration_guard_storage_failed','migration_verification'
                            elif isinstance(error,RuntimeError) and 'verification resource bound exceeded' in str(error):code,phase='migration_guard_resource_limit','migration_verification'
                            elif isinstance(error,RuntimeError) and ('migration required' in str(error) or 'migration is incomplete' in str(error)):
                                code,phase='schema_incomplete','schema_validation'
                            elif isinstance(error,RuntimeError) and 'Offline maintenance exclusion required' in str(error):
                                code,phase='maintenance_required','migration_validation'
                            elif isinstance(error,RuntimeError) and 'authority digest changed' in str(error):
                                code,phase='migration_preservation_failed','migration_verification'
                            elif isinstance(error,RuntimeError) and 'schema drift' in str(error):code,phase='schema_drift','schema_validation'
                            else:code,phase='unexpected_case_error','execution'
                            return {'error_code':code,'error_phase':phase,'side_effect_state':getattr(error,'side_effect_state',
                                    'completed' if 'authority digest changed' in str(error) else 'none'),
                                    'reason':safe_reason(str(error) or code),'data':{'result_count':0}}
                        def summarize(result):
                            if name=='process.run' and result.returncode:
                                return {'result_category':'observed_process_exit','resource_count':1,
                                    'failure':{'error_code':'injected_process_exit','error_phase':'migration_verification',
                                               'side_effect_state':'completed','reason':'owned migration child exited '+str(result.returncode)}}
                            category=('terminal_'+result if isinstance(result,str) and result in {'completed','cancelled','failed'}
                                      else 'verified_operation')
                            return {'result_category':category,'result_count':len(result) if isinstance(result,(list,dict)) else int(result is not None)}
                        return evidence.call(name.removeprefix('tools.'),lambda:actual(*args,**kwargs),summarize,failure=failure,
                                             injection_point=case._testMethodName)
                    return invoke
                owners={'media':media,'interactions':interactions,'research':research,'process':subprocess,'queue':db}
                for label,module in (('historical','migrate_final_protocol'),('v4','migrate_v4'),
                                     ('storyboards','migrate_storyboards'),('dispatch','convert_reference_dispatch'),
                                     ('catalog','convert_catalog_selection'),('design','convert_design_reviews')):
                    if any(name.startswith(label+'.') for name in expected):
                        import importlib
                        owners[label]=importlib.import_module('scripts.'+module)
                if any(name.startswith('schema.') for name in expected):
                    from shared import v4_schema
                    owners['schema']=v4_schema
                if any(name.startswith('migration.') for name in expected):
                    from scripts import migrate_research_selection
                    owners['migration']=migrate_research_selection
                if any(name.startswith('deletion.') for name in expected):
                    from shared import conversation_deletion
                    owners['deletion']=conversation_deletion
                if any(name.startswith('maintenance.') for name in expected):
                    from shared import maintenance
                    owners['maintenance']=maintenance
                for name in expected:
                    owner,attribute=name.split('.')
                    if owner=='tools':continue
                    stack.enter_context(patch.object(owners[owner],attribute,wrapper(name,getattr(owners[owner],attribute))))
                original_tool=getattr(case,'tool',None)
                if any(name.startswith('tools.') for name in expected):
                    def tool(*args,**kwargs):
                        instance=original_tool(*args,**kwargs);call=instance.call
                        instance.call=lambda name,data:wrapper('tools.'+name,call)(name,data)
                        for method_name in ('studio_action', 'refresh_generation_settings'):
                            if 'tools.'+method_name in expected:
                                setattr(instance,method_name,wrapper('tools.'+method_name,getattr(instance,method_name)))
                        return instance
                    case.tool=tool
                try:
                    method(case)
                    def routing():
                        case.assertEqual(Counter(calls),Counter(expected))
                        return {'result_count':len(calls),'expected_count':sum(expected.values())}
                    evidence.assertion('dedicated_tools_first',routing)
                    with db.tx() as cur:
                        cur.execute('SELECT pk_id FROM provider_attempts LIMIT 1');providers=cur.fetchall()
                        cur.execute('SELECT id FROM director_model_requests LIMIT 1');models=cur.fetchall()
                        job_rows=[];gate_rows=[]
                        if jobs:
                            marks=','.join(['%s']*len(jobs))
                            cur.execute('SELECT id,conversation_id,turn_id FROM media_jobs WHERE id IN ('+marks+') LIMIT 33',tuple(jobs));job_rows=cur.fetchall()
                        if gates:
                            marks=','.join(['%s']*len(gates))
                            cur.execute('SELECT gate_id,conversation_id FROM interaction_gates WHERE gate_id IN ('+marks+') LIMIT 33',tuple(gates));gate_rows=cur.fetchall()
                    def duplicates():
                        case.assertFalse(providers);case.assertFalse(models)
                        case.assertEqual(len(job_rows),len(jobs))
                        return {'submit_count':len(providers)+len(models),'resource_count':len(job_rows)}
                    evidence.assertion('no_duplicate_side_effects',duplicates)
                    def identities():
                        case.assertTrue(os.environ['XIAOBAI_DB_NAME'].startswith('xiaobai_claim_check_'))
                        case.assertEqual({row['id']:(row['conversation_id'],row['turn_id']) for row in job_rows},jobs)
                        case.assertEqual({row['gate_id']:row['conversation_id'] for row in gate_rows},gates)
                        return {'matched_count':len(job_rows)+len(gate_rows),'expected_count':len(jobs)+len(gates)}
                    evidence.assertion('original_identity_preserved',identities)
                finally:
                    if original_tool is not None:case.tool=original_tool
        return run
    return decorate
