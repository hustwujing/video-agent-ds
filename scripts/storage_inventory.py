"""Report referenced and potentially reclaimable content-addressed objects."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import re

from shared import db
from shared.objects import ObjectStore


def referenced():
    refs = set()

    def visit(value):
        if isinstance(value, dict):
            sha = value.get("sha256")
            if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha):
                refs.add(sha)
            else:
                for nested in value.values():
                    visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
        for statement in ("SELECT checkpoint,workspace FROM conversations",
                          "SELECT object_ref FROM assets",
                          "SELECT draft_workspace FROM media_jobs WHERE status IN ('queued','running')"):
            cur.execute(statement)
            for row in cur:
                for value in row.values():
                    visit(db.decode(value))
    return refs


def objects(store):
    if store.bucket:
        paginator = store.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=store.bucket, Prefix="sha256/"):
            for item in page.get("Contents", []):
                yield item["Key"].rsplit("/", 1)[-1], item["Size"], item["LastModified"]
    else:
        for path in (store.local / "sha256").glob("*/*"):
            if path.is_file() and not path.is_symlink():
                stat = path.stat()
                yield path.name, stat.st_size, datetime.fromtimestamp(stat.st_mtime, timezone.utc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-age-days", type=int, default=7)
    age = parser.parse_args().min_age_days
    if age < 1:
        parser.error("minimum age must be at least one day")
    cutoff = datetime.now(timezone.utc) - timedelta(days=age)
    refs = referenced()
    seen = set()
    totals = {label: {"count": 0, "bytes": 0} for label in ("referenced", "young_unreferenced", "candidates")}
    for key, size, modified in objects(ObjectStore()):
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            continue
        seen.add(key)
        label = "referenced" if key in refs else "young_unreferenced" if modified > cutoff else "candidates"
        totals[label]["count"] += 1
        totals[label]["bytes"] += size
    print(json.dumps({"mode": "report_only", "min_age_days": age,
                      "missing_references": len(refs - seen), **totals}, indent=2))


if __name__ == "__main__":
    main()
