"""Resolve completed same-conversation storyboard revisions inside the plan tool."""
from contextlib import contextmanager
from pathlib import Path
import tempfile

from shared import run_state, script_confirmation, storyboards
from shared.business import checked_id
from shared.runtime_config import value


def references(args):
    segments = args.get('segments') or []
    if not segments:
        return {}
    if not isinstance(segments,list) or len(segments) > value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise ValueError('分段数量超过计划镜头上限')
    refs = {}
    used_default = False
    for index, segment in enumerate(segments):
        if not isinstance(segment,dict):
            raise ValueError('每个分段必须是对象')
        if set(segment) & {'script_shots','script_doc','staging_bible','script_lineage','_storyboard'}:
            raise ValueError('分段只接受分镜任务编号和修订版本，请省略手写分镜、创作概要和布局')
        ref = segment
        if not {'storyboard_task_id','storyboard_revision'} & segment.keys():
            if (segment.get('blueprint_id') or 'free_create') != 'free_create' or not args.get('storyboard_task_id'):
                continue
            ref = args
            used_default = True
        revision = ref.get('storyboard_revision')
        if not ref.get('storyboard_task_id') or type(revision) is not int or revision < 1:
            raise ValueError('每段分镜任务编号与正整数修订版本必须同时提供')
        refs[index] = (checked_id(ref['storyboard_task_id']), revision)
    if args.get('storyboard_task_id') and not used_default:
        raise ValueError('顶层分镜只用于未指定任务的自由段，模板分镜请绑定到具体分段')
    if args.get('script_shots') is not None or args.get('staging_bible') is not None or refs and 'script_doc' in args:
        raise ValueError('混编分镜请逐段指定任务，省略顶层手写分镜、概要和布局')
    if len(set(refs.values())) > value('STORYBOARD_TASK_LIMIT'):
        raise ValueError('分段引用的分镜任务过多')
    return refs


def read(cur, cid, refs):
    tasks = {}
    for task_id, revision in sorted(set(refs.values())):
        task = storyboards.read(cur, cid, task_id)
        if task['revision'] != revision or task['status'] != 'completed':
            raise ValueError('分段分镜未完成或版本已变化，请读取最新修订')
        tasks[task_id] = task
    return tasks


def resolve(tools, args, refs, tasks, check):
    from storyboard import Runtime
    runtime = Runtime(tools)
    segments = list(args['segments'])
    snapshots = {}
    inputs = {}
    maximum = value('STORYBOARD_REVISION_STATE_BYTES')
    size = shots = 0
    record_sizes = {}
    for index, (task_id, revision) in refs.items():
        check()
        segment = dict(segments[index], storyboard_task_id=task_id, storyboard_revision=revision)
        task = tasks[task_id]
        if task_id not in inputs:
            artifact, snapshot = runtime.completed(task)
            record = {'artifact':artifact}
            if snapshot:
                if snapshot.get('run_source'):
                    raise ValueError('原作品改稿不能作为混编分段重新立项')
                snapshots[task_id] = snapshot
                if snapshot['conversation_id'] != tools.cid:
                    raise ValueError('分段编剧稿件不属于当前会话')
                record['artifact'] = runtime.summary_artifact(artifact)
                record['lineage'] = {key:snapshot[key] for key in
                                     ('conversation_id','script_task_id','script_version','content_sha256')}
                if record['lineage'] != artifact.get('script_lineage'):
                    raise ValueError('分段分镜与原编剧稿件身份不符')
            if snapshot:
                size += run_state.measure(snapshot,maximum-size)[0]
            record_sizes[task_id] = run_state.measure(record,maximum-size)[0]
            inputs[task_id] = record
        size += record_sizes[task_id]
        if size > maximum:
            raise ValueError('混编分镜展开后与原稿总大小超过方案上限')
        snapshot = snapshots.get(task_id)
        if snapshot:
            segment = runtime.production_inputs(segment, snapshot, segment=True,
                defaults={key:args[key] for key in ('aspect_ratio','enable_audio','slots') if key in args})
        shots += len(inputs[task_id]['artifact']['script_shots'])
        if shots > value('GENERATION_SCOPE_TARGET_LIMIT'):
            raise ValueError('混编分镜总数超过计划上限')
        size += run_state.measure(segment,maximum-size)[0]
        segments[index] = segment
    result = {k:v for k,v in args.items() if k not in {'storyboard_task_id','storyboard_revision'}}
    return {**result,'segments':segments}, inputs, snapshots


def recheck(cur, cid, refs, tasks, snapshots):
    current = read(cur,cid,refs)
    for task_id, task in current.items():
        if task['session_ref'] != tasks[task_id]['session_ref']:
            raise ValueError('分段分镜对象已变化，未发布本次修改')
    for snapshot in snapshots.values():
        script_confirmation.validate_handoff(cur,cid,snapshot)


@contextmanager
def command_inputs(root, command, inputs):
    if not inputs:
        yield command
        return
    with tempfile.TemporaryDirectory(prefix='segment-storyboards-',dir=root) as folder:
        path = Path(folder)/'input.json'
        run_state.write(path, inputs)
        yield [*command,'--plan-storyboards',str(path)]
