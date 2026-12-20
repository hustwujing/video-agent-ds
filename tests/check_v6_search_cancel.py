"""Owned SQL, real bounded threads/HTTP and process evidence; no cloud calls."""
from contextlib import contextmanager
from functools import wraps
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import os
from pathlib import Path
from threading import Event,Thread
import sys
import unittest
from unittest.mock import patch
from urllib.request import urlopen

import pymysql
import check_v4_discovery_queue as fixtures
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db,media
from shared.errors import Cancelled,from_exception,safe_reason

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
from core import search_runtime


def evidence(method):
    @wraps(method)
    def run(case):
        case.job('image_search');job=media.claim('discovery',admission=True)
        case.wave_queries=0;case.ran=[];case.expected_checks=None
        execute=pymysql.cursors.DictCursor.execute
        def observe(cur,query,args=None):
            if query.startswith('SELECT cancel_requested,kind,TIMESTAMPDIFF'):case.wave_queries+=1
            return execute(cur,query,args)
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}), \
                patch.object(pymysql.cursors.DictCursor,'execute',observe), \
                DirectToolEvidence(case._testMethodName,{'conversation_id':job['conversation_id'],
                    'turn_id':job['turn_id'],'job_id':job['id']}) as hook:
            case.hook=hook;case.current=job
            method(case)
            def routing():
                case.assertTrue(hook.calls);case.assertNotIn('A',case.ran)
                case.assertEqual(case.wave_queries,case.expected_checks)
                return {'result_count':case.wave_queries,'expected_count':case.expected_checks}
            hook.assertion('dedicated_tools_first',routing)
            with db.tx() as cur:
                cur.execute('SELECT pk_id FROM provider_attempts LIMIT 1');providers=cur.fetchall()
                cur.execute('SELECT id FROM discovery_model_attempts LIMIT 1');models=cur.fetchall()
                cur.execute('SELECT id,conversation_id,turn_id FROM media_jobs WHERE id=%s',(job['id'],));original=cur.fetchone()
            def no_duplicates():
                case.assertFalse(providers);case.assertFalse(models)
                case.assertEqual(len(case.ran),len(set(case.ran)))
                return {'submit_count':len(case.ran),'resource_count':len(providers)+len(models)}
            hook.assertion('no_duplicate_side_effects',no_duplicates)
            def identity():
                case.assertEqual(original,{key:job[key] for key in ('id','conversation_id','turn_id')})
                case.assertTrue(os.environ['XIAOBAI_DB_NAME'].startswith('xiaobai_claim_check_'))
                return {'matched_count':len(original),'expected_count':3}
            hook.assertion('original_identity_preserved',identity)
    return run


class SearchWaveCancellation(unittest.TestCase):
    setUp=fixtures.DiscoveryQueue.setUp
    cleanup=fixtures.DiscoveryQueue.cleanup
    job=fixtures.DiscoveryQueue.job

    def call(self,name,invoke):
        def failure(error):
            detail=from_exception(error)
            return {'error_code':'lease_lost' if isinstance(error,db.LeaseLost) else detail.code,
                'error_phase':'ownership' if isinstance(error,db.LeaseLost) else detail.phase,
                'side_effect_state':'none','reason':safe_reason(str(error) or type(error).__name__),
                'data':{'result_count':0}}
        return self.hook.call(name,invoke,lambda result:{'result_category':'actual_search_operation',
            'result_count':len(result) if isinstance(result,list) else int(result is not None)},
            failure=failure,injection_point=self._testMethodName)

    def cancel(self):
        with db.tx() as cur:
            self.assertEqual(media.cancel(cur,self.current['conversation_id'],self.current['id']),'cancelling')

    def work(self,name):
        self.ran.append(name);return name

    @evidence
    def test_cancel_while_B_http_runs_drains_original_sibling_and_never_submits_A(self):
        started=Event();release=Event();sibling_started=Event();sibling_release=Event()
        case=self
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                case.ran.append('B');started.set()
                if not release.wait(5):raise RuntimeError('owned HTTP release missing')
                self.send_response(200);self.end_headers();self.wfile.write(b'original B')
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=Thread(target=server.serve_forever,daemon=True);thread.start()
        def http():
            with urlopen(f'http://127.0.0.1:{server.server_port}/B',timeout=5) as response:return response.read()
        def sibling():
            self.ran.append('sibling');sibling_started.set()
            if not sibling_release.wait(5):raise RuntimeError('owned sibling release missing')
            return 'original sibling'
        try:
            with search_runtime.SearchPool() as pool:
                original=self.call('search.submit_many',lambda:pool.submit_many([(http,(),{}),(sibling,(),{})]))
                self.assertTrue(started.wait(5));self.assertTrue(sibling_started.wait(5))
                self.cancel();release.set()
                self.assertEqual(self.call('search.result_B',lambda:original[0].result(5)),b'original B')
                with self.assertRaises(Cancelled):
                    self.call('search.submit_A',lambda:pool.submit(self.work,'A'))
                sibling_release.set()
                self.assertEqual(self.call('search.result_sibling',lambda:original[1].result(5)),'original sibling')
                self.assertEqual(pool.count,2)
        finally:
            release.set();sibling_release.set();server.shutdown();server.server_close();thread.join(5)
        self.expected_checks=2

    @evidence
    def test_fast_completed_B_done_then_lease_loss_rejects_new_A(self):
        with search_runtime.SearchPool() as pool:
            original=self.call('search.submit_B',lambda:pool.submit(self.work,'B'))
            self.assertEqual(self.call('search.result_B',lambda:original.result(5)),'B');self.assertTrue(original.done())
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(self.current['id'],))
            with self.assertRaises(db.LeaseLost):self.call('search.submit_A',lambda:pool.submit(self.work,'A'))
        self.expected_checks=2

    @evidence
    def test_simultaneous_completed_Bs_share_one_followup_wave_and_batch_query(self):
        with search_runtime.SearchPool() as pool:
            original=self.call('search.batch_B',lambda:pool.submit_many((self.work,(name,),{}) for name in ('B1','B2')))
            self.assertEqual([future.result(5) for future in original],['B1','B2'])
            following=self.call('search.batch_detail',lambda:pool.submit_many((self.work,(name,),{}) for name in ('detail1','detail2')))
            self.assertEqual([future.result(5) for future in following],['detail1','detail2'])
            self.assertEqual(pool.count,4)
        self.expected_checks=2

    @evidence
    def test_nested_new_pool_after_cancel_does_not_fallback_or_submit_A(self):
        with search_runtime.SearchPool() as pool:
            def original():
                self.work('B');self.cancel()
                with search_runtime.SearchPool() as nested:return nested.submit(self.work,'A').result()
            future=self.call('search.submit_B',lambda:pool.submit(original))
            with self.assertRaises(Cancelled):self.call('search.result_B',lambda:future.result(5))
        self.expected_checks=2

    @evidence
    def test_actual_discovery_followup_cannot_schedule_detail_after_search_cancel(self):
        from core import web_research
        # Controlled already-returned stage-1 metadata; the real followup
        # scheduler, futures and SQL cancellation fence execute unchanged.
        result={'parsed':{'sources':[],'opened_pages':[]},'pj':{},'canonical_title':'测试原片',
                'aliases':[],'original_audio':'','summary':'明确候选','facts':[],
                # Explicit video evidence is required before a speculative follow-up can run.
                'has_strong_video_evidence':True,
                'disambig':[{'title':'测试原片版本一'}],'bili_details':[]}
        def search(*args,**kwargs):
            self.work('B');self.cancel();return [{'bvid':'BV1111111111'}]
        def detail(*args,**kwargs):
            self.work('A');raise AssertionError('cancelled followup detail started')
        with patch.object(web_research,'_run_stage1_search_once',return_value=result), \
                patch.object(web_research,'_relink_local_catalog',return_value=None), \
                patch.object(web_research,'search_bilibili_videos',search), \
                patch.object(web_research,'_fetch_bilibili_view_detail',detail):
            with self.assertRaises(Cancelled):
                self.call('reference_discover',lambda:web_research.discover_reference('测试原片',scope='web'))
        self.assertEqual(self.ran,['B']);self.expected_checks=3

    @evidence
    def test_bounded_fast_independent_nodes_use_one_query_and_original_limit(self):
        limit=search_runtime.MAX_CANDIDATES
        with search_runtime.SearchPool() as pool:
            futures=self.call('search.batch',lambda:pool.submit_many((self.work,('B'+str(i),),{}) for i in range(limit)))
            self.assertEqual([f.result(5) for f in futures],['B'+str(i) for i in range(limit)])
            with self.assertRaisesRegex(ValueError,'扇出'):
                self.call('search.over_limit',lambda:pool.submit(self.work,'A'))
            self.assertEqual(pool.count,limit)
        self.expected_checks=1


if __name__=='__main__':unittest.main(verbosity=2)
