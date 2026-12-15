"""Owned HTTP/MySQL component proof, not a cloud or director acceptance case."""
import json
import os
from pathlib import Path
import unittest

from api import history
from shared import db, media, telemetry
import check_v4_discovery_queue as queue_cases
import test_v6_bilibili_search_outcomes as http_cases
from run_pagination_check import owned_redis
from v6_search_publication_hooks import publication_evidence


class SearchErrorPublication(unittest.TestCase):
    cleanup = queue_cases.DiscoveryQueue.cleanup
    job = queue_cases.DiscoveryQueue.job

    def setUp(self):
        self.assertEqual(os.environ.get('XIAOBAI_DB_HOST'), '127.0.0.1')
        self.assertEqual(os.environ.get('XIAOBAI_DB_PORT'), '13307')
        queue_cases.DiscoveryQueue.setUp(self)
        self.enterContext(owned_redis())
        self.http = http_cases.BilibiliSearchOutcomes()
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    @publication_evidence
    def test_original_completion_persists_notice_and_history_preserves_it(self):
        plans = []
        for kind in ('reference_discover', 'image_search'):
            for status in (412, 200):
                with self.subTest(kind=kind, status=status):
                    self.http.replies['/type'] = status, {'code': 0, 'data': {'result': []}}
                    jid = self.job(kind)
                    job = media.claim('discovery', admission=True)
                    self.assertEqual(job['id'], jid)
                    with telemetry.bind(conversation_id=job['conversation_id'], job_id=jid, turn_id=job['turn_id']):
                        result = self.evidence.call('reference.search', self.http.discover,
                            lambda value: {'result_category': value['status'],
                                'result_count': len(value['video_candidates']),
                                'failed_attempt': value['warning_count']},
                            injection_point='owned_bilibili_search_http_412' if status == 412 else None)
                        result['mode'] = 'search'
                        outcome = self.evidence.call('media.finish', lambda: media.finish(job, result=result),
                            lambda value: {'result_category': value, 'result_count': int(value == 'completed')})
                    self.assertEqual(outcome, 'completed')
                    event_sql = ('SELECT seq,kind,payload,turn_id FROM conversation_events '
                                 'FORCE INDEX(ix_event_live) WHERE conversation_id=%s AND is_deleted=0 '
                                 'ORDER BY seq LIMIT 16')
                    with db.tx() as cur:
                        cur.execute('SELECT id,conversation_id,turn_id,owner_id,status,result FROM media_jobs WHERE id=%s', (jid,))
                        stored = cur.fetchone()
                        cur.execute(event_sql, (job['conversation_id'],))
                        events = cur.fetchall()
                        cur.execute('EXPLAIN ' + event_sql, (job['conversation_id'],))
                        plan = cur.fetchall()
                        self.assertEqual(plan[0]['key'], 'ix_event_live')
                        self.assertIn(plan[0]['type'], ('ref', 'range'))
                        plans.append({'kind': kind, 'http_status': status, 'plan': plan})
                    self.assertLess(len(events), 16, 'Fixture event evidence was truncated')
                    completed = [row for row in events if row['kind'] == 'job.completed']
                    self.assertEqual(len(completed), 1)
                    with telemetry.bind(conversation_id=job['conversation_id'], job_id=jid, turn_id=job['turn_id']):
                        public = self.evidence.call('history.decode', lambda: history.decode(completed[0])['payload'],
                            lambda value: {'result_category': value['status'],
                                'result_count': int(value['job_id'] == jid)})
                    self.assertEqual((public['job_id'], public['kind']), (jid, kind))
                    self.assertEqual(public['result'], db.decode(stored['result']))
                    self.assertEqual(stored['status'], 'completed')
                    self.assertEqual(public['result']['partial_result'], status == 412)
                    if status == 412:
                        self.assertEqual(public['result']['user_message'], result['user_message'])
                        self.assertEqual(public['result']['warnings'][0]['data'], {'http_status': 412})
                        self.assertEqual(public['result']['status'], 'search_incomplete')
                    else:
                        self.assertNotIn('user_message', public['result'])
                        self.assertEqual(public['result']['warnings'], [])
                        self.assertEqual(public['result']['status'], 'no_reliable_result')
                    self.assertNotIn('PRIVATE', json.dumps(public, ensure_ascii=False))
                    self.publication_observations.append({'job': job, 'stored': stored,
                        'public': public, 'completed': completed, 'status': status})
        target = os.environ.get('SEARCH_PUBLICATION_PLAN_OUTPUT')
        if target:
            path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(plans, ensure_ascii=False, indent=2, default=str) + '\n')
            path.chmod(0o600)


if __name__ == '__main__':
    unittest.main()
