"""Offline fixed-duration and evidence contracts. No accounts, sockets, or remote calls."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from generation_domain_capture import DomainCapture
from generation_domain_direct import preflight, unsupported_goal, verify_quote
from generation_duration import AUDIO_DIRECTION, DURATIONS, ledger
from shared import direct_channel
from shared.direct_media import MediaIntent
from test_direct_offers import make_offers
from test_direct_snapshot import plan
from test_direct_story import state
from v6_video_acceptance import SELECTORS, VideoAudit, direct_wire_evidence


class DurationContracts(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('No network')))
        self.enterContext(patch('shared.db.connect', side_effect=AssertionError('No database')))
        root = Path(__file__).resolve().parents[1]
        (root / '.data/tmp').mkdir(parents=True, exist_ok=True)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root/'.data/tmp')))
        self.enterContext(patch.object(sys, 'path', [str(root/'experiments/video-agent'), *sys.path]))

    def test_exact_model_audio_direction_and_quote_only(self):
        for name, goal in DURATIONS.items():
            with self.subTest(name=name):
                original = plan(goal.route)
                intent = MediaIntent('text_to_video', '蓝色陶瓷花瓶。' + ''.join(goal.cues),
                                     '480p', '16:9', duration_sec=goal.seconds, enable_audio=goal.audio)
                original = replace(original, route=replace(original.route, provider=goal.provider), intent=intent)
                goal.verify(original)
                for values in [dict(duration_sec=4), dict(enable_audio=not goal.audio), dict(mode='image_to_video'),
                               dict(aspect_ratio='9:16')] + ([dict(prompt='无声音要求')] if goal.audio else []):
                    with self.assertRaises(ValueError):
                        goal.verify(replace(original, intent=replace(intent, **values)))
                spec = dict(duration_sec=goal.seconds, enable_audio=goal.audio)
                base = dict(provider=goal.provider, model=goal.model, price_version='version', domain='video')
                expected = dict(base, **spec, targets=['s'], quoted_units=40000)
                item = dict(id='s', credits='4.0000', mode=intent.mode, aspect_ratio='16:9', resolution='480p', **spec)
                quote = dict(base, direct=True, phase='smoke', estimated_credits='4.0000', items=[item])
                verify_quote(quote, [expected], 'video', 'smoke', ['s'])
                for change in [dict(duration_sec=4), dict(enable_audio=not goal.audio),
                               dict(reference_asset_id='foreign'), dict(credits='5.0000')]:
                    with self.assertRaises(RuntimeError):
                        verify_quote(dict(quote, items=[dict(item, **change)]), [expected], 'video', 'smoke', ['s'])

    def test_missing_deployed_combination_stops_before_fixture(self):
        with patch.object(direct_channel, '_current', make_offers('ark-video', cases=['A2-T1'])):
            for name, goal in DURATIONS.items():
                blocked = unsupported_goal(name)
                self.assertEqual((blocked['code'], blocked['duration_sec'], blocked['route']),
                                 ('unavailable_video_profile', goal.seconds, goal.route))

    def test_actual_compiler_preserves_unique_script_and_assembly_durations(self):
        from core import orchestrator
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', self.folder / 'runs'))
        for name, goal in DURATIONS.items():
            initial = 5 if name == 'retimed_video' else goal.seconds
            shot = dict(duration_sec=initial, prompt='蓝色花瓶。', enable_audio=goal.audio,
                        dialogue='', dialogue_mode='none')
            if goal.audio:
                shot['voice_direction'] = AUDIO_DIRECTION
            if name == 'native_bgm':
                shot.update(native_bgm=True, native_subtitles=False)
            elif name == 'native_subtitles':
                self.assertIn('音频只保留旁白', goal.cues[0])
                self.assertIn('无 BGM、无配乐', goal.cues[1])
                self.assertIn('画面下方显示与对白一致的字幕', goal.cues[0])
                shot.update(native_bgm=False, native_subtitles=True, dialogue='雨停了，天亮了。',
                            dialogue_mode='voiceover', voice_direction=goal.cues[0])
            source = orchestrator.init_run_plan(blueprint_id='free_create', run_id=name,
                generation_settings=state(video=goal.model)['generation_settings'], resolution='480p',
                aspect_ratio='16:9', max_shots=1, script_shots=[shot], enable_audio=goal.audio)
            self.assertEqual(source['video_shots'][0]['duration_sec'], initial)
            if name == 'retimed_video':
                orchestrator.patch_run_stage(name, 'shot_refs', dict(shot_id='shot_01', duration_sec=8))
            result = orchestrator.load_run_state(name)
            target, = result['video_shots']
            self.assertEqual(target['duration_sec'], goal.seconds)
            self.assertEqual(target['adapter_routes']['primary']['params']['duration'], goal.seconds)
            self.assertEqual(result['script_doc']['video_specs']['duration_sec'], goal.seconds)
            self.assertEqual(result['post_assembly']['video_sequence'][0]['target_duration_ms'], goal.seconds*1000)
            if name == 'duration_audio':
                self.assertEqual(target['voice_direction'], AUDIO_DIRECTION)
                params = target['adapter_routes']['primary']['params']
                self.assertEqual((target['generation_mode'], params['generate_type'], params['mode'], params['sound']),
                                 ('文生视频', 't2v', 'standard', True))
                from shared import direct_story
                prompt = direct_story._prompt(target, None, self.folder)
                self.assertEqual(prompt.count(AUDIO_DIRECTION), 1)
                self.assertEqual(prompt, direct_story._prompt(dict(target, prompt=prompt), None, self.folder))
                for change in (dict(native_bgm=True), dict(native_subtitles=True),
                               dict(dialogue_mode='spoken'), dict(voice_direction='未提交的声音描述')):
                    with self.assertRaises(ValueError):
                        direct_story._video(result, dict(target, **change), prompt)
                for change in ('https://example.invalid', ' ', 7):
                    with self.assertRaises(ValueError):
                        direct_story._prompt(dict(target, voice_direction=change), None, self.folder)
            offers = make_offers(goal.route)
            samples = offers.resolve('video', goal.model, goal.provider).samples
            listed = any(row['duration_sec'] == goal.seconds and row['mode'] == 'text_to_video'
                         and row['enable_audio'] is goal.audio and row['aspect_ratio'] == '16:9'
                         and row['resolution'] == '480p' for row in samples)
            with patch.object(direct_channel, '_current', offers):
                if listed:
                    self.assertIsNone(unsupported_goal(name))
                    profile, = preflight(name, result, {}, self.folder, dict(uid='a'*32, cid='b'*32))
                    self.assertEqual(profile['duration_sec'], goal.seconds)
                    self.assertTrue(profile['quote_digest'])
                else:
                    self.assertEqual(unsupported_goal(name)['code'], 'unavailable_video_profile')

    def test_ledger_one_owned_order_and_no_late_refund(self):
        attempt = dict(approval_id='a', job_id='j', reserved_credits=4, selected=['s'],
                       quote=dict(estimated_credits='4.0000'))
        budget = dict(max_credits=6, reserved_credits=4, remaining_credits=2)
        expected = dict(quote_digest='a'*64, quoted_units=40000)
        order = dict(approval_id='a', job_id='j', quote_digest='a'*64, total_units=40000)
        rows = [dict(account_version=i, kind=kind, units=amount, available_after=amount if i == 1 else 20000,
                     frozen_after=40000 if i == 2 else 0, order_key='direct.a' if i > 1 else None,
                     target='s' if i == 3 else None)
                for i, (kind, amount) in enumerate([('grant',60000), ('freeze',40000), ('settle',40000)], 1)]

        def run(sale, transactions):
            cur = Mock()
            cur.fetchone.side_effect = [sale, dict(snapshot='{"version":1}')]
            cur.fetchall.return_value = transactions
            return ledger(cur, 'uid', attempt, budget, expected)

        self.assertEqual(run(order, rows), {'version': 1})
        for wrong in [dict(order, job_id='other'), dict(order, total_units=41000), dict(order, quote_digest='b'*64)]:
            with self.assertRaises(ValueError):
                run(wrong, rows)
        for corrupt in [rows[1:], rows + [dict(rows[-1], kind='refund')],
                        rows[:2] + [dict(rows[-1], frozen_after=1)], rows[:2] + [dict(rows[-1], target='other')]]:
            with self.assertRaises(ValueError):
                run(order, corrupt)

    def test_body_and_task_hashes_bind_async_worker_before_delivery(self):
        ids = dict(conversation_id='owned', turn_id='turn')
        common = dict(ids, job_id='job', _line_sha256='f'*64)
        receipt = dict(common, request_key='request', attempt='1', route='happywan', upstream_id_sha256='a'*64)
        expected = dict(receipt, duration=45, direct=True, body_sha256='b'*64, body_bytes=411)
        submit = dict(expected, event='media.direct.observed', operation='submit', state='accepted')
        query = dict(receipt, event='media.direct.observed', operation='query', state='accepted')
        final = dict(query, state='completed')
        commit = dict(common, event='media.direct.finishing', status='completed', committed=True, asset_count=1)
        rows = [submit, query, final, commit]
        from scripts.service_runner import SECRET
        from shared.telemetry import scrub
        # Exercise both the structured logger and raw stdout forwarder.
        def logged(row):
            data = scrub(dict(row, debug='sk_' + 'x'*12))
            result = json.loads(SECRET.sub('[REDACTED]', json.dumps(data)))
            self.assertEqual(result.pop('debug'), '[REDACTED]')
            return result
        self.assertTrue(direct_wire_evidence(list(map(logged, rows)), expected)['complete'])
        self.assertTrue(direct_wire_evidence(rows, expected)['complete'])
        self.assertFalse(direct_wire_evidence([submit, commit], expected)['complete'])
        for missing in (submit, query, final):
            partial = [dict(row, upstream_id_sha256=None) if row is missing else row for row in rows]
            self.assertFalse(direct_wire_evidence(partial, expected)['complete'])
        for i, altered in [(0, dict(body_sha256='0'*64)), (0, dict(body_bytes=400)),
                           (1, dict(upstream_id_sha256='c'*64)), (1, dict(operation='submit')),
                           (2, dict(request_key='other')), (3, dict(committed=False))]:
            with self.assertRaises(ValueError):
                direct_wire_evidence(rows[:i] + [dict(rows[i], **altered)] + rows[i+1:], expected)
        # Exercise the real nested evidence gate with synthetic service lines.
        log = self.folder / 'worker.log'
        log.touch()
        pool = Mock(before={})
        pool.finish.return_value = dict(complete=True)
        audit = VideoAudit([log], self.folder/'capture', SELECTORS['duration45'], pool=pool)
        with redirect_stdout(StringIO()):
            for op in ('Canary.generate', 'close_owned_video_fixture'):
                audit.call(ids, op, lambda: True, lambda _: dict(result_category='done', result_count=1))
            with log.open('a') as stream:
                for row in rows:
                    stream.write(json.dumps({k:v for k,v in row.items() if k != '_line_sha256'}) + '\n')
            gate = audit.finish(ids, [expected], business=True, retained=False)
        self.assertEqual(gate['status'], 'passed', gate['reasons'])

    def test_duration_business_success_without_submission_log_cannot_certify(self):
        ids = dict(conversation_id='cid', turn_id='tid', job_id='job')
        hashes = dict(upstream_id_sha256='0'*64, body_sha256='a'*64, body_bytes=101)
        event = dict(ids, event='media.direct.observed', request_key='key', attempt='15', route='ark-video')
        submit = dict(event, operation='submit', state='accepted', **hashes)
        query = dict(event, operation='query', state='completed', upstream_id_sha256=hashes['upstream_id_sha256'])
        commit = dict(ids, event='media.direct.finishing', status='completed', committed=True, asset_count=1)
        job = dict(job_id='job', approval_id='approval', state='completed', artifacts=['decoded'],
                   selected=['shot_01'], domain='video', budget_verified_completed=True,
                   wire_expected=dict(event, duration=8, direct=True, **hashes),
                   provider_receipts=[dict(media_kind='video', item_id='shot_01', state='completed',
                                          task_id='original', request_key='key')])
        for omit in (False, True):
            with self.subTest(omit=omit), patch('generation_domain_capture.MediaPoolProof') as pool:
                pool.return_value.before = {}
                pool.return_value.finish.return_value = {'complete': True}
                log = self.folder / ('media-' + str(omit) + '.log')
                log.touch()
                data = dict(case='generation_domain_retimed_video', jobs=[job], passed=False,
                            business_passed=True, cleanup_complete=True)
                flow = Mock(report=data, output=log.with_suffix('.json'), case=dict(cid='cid', tid='tid'))

                def generate(*args, **kwargs):
                    with log.open('a') as stream:
                        for row in ([query, commit] if omit else [submit, query, commit]):
                            stream.write(json.dumps(row) + '\n')

                flow.generate = generate
                out = StringIO()
                with redirect_stdout(out):
                    audit = DomainCapture(flow, [log])
                    audit.generate('video', 'smoke')
                    audit.close_capture(True)
                flow.save.assert_called_once_with()
                self.assertIs(data['passed'], not omit)
                self.assertIs(json.loads(out.getvalue().splitlines()[-1])['passed'], not omit)
