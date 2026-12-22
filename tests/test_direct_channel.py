"""Boot, retirement and exact video specification barriers."""
import unittest
from unittest.mock import patch

from shared import direct_channel, direct_runtime, generation_settings, media
from shared.errors import OperationError
from test_direct_offers import offer_pair
from test_direct_story import state


class Channel(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(direct_channel, '_current', None))

    def configure(self, route, offer=None):
        rows = {'direct-catalog.json':[route], 'direct-offers.json':[offer] if offer else None}
        with patch.object(direct_runtime, '_read', side_effect=rows.__getitem__):
            catalog = direct_runtime.load_catalog()
            offers = direct_channel.configure(catalog)
        return catalog.with_access(offers.access)

    def test_probe_and_retirement(self):
        route, offer = offer_pair(active=False)
        self.configure(dict(route, price_version='unpriced'))
        self.assertFalse(direct_channel.current().access)
        with self.assertRaises(OperationError):
            direct_channel.current().resolve('video','sed2')
        self.configure(route, offer)
        self.assertFalse(direct_channel.current().access)
        with self.assertRaises(OperationError):
            direct_channel.current().resolve('video','sed2')
        with self.assertRaisesRegex(ValueError, '直连报价'):
            media.submit('cid','lease','turn','run_generation','run',{})
        self.configure(route)
        self.assertIsNotNone(direct_channel.current())

    def test_no_catalog_or_uninitialized_process_cannot_dispatch(self):
        with self.assertRaisesRegex(ValueError, '直连报价'):
            media.submit('cid','lease','turn','run_generation','run',{})
        with patch.object(direct_runtime, '_read', return_value=None):
            direct_channel.configure(None)
        with self.assertRaises(OperationError):
            direct_channel.current().resolve('image', 'any')
        from shared import media_catalog
        self.assertEqual(media_catalog.available('image', ['any']), {})

    def test_active_video_limits(self):
        for name, model, duration in [('ark-video','sed2',4), ('happywan','happywan',2), ('pixverse-v7','paiwo-v7',3)]:
            with self.subTest(name=name):
                self.configure(*offer_pair(name))
                snapshot = state(video=model)['generation_settings']['video']
                caps = generation_settings.video_capabilities(snapshot)
                lengths = {'ark-video':[4,5,8], 'happywan':[2,22,45], 'pixverse-v7':[3]}[name]
                self.assertEqual((caps['min_sec'],caps['max_sec']), (duration,lengths[-1]))
                text = dict(duration_sec=lengths, aspect_ratio=['16:9'], resolution=['480p'],
                            enable_audio=[False, True] if name in ('happywan', 'ark-video') else [False])
                self.assertEqual(generation_settings.video_options(snapshot, ['文生视频']), text)
                if name == 'ark-video':
                    scope = dict(generation_settings=snapshot, shot_ids=['a'], domain='video', phase='smoke')
                    with self.assertRaisesRegex(ValueError, '组合'):
                        generation_settings.video_settings_patch(scope, dict(duration_sec=8, enable_audio=True), ['t2v'])
                voice = name != 'pixverse-v7'
                self.assertEqual(generation_settings.video_options(snapshot),
                                 dict(text, duration_sec=sorted(lengths + ([5] if name=='happywan' else [])),
                                      aspect_ratio=['16:9','9:16'] if name=='happywan' else ['16:9'],
                                      resolution=['480p','720p'] if name=='happywan' else ['480p'],
                                      enable_audio=[False, True] if voice else [False]))
                if name == 'happywan':
                    self.assertEqual(generation_settings.video_options(snapshot, ['template_to_video']),
                                     dict(duration_sec=[5], aspect_ratio=['9:16'], resolution=['720p'], enable_audio=[False]))
                    self.assertEqual(generation_settings.video_options(snapshot, ['dual_reference_to_video']),
                                     dict(text, duration_sec=[2,5], enable_audio=[False]))
                for mode, supported in [('i2v', 'ark-video'), ('ref2v', 'happywan')]:
                    actual = generation_settings.video_options(snapshot, [mode])
                    if name == supported:
                        self.assertEqual(set(actual['enable_audio']), {True, False})
                        self.assertEqual(generation_settings.video_options(snapshot, ['t2v', mode]), dict(text, duration_sec=[duration], enable_audio=[False]))
                    else:
                        self.assertFalse(any(actual.values()))

    def test_restore_without_grant_has_no_sales(self):
        route, offer = offer_pair(allowed=False)
        self.configure(route, offer)
        with self.assertRaises(OperationError):
            generation_settings.video_capabilities(state()['generation_settings']['video'])

    def test_retained_role_requires_continuation_even_when_no_sales(self):
        for role, prefix in [('video', 'GENERATION'), ('image', 'IMAGE_GENERATION')]:
            name = f'XIAOBAI_CLUSTER_{prefix}_POLL_SLOTS'
            with self.subTest(role=role), patch.dict('os.environ', {name: '1'}, clear=True):
                other = 'ark-video' if role == 'image' else 'ark-image'
                self.assertTrue(self.configure(*offer_pair(other)).active_refs)
                for active in (True, False):
                    with self.assertRaisesRegex(ValueError, name):
                        self.configure(*offer_pair('ark-' + role, active=active))

    def test_paused_domain_hidden_from_settings_and_quote_but_original_recovers(self):
        from shared import media_catalog
        from shared.media_routes import AcceptedRequest

        for role, prefix in [('video', 'GENERATION'), ('image', 'IMAGE_GENERATION')]:
            for key, value in [(f'CLUSTER_{prefix}_ADMISSION_SLOTS', '1'),
                               (f'CLUSTER_{prefix}_CONCURRENCY', '0'),
                               (f'PROVIDER_{role.upper()}_INFLIGHT_LIMIT', '0'),
                               (f'PROVIDER_{role.upper()}_REQUESTS_PER_MINUTE', '0'),
                               ('MEDIA_RECOVERY_ONLY', '1')]:
                with self.subTest(role=role, key=key), patch.dict('os.environ', {'XIAOBAI_' + key: value}, clear=True):
                    catalog = self.configure(*offer_pair('ark-' + role))
                    route, = catalog.routes.values()
                    offers = direct_channel.current()
                    self.assertTrue(offers.installed)
                    self.assertFalse(offers.access)
                    self.assertFalse(offers.providers(role, route.model))
                    self.assertEqual(media_catalog.available(role, [route.model]), {})
                    with self.assertRaises(OperationError):
                        offers.resolve(role, route.model, route.provider)
                    token = {'result_ref':'result'} if role == 'image' else {'provider_task_id':'original'}
                    accepted = AcceptedRequest(route, 'request', **token)
                    self.assertIs(offers.registry.recover(accepted), accepted)
                    if key != 'MEDIA_RECOVERY_ONLY':
                        other = 'ark-video' if role == 'image' else 'ark-image'
                        self.configure(*offer_pair(other))
                        self.assertEqual(len(direct_channel.current().access), 1)

    def test_installed_channel_requires_recovery_resources(self):
        with patch.dict('os.environ', {'XIAOBAI_CLUSTER_EXTERNAL_RECONCILE_SLOTS':'1'}, clear=True):
            with self.assertRaisesRegex(ValueError, 'EXTERNAL_RECONCILE'):
                self.configure(*offer_pair(active=False))
        with patch.dict('os.environ', {'XIAOBAI_MEDIA_WORKER_COUNT':'0'}, clear=True):
            with self.assertRaises(ValueError):
                self.configure(*offer_pair(active=False))
