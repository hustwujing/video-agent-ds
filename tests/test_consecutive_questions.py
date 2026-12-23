"""Offline checks for folding consecutive single ask_user calls into one question group."""
import unittest
from unittest.mock import MagicMock

from shared import db, interactions
from shared.errors import WorkspaceChanged


CID, TID, WORKSPACE = 'c' * 32, 'd' * 32, 'a' * 64


def choice(title, gate_type='clarify_choice', size=2):
    return interactions.normalize(dict(gate_type=gate_type, title=title,
        options=[dict(id=str(i), label=f'选项{i}') for i in range(size)]))


def active(index, content, **fields):
    return dict(dict(gate_id=str(index) * 32, state='pending', revision=1, turn_id=TID,
                     workspace_version=WORKSPACE, expired=0, content=db.encode(content)), **fields)


def extend(rows, question):
    return interactions._extend_questions(rows, CID, TID, WORKSPACE, str(len(rows)+1) * 32, question)


class ConsecutiveQuestions(unittest.TestCase):
    def test_stable_order_group_and_limits(self):
        rows = [active(1, choice('画幅', size=3))]
        for i, title in enumerate(('色调', '主题', '风格'), start=2):
            question = choice(title, size=3)
            group = extend(rows, question)
            self.assertEqual(group['member_ids'], [str(n)*32 for n in range(1, i+1)])
            if i > 2:
                self.assertEqual(group['question_group'], db.decode(rows[0]['content'])['question_group'])
            for row in rows:
                row['content'] = db.encode({**db.decode(row['content']), **group})
            rows.append(active(i, {**question, **group}))
        with self.assertRaisesRegex(ValueError, '4'):
            extend(rows, choice('更多'))
        with self.assertRaisesRegex(ValueError, '12'):
            extend([active(1, choice('方向', size=11))], choice('时长'))

    def test_non_independent_cards_and_size_fail_closed(self):
        first = choice('风格', 'style_select')
        other = choice('角色', 'catalog_assets')
        self.assertIsNotNone(extend([active(1, first)], other))
        with self.assertRaisesRegex(ValueError, '重复'):
            extend([active(1, first)], choice('风格'))
        for left, right in (('char:foo#one', 'char:foo#two'), ('asset:123', 'asset:123')):
            first['options'][0]['ref_token'] = left
            other['options'][0]['ref_token'] = right
            with self.assertRaisesRegex(ValueError, '重复'):
                extend([active(1, first)], other)
        first = dict(choice('参考图', 'reference_select'), research_group_id='b'*32)
        with self.assertRaisesRegex(ValueError, '重复'):
            extend([active(1, first)], dict(choice('参考视频', 'reference_select'), research_group_id='b'*32))
        with self.assertRaisesRegex(ValueError, '上限'):
            extend([active(1, dict(first, description='图'*11000))], dict(other, description='图'*11000))

    def test_keep_existing_replacement_and_explicit_group_rules(self):
        first, second = choice('主色'), choice('风格')
        for field in (dict(turn_id='f'*32), dict(state='refreshing', revision=2)):
            self.assertIsNone(extend([active(1, first, **field)], second))
        for separate in (dict(first, gate_type='script_confirm'), dict(first, gate_type='design_review'),
                         dict(first, options=[dict(id='original:demo', ref_token='original:demo')])):
            self.assertIsNone(extend([active(1, separate)], second))
            self.assertIsNone(extend([active(1, second)], separate))
        explicit = dict(question_group='b'*32, member_ids=['1'*32, '2'*32])
        with self.assertRaisesRegex(ValueError, '独立问题'):
            extend([active(1, dict(first, **explicit)), active(2, dict(second, **explicit))], choice('第三项'))

    def test_never_extend_expired_changed_or_partially_answered_groups(self):
        first, second = choice('画幅'), choice('声音')
        with self.assertRaises(WorkspaceChanged):
            extend([active(1, first, workspace_version='b'*64)], second)
        with self.assertRaisesRegex(ValueError, '过期'):
            extend([active(1, first, expired=1)], second)
        group = extend([active(1, first)], second)
        with self.assertRaisesRegex(ValueError, '独立问题'):
            extend([active(1, dict(first, **group))], choice('第三项'))

    def test_batched_events_maintain_shape_identity_and_sequence(self):
        cur = MagicMock()
        cur.fetchone.return_value = dict(next_seq=5, event_at=1000)
        cards = [active(1, choice('画幅')), active(2, choice('声音'))]
        result = dict(id='3'*32, revision=1, status='pending', question_group='e'*32,
                      member_ids=['1'*32, '2'*32, '3'*32], title='新问题')
        interactions._announce_extension(cur, CID, TID, cards, result)
        cur.executemany.assert_called_once()
        rows = cur.executemany.call_args.args[1]
        self.assertEqual([row[1] for row in rows], [5, 6, 7])
        self.assertEqual([row[3] for row in rows], ['interaction.updated']*2 + ['interaction.required'])
        self.assertEqual([row[5] for row in rows], result['member_ids'])
        for row in rows:
            self.assertEqual((row[0], row[2], row[4]), (CID, TID, 'interaction'))
            payload = db.decode(row[6])
            self.assertEqual(payload['id'], row[5])
            self.assertEqual(payload['member_ids'], result['member_ids'])
            self.assertEqual(payload.get('title'), '新问题' if row[1] == 7 else None)
        cur.changed_conversations.add.assert_called_once_with(CID)
        cur.reset_mock()
        self.assertEqual(db.approval_invalidated_events(cur, CID, ['1'*32]), [5])
        row, = cur.executemany.call_args.args[1]
        self.assertEqual(row[:6], (CID, 5, None, 'approval.invalidated', 'approval', '1'*32))
        self.assertEqual(db.decode(row[6])['status'], 'invalidated')
