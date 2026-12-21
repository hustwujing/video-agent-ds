import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import media_crawler as crawler
from shared import bili_search as search
from shared.discovery_diagnostics import ReferenceSourceError


class PreSearch(unittest.TestCase):
    def setUp(self):
        cfg = dict(ENV='pre', SOURCE='source', SERVICE=search.SERVICE, SECRET='fixture', APPKEY='demo')
        env = {search.PREFIX + k: v for k, v in cfg.items()}
        env.update(REGION='sh', ZONE='sh001', DEPLOY_ENV='prod')
        context = patch.dict(os.environ, env, clear=True)
        context.start()
        self.addCleanup(context.stop)

    def test_isolation(self):
        self.assertNotIn('DEPLOY_ENV', search.environment())
        for key, v in [('ENV','prod'), ('SECRET',''), ('SERVICE','example.org'), ('TIMEOUT_SECONDS','16')]:
            with patch.dict(os.environ, {search.PREFIX+key:v}), self.assertRaises(ValueError):
                search.environment()

    def test_nodes(self):
        row = dict(env='pre', appid=search.SERVICE, status=1, addrs=['http://10.0.0.1:80'])
        for change in [dict(env='prod'), dict(status=0), dict(appid='other'),
                       dict(addrs=['http://127.0.0.1:80','grpc://10.0.0.1:80'])]:
            with self.assertRaises(OSError):
                search.endpoints({'zone':[row | change]},search.SERVICE,'pre')
        self.assertEqual(search.endpoints({'zone':[row]},search.SERVICE,'pre'), [('10.0.0.1',80)])

    def test_signature(self):
        import hashlib
        path = search.signed_path(search.environment(),'article','a +中',2,3)
        query, signature = path.split('?')[1].split('&sign=')
        self.assertIn('keyword=a%20%2B%E4%B8%AD',query)
        self.assertEqual(sorted(query.split('&')),query.split('&'))
        self.assertEqual(hashlib.md5((query+'fixture').encode()).hexdigest(),signature)
        self.assertNotIn('fixture',path)

    def test_results(self):
        def result(kind, kw, page, size):
            row = dict(type=kind,aid=170001,id=12,image_urls=['https://i0.hdslb.com/test.jpg'])
            return 200,{},json.dumps(dict(code=0,result=[row])).encode(),''
        with patch.object(search,'fetch',side_effect=result), patch('shared.telemetry.event'):
            self.assertEqual(crawler.search_bilibili_videos('a')[0]['bvid'],'BV17x411w7KC')
            self.assertEqual(len(crawler.search_bilibili_articles('a')[0]['image_urls']),1)

    def test_no_fallback(self):
        for response, reason in [(search.DiscoveryError(),'discovery_unavailable'),
                                 (TimeoutError(),'transport_error'),
                                 ((302,{},b'', ''),'http_non200'),
                                 ((200,{},b'{"code":-3}', ''),'api_rejected'),
                                 ((200,{},b'{"code":0}', ''),'invalid_response')]:
            with patch.object(search,'fetch',side_effect=[response]) as fetch, \
                    patch.object(crawler,'_bilibili_source_failure') as fail, \
                    patch.object(crawler,'_get_bilibili_wbi_context') as public:
                self.assertEqual(crawler.search_bilibili_articles('a'),[])
                self.assertEqual(fail.call_args.args[1],reason)
                fetch.assert_called_once()
                public.assert_not_called()
        self.assertIn('签名',ReferenceSourceError('article_search','api_rejected',api_code=-3).public_message)


@unittest.skipUnless(os.getenv('XIAOBAI_RUN_BILI_PRE') == '1', 'explicit pre search only')
class LivePreSearch(unittest.TestCase):
    def test_pre_video_and_article(self):
        self.assertEqual(search.environment()[search.PREFIX+'ENV'], 'pre')
        from shared import telemetry
        with patch.object(telemetry,'event',wraps=telemetry.event) as events:
            articles = crawler.search_bilibili_articles('原神 宵宫 立绘',limit=3)
            videos = crawler.search_bilibili_videos('故宫',limit=3)
        self.assertTrue(any(row.get('image_urls') for row in articles))
        self.assertTrue(any(row.get('bvid','').startswith('BV1') for row in videos))
        self.assertEqual([call.kwargs['stage'] for call in events.call_args_list
                          if call.args[0]=='reference.pre_search' and call.kwargs['hits']>0],
                         ['article_search','video_search'])
