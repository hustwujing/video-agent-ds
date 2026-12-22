"""Single reviewed provider statement. No user credit operations. See deploy/providers/direct-bills.md."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shared import db, direct_bills as bills
from shared.direct_bills import Refused, require
from shared.errors import OperationError
from shared.storage_budget import require_data_path


TRUST = ROOT / '.data/config/direct-bill-reviewers.json'
MAX_DOCUMENT = 16 * 1024**2


def _private(path, maximum, *, hash_only=False):
    path = Path(path).absolute()
    require(path.resolve(strict=True) == path, 'unsafe_path')
    require_data_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077 and info.st_nlink == 1
                and info.st_uid in (0, os.geteuid()) and 0 < info.st_size <= maximum, 'unsafe_file')
        if hash_only:
            digest = hashlib.sha256()
            left = info.st_size
            while left:
                part = source.read(min(left, 131072))
                require(part, 'document_changed')
                digest.update(part)
                left -= len(part)
            result = digest.hexdigest()
        else:
            result = source.read(info.st_size)
            require(len(result) == info.st_size, 'document_changed')
        require(not source.read(1) and info.st_ctime_ns == os.fstat(fd).st_ctime_ns, 'document_changed')
        return result


def approval(data, approved, signature):
    """Verify the operator attestation outside SQL. No caller-selected trust store or signing key."""
    require(bills.digest(data) == approved, 'approval_digest_mismatch')
    entries = bills.decode(_private(TRUST, bills.MAX_MANIFEST))
    require(type(entries) is list and 1 <= len(entries) <= 64, 'reviewer_policy')
    original = data['original']
    matching = []
    for row in entries:
        require(type(row) is dict and set(row) == {'reviewer', 'provider', 'region', 'account_scope', 'public_key'}
                and bills._matches('[0-9a-f]{64}', row['public_key']), 'reviewer_policy')
        if row['reviewer'] == data['reviewer'] and all(row[k] == original[k] for k in ('provider', 'region', 'account_scope')):
            matching.append(row['public_key'])
    require(len(matching) == 1, 'unauthorized_reviewer')
    detached = _private(signature, 64)
    require(len(detached) == 64, 'bad_signature')
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(matching[0]))
        key.verify(detached, ('direct-bill/v1:' + approved).encode('ascii'))
    except (InvalidSignature, ValueError):
        raise Refused('bad_signature') from None

    def fence(cur, current):
        require(bills.digest(current) == approved, 'approval_digest_mismatch')
        cur.execute('SELECT DATABASE() AS db_name, UNIX_TIMESTAMP() AS now_s')
        clock = cur.fetchone()
        require(clock['db_name'] == os.environ.get('XIAOBAI_DB_NAME'), 'wrong_database')
        require(current['valid_from'] <= clock['now_s'] < current['valid_until'], 'approval_expired')
        return True

    return fence


def _snapshot(cur):
    cur.execute('SET SESSION lock_wait_timeout=3, max_execution_time=3000')
    cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')


def run(args, stream):
    require(os.environ.get('XIAOBAI_DB_NAME'), 'explicit_database_required')
    account = args.account_scope
    if args.pending or args.inspect is not None:
        require(not args.document and not args.signature, 'arguments')
        require(args.pending or args.after is None and args.limit is None, 'arguments')
        with db.tx() as cur:
            _snapshot(cur)
            if args.pending:
                result = bills.pending(cur, account, after=0 if args.after is None else args.after,
                                       limit=50 if args.limit is None else args.limit)
                return dict(mode='pending', ok=True, **result)
            return dict(mode='inspect', ok=True, **bills.inspect(cur, account, args.inspect))
    require(args.after is None and args.limit is None and args.document
            and bool(args.signature) == (args.apply is not None), 'arguments')
    data = bills.parse(stream.read(bills.MAX_MANIFEST+1), account)
    require(_private(args.document, MAX_DOCUMENT, hash_only=True) == data['statement']['document_sha256'],
            'document_mismatch')
    digest = bills.digest(data)
    posted = False
    if args.apply is not None:
        fence = approval(data, args.apply, args.signature)
        with db.tx() as cur:
            cur.execute('SET SESSION innodb_lock_wait_timeout=3, lock_wait_timeout=3, max_execution_time=3000')
            posted = bills.reconcile(cur, data, authorize=fence)
    # Confirm committed state in a fresh read-only transaction, including on
    # idempotent replay. A failed verification is never proof of rollback.
    with db.tx() as cur:
        _snapshot(cur)
        exists = bills.reconcile(cur, data)
    mode = 'apply' if args.apply is not None else 'verify' if args.verify else 'preview'
    return dict(mode=mode, ok=mode == 'preview' or exists, recorded=exists, posted=posted,
                reviewer_signature_checked=args.apply is not None, digest=digest)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused('arguments')


def main(argv=None, stream=None):
    parser = _Parser(allow_abbrev=False, description='Operator only. Explicit DB required. Default read-only preview. '
                     'One reviewed JSON line on stdin and a private original document. '
                     'Writes only original provider cost. On failure verify the exact statement before resuming.')
    parser.add_argument('--account-scope', required=True, help='exact original billing scope')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--pending', action='store_true', help='list one private page, no writes')
    actions.add_argument('--inspect', metavar='SUBMISSION_TRACE', help='read original and cost, no writes')
    actions.add_argument('--verify', action='store_true', help='ledger comparison only, no signature check or writes')
    actions.add_argument('--apply', metavar='APPROVED_DIGEST', help='append this approved charge or reversal')
    parser.add_argument('--after', type=int, help='pending cursor')
    parser.add_argument('--limit', type=int, help='pending page size 1..100')
    parser.add_argument('--document', help='private original statement file')
    parser.add_argument('--signature', help='private detached reviewer signature, required for apply')
    writing = False
    try:
        args = parser.parse_args(argv)
        writing = args.apply is not None
        result = run(args, stream or sys.stdin.buffer)
    except (Refused, OperationError) as error:
        code = error.args[0] if isinstance(error, Refused) else error.failure.code
        result = dict(ok=False, error=code, verify_original=writing)
    except Exception as error:
        result = dict(ok=False, error='operation_failed', category=type(error).__name__, verify_original=writing)
        if error.args and type(error.args[0]) is int and 0 < error.args[0] < 100000:
            result['errno'] = error.args[0]
    print(json.dumps(result, sort_keys=True))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
