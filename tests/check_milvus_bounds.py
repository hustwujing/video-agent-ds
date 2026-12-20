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
from diagnostic_capture import DiagnosticTrace
from pymilvus.grpc_gen import milvus_pb2,milvus_pb2_grpc,schema_pb2
from shared import material_search, telemetry


class MilvusBounds(DiagnosticTrace, unittest.TestCase):
    def checksum(self):
        def classify(error):
            if isinstance(error, subprocess.TimeoutExpired) and error.timeout == 2:
                return dict(error_code='audit_deadline', error_phase='audit', reason='parent_timeout',
                            data={'result_count':0})
            if isinstance(error, RuntimeError) and str(error) == 'Milvus checksum query failed':
                return dict(error_code='audit_query_failed', error_phase='audit', reason='invalid_source_hash',
                            data={'result_count':0})
            return {}

        return self.trace.call('milvus.checksum', lambda: material_search.collection_checksum(self.collection),
                               lambda reply: dict(result_category='checksum', result_count=reply[0]),
                               failure=classify, injection_point=self._testMethodName)

    def tearDown(self):
        health = self._testMethodName.startswith('test_health_')
        killed = self._testMethodName.startswith('test_parent_sigkill_')
        if health:
            self.assertEqual(self.calls, ['version'])
            self.verify_trace(['milvus.health'], self.ids, [], 0)
            return
        self.assertEqual(self.calls.count('describe'), 2)
        self.assertEqual(self.calls.count('version'), 0)
        self.assertTrue(all(op in {'query','describe'} for op in self.calls))
        self.verify_trace(['milvus.parent'] if killed else ['milvus.checksum'], self.ids, [], 0)

    def server(self,*,stall=False,hashes=(),bad_hash=False):
        calls=[];entered=Event();closed=Event();finish=Event()
        self.calls = calls
        self.ids = ids = []
        self.collection = collection = 'owned_' + self.trace_id
        class API(milvus_pb2_grpc.MilvusServiceServicer):
            def Connect(self,request,context):return milvus_pb2.ConnectResponse(identifier=123)
            def GetVersion(self,request,context):
                ids.append(collection.removeprefix('owned_'))
                calls.append('version');return milvus_pb2.GetVersionResponse(version='owned-test')
            def DescribeCollection(self,request,context):
                ids.append(request.collection_name.removeprefix('owned_'))
                calls.append('describe')
                if stall and calls.count('describe')==2:
                    context.add_callback(closed.set);entered.set()
                    until=time.monotonic()+10
                    while not finish.wait(.02) and context.is_active() and time.monotonic()<until:pass
                return milvus_pb2.DescribeCollectionResponse(collectionID=1,collection_name=collection,
                    schema=schema_pb2.CollectionSchema(name=collection,fields=[
                        schema_pb2.FieldSchema(fieldID=100,name='doc_key',is_primary_key=True,data_type=schema_pb2.VarChar),
                        schema_pb2.FieldSchema(fieldID=101,name='doc_hash',data_type=schema_pb2.VarChar)]))
            def Query(self,request,context):
                ids.append(request.collection_name.removeprefix('owned_'))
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
        self.assertEqual(self.checksum(),(2,'3333333333333333'))
        self.assertEqual(calls.count('query'),3)

    def test_real_sdk_empty_collection_is_not_a_missing_result(self):
        self.server()
        self.assertEqual(self.checksum(),(0,'0000000000000000'))

    def test_omitted_sdk_internal_timeout_is_bounded_by_parent_deadline(self):
        _,entered,closed=self.server(stall=True)
        original=material_search.value
        started=time.monotonic()
        with patch.object(material_search,'value',side_effect=lambda name:2 if name=='LIBRARY_INDEX_OPERATION_SECONDS' else original(name)):
            with self.assertRaises(subprocess.TimeoutExpired):self.checksum()
        self.assertTrue(entered.is_set());self.assertTrue(closed.wait(2));self.assertLess(time.monotonic()-started,4)

    def test_parent_sigkill_closes_unbounded_iterator_rpc(self):
        _,entered,closed=self.server(stall=True)
        env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])}
        def kill_parent():
            parent = subprocess.Popen([sys.executable,'-c',
                "import sys;from shared.material_search import collection_checksum;collection_checksum(sys.argv[1])",
                self.collection], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertTrue(entered.wait(6))
                os.kill(parent.pid,signal.SIGKILL)
                self.assertEqual(parent.communicate(timeout=3), (b'', b''))
                self.assertEqual(parent.returncode, -signal.SIGKILL)
                self.assertTrue(closed.wait(3))
                telemetry.event('milvus.parent_exit', exit_code=parent.returncode, error_code='audit_parent_killed',
                                error_phase='audit', reason='sigkill_after_owned_rpc', result_count=int(closed.is_set()))
                return parent.returncode
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.communicate(timeout=3)
        self.trace.call('milvus.parent', kill_parent,
                        lambda code: dict(result_category='terminated', result_count=int(code == -signal.SIGKILL)), injection_point=self._testMethodName)

    def test_health_uses_constant_response_without_enumerating_collections(self):
        calls,_,_=self.server()
        self.assertTrue(self.checked('milvus.health', lambda: material_search.health(raise_errors=True), int));self.assertEqual(calls,['version'])

    def test_malformed_hash_preserves_failure_evidence_without_false_checksum(self):
        self.server(hashes=['1'*64],bad_hash=True)
        emit = telemetry.event
        def capture(name, **fields):
            if name == 'material.audit.failed':
                self.assertEqual(fields['collection'], self.collection)
                self.assertEqual(fields['error_type'], 'ValueError')
                self.assertIn('invalid', fields['reason'])
                self.assertTrue(fields['frames'])
                fields.update(error_code='audit_invalid_hash', error_phase='audit', result_count=0)
            return emit(name, **fields)
        with patch.object(material_search.obs, 'event', side_effect=capture) as event:
            with self.assertRaisesRegex(RuntimeError,'checksum query failed'):self.checksum()
        self.assertEqual([row.args[0] for row in event.call_args_list], ['material.audit.failed'])


if __name__=='__main__':unittest.main(verbosity=2)
