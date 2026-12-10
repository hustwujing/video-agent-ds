"""Normalize stored media API URLs for the deployed application subpath."""

from shared import db


def migrate():
    changed={}
    with db.tx() as cur:
        for table in ('conversation_events','turns'):
            cur.execute("UPDATE "+table+" SET payload=CAST(REPLACE(CAST(payload AS CHAR),"
                        "'\"/api/conversations/','\"./api/conversations/') AS JSON) "
                        "WHERE CAST(payload AS CHAR) LIKE %s",('%"/api/conversations/%',))
            changed[table]=cur.rowcount
        for table in ('conversation_events','turns'):
            cur.execute("SELECT COUNT(*) AS n FROM "+table+" WHERE CAST(payload AS CHAR) LIKE %s",
                        ('%"/api/conversations/%',))
            if cur.fetchone()['n']:
                raise RuntimeError('Stored root-relative media URLs remain in '+table)
    print('Media URLs normalized:',changed)


if __name__=='__main__':migrate()
