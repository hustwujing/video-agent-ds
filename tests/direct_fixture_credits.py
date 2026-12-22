"""Seed only a new, explicitly authorized paid fixture. Ledger keys survive interruption."""
import os
import re

from shared import credit_ledger, db
from shared.credit_pricing import credit_units


def grant_for_case(owner_id, maximum, *, username=None):
    if os.environ.get('XIAOBAI_RUN_PAID_MATERIAL_SHOOT') != '1':
        raise RuntimeError('Paid fixture grant disabled')
    if type(maximum) is not int or not 1 <= maximum <= 100000:
        raise ValueError('Invalid approved fixture ceiling')
    if not isinstance(owner_id, str) or not re.fullmatch('[0-9a-f]{32}', owner_id):
        raise ValueError('Invalid fixture account')
    material = 'real-material-' + owner_id[:12]
    if username is None:
        username = material
    if username != material and not re.fullmatch('real-v6-[a-f0-9]{16}', username):
        raise ValueError('Invalid owned canary name')
    with db.tx() as cur:
        cur.execute("""SELECT username, password_hash='unused' AS synthetic FROM accounts
                       WHERE id=%s AND is_deleted=0 AND ctime>=NOW(6)-INTERVAL 10 MINUTE
                       LIMIT 1 FOR UPDATE""", (owner_id,))
        row = cur.fetchone()
        if not row or row['username'] != username or bool(row['synthetic']) != (username == material):
            raise RuntimeError('Expected the original newly created fixture account')
        return credit_ledger.grant(cur, owner_id, 'direct-fixture-grant', units=credit_units(maximum),
                                   actor='direct-canary', evidence='fixture-' + owner_id)
