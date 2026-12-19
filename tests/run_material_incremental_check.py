"""Own an isolated MySQL database; test only randomly named Milvus collections."""
import os
import sys
from pathlib import Path
import unittest
import pymysql
from shared import db


def main(selectors=None):
    root=Path(__file__).resolve().parents[1]
    name='xiaobai_claim_check_incremental_'+db.ident()[:10]
    admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                          user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
    created=False
    try:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        created=True
        os.environ.update(XIAOBAI_DB_NAME=name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],XIAOBAI_REDIS_URL='')
        with db.connect(autocommit=True) as conn,conn.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):
                for sql in (root/file).read_text().split(';'):
                    if sql.strip():cur.execute(sql)
        from check_material_incremental import MaterialIncremental
        suite=(unittest.TestSuite(MaterialIncremental(name) for name in selectors) if selectors else
               unittest.defaultTestLoader.loadTestsFromTestCase(MaterialIncremental))
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():raise SystemExit(1)
    finally:
        if created:
            with admin.cursor() as cur:cur.execute('DROP DATABASE `'+name+'`')
        admin.close()


if __name__=='__main__':
    if sys.argv[1:]:
        if len(sys.argv)!=2 or not sys.argv[1].startswith('test_') or not sys.argv[1].isidentifier():
            raise ValueError('One incremental test selector required')
        main(sys.argv[1:])
    else:
        main()
