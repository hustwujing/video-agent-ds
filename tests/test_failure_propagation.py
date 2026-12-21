"""Isolated cross-boundary failures, no real vendor calls or task writes."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from shared import business, db, discovery_models as models, failure_diagnostics
from shared.errors import Failure, OperationError, Cancelled, from_exception


class Faults(unittest.TestCase):
    def model(self, send, store):
        job_id = '1' * 32
        def reserve(job, *args):
            job['_model_deadline'] = 9999999999
            return 'request', None
        cur = Mock()
        cur.fetchone.return_value = {'kind':'image_search'}
        with patch.dict(os.environ,XIAOBAI_MEDIA_JOB_ID=job_id,XIAOBAI_MEDIA_JOB_LEASE='2'*32), \
             patch.object(models.db,'tx',return_value=nullcontext(cur)), \
             patch.object(models,'reserve',reserve), patch.object(models,'receipt',store):
            with self.assertRaises(OperationError) as caught:
                models.invoke('responses',{},send)
        send.assert_called_once_with('request')
        return caught.exception.failure

    def test_ledger_failure_matches_caller(self):
        for error in (ValueError('private'),KeyError('private'),TimeoutError()):
            with self.subTest(error=type(error).__name__):
                store=Mock()
                failure=self.model(Mock(side_effect=error),store)
                self.assertEqual(store.call_args.kwargs['failure'],failure)
                self.assertEqual(failure.side_effect_state,'unknown')
                self.assertFalse(failure.retryable)
                self.assertNotIn('private',str(failure))

    def test_success_cannot_turn_into_unknown_on_local_storage_failure(self):
        store=Mock(side_effect=[OSError('private'),None])
        failure=self.model(Mock(return_value={'result':1}),store)
        self.assertEqual((failure.code,failure.side_effect_state,failure.retryable),
                         ('discovery_receipt_failed','completed',False))
        self.assertEqual(store.call_args_list[0],store.call_args_list[1])

    def test_known_failure_and_control_signals(self):
        original=Failure('vision_busy','模型服务繁忙','admission','检查原请求',False,'none')
        self.assertEqual(self.model(Mock(side_effect=OperationError(original)),Mock()),original)
        for signal in (Cancelled,db.LeaseLost):
            with self.assertRaises(signal):
                self.model(Mock(side_effect=signal()),Mock())

    def cli(self, value, exit_code=1):
        with tempfile.TemporaryDirectory() as folder,patch.object(business,'current',return_value=folder), \
             patch.object(failure_diagnostics,'DATA',Path(folder)), \
             patch.object(business.process,'run',return_value=subprocess.CompletedProcess(
                 [],exit_code,json.dumps(value).encode(),b'')),self.assertRaises(OperationError) as caught:
            business._run_cli(['image-search'],Path(folder),job=dict(id='a'*32,lease='b'*32,kind='image_search'))
        return caught.exception.failure

    def test_cli_invalid_envelopes(self):
        for value in ({'ok':True},{'ok':False,'error':{}},{'ok':False,'error':{'type':'OperationError'}}):
            with self.subTest(keys=list(value)):
                failure=self.cli(value,0)
                self.assertEqual((failure.code,failure.side_effect_state),('cli_invalid_response','unknown'))

    def test_child_error_kinds(self):
        for kind in ('KeyError','JSONDecodeError','UnicodeDecodeError','TypeError'):
            with self.subTest(kind=kind):
                failure=self.cli(dict(ok=False,error=dict(type=kind,message='private')))
                self.assertEqual(failure.phase,'result_validation')
                self.assertNotIn('private',str(failure))
                self.assertEqual(failure.side_effect_state,'unknown')
        self.assertEqual(self.cli(dict(ok=False,error=dict(type='ValueError',message='数量无效'))).code,'invalid_input')

    def test_structured_error_survives(self):
        original=Failure('vision_busy','模型繁忙','admission','核对原请求',False,'completed')
        self.assertEqual(self.cli(dict(ok=False,error=dict(type='OperationError',**original.public()))),original)

    def test_internal_decoding_is_not_user_input(self):
        for exc in (json.JSONDecodeError('private','',0),UnicodeDecodeError('utf8',b'x',0,1,'private')):
            self.assertEqual(from_exception(exc).code,'internal_decode_failed')

    def test_child_event_uses_parent_identity(self):
        entry = dict(service='edit-cli', event='discovery.request_failed', job_id='forged',
                     request_key='a'*32, error_code='vision_busy', detail='private')
        with patch.object(business.obs,'event') as emit:
            business._forward_child_line(json.dumps(entry),'image-search',dict(id='b'*32,kind='image_search'))
            emit.assert_called_once()
            self.assertEqual(emit.call_args.kwargs['job_id'],'b'*32)
            self.assertEqual(emit.call_args.kwargs['error_code'],'vision_busy')
            self.assertNotIn('private',str(emit.call_args))

    def test_mcp_preserves_reason_without_resending(self):
        from mcp import call_tool
        from tools import Tools
        runtime=Tools(dict(id='c'*32,lease='a'*32),dict(id='t'*32),Path.cwd())
        failure=Failure('execution_failed','回执归档失败','collection','核对原任务',False,'unknown')
        runtime._call=Mock(side_effect=OperationError(failure))
        with patch('tools.configured',return_value=5):
            for _ in range(2):
                result=call_tool(runtime,dict(name='fixture',arguments={}))['__mcp_error__']
                self.assertEqual(result['code'],failure.code)
                self.assertIn(failure.message,result['message'])
        runtime._call.assert_called_once()

    def test_segment_errors_keep_execution_evidence(self):
        from core import web_research as web
        for error, code, effect in [(OSError(), 'video_analysis_segment_failed','unknown'),
                                    (None,'video_analysis_merge_failed','completed')]:
            first, second = Mock(), Mock()
            second.result.side_effect = error
            with patch.object(web,'_plan_video_segments',return_value=[(0,1),(1,2)]), \
                 patch.object(web,'SearchPool') as pool, patch.object(web,'_emit_progress'), \
                 patch.object(web,'_merge_segment_decompositions',side_effect=KeyError('private')), \
                 self.assertRaises(OperationError) as caught:
                pool.return_value.__enter__.return_value.submit_many.return_value=[first,second]
                web._default_vlm_decompose(Path(__file__),None,'',dict(duration_sec=2,model_call_limit=2))
            failure=caught.exception.failure
            self.assertEqual((failure.code,failure.side_effect_state),(code,effect))
            if error:
                self.assertIn('第 2 段',failure.message)

    def test_malformed_sandbox_reason_does_not_raise_another_error(self):
        from shared.errors import media_failure
        for reason in ({},dict(code='bad',message='x',phase='test',retryable='false')):
            failure=media_failure(dict(ok=False,failure_reason=reason),'agent_edit')
            self.assertEqual((failure.code,failure.side_effect_state),('invalid_media_result','unknown'))
            self.assertFalse(failure.retryable)

    def test_corrupt_saved_response_is_not_an_empty_search_or_resent(self):
        def reserve(job,*args):
            job['_original_request_key']='3'*32
            return None, dict(status='completed',output=[{}])
        send=Mock()
        cur=Mock()
        cur.fetchone.return_value={'kind':'image_search'}
        with patch.dict(os.environ,XIAOBAI_MEDIA_JOB_ID='1'*32,XIAOBAI_MEDIA_JOB_LEASE='2'*32), \
             patch.object(models.db,'tx',return_value=nullcontext(cur)), \
             patch.object(models,'reserve',reserve), self.assertRaises(OperationError) as caught:
            models.invoke('responses',{},send)
        self.assertEqual(caught.exception.failure.code,'vision_response_invalid')
        send.assert_not_called()
