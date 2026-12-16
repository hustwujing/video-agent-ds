"""Preserve successful deliveries alongside a terminal generation failure."""
from shared.objects import public


def completion_result(value, kind, workspace, failure):
    if failure is None:
        return public(value, workspace)
    result = {'code': failure.code, 'message': failure.message, 'error': failure.public()}
    if kind != 'run_generation' or not isinstance(value, dict):
        return result
    for group, identity in (('video_results', 'shot_id'), ('design_results', 'design_id')):
        rows = value.get(group)
        if not isinstance(rows, list):
            continue
        completed = []
        for row in rows[:100]:
            if not isinstance(row, dict) or row.get('status') != 'completed':
                continue
            path, item_id = row.get('local_path'), row.get(identity)
            if not isinstance(path, str) or not path or len(path) > 4096:
                continue
            if not isinstance(item_id, str) or not item_id or len(item_id) > 100:
                continue
            completed.append({identity: item_id, 'status': 'completed', 'local_path': public(path, workspace)})
        result[group] = completed
    return result
