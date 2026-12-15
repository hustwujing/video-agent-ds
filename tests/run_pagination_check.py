"""Run the real-SQL pagination regression in a disposable final-schema database."""

import importlib.util
import json
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import pymysql
import redis

from shared import db


ROOT=Path(__file__).resolve().parents[1]


@contextmanager
def isolated_storage():
    """Keep real API startup, but forbid every SDK storage request in this SQL fixture."""
    import boto3
    from botocore.endpoint import Endpoint
    from botocore.httpsession import URLLib3Session

    environment={
        'XIAOBAI_S3_BUCKET':'pagination-owned', 'XIAOBAI_S3_ENDPOINT':'http://127.0.0.1:9',
        'XIAOBAI_BOS_BUCKET':'pagination-owned', 'XIAOBAI_BOS_ENDPOINT':'http://127.0.0.1:9',
        'XIAOBAI_BOS_PUBLIC_ENDPOINT':'https://127.0.0.1:9', 'XIAOBAI_BOS_PREFIX':'pagination-owned',
        'XIAOBAI_BOS_REGION':'us-east-1', 'XIAOBAI_BOS_ACCESS_KEY_ID':'pagination-test-access',
        'XIAOBAI_BOS_SECRET_ACCESS_KEY':'pagination-test-secret',
        'AWS_ACCESS_KEY_ID':'pagination-test-access', 'AWS_SECRET_ACCESS_KEY':'pagination-test-secret',
        'AWS_DEFAULT_REGION':'us-east-1', 'AWS_EC2_METADATA_DISABLED':'true',
        'AWS_CONFIG_FILE':os.devnull, 'AWS_SHARED_CREDENTIALS_FILE':os.devnull,
        'BOTO_CONFIG':os.devnull,
    }
    counts={'sdk_requests':0, 'transport_requests':0}
    lock=threading.Lock()

    def reject(counter):
        def blocked(*args,**kwargs):
            with lock:counts[counter]+=1
            raise RuntimeError('Pagination SQL fixture forbids storage requests')
        return blocked

    with patch.dict(os.environ,environment), \
         patch.object(boto3,'DEFAULT_SESSION',None), \
         patch.object(Endpoint,'make_request',reject('sdk_requests')), \
         patch.object(URLLib3Session,'send',reject('transport_requests')):
        for key in tuple(os.environ):
            if key.startswith(('AWS_', 'XIAOBAI_S3_', 'XIAOBAI_BOS_')) and key not in environment:
                del os.environ[key]
        try:
            yield counts
        except BaseException as error:
            if any(counts.values()):
                error.add_note('Pagination storage guard observed requests: '+json.dumps(counts))
            raise
        else:
            if any(counts.values()):
                raise RuntimeError('Pagination storage request count must remain zero: '+json.dumps(counts))


@contextmanager
def owned_redis():
    with tempfile.TemporaryDirectory(dir=ROOT/'.data',prefix='pagination-redis-') as folder:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        process=subprocess.Popen(['redis-server','--bind','127.0.0.1','--port',str(port),
            '--save','','--appendonly','no','--maxmemory','64mb','--maxmemory-policy','noeviction',
            '--dir',folder],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        url=f'redis://127.0.0.1:{port}/0'
        cache=redis.Redis.from_url(url,socket_timeout=.5,socket_connect_timeout=.5)
        try:
            deadline=time.monotonic()+5
            while True:
                if process.poll() is not None:raise RuntimeError('Owned pagination Redis exited before readiness')
                if time.monotonic()>=deadline:raise RuntimeError('Owned pagination Redis readiness deadline exceeded')
                try:
                    if cache.ping():
                        if cache.info('server')['process_id']!=process.pid:
                            raise RuntimeError('Pagination Redis port belongs to a different process')
                        break
                except redis.RedisError:
                    if time.monotonic()>=deadline:raise
                time.sleep(.03)
            with patch.dict(os.environ,{'XIAOBAI_REDIS_URL':url,'XIAOBAI_REDIS_CLUSTER_MODE':'0',
                                        'XIAOBAI_REDIS_PREFIX':'pagination:'+db.ident()+':'}):
                yield
        finally:
            cache.close()
            if process.poll() is None:process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill();process.wait(timeout=5)


def run_database():
    admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                          user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
    name='xiaobai_claim_check_pagination_'+db.ident()[:10];created=False
    try:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        created=True
        with patch.dict(os.environ,{'XIAOBAI_DB_NAME':name,'XIAOBAI_DB_USER':'root',
                                    'XIAOBAI_DB_PASSWORD':os.environ['MYSQL_ROOT_PASSWORD']}):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                for file in ('shared/schema.sql','shared/material_schema.sql'):
                    for statement in (ROOT/file).read_text().split(';'):
                        if statement.strip():cur.execute(statement)
            spec=importlib.util.spec_from_file_location('check_pagination',ROOT/'tests/check_pagination.py')
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);module.main()
    finally:
        original_error=sys.exception()
        cleanup_errors=[]
        try:
            if created:
                with admin.cursor() as cur:cur.execute('DROP DATABASE `'+name+'`')
        except BaseException as error:cleanup_errors.append(error)
        finally:
            try:admin.close()
            except BaseException as error:cleanup_errors.append(error)
        if cleanup_errors:
            primary=original_error or cleanup_errors[0]
            for error in cleanup_errors:
                primary.add_note('Pagination fixture cleanup failed: '+type(error).__name__)
            if original_error is None:raise primary


def main():
    # API startup/refresh and shutdown all occur while this exact Redis is alive.
    try:
        with isolated_storage() as storage_counts:
            with owned_redis():run_database()
    except BaseException:
        print(json.dumps({'case':'all_cursor_sql_collections','passed':False,
                          'business_evidence':'actual_pagination_assertions_and_fixture_cleanup'}),flush=True)
        raise
    print(json.dumps({'case':'all_cursor_sql_collections','passed':True,
                      'storage_requests':storage_counts,
                      'business_evidence':'actual_pagination_assertions_and_fixture_cleanup'}),flush=True)


if __name__=='__main__':main()
