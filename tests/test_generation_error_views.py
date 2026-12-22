"""Legacy rows, reconnect, live reads and the director's public answer."""
from copy import deepcopy
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from api import history, main, studio
from api.event_reads import EventPage
from shared import db, generation_public as view, media_errors
from shared.errors import PROVIDER


class ErrorViews(unittest.TestCase):
    def setUp(self):
        failure = PROVIDER['TASK_SERVICE_UNAVAILABLE'].public('original')
        failure['message'] += '（SERVICE_UNAVAILABLE）'
        detail = dict(original_code='SERVICE_UNAVAILABLE', reason='Private vendor detail')
        self.result = dict(phase='smoke', message=failure['message'], error=dict(failure, receipt=detail),
                           publication_error=dict(failure, private=detail),
                           provider_attempts=[dict(receipt=detail, task_id='private-id')],
                           video_results=[dict(shot_id='one', status='completed', local_path='video.mp4',
                                               attempts=[detail], task_id='private-id')],
                           design_results=[dict(design_id='two', error=detail)] * 101)
        self.body = dict(kind='run_generation', result=self.result, job_id='job', status='failed',
                         assets=[dict(id='asset')], untrusted_diagnostic=detail)
        self.row = dict(seq=4, kind='job.failed', turn_id='turn', payload=db.encode(self.body))

    def safe(self, value):
        for private in ('SERVICE_UNAVAILABLE', 'Private vendor detail', 'private-id', 'receipt',
                        'provider_attempts', 'untrusted_diagnostic'):
            self.assertNotIn(private, str(value))

    def test_event_projection_is_idempotent_and_does_not_change_agent_input(self):
        original = deepcopy(self.body)
        for kind in ('job.failed', 'job.completed', 'job.cancelled', 'turn.queued'):
            event = view.event(kind, dict(self.body, source='media'))
            self.assertEqual(view.event(kind, event), event)
            self.safe(event)
            self.assertEqual(event['assets'], self.body['assets'])
            self.assertEqual(event['result']['phase'], 'smoke')
            self.assertEqual(event['result']['video_results'],
                             [dict(shot_id='one', status='completed', local_path='video.mp4')])
            self.assertEqual(len(event['result']['design_results']), 100)
            self.assertEqual(event['result']['error']['reference'], 'original')
        self.assertEqual(self.body, original)
        self.assertIs(view.result('agent_edit', self.result), self.result)

    def test_old_progress_contains_only_fixed_reasons(self):
        counts = dict(video=dict(failed=1, pending=0, reasons=[self.result['message'], 'Private vendor detail']))
        event = view.event('job.progress', dict(generation_counts=counts, job_id='job', stage='generating'))
        self.safe(event)
        self.assertEqual(event['generation_counts']['video']['failed'], 1)
        self.assertIn('暂时不可用', event['generation_counts']['video']['reasons'][0])

    def test_direct_attachment_survives_public_filter_without_leaking_input_ids(self):
        value = dict(plan_update='unavailable',video_results=[
            dict(shot_id='ok',status='completed',asset_id='f'*32,object_ref='private'),
            dict(shot_id='other',status='failed',asset_id='d'*32),
            dict(shot_id='bad',status='completed',asset_id='private')])
        public = view.result('run_generation',value)
        self.assertEqual(public['plan_update'],'unavailable')
        self.assertEqual(public['video_results'][0]['asset_id'],'f'*32)
        self.assertNotIn('private',str(public))
        self.assertNotIn('asset_id',public['video_results'][1])
        self.assertNotIn('plan_update',view.result('run_generation',dict(plan_update='private')))

    def test_historical_top_level_vendor_error_is_not_a_public_failure(self):
        for code in ('PRIVATE_UPSTREAM', 'invalid_value', 402):
            value = dict(error=dict(code=code, message='Private vendor detail'), message='Private vendor detail')
            public = view.result('run_generation', value)
            self.safe(public)
            self.assertEqual(public['error']['code'], 'provider_unclassified_error')
            self.assertEqual(public['error']['side_effect_state'], 'unknown')

    def test_live_history_and_job_read_return_the_same_projection(self):
        for row in (self.row, dict(self.row, _payload=self.body)):
            archival = history.decode(row)['payload']
            self.safe(archival)
        with patch.object(db, 'tx') as tx, patch.object(main, 'conversation'), patch.object(
                studio, 'conversation'), patch('api.event_reads.page', return_value=EventPage([self.row], more=True)):
            live = main.event_page('cid', 'owner', 3)
            tx.return_value.__enter__.return_value.fetchone.return_value = dict(
                kind='run_generation', status='failed', result=db.encode(self.result))
            single = studio.job_status('cid', 'job', 'owner')
        self.assertTrue(live.more)
        self.safe(live)
        self.safe(single)
        self.assertEqual(archival['result'], single['result'])
        self.assertEqual(live[0]['payload']['result'], single['result'])

    def test_agent_cannot_echo_diagnostic_in_failure_update(self):
        with patch.object(sys, 'path', [str(Path('dsh-worker').resolve()), *sys.path]):
            render = runpy.run_path('dsh-worker/main.py')['public_assistant_text']
        context = SimpleNamespace(source='media', request=self.body)
        text = render('Private vendor detail. SERVICE_UNAVAILABLE', context)
        self.safe(text)
        self.assertIn('暂时不可用', text)
        self.assertIn('不自动重发', text)
        context.suppress_assistant = True
        self.assertIsNone(render('private', context))

    def diagnostic(self, reason):
        scope = media_errors.Scope('account', 'job', 'target', 'version', 'attempt', 'request', 'route')
        incident = media_errors.capture(scope, phase='submission', outcome='rejected', http_status=400,
            body=dict(error=dict(code=500044, message=reason), code='QUEUE_BUSY'))
        return media_errors.restore(db.decode(db.encode(incident.private_record())), scope)

    def test_malformed_diagnostic_cannot_prevent_receipt_encoding(self):
        incident = self.diagnostic('remote \ud800 failed')
        self.assertIn(b'remote ? failed', db.encode(incident.private_record()).encode())

    def test_private_record_can_locate_backend_without_exposing_request(self):
        incident = self.diagnostic('capacity hit https://private.invalid/secret prompt=private input')
        self.assertEqual([cause.code for cause in incident.causes], ['500044','QUEUE_BUSY'])
        self.assertIn('capacity hit',str(incident.private_record()))
        self.assertNotIn('private',str(incident.private_record()))
        self.assertNotIn('500044',str(incident.public()))
