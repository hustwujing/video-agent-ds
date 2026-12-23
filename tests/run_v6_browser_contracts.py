"""Real Chromium, controlled loopback API; no Agent, SQL or cloud calls.

Each invocation owns one static server and one bounded Node process. Raw merged
stdout/stderr is preserved before parsing and forwarded unchanged to the outer
collector. Checkpoints are emitted by actual executed JS assertions, not inferred
from the final business summary. No automatic retry is performed.
"""
import argparse
from contextlib import contextmanager
from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.real_machine_acceptance import REQUIRED_CHECKS
from scripts.real_machine_hooks import DirectToolEvidence
from scripts.run_real_machine_cases import capture
from scripts.process_evidence_files import RawEvidence

OUTPUT_LIMIT = 256 * 1024
TIMEOUT = 120
SPECS = {
    'interaction_group_independent_choices': ('check_interaction_group_client.cjs', 4, 60),
    'image_video_post_exact_scope_double_submit_and_stale_confirmation': ('check_media_scope_client.cjs', 4, 50),
    'chat_video_duration': ('check_chat_video_duration.cjs', 0, 50),
    'library_upload_wait': ('check_library_upload_wait.cjs', 5, 30),
    'chat_file_previews': ('check_chat_file_previews.cjs', 0, 120),
    'delivery_links': ('check_delivery_links_client.cjs', 0, 80),
    'provider_partial_progress': ('check_vision_progress_client.cjs', 0, 80),
    'library_preview_scope': ('check_library_preview_scope.cjs', 0, 40),
    'v6_storyboard_browser_contract': ('check_v6_storyboard_client.cjs', 3, 80),
    'v6_reference_source_notice_browser_contract': ('check_v6_reference_message_client.cjs', 0, 30),
    'child_progress_revision_history': ('check_child_progress_client.cjs', 0, 40),
    'agent_settings_builtin_drafts': ('check_agent_settings_client.cjs', 8, 200),
    'image_settings_original_request_and_requote': ('check_image_settings_client.cjs', 3, 100),
    'video_settings_original_request_and_requote': ('check_video_settings_client.cjs', 2, 100),
    'take_history_original_inputs': ('check_take_history_client.cjs', 0, 50),
}
POLICIES = {
    'interaction_group_independent_choices': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'image_video_post_exact_scope_double_submit_and_stale_confirmation': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'video_settings_original_request_and_requote': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': [{
            'code': 'fixture_settings_transport_aborted', 'phase': 'browser_transport',
            'injection_point': 'original_video_settings_submit', 'min_count': 1, 'max_count': 1,
            'expected_data': {'submit_count': 1}}]},
    'take_history_original_inputs': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'chat_video_duration': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'library_upload_wait': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'chat_file_previews': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'delivery_links': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'provider_partial_progress': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'library_preview_scope': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'v6_storyboard_browser_contract': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'],
        'expected_errors': [{'code': 'fixture_reply_transport_aborted', 'phase': 'browser_transport',
            'injection_point': 'original_clarification_reply', 'min_count': 1, 'max_count': 1,
            'expected_data': {'submit_count': 1}}]},
    'v6_reference_source_notice_browser_contract': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'child_progress_revision_history': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'agent_settings_builtin_drafts': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': []},
    'image_settings_original_request_and_requote': {
        'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': [{
            'code': 'fixture_settings_transport_aborted', 'phase': 'browser_transport',
            'injection_point': 'original_image_settings_submit', 'min_count': 1, 'max_count': 1,
            'expected_data': {'submit_count': 1}}]},
}


class QuietStatic(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        fixture = self.server.download_fixture
        if fixture and self.path == fixture[0]:
            body = b'owned-download-fixture'
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Disposition', 'attachment; filename="result.mp4"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


class BoundedServer(ThreadingHTTPServer):
    """At most sixteen localhost static requests; API/SSE stay in Playwright."""
    daemon_threads = False
    block_on_close = True

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(*args, **kwargs)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        request.settimeout(5)
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


@contextmanager
def static_server(*, download_fixture=None):
    server = BoundedServer(('127.0.0.1', 0), partial(QuietStatic, directory=str(ROOT / 'frontend')))
    server.download_fixture = download_fixture
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .1}, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(6)
        if thread.is_alive():
            raise RuntimeError('Owned static server did not stop')


def read_transcript(raw, selector, execution_id):
    """Require exact original execution/check identity; duplicates fail closed."""
    if len(raw) > OUTPUT_LIMIT:
        raise ValueError('Browser transcript exceeds budget')
    checks = {}
    summaries = []
    for line in raw.decode('utf-8', errors='strict').splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # Unstructured failures remain in the complete outer capture.
        if not isinstance(row, dict):
            continue
        if row.get('event') == 'browser.contract.assertion':
            name = row.get('operation')
            if (row.get('execution_id') != execution_id or row.get('case') != selector
                    or row.get('outcome') != 'passed' or name not in REQUIRED_CHECKS or name in checks):
                raise ValueError('Conflicting browser assertion identity')
            checks[name] = row
        if row.get('case') == selector and 'passed' in row:
            summaries.append(row)
    if set(checks) != set(REQUIRED_CHECKS) or len(summaries) != 1 or summaries[0].get('passed') is not True:
        raise ValueError('Missing or unsuccessful original browser assertions')
    return checks, summaries[0]


def verify_check(name, checks, summary, selector):
    """Execute independent checks of the actual child's numeric observations."""
    row = checks[name]
    _, writes, max_reads = SPECS[selector]
    assert summary['fidelity'] == 'browser_contract'
    for key in ('model_calls', 'sql_calls', 'blocked_external_requests'):
        assert type(summary[key]) is int and summary[key] == 0, key
    assert type(summary['writes']) is int and summary['writes'] == writes
    assert type(summary['reads']) is int and 0 < summary['reads'] < max_reads
    if name == 'dedicated_tools_first':
        assert row['submit_count'] == 0 and row['result_count'] == summary['reads']
        return {'submit_count': 0, 'result_count': row['result_count']}
    if name == 'no_duplicate_side_effects':
        expected_results = (4 if selector == 'interaction_group_independent_choices' else
                            3 if selector == 'library_upload_wait' else
                            2 if selector == 'image_settings_original_request_and_requote' else 1)
        assert row['submit_count'] == writes and row['result_count'] == expected_results
        return {'submit_count': writes, 'result_count': expected_results}
    assert row['matched_count'] == 1
    if selector == 'interaction_group_independent_choices':
        assert row['conversation_id'] == 'a' * 32
        assert row['response_paths'] == [
            '/api/conversations/' + 'a' * 32 + '/interactions/' + gate * 32 + '/responses' for gate in '4213']
        assert row['distinct_requests'] == 4 and row['restored_count'] == 4
        assert row['first_focus_preserved'] is True and row['superseded_readonly'] is True
    elif selector == 'chat_video_duration':
        assert row['conversation_id'] == 'a'*32 and row['asset_id'] == 'b'*32
        assert row['duration_seconds'] == 1 and row['player_paths'] == 3
        assert row['before_play'] is True and row['refresh_preserved'] is True and row['reload_checked'] is True
    elif selector == 'library_upload_wait':
        assert row['upload_requests'] == 5 and row['accepted_files'] == 3
        assert row['manual_retry'] is True and row['no_duplicate_accepted'] is True and row['unknown_not_retried'] is True
    elif selector == 'chat_file_previews':
        assert row['conversation_id'] == 'a' * 32 and row['preview_checks'] == 8
        assert row['text_bytes'] == 65536 and row['reload_checked'] is True and row['close_aborts'] is True
    elif selector == 'delivery_links':
        assert row['conversation_id'] == 'a' * 32 and row['asset_id'] == 'b' * 32
        assert row['download_count'] == 1 and row['reload_checked'] is True
    elif selector == 'provider_partial_progress':
        assert row['job_id'] == 'partial' and row['failed_count'] == 2 and row['pending_count'] == 2
        assert row['reload_checked'] is True
    elif selector == 'v6_storyboard_browser_contract':
        assert row['gate_id'] == 'd' * 32 and row['result_revision'] == 1
        assert len(row['request_id']) == 32 and all(c in '0123456789abcdef' for c in row['request_id'])
    elif selector == 'library_preview_scope':
        assert row['conversation_id'] == 'a' * 32 and row['preview_conversation_id'] == 'b' * 32
        assert row['scope_checks'] == 4
    elif selector == 'child_progress_revision_history':
        assert row['conversation_id'] == 'child-progress' and row['child_task_id'] == 'task-b'
        assert row['child_revision'] == 1 and row['latest_sample_restore'] is True
        assert row['terminal_ignored_late'] is True
    elif selector == 'agent_settings_builtin_drafts':
        assert row['conversation_id'] == 'a' * 32 and row['builtin_count'] == 4
        assert row['replay_count'] == 2 and row['server_restore_checked'] is True and row['copy_only'] is True
    elif selector == 'image_settings_original_request_and_requote':
        assert row['conversation_id'] == 'a' * 32 and row['replay_count'] == 1
        assert str(uuid.UUID(row['request_id'])) == row['request_id']
        assert row['draft_restore_checked'] is True and row['requote_before_confirm'] is True
        assert row['actual_specs'] is True and row['mobile_checked'] is True
    elif selector == 'video_settings_original_request_and_requote':
        assert row['conversation_id'] == 'a' * 32 and row['replay_count'] == 1
        assert str(uuid.UUID(row['request_id'])) == row['request_id']
        assert row['draft_restore_checked'] is True and row['no_paid_confirmation'] is True
        assert row['mixed_values_checked'] is True and row['mobile_checked'] is True
    elif selector == 'image_video_post_exact_scope_double_submit_and_stale_confirmation':
        assert row['conversation_id'] == 'a' * 32
        assert row['approval_paths'] == [
            '/api/conversations/' + 'a' * 32 + '/approvals/' + gate * 32 + '/approved' for gate in ('1', '2', '4', '9')]
        assert row['stale_card_retained'] is True and summary['owned_server_closed'] is True
    elif selector == 'take_history_original_inputs':
        assert row['conversation_id'] == 'a' * 32 and row['version_checks'] == 4
        assert row['reload_checked'] is True and row['missing_not_fabricated'] is True and row['mobile_checked'] is True
    else:
        assert row['job_id'] == 'partial-video' and row['turn_id'] == 'original-turn'
    return {'matched_count': 1}


def invoke_browser(argv, env, output, evidence, *, timeout=TIMEOUT):
    sink = RawEvidence(output, OUTPUT_LIMIT)
    result = None
    try:
        result = capture(argv, env, timeout=timeout, output_limit=OUTPUT_LIMIT, raw_sink=sink)
    finally:
        metadata = sink.finish(stream_complete=result is not None and not result['timed_out'])
        (output.parent / 'capture.json').write_text(json.dumps(metadata, indent=2))
    raw = output.read_bytes()  # Capture enforces OUTPUT_LIMIT before persistence.
    sys.stdout.flush()
    sys.stdout.buffer.write(raw)
    if raw and not raw.endswith(b'\n'):
        sys.stdout.buffer.write(b'\n')  # Separator is outside the saved original bytes.
    sys.stdout.buffer.flush()
    evidence.collector.feed('process_output', raw + (b'\n' if raw and not raw.endswith(b'\n') else b''))
    print(json.dumps({'event': 'browser.subprocess.end', 'case': evidence.selector,
        **evidence.identities, 'exit_code': result['returncode'], 'actual_bytes': len(raw),
        'sha256': hashlib.sha256(raw).hexdigest(), 'complete': metadata['complete'],
        'timed_out': result['timed_out']}), flush=True)
    if not result['output_complete'] or not metadata['complete']:
        raise RuntimeError('Browser subprocess transcript incomplete or timed out')
    if (len(raw) != metadata['bytes'] or len(raw) != metadata['saved_bytes']
            or hashlib.sha256(raw).hexdigest() != metadata['sha256']
            or metadata['sha256'] != metadata['saved_sha256']):
        raise RuntimeError('Browser subprocess original byte binding mismatch')
    if result['returncode'] != 0:
        raise RuntimeError('Browser subprocess failed; original output preserved')
    return raw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('selector', choices=sorted(SPECS))
    args = parser.parse_args()
    execution_id = uuid.uuid4().hex
    private = ROOT / '.data' / 'source-migration' / 'v6-browser-contract-process'
    private.mkdir(parents=True, exist_ok=True)
    output = private / execution_id
    output.mkdir(mode=0o700)
    filename = SPECS[args.selector][0]
    # Do not inherit production credentials, proxy settings or operator HOME.
    env = {key: os.environ[key] for key in ('PATH', 'NODE_PATH', 'CHROME_PATH', 'LANG') if key in os.environ}
    # Chromium's AF_UNIX singleton socket cannot fit below a deep worktree/report path.
    # Keep its owned temporary home on the same data volume with a short parent.
    temporary_parent = ROOT.parent / '.data'
    temporary_parent.mkdir(mode=0o700, exist_ok=True)
    fixture = ('/api/conversations/' + 'a'*32 + '/assets/' + 'b'*32 + '?download=true',) if args.selector == 'delivery_links' else None
    with tempfile.TemporaryDirectory(prefix='vb-', dir=temporary_parent) as temporary, static_server(download_fixture=fixture) as base:
        env.update(HOME=temporary, TMPDIR=temporary, TEST_BASE=base, V6_BROWSER_EXECUTION_ID=execution_id)
        with DirectToolEvidence(args.selector, {'execution_id': execution_id}) as evidence:
            raw = evidence.call('chromium_contract',
                lambda: invoke_browser(['node', str(ROOT / 'tests' / filename)], env, output / 'node.stdout', evidence),
                lambda data: {'result_category': 'browser_process_completed', 'actual_bytes': len(data), 'result_count': 1})
            checks, summary = read_transcript(raw, args.selector, execution_id)
            for name in REQUIRED_CHECKS:
                evidence.assertion(name, lambda name=name: verify_check(name, checks, summary, args.selector))


if __name__ == '__main__':
    main()
