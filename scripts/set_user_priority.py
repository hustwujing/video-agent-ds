"""Preview or set one user's message priority. No client can self-elevate."""
import argparse
import json

from shared import db
from shared.priority_cache import stage_user


def set_priority(uid, priority):
    if priority not in (0, 1):
        raise ValueError('Priority must be 0 or 1')
    with db.tx() as cur:
        cur.execute('SELECT id FROM accounts WHERE id=%s AND is_deleted=0 FOR UPDATE', (uid,))
        if not cur.fetchone():
            raise ValueError('User not found')
        cur.execute('UPDATE accounts SET message_priority=%s,priority_version=priority_version+1 '
                    'WHERE id=%s AND is_deleted=0', (priority, uid))
        cur.execute('SELECT id,username,message_priority,priority_version FROM accounts WHERE id=%s AND is_deleted=0', (uid,))
        result = cur.fetchone()
        stage_user(cur, uid, result['message_priority'], result['priority_version'])
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user-id', required=True)
    parser.add_argument('--priority', type=int, choices=(0, 1), required=True)
    parser.add_argument('--apply', action='store_true', help='Commit this one user update; default is preview')
    args = parser.parse_args()
    with db.tx() as cur:
        cur.execute('SELECT id,username,message_priority,priority_version FROM accounts WHERE id=%s AND is_deleted=0', (args.user_id,))
        row = cur.fetchone()
    if not row:
        raise SystemExit('User not found')
    print(json.dumps({'applied': args.apply, 'current': set_priority(args.user_id, args.priority) if args.apply else row,
                      'requested_priority': args.priority}, ensure_ascii=False))
