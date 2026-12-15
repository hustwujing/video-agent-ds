"""Installed Milvus SDK with owned gRPC faults and real process lifecycle."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
import time
import unittest
from unittest.mock import patch

import grpc
from pymilvus.grpc_gen import milvus_pb2,milvus_pb2_grpc,schema_pb2
from shared import material_search


class MilvusBounds(unittest.TestCase):
    def server(self,*,stall=False,hashes=(),bad_hash=False):
        calls=[];entered=Event();closed=Event();finish=Event()
        class API(milvus_pb2_grpc.MilvusServiceServicer):
            def Connect(self,request,context):return milvus_pb2.ConnectResponse(identifier=123)
            def GetVersion(self,request,context):
                calls.append('version');return milvus_pb2.GetVersionResponse(version='owned-test')
            def DescribeCollection(self,request,context):
                calls.append('describe')
                if stall and calls.count('describe')==2:
                    context.add_callback(closed.set);entered.set()
                    until=time.monotonic()+10
                    while not finish.wait(.02) and context.is_active() and time.monotonic()<until:pass
                return milvus_pb2.DescribeCollectionResponse(collectionID=1,collection_name='owned',
                    schema=schema_pb2.CollectionSchema(name='owned',fields=[
                        schema_pb2.FieldSchema(fieldID=100,name='doc_key',is_primary_key=True,data_type=schema_pb2.VarChar),
                        schema_pb2.FieldSchema(fieldID=101,name='doc_hash',data_type=schema_pb2.VarChar)]))
            def Query(self,request,context):
                calls.append('query')
                values=list(hashes) if calls.count('query')==2 else []
                if bad_hash and values:values[0]='invalid'
                fields=[schema_pb2.FieldData(type=schema_pb2.VarChar,field_name=name,
                    scalars=schema_pb2.ScalarField(string_data=schema_pb2.StringArray(data=data)))
                    for name,data in [('doc_key',[f'key-{i}' for i in range(len(values))]),('doc_hash',values)]]
                return milvus_pb2.QueryResults(fields_data=fields,session_ts=1)
        server=grpc.server(ThreadPoolExecutor(max_workers=2));milvus_pb2_grpc.add_MilvusServiceServicer_to_server(API(),server)
        port=server.add_insecure_port('127.0.0.1:0');server.start()
        self.addCleanup(lambda:server.stop(0).wait(3));self.addCleanup(finish.set)
        self.addCleanup(material_search.reset_client)
        env=patch.dict(os.environ,{'XIAOBAI_MILVUS_URI':f'http://127.0.0.1:{port}',
            'XIAOBAI_MILVUS_TOKEN_FILE':'/nonexistent-owned-test','XIAOBAI_MILVUS_CA_CERT':'',
            'XIAOBAI_LIBRARY_SEARCH_TIMEOUT_SECONDS':'.2','XIAOBAI_LIBRARY_INDEX_OPERATION_SECONDS':'10'})
        env.start();self.addCleanup(env.stop)
        return calls,entered,closed

    def test_real_sdk_checksum_reads_pages_and_closes_connection(self):
        calls,_,_=self.server(hashes=['1'*64,'2'*64])
        self.assertEqual(material_search.collection_checksum('owned'),(2,'3333333333333333'))
        self.assertEqual(calls.count('query'),3)

    def test_real_sdk_empty_collection_is_not_a_missing_result(self):
        self.server()
        self.assertEqual(material_search.collection_checksum('owned'),(0,'0000000000000000'))

    def test_omitted_sdk_internal_timeout_is_bounded_by_parent_deadline(self):
        _,entered,closed=self.server(stall=True)
        original=material_search.value
        started=time.monotonic()
        with patch.object(material_search,'value',side_effect=lambda name:2 if name=='LIBRARY_INDEX_OPERATION_SECONDS' else original(name)):
            with self.assertRaises(subprocess.TimeoutExpired):material_search.collection_checksum('owned')
        self.assertTrue(entered.is_set());self.assertTrue(closed.wait(2));self.assertLess(time.monotonic()-started,4)

    def test_parent_sigkill_closes_unbounded_iterator_rpc(self):
        _,entered,closed=self.server(stall=True)
        env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])}
        parent=subprocess.Popen([sys.executable,'-c',"from shared.material_search import collection_checksum;collection_checksum('owned')"],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            self.assertTrue(entered.wait(6))
            os.kill(parent.pid,signal.SIGKILL);parent.communicate(timeout=3)
            self.assertTrue(closed.wait(3))
        finally:
            if parent.poll() is None:parent.kill();parent.communicate(timeout=3)

    def test_health_uses_constant_response_without_enumerating_collections(self):
        calls,_,_=self.server()
        self.assertTrue(material_search.health(raise_errors=True));self.assertEqual(calls,['version'])

    def test_malformed_hash_preserves_failure_evidence_without_false_checksum(self):
        self.server(hashes=['1'*64],bad_hash=True)
        with patch.object(material_search.obs,'event') as event:
            with self.assertRaisesRegex(RuntimeError,'checksum query failed'):material_search.collection_checksum('owned')
        self.assertEqual(event.call_args.kwargs['error_type'],'ValueError')
        self.assertTrue(event.call_args.kwargs['frames'])


if __name__=='__main__':unittest.main(verbosity=2)
