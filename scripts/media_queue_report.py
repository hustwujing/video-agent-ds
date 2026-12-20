"""Summarize media backlog and per-kind time from enqueue to completion."""
import json
from shared import db


def main():
    with db.tx() as cur:
        cur.execute("SELECT kind,status,COUNT(*) AS jobs FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running') "
                    "GROUP BY kind,status ORDER BY kind,status")
        backlog = cur.fetchall()
        # MySQL may spill window sorts to disk. Only one row per kind is
        # transferred. TRUNCATE preserves the original int(milliseconds).
        cur.execute("""
            WITH durations AS (
                SELECT kind, TRUNCATE(TIMESTAMPDIFF(MICROSECOND,created_at,started_at)/1000,0) queue_ms,
                       TRUNCATE(TIMESTAMPDIFF(MICROSECOND,started_at,finished_at)/1000,0) elapsed_ms
                FROM media_jobs WHERE is_deleted=0 AND finished_at > NOW(6)-INTERVAL 24 HOUR
                  AND created_at IS NOT NULL AND started_at IS NOT NULL
            ), ranked AS (
                SELECT kind, queue_ms, elapsed_ms, COUNT(*) OVER (PARTITION BY kind) samples,
                       ROW_NUMBER() OVER (PARTITION BY kind ORDER BY queue_ms) q,
                       ROW_NUMBER() OVER (PARTITION BY kind ORDER BY elapsed_ms) e FROM durations
            )
            SELECT /*+ MAX_EXECUTION_TIME(30000) */ kind, MAX(samples) samples,
                   MAX(IF(q=CEIL(0.95*samples),queue_ms,NULL)) queue_p95_ms,
                   MAX(IF(e=CEIL(0.95*samples),elapsed_ms,NULL)) elapsed_p95_ms
            FROM ranked GROUP BY kind ORDER BY kind
        """)
        result = cur.fetchall()
    print(json.dumps({"backlog":backlog,"last_24h":result}, default=int, indent=2))


if __name__ == "__main__":
    main()
