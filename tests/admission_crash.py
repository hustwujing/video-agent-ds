"""Stop one owned child at the actual transaction boundary, before a caller gets a reply."""
import json
import multiprocessing
import os
import signal
import sys
import threading
from unittest.mock import patch

from pymysql.cursors import DictCursor

from shared import credit_ledger, db, media_queue, telemetry
from sql_case_capture import Profile


def _submit(case, point, sender, release):
    profile = sys.getprofile()
    if not isinstance(profile, Profile) or profile.database != case.name.encode():
        raise RuntimeError('Child did not inherit the owned SQL profile')
    before = profile.statements
    original = DictCursor.execute
    enqueue = media_queue.enqueue
    freeze = credit_ledger.freeze
    commit = db.BudgetConnection.commit
    transaction = None
    steps = []

    def checkpoint(name):
        steps.append(name)
        if point != name:
            return
        if (sys.getprofile() is not profile or profile.foreign or profile.tools or profile.external
                or threading.active_count() != 1 or not 0 < profile.statements - before <= 1000):
            raise RuntimeError('Missing child SQL or routing evidence')
        sender.send_bytes(json.dumps([os.getpid(), case.aid, steps, profile.statements - before]).encode())
        # Keep the exact transaction open until the parent observes this window.
        release.poll(15)
        os._exit(91)

    def execute(cur, sql, *args, **kwargs):
        nonlocal transaction
        if isinstance(sql, str) and sql.startswith("UPDATE approvals SET status='consumed'"):
            if transaction or args[0][1] != case.aid:
                raise AssertionError('Unexpected approval update')
            transaction = cur.connection
            checkpoint('before_approval')
            result = original(cur, sql, *args, **kwargs)
            if result != 1:
                raise AssertionError('Approval was not consumed')
            checkpoint('after_approval')
            return result
        return original(cur, sql, *args, **kwargs)

    def queue(cur, job):
        if cur.connection is not transaction or job['owner_id'] != case.uid:
            raise AssertionError('Queue write is outside the checkout transaction')
        checkpoint('before_queue')
        result = enqueue(cur, job)
        checkpoint('after_queue')
        return result

    def hold(cur, owner, key, **kwargs):
        if cur.connection is not transaction or key != 'direct.' + case.aid:
            raise AssertionError('Freeze is outside the checkout transaction')
        checkpoint('before_freeze')
        result = freeze(cur, owner, key, **kwargs)
        if not result.posted:
            raise AssertionError('No first freeze was posted')
        checkpoint('after_freeze')
        return result

    def complete(conn):
        if conn is not transaction:
            return commit(conn)
        checkpoint('before_commit')
        result = commit(conn)
        checkpoint('after_commit')
        return result

    with patch.object(DictCursor, 'execute', execute), patch.object(media_queue, 'enqueue', queue), \
            patch.object(credit_ledger, 'freeze', hold), patch.object(db.BudgetConnection, 'commit', complete):
        case.submit()
    raise AssertionError('Selected checkout boundary was not reached')


def interrupt(case, point):
    ctx = multiprocessing.get_context('fork')
    steps = ['before_approval', 'after_approval', 'before_queue', 'after_queue',
             'before_freeze', 'after_freeze', 'before_commit', 'after_commit']
    receiver, sender = ctx.Pipe(duplex=False)
    release, held = ctx.Pipe(duplex=False)
    with receiver, sender, release, held:
        child = ctx.Process(target=_submit, args=(case, point, sender, release))
        child.start()
        try:
            sender.close()
            release.close()
            case.assertTrue(receiver.poll(12), 'Timed out waiting for the selected checkout boundary')
            pid, approval, path, statements = json.loads(receiver.recv_bytes(1024))
            case.assertEqual((pid, approval, path), (child.pid, case.aid, steps[:steps.index(point)+1]))
            case.assertTrue(0 < statements <= 1000)
            case.assertTrue(child.is_alive())
        finally:
            if child.is_alive():
                child.kill()
            child.join(5)
            code = child.exitcode
            child.close()
        case.assertEqual(code, -signal.SIGKILL)
        telemetry.event('admission.child_exit', injection_point=case._testMethodName,
                        operation=point, error_code='checkout_child_killed', error_phase='execution',
                        reason='checkout_child_killed', exit_code=code, child_pid=pid, result_count=statements,
                        approval_id=approval, turn_id=case.turn['id'], conversation_id=case.cid)
