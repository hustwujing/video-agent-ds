"""Run queue regression suites inside a newly created, finally removed MySQL DB."""
import importlib.util
import json
import os
from pathlib import Path
import unittest

import pymysql
from shared import db
from run_pagination_check import owned_redis

ROOT=Path(__file__).resolve().parents[1]


class ObservedResult(unittest.TextTestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        print(json.dumps({'case': test._testMethodName, 'passed': True,
                          'business_evidence': 'original_queue_assertions_completed'}), flush=True)

    def addFailure(self, test, error):
        super().addFailure(test, error)
        print(json.dumps({'case': test._testMethodName, 'passed': False}), flush=True)

    def addSubTest(self, test, subtest, error):
        super().addSubTest(test, subtest, error)
        if error is not None:
            print(json.dumps({'case': test._testMethodName, 'passed': False}), flush=True)

    def addError(self, test, error):
        super().addError(test, error)
        selector = getattr(test, '_testMethodName', None)
        if selector:
            print(json.dumps({'case': selector, 'passed': False}), flush=True)


def main():
    admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                         user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
    name='xiaobai_claim_check_queues_'+db.ident()[:10];created=False
    try:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        created=True
        os.environ.update(XIAOBAI_DB_NAME=name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
                          XIAOBAI_REDIS_URL='',XIAOBAI_SERVICE='real-mysql-test')
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):
                for sql in (ROOT/file).read_text().split(';'):
                    if sql.strip():cur.execute(sql)
        suite=unittest.TestSuite()
        for filename in ('check_director_claim.py','check_media_claim.py','check_turn_admission.py','check_memory_resources.py'):
            spec=importlib.util.spec_from_file_location(filename[:-3],ROOT/'tests'/filename)
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))
        with owned_redis():
            if not unittest.TextTestRunner(verbosity=2, resultclass=ObservedResult).run(suite).wasSuccessful():raise SystemExit(1)
    finally:
        if created:
            with admin.cursor() as cur:cur.execute('DROP DATABASE `'+name+'`')
        admin.close()


if __name__=='__main__':main()
