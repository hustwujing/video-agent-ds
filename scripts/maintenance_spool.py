"""Private, disposable on-disk maps for offline scans. Never authoritative."""
from collections.abc import MutableMapping
from contextlib import contextmanager, closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile

from shared.settings import DATA


@contextmanager
def spool():
    with tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='maintenance-spool-') as folder:
        with closing(sqlite3.connect(Path(folder)/'scratch.sqlite')) as conn:
            conn.execute('PRAGMA cache_size=-4096')
            conn.execute('PRAGMA max_page_count=4194304')
            conn.execute('CREATE TABLE entries (bucket TEXT, key TEXT, value TEXT, PRIMARY KEY(bucket,key)) WITHOUT ROWID')
            yield lambda bucket: DiskMap(conn, bucket)


def _pack(value):
    # Preserve arbitrary nested user JSON. Type tags live outside its payload.
    dates = {}
    if isinstance(value, dict):
        dates = {k:v.isoformat() for k,v in value.items() if isinstance(v, datetime)}
        if dates:
            value = {k:v for k,v in value.items() if k not in dates}
    return json.dumps([value, dates])


def _unpack(data):
    value, dates = json.loads(data)
    if dates:
        value.update({k:datetime.fromisoformat(v) for k,v in dates.items()})
    return value


class DiskMap(MutableMapping):
    def __init__(self, conn, bucket):
        self.conn, self.bucket = conn, bucket

    def __len__(self):
        return self.conn.execute('SELECT COUNT(*) FROM entries WHERE bucket=?',(self.bucket,)).fetchone()[0]

    def __iter__(self):
        for row in self.conn.execute('SELECT key FROM entries WHERE bucket=? ORDER BY key',(self.bucket,)):
            key = json.loads(row[0])
            yield tuple(key) if isinstance(key,list) else key

    def __getitem__(self, key):
        row = self.conn.execute('SELECT value FROM entries WHERE bucket=? AND key=?',
                                (self.bucket,json.dumps(key))).fetchone()
        if not row:
            raise KeyError(key)
        return _unpack(row[0])

    def __setitem__(self, key, value):
        self.conn.execute('INSERT OR REPLACE INTO entries(bucket,key,value) VALUES(?,?,?)',
                          (self.bucket,json.dumps(key),_pack(value)))

    def __delitem__(self, key):
        if not self.conn.execute('DELETE FROM entries WHERE bucket=? AND key=?',
                                 (self.bucket,json.dumps(key))).rowcount:
            raise KeyError(key)
