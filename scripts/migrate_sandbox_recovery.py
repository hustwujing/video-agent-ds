#!/usr/bin/env python3
"""Install and verify the final sandbox recovery counter column."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from shared import db


def main():
    with db.tx() as cur:
        cur.execute(
            "SELECT COLUMN_TYPE,COLUMN_DEFAULT,IS_NULLABLE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='media_jobs' AND COLUMN_NAME='sandbox_retries'"
        )
        column = cur.fetchone()
        if column is None:
            cur.execute(
                "ALTER TABLE media_jobs ADD COLUMN sandbox_retries SMALLINT NOT NULL DEFAULT 0 "
                "AFTER collection_retries"
            )
    with db.tx() as cur:
        cur.execute(
            "SELECT COLUMN_TYPE,COLUMN_DEFAULT,IS_NULLABLE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='media_jobs' AND COLUMN_NAME='sandbox_retries'"
        )
        column = cur.fetchone()
        if column is None or column["IS_NULLABLE"] != "NO" or str(column["COLUMN_DEFAULT"]) != "0":
            raise RuntimeError("media_jobs.sandbox_retries schema verification failed")
        cur.execute("SELECT COUNT(*) AS n FROM media_jobs WHERE sandbox_retries IS NULL")
        if cur.fetchone()["n"]:
            raise RuntimeError("media_jobs.sandbox_retries contains NULL values")
    print("Sandbox recovery schema ready")


if __name__ == "__main__":
    main()
