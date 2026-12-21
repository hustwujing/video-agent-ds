"""Character work titles, signed-link exclusion and exact-version media signals."""
import unittest

from shared import catalog_ranking, material_views


class CharacterViews(unittest.TestCase):
    url = 'https://i1.hdslb.com/bfs/archive/cast/test-pose_2.jpg'

    def test_exact_work_evidence_without_substring_recall(self):
        doc = dict(entity_type='character', title='雨燕', aliases=['晴空雨燕', '银色飞鸟'],
                   trigger_scenarios=['用户点名《晴空》的角色，也可与《邻居》同框'])
        for query in ['晴空', '《晴空》', '晴空人物', '《晴空》角色']:
            self.assertEqual(catalog_ranking._character_work(query, doc), '晴空')
        for query in ['银色', '空雨', '邻居', '角色', '晴', '晴空岛']:
            self.assertFalse(catalog_ranking._character_work(query, doc))
        for variant in [dict(entity_type='blueprint'),dict(aliases=[]),dict(trigger_scenarios=[])]:
            self.assertFalse(catalog_ranking._character_work('晴空',dict(doc,**variant)))
        self.assertEqual(catalog_ranking._character_work('长夜',dict(doc,title='小岚（长夜）')), '长夜')

    def test_cloud_image_is_never_a_generic_url_passthrough(self):
        self.assertEqual(material_views.cloud_preview(self.url), self.url)
        for url in [None, {}, 'http:' + self.url[6:], self.url + '?token=x', self.url + '#x',
                    self.url.replace('.com/', '.com.evil/'), self.url.replace('i1.', 'evil@i1.'),
                    self.url.replace('/archive/', '/../'), self.url.replace('/cast/', '/%2e%2e/'),
                    self.url.replace('jpg','svg'), self.url.replace('cast','a'*2048),
                    self.url.replace('cast','a\\b'), self.url + '\n']:
            self.assertIsNone(material_views.cloud_preview(url))
        self.assertEqual(material_views.preview_url('abc', True, self.url), './api/library/items/abc/preview')

    def test_descriptor_does_not_infer_readiness_from_a_manifest_or_cover(self):
        descriptor = dict(metadata=dict(views=[dict(path='pose.png')]),
                          file_index=[dict(path='cover.png'),dict(path='manifest.json')])
        self.assertFalse(material_views.descriptor_flags(descriptor)['has_ready_media'])
        descriptor['file_index'].append(dict(path='pose.png'))
        self.assertTrue(material_views.descriptor_flags(descriptor)['has_local_media'])
        descriptor['metadata']['views'] = [dict(cloud_asset_id=self.url)]
        flags = material_views.descriptor_flags(descriptor)
        self.assertEqual(flags,dict(has_ready_media=True, has_local_media=False,
                                    has_cloud_media=True, views_count=1))
        self.assertNotIn(self.url, str(flags))
