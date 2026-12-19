import json
import unittest

from shared.agent_stream import ChatStream


def frame(delta=None, reason=None):
    return ('data: ' + json.dumps({'choices': [{'index': 0, 'delta': delta or {},
        'finish_reason': reason}]}, ensure_ascii=False) + '\r\n\r\n').encode()


class Stream(unittest.TestCase):
    def decoder(self, **kwargs):
        return ChatStream(maximum_event_bytes=1024, maximum_events=8, maximum_output_bytes=1024, **kwargs)

    def test_split_utf8_and_private_reasoning_only_visible_content_returns(self):
        stream = self.decoder()
        body = frame({'reasoning_content': 'PRIVATE_NEVER_PERSIST', 'content': '你好'}) + frame(reason='stop')
        for byte in body:stream.feed(bytes([byte]))
        self.assertEqual(stream.answer(), '你好')
        self.assertEqual(stream.finish_reason, 'stop')
        self.assertNotIn('PRIVATE_NEVER_PERSIST', repr(vars(stream)))

    def test_missing_terminal_done_and_eof_are_not_completion(self):
        for ending in (b'', b'data: [DONE]\n\n'):
            stream = self.decoder()
            try:
                stream.feed(frame({'content': 'partial'}) + ending)
                stream.answer()
            except ValueError:pass
            else:self.fail('No explicit finish_reason was accepted as complete')

    def test_terminal_fact_survives_invalid_or_truncated_content(self):
        for reason in ('length', 'content_filter', 'stop'):
            stream = self.decoder()
            stream.feed(frame(reason=reason))
            self.assertEqual(stream.finish_reason, reason)
            with self.assertRaises(ValueError):stream.answer()

    def test_limits_apply_to_comments_lines_events_and_visible_bytes(self):
        for body in (b':' + b'x' * 1025, b'data: ' + b'x' * 1025,
                     frame({'content': 'x'}) * 9,
                     frame({'content': 'x' * 600}) * 2):
            stream = self.decoder()
            with self.assertRaises(ValueError):stream.feed(body)

    def test_invalid_multichoice_error_and_finish_reason_fail_closed(self):
        for payload in ({'error': {'code': 'rejected'}}, {'choices': [{}]},
                        {'choices': [{'index': 1, 'delta': {'content': 'other'}}]},
                        {'choices': [{'index': 0, 'finish_reason': 'tool_calls'}]}):
            stream = self.decoder()
            with self.assertRaises(ValueError):
                stream.feed(('data: ' + json.dumps(payload) + '\n\n').encode())


if __name__ == '__main__':unittest.main()
