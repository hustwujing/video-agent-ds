"""Offline safety tests for the pagination runner; no database, HTTP or Redis."""
from contextlib import contextmanager
import io
import json
import os
import unittest
from unittest.mock import Mock, patch

import boto3
from botocore.awsrequest import AWSPreparedRequest
from botocore.endpoint import Endpoint
from botocore.httpsession import URLLib3Session

from tests import run_pagination_check as runner


class PaginationStorageFixture(unittest.TestCase):
    def test_inherited_configuration_and_cached_session_are_isolated_and_restored(self):
        inherited={'AWS_PROFILE':'production-profile','AWS_SESSION_TOKEN':'test-inherited-token',
                   'AWS_ENDPOINT_URL':'https://not-a-fixture.invalid',
                   'AWS_WEB_IDENTITY_TOKEN_FILE':'/no-such-production-token',
                   'AWS_CONTAINER_CREDENTIALS_FULL_URI':'http://not-a-fixture.invalid',
                   'XIAOBAI_S3_ENDPOINT':'https://not-a-fixture.invalid',
                   'XIAOBAI_BOS_PUBLIC_ENDPOINT':'https://not-a-fixture.invalid',
                   'XIAOBAI_BOS_SECRET_ACCESS_KEY':'test-inherited-secret',
                   'XIAOBAI_DB_NAME':'original-db','XIAOBAI_REDIS_URL':'original-redis',
                   'XIAOBAI_STORE_REQUIRE_DATA_DISK':'1','TMPDIR':'/data/fixture'}
        original_session=object()
        with patch.dict(os.environ,inherited),patch.object(boto3,'DEFAULT_SESSION',original_session):
            before=dict(os.environ)
            with runner.isolated_storage() as counts:
                from shared.objects import ObjectStore
                self.assertIsNone(boto3.DEFAULT_SESSION)
                for key in ('AWS_PROFILE','AWS_SESSION_TOKEN','AWS_ENDPOINT_URL',
                            'AWS_WEB_IDENTITY_TOKEN_FILE','AWS_CONTAINER_CREDENTIALS_FULL_URI'):
                    self.assertNotIn(key,os.environ)
                for key in ('XIAOBAI_DB_NAME','XIAOBAI_REDIS_URL','XIAOBAI_STORE_REQUIRE_DATA_DISK','TMPDIR'):
                    self.assertEqual(os.environ[key],before[key])
                self.assertEqual(os.environ['AWS_EC2_METADATA_DISABLED'],'true')
                for key in ('AWS_CONFIG_FILE','AWS_SHARED_CREDENTIALS_FILE','BOTO_CONFIG'):
                    self.assertEqual(os.environ[key],os.devnull)
                s3,bos=ObjectStore(),ObjectStore('bos')
                for client in (s3.client,bos.client):
                    self.assertEqual(client.meta.endpoint_url,'http://127.0.0.1:9')
                    self.assertEqual(client._request_signer._credentials.access_key,'pagination-test-access')
                self.assertEqual(bos.public_client.meta.endpoint_url,'https://127.0.0.1:9')
                self.assertEqual(counts,{'sdk_requests':0,'transport_requests':0})
                for client in (s3.client,bos.client,bos.public_client):client.close()
            self.assertEqual(dict(os.environ),before)
            self.assertIs(boto3.DEFAULT_SESSION,original_session)

    def test_installed_sdk_requests_are_blocked_and_swallowed_errors_fail_final_guard(self):
        from shared.objects import ObjectStore
        with patch.object(URLLib3Session,'send') as wire:
            with self.assertRaisesRegex(RuntimeError,'count must remain zero'):
                with runner.isolated_storage() as counts:
                    for profile in (None,'bos'):
                        store=ObjectStore(profile)
                        try:
                            with self.assertRaisesRegex(RuntimeError,'forbids storage'):
                                store.client.head_object(Bucket=store.bucket,Key='owned')
                        finally:
                            store.client.close()
                            if profile:store.public_client.close()
                    self.assertEqual(counts,{'sdk_requests':2,'transport_requests':0})
            wire.assert_not_called()

    def test_installed_transport_boundary_is_blocked_and_restored(self):
        endpoint=Endpoint.make_request;send=URLLib3Session.send
        with self.assertRaisesRegex(RuntimeError,'count must remain zero'):
            with runner.isolated_storage() as counts:
                session=URLLib3Session()
                try:
                    request=AWSPreparedRequest(method='GET',url='http://127.0.0.1:9/owned',
                                               headers={},body=None,stream_output=False)
                    with self.assertRaisesRegex(RuntimeError,'forbids storage'):session.send(request)
                    self.assertEqual(counts,{'sdk_requests':0,'transport_requests':1})
                finally:session.close()
        self.assertIs(Endpoint.make_request,endpoint)
        self.assertIs(URLLib3Session.send,send)

    def test_original_failure_is_preserved_after_storage_rejection(self):
        original=ValueError('original pagination failure');before=dict(os.environ)
        with self.assertRaises(ValueError) as caught:
            with runner.isolated_storage():
                try:URLLib3Session.send(None,None)
                except RuntimeError:pass
                raise original
        self.assertIs(caught.exception,original)
        self.assertIn('transport_requests',original.__notes__[0])
        self.assertEqual(dict(os.environ),before)

    def test_main_wraps_original_fixture_and_reports_actual_zero_counts(self):
        steps=[]
        @contextmanager
        def redis():
            self.assertEqual(os.environ['XIAOBAI_S3_ENDPOINT'],'http://127.0.0.1:9')
            steps.append('redis_enter');yield;steps.append('redis_exit')
        def database():
            self.assertEqual(os.environ['AWS_EC2_METADATA_DISABLED'],'true');steps.append('database')
        output=io.StringIO()
        with patch.object(runner,'owned_redis',redis),patch.object(runner,'run_database',database),patch('sys.stdout',output):
            runner.main()
        self.assertEqual(steps,['redis_enter','database','redis_exit'])
        receipt=json.loads(output.getvalue())
        self.assertTrue(receipt['passed'])
        self.assertEqual(receipt['storage_requests'],{'sdk_requests':0,'transport_requests':0})

    def test_main_never_reports_success_if_inner_boundary_rejection_is_swallowed(self):
        @contextmanager
        def redis():yield
        def database():
            try:URLLib3Session.send(None,None)
            except RuntimeError:pass
        output=io.StringIO()
        with patch.object(runner,'owned_redis',redis),patch.object(runner,'run_database',database),patch('sys.stdout',output):
            with self.assertRaisesRegex(RuntimeError,'count must remain zero'):runner.main()
        self.assertFalse(json.loads(output.getvalue())['passed'])

    def test_database_environment_and_connection_restore_even_if_drop_fails(self):
        # SQL methods are inert doubles; this test cannot create or contact a database.
        admin=Mock();cursor=Mock();admin.cursor.return_value.__enter__=Mock(return_value=cursor)
        admin.cursor.return_value.__exit__=Mock(return_value=False)
        statements=[]
        def execute(sql):
            statements.append(sql)
            if sql.startswith('DROP'):raise RuntimeError('controlled drop failure')
        cursor.execute.side_effect=execute
        original=ValueError('controlled initial fixture failure')
        with patch.dict(os.environ,{'MYSQL_ROOT_PASSWORD':'unused-test','XIAOBAI_DB_NAME':'original'}):
            before=dict(os.environ)
            with patch.object(runner.pymysql,'connect',return_value=admin),patch.object(runner.db,'connect',side_effect=original):
                with self.assertRaises(ValueError) as caught:runner.run_database()
            self.assertIs(caught.exception,original)
            self.assertEqual(dict(os.environ),before)
        admin.close.assert_called_once()
        self.assertEqual(len(statements),2)
        self.assertEqual(statements[0].split('`')[1],statements[1].split('`')[1])
        self.assertIn('RuntimeError',original.__notes__[0])


if __name__=='__main__':unittest.main()
