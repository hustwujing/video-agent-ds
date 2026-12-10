"""Run the real-SQL pagination regression in a disposable final-schema database."""

import importlib.util
import os
from pathlib import Path

import pymysql

from shared import db


ROOT=Path(__file__).resolve().parents[1]


def main():
    admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                          user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
    name='xiaobai_claim_check_pagination_'+db.ident()[:10];created=False
    try:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        created=True
        os.environ.update(XIAOBAI_DB_NAME=name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],XIAOBAI_REDIS_URL='')
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):
                for statement in (ROOT/file).read_text().split(';'):
                    if statement.strip():cur.execute(statement)
        spec=importlib.util.spec_from_file_location('check_pagination',ROOT/'tests/check_pagination.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);module.main()
    finally:
        if created:
            with admin.cursor() as cur:cur.execute('DROP DATABASE `'+name+'`')
        admin.close()


if __name__=='__main__':main()
