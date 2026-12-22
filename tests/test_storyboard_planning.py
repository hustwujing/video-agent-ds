"""Offline creative and offer boundaries. Never contact a provider or issue a charge."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from shared import agent_policy, direct_channel, generation_settings as settings, video_analysis
from shared.errors import Failure, OperationError
from test_direct_offers import make_offers, multi_provider
from test_generation_settings import settings as frozen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
from core import gate_resolver, storyboard_director as protocol
import storyboard
import tools


class Planning(unittest.TestCase):
    def session(self, snapshot):
        prepared = dict(generation_settings=snapshot, images=[],
                        effective_settings=dict(model='hy4-flash', settings_hash='h'))
        host = storyboard.Runtime.__new__(storyboard.Runtime)
        host.tools = SimpleNamespace(cid='c', turn='t', lease='l')
        host.protocol = Mock(side_effect=StopIteration)
        args = dict(action='create', brief='短片方案', context=dict(aspect_ratio='9:16', shot_count=6))
        tools.validate('director_storyboard_a2a', args)
        with patch.object(storyboard.storyboards, 'prepare', return_value=prepared), \
                patch.object(storyboard.transport, 'settings'), \
                patch.object(storyboard.storyboards, 'reserve') as reserve, self.assertRaises(StopIteration):
            host.call(args)
        reserve.assert_not_called()
        step, data = host.protocol.call_args.args
        self.assertEqual(step, 'prepare')
        session = data['session']
        messages = protocol.prepare_messages(session, args, 'protocol')
        self.assertNotIn(snapshot['settings_hash'], json.dumps(messages))
        self.assertEqual(session['context_bundle']['generation_settings'], snapshot)
        session.update(task_id='a'*32, revision=1)
        return session

    def complete(self, session, seconds):
        reply = dict(a2a_state='completed', artifact=dict(script_shots=[
            dict(shot_id=f's{i}', duration_sec=seconds, visual_action='转身') for i in range(6)]))
        result = protocol.apply_reply(session, [], json.dumps(reply))
        view = protocol._build_a2a_response(result)
        self.assertEqual([shot['duration_sec'] for shot in view['shots_summary']], [seconds]*6)
        return view['video_plan']

    def test_unavailable_original_model_keeps_creative_plan_only(self):
        video = frozen()['video']
        with patch.object(direct_channel, '_current', make_offers('ark-video')):
            session = self.session(video)
            view = self.complete(session, 3)
            self.assertEqual(view['model'], 'paiwo-v7')
            self.assertFalse(view['samples'])
            self.assertIn('未开放', view['guidance'])
            for call in (settings.video_options, settings.video_capabilities):
                with self.assertRaises(OperationError):
                    call(video)

    def test_sale_freezes_complete_combinations_and_replay_does_not_resolve_new_route(self):
        video = frozen(video='sed2')['video']
        offers = make_offers('ark-video', cases=['A2-IA'])
        with patch.object(direct_channel, '_current', offers):
            session = self.session(video)
        with patch.object(direct_channel, 'current', side_effect=AssertionError('live resolution')):
            row, = self.complete(session, 4)['samples']
            self.assertEqual(row, dict(mode='image_to_video', duration_sec=4, resolution='480p',
                aspect_ratio='16:9', enable_audio=True, reference_images=1, reference_audios=1, reference_videos=0))
            self.assertEqual(session['context_bundle']['aspect_ratio'], '9:16')
            with self.assertRaisesRegex(ValueError, '时长'):
                self.complete(session, 5)
            altered = deepcopy(session)
            altered['context_bundle']['generation_capabilities']['settings_hash'] = 'b'*64
            with self.assertRaisesRegex(ValueError, '原视频设置'):
                self.complete(altered, 4)

    def test_retired_provider_may_not_switch_to_another_offer(self):
        with patch.dict(os.environ, XIAOBAI_VIDEO_MODEL='sed2', XIAOBAI_VIDEO_ALLOWED_MODELS='sed2'):
            video = agent_policy.effective('video', None, dict(model='sed2', provider='test-secondary'))
        self.assertEqual(video['provider'], 'test-secondary')
        with patch.object(direct_channel, '_current', multi_provider(alternate=False)):
            self.assertFalse(self.complete(self.session(video), 5)['samples'])
            with self.assertRaises(OperationError):
                settings.video_options(video)

    def test_analysis_recommendations_do_not_authorize(self):
        video = frozen()['video']
        args = dict(task_id='a'*32, revision=1, calls=1, action='create', task=None, settings={})
        with patch.object(direct_channel, '_current', make_offers('pixverse-v7', allowed=False)), \
                patch.object(video_analysis.agent_settings, 'resolve', return_value=video):
            bound = video_analysis.bind(Mock(), dict(id='c', owner_id='u'), 'j', args, {}, source={})
            self.assertEqual(bound['video_recommendation'], dict(model='paiwo-v7', min_sec=3, max_sec=60))
            with self.assertRaises(OperationError):
                settings.video_options(video)

    def test_reject_invalid_snapshot_or_non_availability_error(self):
        video = frozen()['video']
        with self.assertRaises(ValueError):
            settings.video_plan_constraints(dict(video, model='sed2'))
        with patch.object(direct_channel, '_current') as offers:
            offers.resolve.side_effect = OperationError(Failure('unexpected', '错误', 'authorization', '停止'))
            with self.assertRaises(OperationError):
                settings.video_plan_constraints(video)
        with self.assertRaises(ValueError):
            storyboard.validate(dict(action='create', brief='a', context=dict(generation_capabilities={})))
        with self.assertRaisesRegex(ValueError, '顶层'):
            tools.validate('director_storyboard_a2a', dict(action='create', duration_sec=3, brief='a'))

    def test_exact_catalog_detail_supplies_only_pinned_variants(self):
        dispatcher = tools.Tools.__new__(tools.Tools)
        dispatcher.cid, dispatcher.turn, dispatcher.lease, dispatcher.source = 'c', 't', 'l', 'user'
        original = dict(id='char_owned', pack_id='char_owned', style_variants=[dict(variant_id='blue')])
        latest = dict(original, style_variants=[dict(variant_id='red')])
        with patch.object(tools.db, 'tx'), patch.object(tools.turns, 'assert_running'), \
                patch.object(tools.db, 'fence', return_value={'active_run':None}), patch.object(tools.db, 'event'), \
                patch('shared.catalog_service.get_located', return_value=(latest, 11, 2)), \
                patch('shared.materials.pin_current', return_value={'bound_version':1}), \
                patch('shared.catalog_service.get_version', return_value=original) as pinned, \
                patch('shared.library_paths.current'), patch('shared.library_paths.attach_task_refs'):
            result = dispatcher._call('catalog_get', dict(type='character', id='char_owned'))
        pinned.assert_called_once_with('character', 'char_owned', 11, 1)
        self.assertNotIn('ref_token', original)
        self.assertEqual(result['ref_token'], 'char:char_owned#default')
        variant, = result['style_variants']
        self.assertEqual(variant['ref_token'], 'char:char_owned#blue')
        pack = dict(canonical_name='角色', preview_local='original.png',
                    style_variants=[dict(variant_id='blue', views=[dict(local_path='blue.png')])])
        with patch.object(gate_resolver, 'load_character_pack', return_value=pack):
            for token, image in [(result['ref_token'], 'original.png'), (variant['ref_token'], 'blue.png')]:
                self.assertEqual(gate_resolver._resolve_asset(token, {}, 'c', None)['image'], image)
            with self.assertRaises(ValueError):
                gate_resolver._resolve_asset('char:char_owned#red', {}, 'c', None)
        with self.assertRaises(ValueError):
            tools._character_options(original, 'other')
        with self.assertRaises(ValueError):
            tools._character_options(dict(original, style_variants=[{'variant_id':'../x'}]), 'char_owned')
