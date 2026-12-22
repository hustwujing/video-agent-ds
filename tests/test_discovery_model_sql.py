"""Offline SQL call contracts. Real plan and race checks live in check_v6_sql_budget."""
from contextlib import nullcontext
import unittest
from unittest.mock import Mock, patch

from shared import db, discovery_models as models
from shared.errors import Cancelled, Failure


class DiscoverySQL(unittest.TestCase):
    def test_active_success_writes_once(self):
        cur = Mock(rowcount=1)
        with patch.object(db, 'tx', return_value=nullcontext(cur)):
            models.receipt('j', 'r', result={'ok': True})
        cur.execute.assert_called_once()
        sql, args = cur.execute.call_args.args
        self.assertIn("FORCE INDEX(uk_discovery_request)", sql)
        self.assertIn("WHERE job_id=%s AND request_key=%s AND (state IN ('started','unknown')", sql)
        self.assertEqual(args, (db.encode({'ok': True}), 'j', 'r'))

    def test_success_uses_one_conditional_write_even_when_already_settled(self):
        cur = Mock(rowcount=0)
        with patch.object(db, 'tx', return_value=nullcontext(cur)) as transaction:
            models.receipt('j', 'r', result='first')
        transaction.assert_called_once_with()
        cur.execute.assert_called_once()
        sql, args = cur.execute.call_args.args
        self.assertIn("response=%s,error=IF(state='expired_unknown',error,NULL),"
                      "state=IF(state='expired_unknown',state,'completed')", sql)
        self.assertIn("OR (state='expired_unknown' AND response IS NULL)", sql)
        self.assertEqual(args, (db.encode('first'), 'j', 'r'))

    def test_late_failure_never_appends_or_reopens(self):
        for effect, expected in (('unknown', 'unknown'), ('none', 'failed')):
            cur = Mock(rowcount=0)
            with patch.object(db, 'tx', return_value=nullcontext(cur)):
                models.receipt('j', 'r', failure=Failure('test','test','test',side_effect_state=effect))
            cur.execute.assert_called_once()
            sql, args = cur.execute.call_args.args
            self.assertIn("state IN ('started','unknown')", sql)
            self.assertEqual(args[0], expected)
            self.assertIn("state=%s,response=NULL,error=%s", sql)
            self.assertEqual(args[2:], ('j', 'r'))
            self.assertEqual(db.decode(args[1])['side_effect_state'], effect)

    def test_lost_or_cancelled_job_stops_at_parent_bound_projection(self):
        for row, signal in ((None, db.LeaseLost), (dict(kind='image_search', status='running',
                                                      cancel_requested=True, payload=None), Cancelled)):
            cur = Mock()
            cur.fetchone.side_effect = [{'conversation_id':'parent'}, {'id':'parent'}, row]
            with patch.object(db, 'tx', return_value=nullcontext(cur)), self.assertRaises(signal):
                models.reserve(dict(id='j', lease='l', conversation_id='untrusted'), 'responses', {'max_tokens':1})
            lookup, parent, locked = cur.execute.call_args_list
            self.assertIn('SELECT conversation_id FROM media_jobs', lookup.args[0])
            self.assertIn('FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE', parent.args[0])
            self.assertEqual(parent.args[1], ('parent',))
            self.assertIn("SELECT kind,status,cancel_requested,IF(kind='reference_analyze',payload,NULL) AS payload",
                          locked.args[0])
            self.assertIn('WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0 '
                          'AND conversation_id=%s FOR UPDATE', locked.args[0])
            self.assertEqual(locked.args[1], ('j','l','parent'))
