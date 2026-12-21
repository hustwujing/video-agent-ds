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


def publication_failure(error, failure, step, completed):
    """Classify local publication faults without echoing paths or remote data."""
    from dataclasses import replace
    from shared.errors import Failure

    guidance = '请保留排查编号，核对原任务和已保存的产物，避免重复执行'
    if failure.code in {'invalid_input', 'execution_failed', 'media_input_missing'}:
        code, message = 'media_publication_failed', f'{step}失败'
        if isinstance(error, FileNotFoundError):
            code, message = 'media_output_missing', f'{step}时找不到待发布文件'
        elif isinstance(error, ValueError):
            detail = str(error)
            if detail.startswith('Workspace snapshot ') and detail.endswith(' limit exceeded'):
                code, message = 'media_snapshot_limit', '工作区文件、目录或变更数量超过发布上限'
            elif detail == 'Symbolic links are not workspace files':
                code, message = 'media_snapshot_symlink', '工作区包含无法发布的符号链接'
            elif detail == 'Workspace snapshot changed during publication':
                code, message = 'media_snapshot_changed', '发布期间工作区文件发生变化'
            else:
                code, message = 'media_publication_invalid', f'{step}时结果校验未通过'
        failure = Failure(code, message, 'publication', guidance)
    if completed and failure.side_effect_state == 'none':
        failure = replace(failure, side_effect_state='completed', guidance=guidance)
    return failure
