"""Offline tests of the live-case direct upload adapter. No sockets or SQL."""
from hashlib import sha256
import time
import unittest
from unittest.mock import Mock, call, patch

import live_attachment as direct


AID, OID = 'a' * 32, 'b' * 32


def plan(size):
    url = (direct.BOSS_PUBLIC + '/owned/uploads/direct/' + OID +
           '?uploadId=original&X-Amz-SignedHeaders=content-length%3Bhost' +
           '&X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=' + 'c'*64)
    parts = [dict(part_number=i, size=min(direct.PART, size-start), headers={},
                  url=url+'&partNumber='+str(i)) for i, start in enumerate(range(0, size, direct.PART), 1)]
    return dict(id=AID, part_size=direct.PART, expires_at=int(time.time()) + 120, parts=parts)


class DirectAttachment(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(direct, 'PART', 4))
        self.send = self.enterContext(patch.object(direct, 'exchange'))
        self.receipts = []

    def upload(self, body=b'abcdef', *, prepared=None, commit=None):
        self.plan = plan(len(body)) if prepared is None else prepared
        self.control = Mock(side_effect=[self.plan, commit or dict(id=AID, name=AID+'-owned')])
        return direct.upload('owned', body, control=self.control, remaining=lambda: 10,
                             save=lambda row: self.receipts.append(dict(row)))

    def test_only_control_metadata_and_original_part_bytes(self):
        self.assertEqual(self.upload(), AID)
        self.assertEqual(self.control.call_args_list, [
            call('prepare', {'name':'owned', 'size':6}), call('commit', {'id':AID})])
        self.assertEqual(self.send.call_args_list, [call(part['url'], 'PUT', data, 4096)
                         for part, data in zip(self.plan['parts'], (b'abcd',b'ef'), strict=True)])
        last = self.receipts[-1]
        self.assertEqual((last['asset_id'], last['object_id'], last['confirmed_parts']), (AID, OID, 2))
        self.assertEqual(last['sha256'], sha256(b'abcdef').hexdigest())
        self.assertEqual(last['phase'], 'verified')
        for sensitive in ('X-Amz', direct.BOSS_PUBLIC, 'uploadId', 'abcdef'):
            self.assertNotIn(sensitive, str(self.receipts))

    def test_empty_uses_no_put_and_requires_same_commit(self):
        self.assertEqual(self.upload(b''), AID)
        self.send.assert_not_called()
        self.assertEqual(self.receipts[-1]['part_count'], 0)
        with self.assertRaises(ValueError):
            self.upload(b'', commit=dict(id=OID, name=OID+'-owned'))
        self.assertEqual(self.receipts[-1]['phase'], 'committing')

    def test_entire_plan_must_be_valid_before_first_byte(self):
        for old, new in ((OID,AID), ('original','other'), ('partNumber=2','partNumber=1'),
                         ('partNumber=2','partNumber=2&partNumber=2'),
                         ('content-length%3Bhost','host'), ('https://','http://'),
                         (direct.BOSS_PUBLIC,direct.BOSS_PUBLIC+'@elsewhere.invalid')):
            with self.subTest(old=old):
                prepared = plan(6)
                tail = prepared['parts'][-1]
                tail['url'] = tail['url'].replace(old,new)
                with self.assertRaises(ValueError):
                    self.upload(prepared=prepared)
                self.assertEqual(self.control.call_count, 1)
                self.send.assert_not_called()

    def test_lost_put_retains_original_identity_and_never_retries(self):
        self.send.side_effect = [b'', TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.upload()
        last = self.receipts[-1]
        self.assertEqual((last['upload_id'],last['phase'],last['confirmed_parts']), (AID,'submitting_part',1))
        self.assertEqual((self.control.call_count, self.send.call_count), (1,2))

    def test_lost_commit_never_resends(self):
        with self.assertRaises(TimeoutError):
            self.upload(commit=TimeoutError())
        self.assertEqual(self.receipts[-1]['phase'], 'committing')
        self.assertEqual((self.control.call_count, self.send.call_count), (2,2))


class ManagedTransport(unittest.TestCase):
    def test_does_not_forward_cookies_or_follow_redirects(self):
        url = plan(1)['parts'][0]['url']
        with patch('http.client.HTTPSConnection') as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 307
            with self.assertRaisesRegex(RuntimeError, '307'):
                direct.exchange(url, 'PUT', b'x', 4096)
            connection.request.assert_called_once_with('PUT', url[len(direct.BOSS_PUBLIC):], body=b'x')
            connection.close.assert_called_once()
            response.read.assert_not_called()

    def test_bounds_download_even_on_200(self):
        url = plan(1)['parts'][0]['url']
        with patch('http.client.HTTPSConnection') as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'12345'
            with self.assertRaisesRegex(RuntimeError, 'byte bound'):
                direct.exchange(url, 'GET', None, 4)
            response.read.assert_called_once_with(5)
