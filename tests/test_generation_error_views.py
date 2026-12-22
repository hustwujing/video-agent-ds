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
from shared import db, generation_public as view, provider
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

    def test_malformed_diagnostic_cannot_prevent_receipt_encoding(self):
        record = provider.private_failure(dict(error=dict(message='remote \ud800 failed')),
                                          'UPSTREAM_ERROR')
        self.assertIn(b'remote ? failed', db.encode(record).encode())

    def test_cli_private_record_can_locate_backend_without_exposing_request(self):
        reply = dict(error=dict(details=dict(provider_error_code=500044, provider_error_type='QUEUE_BUSY'),
                                message='capacity hit https://private.invalid/secret prompt=private input'))
        record = provider.private_failure(reply, 'UPSTREAM_ERROR')
        self.assertEqual(record['provider_code'], '500044')
        self.assertEqual(record['provider_type'], 'QUEUE_BUSY')
        self.assertEqual(record['original_code'], 'UPSTREAM_ERROR')
        self.assertIn('capacity hit', record['reason'])
        self.assertNotIn('private', str(record))
