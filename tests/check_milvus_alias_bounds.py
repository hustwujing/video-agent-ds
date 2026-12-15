"""Installed SDK targets only an owned alias; failed reads never initiate writes."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Event
import time
import unittest
from unittest.mock import patch

import grpc
from pymilvus.exceptions import MilvusException
from pymilvus.grpc_gen import common_pb2,milvus_pb2,milvus_pb2_grpc
from shared import material_search


class MilvusAliasBounds(unittest.TestCase):
    def server(self,*,code=0,stall=False):
        calls=[];entered=Event();closed=Event();finish=Event()
        class API(milvus_pb2_grpc.MilvusServiceServicer):
            def Connect(self,request,context):return milvus_pb2.ConnectResponse(identifier=123)
            def DescribeAlias(self,request,context):
                calls.append(('describe',request.alias));entered.set()
                if stall:
                    context.add_callback(closed.set);until=time.monotonic()+2
                    while context.is_active() and time.monotonic()<until and not finish.wait(.01):pass
                return milvus_pb2.DescribeAliasResponse(status=common_pb2.Status(code=code,reason='owned test response'),collection='old_owned')
            def ListAliases(self,request,context):
                calls.append(('list',request.collection_name));context.abort(grpc.StatusCode.INTERNAL,'Enumeration forbidden')
            def CreateAlias(self,request,context):
                calls.append(('create',request.alias,request.collection_name));return common_pb2.Status()
            def AlterAlias(self,request,context):
                calls.append(('alter',request.alias,request.collection_name));return common_pb2.Status()
        server=grpc.server(ThreadPoolExecutor(max_workers=2));milvus_pb2_grpc.add_MilvusServiceServicer_to_server(API(),server)
        port=server.add_insecure_port('127.0.0.1:0');server.start()
        self.addCleanup(lambda:server.stop(0).wait(3));self.addCleanup(finish.set);self.addCleanup(material_search.reset_client)
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_MILVUS_URI':f'http://127.0.0.1:{port}',
            'XIAOBAI_MILVUS_ALIAS':'owned_alias','XIAOBAI_MILVUS_TOKEN_FILE':'/nonexistent-owned-test',
            'XIAOBAI_MILVUS_CA_CERT':'','XIAOBAI_LIBRARY_SEARCH_TIMEOUT_SECONDS':'.2'}))
        return calls,entered,closed

    def test_existing_alias_uses_one_exact_read_and_one_alter(self):
        calls,_,_=self.server();material_search.switch_alias('new_owned')
        self.assertEqual(calls,[('describe','owned_alias'),('alter','owned_alias','new_owned')])

    def test_explicit_alias_not_found_allows_one_create(self):
        calls,_,_=self.server(code=1600);material_search.switch_alias('new_owned')
        self.assertEqual(calls,[('describe','owned_alias'),('create','owned_alias','new_owned')])

    def test_other_error_does_not_prove_alias_absent(self):
        calls,_,_=self.server(code=65535)
        with self.assertRaises(MilvusException):material_search.switch_alias('new_owned')
        self.assertEqual(calls,[('describe','owned_alias')])

    def test_read_deadline_closes_rpc_without_alias_write(self):
        calls,entered,closed=self.server(stall=True);started=time.monotonic()
        with self.assertRaises(grpc.RpcError):material_search.switch_alias('new_owned')
        self.assertTrue(entered.is_set());self.assertTrue(closed.wait(1));self.assertLess(time.monotonic()-started,1.5)
        self.assertEqual(calls,[('describe','owned_alias')])


if __name__=='__main__':unittest.main(verbosity=2)
