"""Versioned, provider-neutral sandbox input and delivery contract."""
import re
from pathlib import PurePosixPath

VERSION = 2
SOURCES = {'workspace', 'asset', 'material'}
SUBMISSION_FIELDS = ('title', 'instruction', 'input_mode', 'result_mode', 'expected_artifacts')
SUBMISSION_GUIDE = ('新建 run_sandbox_task 必传 ' + '、'.join(SUBMISSION_FIELDS) +
                    '。title 为任务标题，instruction 写目标与验收标准。'
                    '配对示例 "result_mode":"files","expected_artifacts":["文件名.ext"]，'
                    '替换为实际文件名，text 传 []。')


def director_input(text):
    # Refresh the protocol even when resuming a checkpoint with retired tools.
    return ("当前沙箱交接协议 v2：自定义剪辑和文件处理统一使用 run_sandbox_task。"
            "旧 run_edit_script 工具已移除，不得照搬历史调用；导演不编写或提交待执行脚本。"
            "只交代用户目标、素材引用、输出格式和验收标准，由沙箱 Agent 根据实际环境自行写代码、执行和修正。"
            "edit_context.inputs 是可选素材，metadata 只供规划；读取上下文不等于传输文件。"
            f"{SUBMISSION_GUIDE}必须明确 input_mode=none/selected 和 result_mode=text/files；依赖素材时传所选 input_refs，"
            "每次新提交必须显式提供 expected_artifacts：files 传非空最终文件名清单，text 传 []；"
            "update_sandbox_task 部分修改可省略并继承原交付清单。沙箱实际读取 inputs[].local_path，"
            "不自动获得 shots、bgm_path 或 OUTPUT_PATH；用 artifact_path 交付文件并调用 finish_task 提交回执。"
            "产物不会隐式替换计划 Take 或 post_output；使用返回的真实路径或附件 ID 验收。"
            "缺依赖不能用占位替代；已失败任务不得自动重提。\n本轮消息：\n" + text)


def split_ref(ref):
    if not isinstance(ref, str) or len(ref) > 1000 or ':' not in ref:
        raise ValueError('素材引用格式无效')
    source, path = ref.split(':', 1)
    if source not in SOURCES or not path or '\\' in path or any(ord(c) < 32 for c in path):
        raise ValueError('素材引用格式无效')
    if source == 'asset':
        if not re.fullmatch('[a-f0-9]{32}', path):
            raise ValueError('附件引用无效')
    elif (PurePosixPath(path).is_absolute() or any(p in ('', '.', '..') for p in path.split('/'))):
        raise ValueError('素材引用必须为库内或工作区内的相对路径')
    return source, path


def input_refs(spec):
    refs = spec.get('input_refs', [])
    if not isinstance(refs, list):
        raise ValueError('input_refs 必须是素材引用列表')
    result = []
    for item in refs:
        if not isinstance(item, dict) or set(item) - {'ref', 'role'} or 'ref' not in item:
            raise ValueError('素材引用只接受 ref 和可选的 role')
        split_ref(item['ref'])
        role = item.get('role', '')
        if not isinstance(role, str) or len(role) > 180 or any(ord(c) < 32 for c in role):
            raise ValueError('素材用途名称无效')
        result.append({'ref': item['ref'], 'role': role})
    for path in spec.get('workspace_paths', []):
        ref = 'workspace:' + path
        split_ref(ref)
        result.append({'ref': ref, 'role': ''})
    for aid in spec.get('upload_ids', []):
        ref = 'asset:' + aid
        split_ref(ref)
        result.append({'ref': ref, 'role': ''})
    return result


def validate_input_mode(mode, has_inputs, fields):
    """Sandbox submissions require an explicit, consistent input choice."""
    if mode not in ('none', 'selected'):
        raise ValueError('请声明 input_mode：none（无需素材）或 selected（使用已选素材）')
    if mode == 'selected' and not has_inputs:
        raise ValueError('任务声明使用素材，但未选择任何素材；请传入 ' + fields + '。读取素材上下文不会自动传输文件')
    if mode == 'none' and has_inputs:
        raise ValueError('已有素材引用时 input_mode 必须为 selected')


def normalize_request(spec):
    """Only new submissions are strict; persisted v1 jobs retain their contract."""
    refs = input_refs(spec)
    validate_input_mode(spec.get('input_mode'), bool(refs), 'input_refs、upload_ids 或 workspace_paths')
    mode = spec.get('result_mode')
    names = spec.get('expected_artifacts', [])
    if mode not in ('text', 'files'):
        raise ValueError('请声明 result_mode：text（正文交付）或 files（文件交付）')
    if mode == 'files' and not names:
        raise ValueError('文件交付必须声明 expected_artifacts；不能省略产物来绕过文件验收')
    if mode == 'text' and names:
        raise ValueError('正文交付不能同时声明文件产物')
    return {**spec, 'protocol_version': VERSION, 'input_refs': spec.get('input_refs', []),
            'expected_artifacts': names}


def validate_status(value):
    if (not isinstance(value, dict) or set(value) - {'status', 'summary', 'missing_inputs', 'deviations'}
            or value.get('status') not in ('completed', 'blocked', 'failed')):
        raise ValueError('任务回执格式无效')
    summary = value.get('summary', '')
    if not isinstance(summary, str):
        raise ValueError('summary 必须是字符串，请直接提交正文或摘要。')
    if len(summary) > 3000:
        raise ValueError(f'summary 共 {len(summary)} 字符，上限 3000。请保留必要结论和实测值，精简后重新提交回执。')
    for field in ('missing_inputs', 'deviations'):
        items = value.get(field, [])
        if (not isinstance(items, list) or len(items) > 32
                or any(not isinstance(s, str) or not s.strip() or len(s) > 200 for s in items)):
            raise ValueError('任务缺失项或偏离项格式无效')
    if value['status'] != 'completed' and not summary.strip():
        raise ValueError('受阻或失败时必须说明原因')
    if value['status'] == 'completed' and (value.get('missing_inputs') or value.get('deviations')):
        raise ValueError('缺少依赖或存在未授权替代时不能声明完成')
    return value


def delivery_error(spec, status, artifacts):
    """Validate explicit completion without interpreting free-form model prose."""
    if spec.get('protocol_version', 1) < VERSION:
        return None
    if not isinstance(artifacts, list) or any(not isinstance(a, dict) or not isinstance(a.get('name'), str) for a in artifacts):
        return {'code': 'sandbox_result_invalid', 'message': '沙箱产物清单格式无效'}
    if status is None:
        return {'code': 'sandbox_result_missing', 'message': '沙箱未提交结构化任务结果'}
    try:
        validate_status(status)
    except ValueError:
        return {'code': 'sandbox_result_invalid', 'message': '沙箱任务回执不符合交付约定'}
    if status['status'] != 'completed':
        return {'code': 'sandbox_task_blocked' if status['status'] == 'blocked' else 'sandbox_task_failed',
                'message': '任务受阻：' + status['summary'] if status['status'] == 'blocked' else status['summary']}
    if spec['result_mode'] == 'text' and not status.get('summary', '').strip():
        return {'code': 'sandbox_text_missing', 'message': '正文交付未返回最终正文'}
    missing = set(spec.get('expected_artifacts', [])) - {a['name'] for a in artifacts}
    if missing:
        return {'code': 'edit_artifacts_incomplete', 'message': '缺少约定交付文件：' + '、'.join(sorted(missing))}
    if spec['result_mode'] == 'text' and artifacts:
        return {'code': 'sandbox_result_invalid', 'message': '正文任务产生了未声明的交付文件'}
    return None
