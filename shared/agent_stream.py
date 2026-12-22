"""Bounded Chat SSE decoder; retains visible output and terminal facts only."""
import json


def reported_usage(usage):
    """Counts explicitly reported in a Chat response, never inferred from bytes."""
    if not isinstance(usage, dict):
        return {}
    counts = {}
    details = usage.get('completion_tokens_details')
    for key, source, name in (('output_tokens', usage, 'completion_tokens'),
                              ('reasoning_tokens', details, 'reasoning_tokens')):
        count = source.get(name) if isinstance(source, dict) else None
        if type(count) is int and 0 <= count <= 2**31:
            counts[key] = count
    return counts


class ChatStream:
    def __init__(self, *, maximum_event_bytes, maximum_events, maximum_output_bytes):
        self.maximum_event_bytes = maximum_event_bytes
        self.maximum_events = maximum_events
        self.maximum_output_bytes = maximum_output_bytes
        self.pending = bytearray()
        self.data = bytearray()
        self.output = bytearray()
        self.events = 0
        self.usage = {}
        self.finish_reason = None

    def feed(self, chunk):
        # Caller reads at most 16 KiB per chunk and enforces a total wire budget.
        self.pending.extend(chunk)
        while not self.finish_reason and (end := self.pending.find(b'\n')) >= 0:
            line = bytes(self.pending[:end]).rstrip(b'\r')
            del self.pending[:end + 1]
            if len(line) > self.maximum_event_bytes:
                raise ValueError('child_stream_line_limit')
            if not line:
                if self.data:
                    raw = bytes(self.data)
                    self.data.clear()
                    self.event(raw)
            elif line.startswith(b'data:'):
                self.data.extend(line[5:].lstrip(b' '))
                self.data.extend(b'\n')
                if len(self.data) > self.maximum_event_bytes:
                    raise ValueError('child_stream_event_limit')
            elif line.startswith(b'event:') and line[6:].strip() == b'error':
                raise ValueError('child_stream_error_event')
        if self.finish_reason:
            self.pending.clear()
            self.data.clear()
        elif len(self.pending) > self.maximum_event_bytes:
            raise ValueError('child_stream_line_limit')

    def event(self, raw):
        self.events += 1
        if self.events > self.maximum_events:
            raise ValueError('child_stream_event_count_limit')
        if raw.strip() == b'[DONE]':
            raise ValueError('child_stream_missing_finish_reason')
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('error'):
            raise ValueError('child_stream_error_event')
        if 'usage' in data:
            self.usage.update(reported_usage(data['usage']))
        choices = data.get('choices')
        if choices == [] and isinstance(data.get('usage'), dict):
            return
        if not isinstance(choices, list) or len(choices) != 1:
            raise ValueError('child_stream_choice_count')
        choice = choices[0]
        if not isinstance(choice, dict) or type(choice.get('index')) is not int or choice['index'] != 0:
            raise ValueError('child_stream_choice_identity')
        reason = choice.get('finish_reason')
        if reason is not None:
            if reason not in {'stop', 'length', 'content_filter'}:
                raise ValueError('child_stream_finish_reason')
            # Save the external terminal fact before inspecting local content.
            self.finish_reason = reason
        delta = choice.get('delta') or {}
        if not isinstance(delta, dict):
            raise ValueError('child_stream_delta_type')
        content = delta.get('content')
        if content is not None:
            if not isinstance(content, str):
                raise ValueError('child_stream_content_type')
            encoded = content.encode('utf-8')
            if len(self.output) + len(encoded) > self.maximum_output_bytes:
                raise ValueError('child_stream_output_limit')
            self.output.extend(encoded)

    def answer(self):
        if self.finish_reason != 'stop':
            raise ValueError('child_stream_missing_or_incomplete_output')
        answer = self.output.decode('utf-8')
        if not answer.strip():
            raise ValueError('child_stream_empty_output')
        return answer
