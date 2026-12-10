"""Summarize media backlog and per-kind time from enqueue to completion."""
import json
from collections import defaultdict

from shared import db


def p95(values):
    return sorted(values)[(95 * len(values) + 99) // 100 - 1] if values else None


def main():
    with db.tx() as cur:
        cur.execute("SELECT kind,status,COUNT(*) AS jobs FROM media_jobs WHERE is_deleted=0 AND status IN ('queued','running') "
                    "GROUP BY kind,status ORDER BY kind,status")
        backlog = cur.fetchall()
        cur.execute("SELECT kind,TIMESTAMPDIFF(MICROSECOND,created_at,started_at)/1000 AS queue_ms, "
                    "TIMESTAMPDIFF(MICROSECOND,started_at,finished_at)/1000 AS elapsed_ms FROM media_jobs "
                    "WHERE is_deleted=0 AND finished_at > NOW(6)-INTERVAL 24 HOUR AND created_at IS NOT NULL AND started_at IS NOT NULL")
        samples = defaultdict(list)
        for row in cur:
            samples[row["kind"]].append((int(row["queue_ms"]), int(row["elapsed_ms"])))
    print(json.dumps({"backlog": backlog, "last_24h": [
        {"kind": name, "samples": len(values), "queue_p95_ms": p95([wait for wait, _ in values]),
         "elapsed_p95_ms": p95([elapsed for _, elapsed in values])}
        for name, values in sorted(samples.items())
    ]}, indent=2))


if __name__ == "__main__":
    main()
