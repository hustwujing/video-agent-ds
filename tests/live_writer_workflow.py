"""Three owned, opt-in deployed writer journeys. No model or provider invocation here."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import tempfile


WRITER_ACTIONS = {'writer': ['create'], 'writer_revision': ['create', 'revise'],
                  'writer_storyboard': ['create', 'to_video']}
PROMPT = ('请让编剧写纯剧本《借伞》，两位成年朋友在车站相遇，左边的人递伞，右边的人接过后两人挥手道别，'
          '写实温暖，两个分场，恰好两句对白，每人各一句且每句不超过六个字，结尾静默。'
          '人物均为原创虚构人物，细节自行决定。请用可继续反馈的剧本确认卡展示完整原稿并停下。'
          '现在只写剧本，不搜素材、不建方案、不拍摄，不申请或授权任何付费生成。')
FOLLOWUP = {
    'writer_revision': '请编剧只润色第一句对白，换成更口语且不同于原文的表达，第二句和其他内容原样保留。'
                       '仍是纯剧本，用新剧本卡展示后停下，不建方案、不生成媒体。',
    'writer_storyboard': '把原剧本转成拍摄稿，保留原人物、动作、逐字对白及静默结尾。18秒，9:16，写实，有声，'
                         '需要分镜。先重新展示拍摄稿让我确认。我确认后请分镜导演按确认版本设计多镜头站位、'
                         '视线与衔接，建立可查看的拍摄方案后停下。不搜索、不生图、不生成视频、不申请付费。'}


def read_draft(flow, version):
    flow.wait_idle()
    cards = flow.cards()
    if len(cards) != 1 or cards[0]['gate_type'] != 'script_confirm':
        raise AssertionError('Expected exactly one original script review card')
    card = cards[0]
    artifact = card.get('script_artifact')
    if not artifact or card.get('script_version') != version or card.get('script_revision') != version:
        raise AssertionError('Missing complete short draft or unexpected version')
    digest = hashlib.sha256(json.dumps(artifact, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    if digest != card.get('script_hash') or card['script_doc'] != artifact['script_doc']:
        raise AssertionError('Script card and immutable artifact disagree')
    lines = dialogue(artifact)
    if (len(lines) != 2 or len({line['line_id'] for line in lines}) != 2
            or len({line['slot_id'] for line in lines}) != 2 or not all(line['text'].strip() for line in lines)):
        raise AssertionError('Expected two distinct original lines and speakers')
    flow.report.setdefault('drafts', []).append({k: card[k] for k in
        ('id', 'revision', 'script_task_id', 'script_version', 'script_revision', 'script_hash')})
    flow.save()
    return card


def dialogue(artifact):
    return [line for scene in artifact['scenes'] for line in scene['dialogue_lines']]


def verify_revision(before, after):
    expected = deepcopy(before)
    target = dialogue(expected)[0]
    updated = dialogue(after)[0]
    if not updated['text'].strip() or target['text'] == updated['text']:
        raise AssertionError('Original dialogue was not revised')
    target['text'] = updated['text']
    # A text change intentionally invalidates the old line-specific acting hints.
    for key in ('emotion', 'subtext'):
        target.pop(key, None)
    if expected != after:
        raise AssertionError('Unrequested changes outside original line')
    return target['line_id']


def compiled_state(flow, rid):
    """Read only the selected plan. No transaction held during bounded object I/O."""
    from shared import db, run_state, storyboard_storage
    from shared.business import checked_id
    from shared.objects import ObjectStore
    key = 'runs/' + checked_id(rid) + '/run_state.json'
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('SELECT JSON_EXTRACT(workspace,%s) AS ref FROM conversations '
                    'WHERE id=%s AND owner_id=%s AND active_run=%s AND is_deleted=0',
                    ('$.' + json.dumps(key), flow.cid, flow.uid, rid))
        row = cur.fetchone()
        ref = db.decode(row['ref']) if row else None
    if (not ref or not re.fullmatch('[a-f0-9]{64}', ref.get('sha256', ''))
            or not 0 < ref['size'] <= min(run_state.HARD_BYTES, storyboard_storage.MAX_OBJECT_BYTES)):
        raise ValueError('Exact compiled run reference unavailable')
    with tempfile.TemporaryDirectory(dir=flow.directory) as folder:
        path = Path(folder) / 'run_state.json'
        storyboard_storage.run(ObjectStore(), 'get', path, ref=ref, deadline=flow.deadline)
        state = run_state.read(path)
    if state['conversation_id'] != flow.cid or state['run_id'] != rid:
        raise AssertionError('Wrong owner or plan in compiled workspace')
    return state, ref['sha256']


def compiled_lineage(flow, rid):
    state, sha256 = compiled_state(flow, rid)
    return {'lineage': state['script_lineage'], 'state_sha256': sha256}


def run_writer(flow):
    original = read_draft(flow, 1)
    if flow.kind != 'writer':
        if original.get('allow_custom'):
            flow.submit(flow.path + '/interactions/' + original['id'] + '/responses',
                        {'revision': original['revision'], 'action': 'custom', 'text': FOLLOWUP[flow.kind]})
        else:
            flow.submit(flow.path + '/messages', {'text': FOLLOWUP[flow.kind]})
        revised = read_draft(flow, 2)
        if revised['script_task_id'] != original['script_task_id'] or revised['id'] == original['id']:
            raise AssertionError('Revised draft lost the original task or reused its gate')
        before, after = original['script_artifact'], revised['script_artifact']
        if flow.kind == 'writer_revision':
            flow.report['changed_line_id'] = verify_revision(before, after)
        else:
            specs = after['script_doc']['video_specs']
            if dialogue(before) != dialogue(after) or specs['duration_sec'] != 18 or specs['aspect_ratio'] != '9:16':
                raise AssertionError('To-video conversion changed dialogue or omitted requested specs')
            flow.submit(flow.path + '/interactions/' + revised['id'] + '/responses',
                        {'revision': revised['revision'], 'action': 'confirm'})
            flow.wait_idle()
    page = flow.request('GET', flow.path + '/runs?paged=true&page_size=4')
    if page.get('has_more') or len(page['items']) != int(flow.kind == 'writer_storyboard'):
        raise AssertionError('Unexpected plan creation count')
    if flow.kind == 'writer_storyboard':
        flow.verify_plan(page)
        flow.report.update(compiled_lineage(flow, flow.report['run_id']))
    flow.report['business_passed'] = True
    flow.save()


def inspect_writer(receipts, business, turns, issues, missing):
    kind = receipts['kind']
    expected = WRITER_ACTIONS[kind]
    filming = kind == 'writer_storyboard'
    drafts = business.get('drafts', [])
    steps = receipts.get('writer_operations', [])
    writers = receipts.get('writers', [])
    models = {row['request_id']: row for row in receipts.get('writer_models', [])}
    inputs = [req.get('turn_id') for req in business.get('requests', [])]
    if receipts.get('jobs'):
        issues.add('unexpected_writer_media_job')
    if not filming and any(receipts.get(key) for key in ('plans', 'tasks', 'operations', 'models')):
        issues.add('unexpected_script_only_plan')
    if (len(writers) != 1 or len(drafts) != len(expected) or len(steps) != len(expected)
            or len(inputs) != len(expected) + int(filming) or set(inputs) != set(turns) or len(set(inputs)) != len(inputs)):
        missing.add('missing_unique_writer_receipts')
        return
    task, last = writers[0], drafts[-1]
    if (task['status'] != 'completed' or task['revision'] != len(expected) or task['artifact_version'] != len(expected)
            or task['content_hash'] != last['script_hash'] or task['request_count'] != len(models)
            or len(models) != expected.count('create') + expected.count('revise')
            or set(models).intersection(row['request_id'] for row in receipts.get('models', []))):
        issues.add('writer_final_revision_mismatch')
    for revision, (action, step, draft) in enumerate(zip(expected, steps, drafts), 1):
        local = action == 'to_video'
        model = models.get(step['model_request_id'])
        if (step['action'] != action or step['task_id'] != task['task_id'] or step['input_id'] != inputs[revision - 1]
                or step['revision'] != revision or step['artifact_version'] != revision or step['state'] != 'completed'
                or step['side_effect_state'] != ('none' if local else 'completed')
                or draft['script_revision'] != revision or draft['script_version'] != revision
                or draft['script_task_id'] != task['task_id'] or not re.fullmatch('[a-f0-9]{64}', draft['script_hash'])
                or (step['model_request_id'] is not None if local else
                    not model or model['state'] != 'completed' or model['input_id'] != step['input_id'])):
            issues.add('writer_original_operation_mismatch')
    if kind == 'writer_revision' and (not business.get('changed_line_id') or drafts[0]['script_hash'] == last['script_hash']):
        missing.add('missing_single_line_revision')
    if not filming:
        if task['confirmed_hash'] or task['confirmed_artifact_version'] or task['confirmation_gate_id']:
            issues.add('unexpected_writer_confirmation')
        return
    plans = receipts.get('plans', [])
    origin = {'conversation_id': receipts['conversation_id'], 'script_task_id': task['task_id'],
              'script_version': len(expected), 'content_sha256': task['content_hash']}
    if (task['confirmed_hash'] != task['content_hash'] or task['confirmed_artifact_version'] != len(expected)
            or task['confirmation_gate_id'] != last['id'] or business.get('lineage') != origin
            or not re.fullmatch('[a-f0-9]{64}', business.get('state_sha256', ''))
            or len(plans) != 1 or plans[0]['run_id'] != business.get('run_id')
            or any(step['input_id'] != inputs[-1] for step in receipts.get('operations', []))):
        issues.add('unconfirmed_or_wrong_writer_handoff')
    elif plans[0]['confirmed_hash'] and (plans[0]['confirmed_hash'] != plans[0]['content_hash']
                                        or plans[0]['confirmation_gate_id'] != last['id']):
        issues.add('wrong_inherited_confirmation')


def bind_writer(receipts, calls, observations, missing):
    """The local conversion has a publication and MCP call, but no model request."""
    bindings = []
    published = [r for r in observations if r['event'] == 'script_writer.published']
    if len(published) != len(receipts.get('writer_operations', [])):
        missing.add('writer_publication_count_mismatch')
    for step in receipts.get('writer_operations', []):
        expected_mode = 'video' if step['action'] == 'to_video' else 'script'
        matches = [r for r in published if r.get('operation') == step['action'] and r.get('status') == 'completed'
                   and r['identities'].get('task_id') == step['task_id']
                   and r['identities'].get('turn_id') == step['input_id']
                   and r['identities'].get('model_request_id') == step['model_request_id']
                   and r['data'].get('revision') == step['revision']
                   and r['data'].get('result_revision') == step['artifact_version']
                   and r.get('result_category') == expected_mode]
        if len(matches) != 1:
            missing.add('missing_exact_writer_publication')
            continue
        event = matches[0]
        call_id = event['identities'].get('call_id')
        interval = [r for r in observations if r['identities'].get('call_id') == call_id
                    and r['source_id'] == event['source_id'] and r['identities'].get('turn_id') == step['input_id']]
        edges = [r for r in interval if r['event'] in ('mcp.start', 'mcp.end') and r.get('operation') == 'script_writer_a2a']
        requests = [r for r in interval if r['event'] == 'script_writer.request_result']
        if (not any(c['id'] == call_id and c['name'] == 'script_writer_a2a' for c in calls)
                or len(edges) != 2 or not edges[0]['line'] < event['line'] < edges[1]['line']
                or not any(c['name'] == 'ask_user' and c.get('turn_id') == step['input_id'] for c in calls)
                or len(requests) != int(bool(step['model_request_id']))
                or any(r['identities'].get('model_request_id') != step['model_request_id']
                       or r.get('status') != 'completed' or not edges[0]['line'] < r['line'] < event['line'] for r in requests)):
            missing.add('missing_writer_mcp_binding')
            continue
        bindings.append({**step, 'call_id': call_id, 'observation_refs': [r['sha256'] for r in [*requests, event]]})
    return bindings
