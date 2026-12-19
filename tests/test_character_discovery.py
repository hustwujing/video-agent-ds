"""Run the real search, bounded preview, image cache and reference card producer offline."""
from collections import Counter
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_v4_image_search import params, png, response, search, web
from scripts.real_machine_hooks import DirectToolEvidence
from shared.research_selection import discover_groups


class CharacterDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='character-')))
        self.enterContext(patch.multiple(web, RESEARCH_DIR=self.root, RESEARCH_CACHE_DIR=self.root,
                                       RESEARCH_IMAGES_INDEX=self.root/'index.json'))
        self.enterContext(patch.dict(os.environ, XIAOBAI_MEDIA_JOB_ID='', VIDEO_AGENT_IMAGE_VLM_FILTER='auto'))
        self.enterContext(patch.object(web.socket, 'getaddrinfo', return_value=[(0, 0, 0, '', ('8.8.8.8', 443))]))
        self.enterContext(patch('shared.vision.responses', side_effect=AssertionError('unexpected gateway')))
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':self.root.name}))
        self.downloads = []
        self.host = 'https://storage.moegirl.org.cn/'
        self.main = self.host + 'Claude_main.png'
        self.other = self.host + 'GPT_gallery.png'
        self.files = {self.main: png(73), self.other: png(55)}
        self.api = []

    def fetch(self, url, headers, timeout, max_bytes):
        self.assertGreater(timeout, 0)
        self.assertLessEqual(max_bytes, 8 * 1024 * 1024)
        if url in self.files:
            self.downloads.append(url)
            return 200, {}, self.files[url], url
        if 'zh.moegirl.org.cn/api.php?' in url:
            q = params(url)
            self.api.append(q.get('prop'))
            if q.get('prop') == 'pageimages':
                data = {'query':{'pages':{'1':{'pageid':1, 'title':'Claude娘',
                    'original':{'source':self.main, 'width':480, 'height':640}}}}}
            else:
                data = {'query':{'pages':{'2':{'title':'File:GPT娘.png',
                    'imageinfo':[{'url':self.other, 'width':480, 'height':640}]}}}}
            return 200, {}, json.dumps(data).encode(), url
        if url.endswith('/finger/spi'):
            data = {'code':0, 'data':{'b_3':'fixture'}}
        elif url.endswith('/nav'):
            data = {'code':0, 'data':{'wbi_img':{'img_url':'https://i.test/'+'a'*32+'.png',
                                                'sub_url':'https://i.test/'+'b'*32+'.png'}}}
        elif 'wbi/search/type' in url:
            data = {'code':0,'data':{'result':[]}}
        elif 'bing.com/images/async' in url:
            return 200, {}, b'<html></html>', url
        elif 'image.so.com/j' in url:
            data = {'list':[]}
        elif '/api.php?' in url:
            data = {'query':{'pages':{}}}
        else:
            raise AssertionError('Unexpected fixture endpoint ' + url.split('?')[0])
        return 200, {'content-type':'application/json'}, json.dumps(data).encode(), url

    def verify(self, tool, operation, expected, downloads):
        result = self.trace.call(tool, operation, lambda r:dict(
            result_category=r['status'], result_count=len(r['preview_images'])))
        images = result['preview_images']
        def route():
            self.assertEqual([item['name'] for item in self.trace.calls], [tool])
            self.assertEqual([im['image_url'] for im in images], expected)
            return dict(matched_count=1, expected_count=1)

        def effects():
            self.assertEqual(Counter(self.downloads), Counter(downloads))
            return dict(result_count=len(self.downloads), expected_count=len(downloads))

        def identity():
            index = web.RESEARCH_IMAGES_INDEX
            saved = json.loads(index.read_text()) if index.exists() else {}
            self.assertEqual(len(saved), len(downloads))
            self.assertEqual({rec['image_url'] for rec in saved.values()}, set(downloads))
            for item in images:
                resolved = web.resolve_research_image(item['ref_token'])
                self.assertEqual(resolved['image_url'], item['image_url'])
                self.assertEqual(Path(resolved['local_path']).read_bytes(), self.files[item['image_url']])
            return dict(matched_count=len(saved), expected_count=len(downloads))

        self.trace.assertion('dedicated_tools_first', route)
        self.trace.assertion('no_duplicate_side_effects', effects)
        self.trace.assertion('original_identity_preserved', identity)
        return result

    def test_competing_names_are_filtered_before_registration_and_card(self):
        def invoke(payload):
            return response(canonical_title='Claude娘', aliases=['克劳德娘'], summary='暖橙长发的社区拟人形象',
                            appearance_anchors=['暖橙长发','学院风'], image_url_hints=[self.other, self.main])
        result = self.verify('reference.discover', lambda:web.discover_reference(
            query='GPT娘 Claude娘 拟人 萌娘百科', scope='moegirl', responses_invoker=invoke,
            http_fetcher=self.fetch), [self.main], [self.main])
        self.assertIn('pageimages', self.api)
        self.assertIn('imageinfo', self.api)
        self.assertEqual(result['status'], 'character_needs_confirmation')
        self.assertFalse(result.get('video_candidates'))
        image = result['preview_images'][0]
        self.assertEqual(web.resolve_research_image(image['ref_token'])['character_name'], 'Claude娘')
        self.assertEqual(discover_groups('reference_discover', {}, result), [('image', [image['ref_token']])])

    def test_automatic_filter_and_single_backfill_stop_after_two_rejections(self):
        urls = ['https://images.example.org/Claude%d.png' % i for i in range(2)]
        self.files.update({url:png(25+i) for i,url in enumerate(urls)})
        candidates = [dict(title='Claude娘 立绘', image_url=url, engine='bilibili_opus',
                           source_url='https://www.bilibili.com/opus/123') for url in urls]
        calls = []
        def reject(query, items):
            calls.append([item['image_url'] for item in items])
            return []
        def guided(payload):
            calls.append('guided')
            return response(image_url_hints=[self.main])
        result = self.verify('image.search', lambda:search.search_images('Claude娘', limit=2,
            prefetched_candidates=candidates, http_fetcher=self.fetch, responses_invoker=guided,
            vlm_filter_fn=reject), [], [*urls, self.main])
        self.assertEqual(calls, [urls, 'guided', [self.main]])
        self.assertEqual(result['status'], 'no_image_found')
        self.assertFalse(result['has_more'])
        self.assertIsNone(result['next_page'])

    def test_untrusted_gallery_uses_one_sheet_and_preserves_reference_identity(self):
        candidates = [dict(title='Claude娘', image_url=url, engine='moegirl', source_kind=kind)
                      for url,kind in ((self.main,'moegirl_main'),(self.other,'moegirl_gallery'))]
        with patch('shared.vision.complete', return_value='{"keep":[1]}') as gateway:
            result = self.verify('image.search', lambda:search.search_images('Claude娘', limit=2,
                prefetched_candidates=candidates, http_fetcher=self.fetch, vlm_filter_fn=search._vlm_order,
                enable_site_guided=False), [self.main], [self.main, self.other])
        gateway.assert_called_once()
        self.assertTrue(result['vlm_filtered'])
        self.assertTrue(Path(result['preview_sheet_path']).is_file())
        self.assertEqual(discover_groups('image_search', {}, result),
                         [('image',[result['images'][0]['ref_token']])])


if __name__ == '__main__':
    unittest.main()
