"""Deterministic delivery and public text regression; no network/model calls."""
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
from delivery import delivery_assets, download_links
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
from result_payload import completion_result
from shared.errors import PROVIDER

CID = 'a' * 32
AID = 'b' * 32
URL = f'./api/conversations/{CID}/assets/{AID}'


def completed_payload():
    return {'kind': 'run_generation', 'status': 'completed',
            'result': {'video_results': [{'local_path': '{conversation-workspace}/runs/run_example/generated/shot_03_v1.mp4'}]},
            'assets': [
                {'id': 'c'*32, 'name': '1234abcd-0-shot_03_silent_up.mp4', 'media_type': 'video/mp4'},
                {'id': AID, 'name': '1234abcd-1-shot_03_v1.mp4', 'media_type': 'video/mp4'}]}


class DeliveryLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public_text = staticmethod(runpy.run_path('dsh-worker/main.py')['public_assistant_text'])

    def test_private_state_annotations_preserve_creative_text_and_delivery(self):
        ctx = SimpleNamespace(cid=CID)
        self.assertEqual(self.public_text('请确认本轮配音。（内部工作记忆显示已授权。仅限本轮。）', ctx),
                         '请确认本轮配音。')
        self.assertEqual(self.public_text('已收到选择（approval_id=abc）。下一步检查声音。', ctx),
                         '已收到选择。下一步检查声音。')
        self.assertEqual(self.public_text('静帧已保存。WORKING_MEMORY status=pending。', ctx), '静帧已保存。')
        for field in ('approval_id', 'gate_id', 'conversation_id', 'turn_id', 'consumed_job_id', 'lease_token'):
            self.assertIsNone(self.public_text('本轮' + field + '为隐藏字段。', ctx))
        for note in ('SQL authorization checks', '数据库校验不是授权', '工作记忆里记录了审批信息'):
            self.assertEqual(self.public_text('片段已就绪。(' + note + ')\n' + URL, ctx),
                             '片段已就绪。\n[下载文件](' + URL + '?download=true)')
        for text in ('拍一集关于工作记忆与长期记忆的科普片。', '本节演示 SQL 查询与索引。', '请在界面上确认后再继续。'):
            self.assertEqual(self.public_text(text, ctx), text)

    def test_actual_generation_shape_only_delivers_saved_final_video(self):
        payload = completed_payload()
        expected = [('下载视频 1', URL + '?download=true')]
        self.assertEqual(download_links(payload, CID), expected)
        self.assertEqual(delivery_assets(payload, CID), [{'id':AID,'name':'1234abcd-1-shot_03_v1.mp4',
            'media_type':'video/mp4','url':URL}])
        payload['status'] = 'failed'
        self.assertEqual(download_links(payload, CID), expected, 'Partial success remains deliverable')
        payload['result']['video_results'] = []
        self.assertEqual(download_links(payload, CID), [], 'Reference is not a generated result')

    def test_arbitrary_files_identity_and_bounds(self):
        assets = [{'id': f'{n:032x}', 'name': 'output.bin', 'media_type': 'application/octet-stream',
                   'url': 'https://untrusted.invalid/wrong'} for n in range(400)]
        result = download_links({'kind': 'agent_edit', 'assets': assets}, CID)
        self.assertEqual(len(result), 20)
        self.assertTrue(all(label.startswith('下载文件') and f'/conversations/{CID}/' in url for label, url in result))
        self.assertEqual(download_links({'assets': [assets[0], assets[0], {'id': '../../private'}]}, CID), result[:1])
        self.assertEqual(download_links({'assets': assets}, '../foreign'), [])
        self.assertEqual(download_links({'assets': 'bad'}, CID), [])

    def test_partial_failure_preserves_only_actual_completed_output_metadata(self):
        root = Path('/owned/workspace')
        payload = completed_payload()
        raw = {'ok': False, 'video_results': [
            {'shot_id':'shot_03', 'status':'completed', 'local_path':str(root/'runs/generated/shot_03_v1.mp4'),
             'result_url':'https://private.invalid/signed', 'attempts':['private']},
            {'shot_id':'shot_04', 'status':'failed', 'local_path':str(root/'runs/generated/shot_04_v1.mp4')},
            {'shot_id':'shot_05', 'status':'completed', 'local_path':None}], 'design_results':[]}
        failure = PROVIDER['INSUFFICIENT_CREDIT']
        result = completion_result(raw, 'run_generation', root, failure)
        self.assertEqual(result['error'], failure.public())
        self.assertEqual(result['video_results'], [{'shot_id':'shot_03', 'status':'completed',
            'local_path':'{conversation-workspace}/runs/generated/shot_03_v1.mp4'}])
        payload.update(status='failed', result=result)
        self.assertEqual(delivery_assets(payload, CID)[0]['id'], AID)
        self.assertEqual(len(delivery_assets(payload, CID)), 1)
        self.assertNotIn('video_results', completion_result(raw, 'agent_edit', root, failure))

    def test_partial_delivery_metadata_is_bounded_and_success_keeps_original_shape(self):
        failure = PROVIDER['INSUFFICIENT_CREDIT']
        row = {'design_id':'image', 'status':'completed', 'local_path':'image.png'}
        raw = {'design_results':[row]*101, 'video_results':'malformed', 'ok':False}
        result = completion_result(raw, 'run_generation', Path('/owned'), failure)
        self.assertEqual(len(result['design_results']), 100)
        self.assertNotIn('video_results', result)
        self.assertEqual(completion_result(raw, 'run_generation', Path('/owned'), None), raw)

    def test_query_delimiter_does_not_leave_half_canvas_url(self):
        text = '首镜完成。\nhttps://www.updream.cn/canvas?project=123456\n可以查看。'
        self.assertEqual(self.public_text(text), text)
        internal = '首镜完成。\nhttps://www.updream.cn/canvas?project=123456 对应 shot_03。\n可以查看。'
        result = self.public_text(internal)
        self.assertNotIn('/canvas?', result)
        self.assertNotIn('shot_03', result)
        self.assertIn('首镜完成', result)

    def test_asset_links_survive_internal_labels_and_are_clickable(self):
        ctx = SimpleNamespace(cid=CID, suppress_assistant=False, background_job=None)
        for text in (URL, f'`{URL}`', f'```text\n{URL}\n```', f'[shot_03_v1.mp4]({URL})'):
            with self.subTest(text=text):
                result = self.public_text(text, ctx)
                self.assertEqual(result, f'[下载文件]({URL}?download=true)')
        foreign = URL.replace(CID, 'd'*32)
        self.assertEqual(self.public_text(f'`{foreign}`', ctx), f'`{foreign}`')
        ctx.suppress_assistant = True
        self.assertIsNone(self.public_text(URL, ctx))

if __name__ == '__main__':
    unittest.main()
