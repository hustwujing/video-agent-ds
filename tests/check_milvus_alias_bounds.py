"""Installed SDK targets only an owned alias; failed reads never initiate writes."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import os
import sys
from threading import Event
import time
import unittest
from unittest.mock import patch

import grpc
from diagnostic_capture import DiagnosticTrace
from pymilvus.exceptions import MilvusException
from pymilvus.grpc_gen import common_pb2,milvus_pb2,milvus_pb2_grpc
from pymilvus import decorators
from shared import material_search, telemetry


class MilvusAliasBounds(DiagnosticTrace, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.alias = 'owned_' + self.trace_id
        owner = self

        class Capture(logging.Handler):
            def emit(self, record):
                raw = record.getMessage()
                owner.assertLessEqual(len(raw.encode()), 16384)
                error = sys.exc_info()[1]
                details = {}
                if record.levelno >= logging.ERROR:
                    owner.assertIn('[describe_alias]', raw)
                    owner.assertEqual(owner.calls, [('describe', owner.alias)])
                    if isinstance(error, MilvusException) and error.code in (1600, 65535):
                        code = 'alias_absent' if error.code == 1600 else 'alias_read_failed'
                    elif isinstance(error, grpc.RpcError) and error.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                        code = 'alias_deadline'
                    else:
                        raise AssertionError('Unexpected Milvus SDK exception')
                    details = dict(error_code='sdk_' + code, error_phase='alias_read',
                                   reason=code, result_count=0, matched_count=1)
                telemetry.event('milvus.sdk_record', sdk_record=raw, level=record.levelno,
                                sdk_record_sha256=hashlib.sha256(raw.encode()).hexdigest(), **details)

        self.enterContext(patch.object(decorators.LOGGER, 'handlers', [Capture()]))
        self.enterContext(patch.object(decorators.LOGGER, 'propagate', False))

    def switch(self):
        def classify(error):
            if isinstance(error, MilvusException) and error.code == 65535:
                return dict(error_code='milvus_alias_read_failed', error_phase='alias_read',
                            reason='milvus_status_65535', data={'result_count': 0})
            if isinstance(error, grpc.RpcError) and error.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                return dict(error_code='milvus_alias_deadline', error_phase='alias_read',
                            reason='grpc_deadline_exceeded', data={'result_count': 0})
            return {}

        return self.trace.call('milvus.switch_alias', lambda: material_search.switch_alias('new_owned'),
                               lambda _: dict(result_category='switched', submit_count=len(self.calls)-1),
                               failure=classify, injection_point=self._testMethodName)

    def tearDown(self):
        selector = self._testMethodName
        write = {'test_existing_alias_uses_one_exact_read_and_one_alter': 'alter',
                 'test_explicit_alias_not_found_allows_one_create': 'create'}.get(selector)
        expected = [('describe',self.alias)]
        if write:
            expected.append((write,self.alias,'new_owned'))
        self.assertEqual(self.calls, expected)
        self.verify_trace(['milvus.switch_alias'], self.invocations, self.calls[1:], int(bool(write)))

    def server(self,*,code=0,stall=False):
        calls=[];entered=Event();closed=Event();finish=Event()
        self.calls = calls
        self.invocations = invocations = []
        class API(milvus_pb2_grpc.MilvusServiceServicer):
            def Connect(self,request,context):return milvus_pb2.ConnectResponse(identifier=123)
            def DescribeAlias(self,request,context):
                invocations.append(request.alias.removeprefix('owned_'))
                calls.append(('describe',request.alias));entered.set()
                if stall:
                    context.add_callback(closed.set);until=time.monotonic()+2
                    while context.is_active() and time.monotonic()<until and not finish.wait(.01):pass
                return milvus_pb2.DescribeAliasResponse(status=common_pb2.Status(code=code,reason='owned test response'),collection='old_owned')
            def ListAliases(self,request,context):
                invocations.append('list')
                calls.append(('list',request.collection_name));context.abort(grpc.StatusCode.INTERNAL,'Enumeration forbidden')
            def CreateAlias(self,request,context):
                invocations.append(request.alias.removeprefix('owned_'))
                calls.append(('create',request.alias,request.collection_name));return common_pb2.Status()
            def AlterAlias(self,request,context):
                invocations.append(request.alias.removeprefix('owned_'))
                calls.append(('alter',request.alias,request.collection_name));return common_pb2.Status()
        server=grpc.server(ThreadPoolExecutor(max_workers=2));milvus_pb2_grpc.add_MilvusServiceServicer_to_server(API(),server)
        port=server.add_insecure_port('127.0.0.1:0');server.start()
        self.addCleanup(lambda:server.stop(0).wait(3));self.addCleanup(finish.set);self.addCleanup(material_search.reset_client)
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_MILVUS_URI':f'http://127.0.0.1:{port}',
            'XIAOBAI_MILVUS_ALIAS':self.alias,'XIAOBAI_MILVUS_TOKEN_FILE':'/nonexistent-owned-test',
            'XIAOBAI_MILVUS_CA_CERT':'','XIAOBAI_LIBRARY_SEARCH_TIMEOUT_SECONDS':'.2'}))
        return calls,entered,closed

    def test_existing_alias_uses_one_exact_read_and_one_alter(self):
        calls,_,_=self.server();self.switch()
        self.assertEqual(calls,[('describe',self.alias),('alter',self.alias,'new_owned')])

    def test_explicit_alias_not_found_allows_one_create(self):
        calls,_,_=self.server(code=1600);self.switch()
        self.assertEqual(calls,[('describe',self.alias),('create',self.alias,'new_owned')])

    def test_other_error_does_not_prove_alias_absent(self):
        calls,_,_=self.server(code=65535)
        with self.assertRaises(MilvusException):self.switch()
        self.assertEqual(calls,[('describe',self.alias)])

    def test_read_deadline_closes_rpc_without_alias_write(self):
        calls,entered,closed=self.server(stall=True);started=time.monotonic()
        with self.assertRaises(grpc.RpcError):self.switch()
        self.assertTrue(entered.is_set());self.assertTrue(closed.wait(1));self.assertLess(time.monotonic()-started,1.5)
        self.assertEqual(calls,[('describe',self.alias)])


if __name__=='__main__':unittest.main(verbosity=2)
