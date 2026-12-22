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
                self.assertEqual((caps['min_sec'],caps['max_sec']), (duration,duration))
                text = dict(duration_sec=[duration], aspect_ratio=['16:9'], resolution=['480p'], enable_audio=[False])
                self.assertEqual(generation_settings.video_options(snapshot, ['文生视频']), text)
                voice = name != 'pixverse-v7'
                self.assertEqual(generation_settings.video_options(snapshot),
                                 dict(text, enable_audio=[False, True] if voice else [False]))
                for mode, supported in [('i2v', 'ark-video'), ('ref2v', 'happywan')]:
                    actual = generation_settings.video_options(snapshot, [mode])
                    if name == supported:
                        self.assertEqual(set(actual['enable_audio']), {True, False})
                        self.assertEqual(generation_settings.video_options(snapshot, ['t2v', mode]), text)
                    else:
                        self.assertFalse(any(actual.values()))

    def test_restore_without_grant_has_no_sales(self):
        route, offer = offer_pair(allowed=False)
        self.configure(route, offer)
        with self.assertRaises(OperationError):
            generation_settings.video_capabilities(state()['generation_settings']['video'])
