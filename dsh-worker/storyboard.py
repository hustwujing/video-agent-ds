"""Host orchestration for one storyboard step; the child has no executable tools."""
import base64
import json
import logging
from pathlib import Path
import re
import tempfile
from time import monotonic

from shared import db, storyboards, director_model_requests as ledger, telemetry as obs
from shared import storyboard_transport as transport
from shared import storyboard_storage
from shared.child_progress import Progress
from child_failure import result_boundary, result_error, task_guidance
from shared.documents import parse
from shared.error_diagnostics import exception_details
from shared.errors import Cancelled, OperationError, from_exception, safe_reason
from shared.objects import ObjectStore
from shared.runtime_config import value


def validate(args):
    action = args['action']
    if action not in {'create', 'reply', 'revise', 'get'}:
        raise ValueError('未知分镜操作')
    if action == 'create':
        if args.get('task_id') or 'expected_revision' in args or not args.get('brief', '').strip():
            raise ValueError('创建分镜须提供 brief，不得指定已有任务或版本')
        if ('script_task_id' in args) != ('script_version' in args):
            raise ValueError('编剧任务编号与稿件版本必须同时提供')
        if 'script_task_id' in args and (not isinstance(args['script_task_id'], str)
                or not re.fullmatch(r'[0-9a-f]{32}', args['script_task_id'])
                or type(args['script_version']) is not int or not 1 <= args['script_version'] <= 256):
            raise ValueError('编剧任务或稿件版本无效')
        context = args.get('context', {})
        if not isinstance(context, dict) or any(key.startswith('_') or key in {
                'approved_script', 'script_lineage', 'generation_settings', 'generation_capabilities',
                'script_confirmed', 'reference_analysis'} for key in context):
            raise ValueError('分镜上下文不能声明剧本确认或覆盖宿主快照')
        if args.get('script_task_id') and context:
            raise ValueError('编剧交接使用冻结创作条件，不同时手写 context')
    else:
        if not re.fullmatch(r'[0-9a-f]{32}', args.get('task_id', '')):
            raise ValueError('请提供准确的分镜任务编号')
        if action != 'get' and (type(args.get('expected_revision')) is not int or args['expected_revision'] < 1):
            raise ValueError('修改分镜须提供读取结果中的 expected_revision')
        if any(key in args for key in ('context', 'reference_images', 'brief', 'script_task_id', 'script_version')):
            raise ValueError('上下文与参考图在创建时固定；修改请用反馈说明')
    if action in {'reply', 'revise'} and not any(args.get(k) for k in ('message', 'answers', 'feedback')):
        raise ValueError('请提供补充回答或修改意见')


def encoded(data):
    body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    maximum = value('STORYBOARD_SESSION_BYTES')
    if len(body) > maximum:
        raise storyboards.failed('storyboard_context_limit', f'分镜上下文 {len(body)} 字节，超过上限 {maximum}')
    return body


class Runtime:
    def __init__(self, tools):
        self.tools = tools
        self.store = ObjectStore.attachments()
        self.deadline = monotonic() + value('DSH_TOOL_TIMEOUT_SECONDS') - 15

    def check(self):
        if self.tools.check:
            self.tools.check()
        if monotonic() >= self.deadline:
            raise storyboards.failed('storyboard_deadline',
                f"分镜工具达到 {value('DSH_TOOL_TIMEOUT_SECONDS') - 15} 秒执行期限，已停止当前步骤")

    def protocol(self, action, data):
        with tempfile.TemporaryDirectory(prefix='storyboard-', dir=self.tools.root) as folder:
            path = Path(folder) / 'input.json'
            path.write_bytes(encoded(data))
            return self.tools.cli(['storyboard-protocol', '--action', action, '--input', str(path)], self.tools.root,
                                  check=self.check)

    def put(self, data):
        with tempfile.TemporaryDirectory(prefix='storyboard-', dir=self.tools.root) as folder:
            path = Path(folder) / 'context.json'
            path.write_bytes(encoded(data))
            return storyboard_storage.run(self.store, 'put', path, check=self.check, deadline=self.deadline)

    def get(self, ref, *, text=False):
        ref = db.decode(ref)
        maximum = 262144 if text else value('STORYBOARD_SESSION_BYTES')
        if not isinstance(ref, dict) or type(ref.get('size')) is not int or not 0 < ref['size'] <= maximum:
            raise storyboards.failed('storyboard_context_invalid', '分镜上下文对象引用缺失或大小超界')
        with tempfile.TemporaryDirectory(prefix='storyboard-', dir=self.tools.root) as folder:
            path = Path(folder) / 'context.json'
            storyboard_storage.run(self.store, 'get', path, ref=ref, check=self.check, deadline=self.deadline)
            return path.read_text(encoding='utf-8') if text else json.loads(path.read_bytes())

    def images(self, sources):
        result = []
        for index, source in enumerate(sources, 1):
            with tempfile.TemporaryDirectory(prefix='storyboard-image-', dir=self.tools.root) as folder:
                path = Path(folder) / 'source'
                storyboard_storage.run(self.store, 'get', path, ref=source['ref'], check=self.check, deadline=self.deadline)
                preview = parse(path, 'image', check=self.check, image_side=1024, image_quality=8)
                raw = preview.read_bytes()
                if len(raw) > 140 * 1024:
                    preview = parse(path, 'image', check=self.check, image_side=512, image_quality=12)
                    raw = preview.read_bytes()
                if len(raw) > 140 * 1024:
                    raise storyboards.failed('storyboard_image_limit', f'第 {index} 张参考图预览 {len(raw)} 字节，超过 143360 字节')
                result.append({'name': source['name'], 'source_ref': source['ref'],
                               'data_url': 'data:image/jpeg;base64,' + base64.b64encode(raw).decode()})
        return result

    def view(self, session):
        return self.protocol('view', {'session': session})

    def original_result(self, operation):
        session = self.get(operation['result_ref'])
        if (not isinstance(session, dict) or session.get('task_id') != operation['task_id']
                or session.get('revision') != operation['revision']):
            raise storyboards.failed('storyboard_context_mismatch', '分镜结果对象与原任务修订不一致')
        return session

    def prior(self, operation):
        if operation['state'] == 'completed' and operation['result_ref']:
            with result_boundary(operation, 'storyboard', 'completed'):
                return self.view(self.original_result(operation))
        raise storyboards.original_failure(operation)

    def recover_response(self, task, original):
        try:
            return self._recover_response(task, original)
        except (Cancelled, db.LeaseLost):
            raise
        except Exception as error:
            failure = error.failure if isinstance(error, OperationError) else from_exception(error, 'recovery')
            try:
                ref = db.decode(original.get('response_ref'))
            except ValueError:
                ref = None
            size = ref.get('size') if isinstance(ref, dict) else None
            obs.event('storyboard.recovery_failed', level=logging.ERROR,
                      task_id=task['task_id'], revision=task['revision'],
                      model_request_id=original['model_request_id'], error_code=failure.code,
                      error_phase='recovery', model_completed=True,
                      reason=safe_reason(failure.message), side_effect_state='completed',
                      response_bytes=size if type(size) is int else None, **exception_details(error))
            raise storyboards.failed(failure.code, failure.message, side_effect='completed', phase='recovery') from error

    def _recover_response(self, task, original):
        """Reprocess the original visible response, without model admission or network replay."""
        content = self.get(original['response_ref'])
        identity = {'task_id': task['task_id'], 'revision': task['revision'],
                    'model_request_id': original['model_request_id']}
        if (not isinstance(content, dict) or any(content.get(key) != val for key, val in identity.items())
                or not isinstance(content.get('response'), str)):
            raise storyboards.failed('storyboard_response_identity_mismatch',
                '原响应检查点与分镜任务、修订或模型请求不一致', side_effect='completed', phase='recovery')
        frozen = self.get(original['input_ref'])
        session = frozen['session']
        session.update(task_id=task['task_id'], revision=task['revision'])
        result = self.protocol('apply', {'session': session, 'messages': frozen['messages'],
                                         'response': content['response']})
        ref = self.put(result)
        operation = {**identity, 'lease': original['lease_token']}
        if not storyboards.receipt(operation, result_ref=ref):
            raise storyboards.failed('storyboard_version_conflict',
                '原操作回执已变化，请重新读取原任务', side_effect='completed', phase='recovery')
        storyboards.recover_result(self.tools.cid, self.tools.turn, self.tools.lease, task, result, ref)
        return self.view(result)

    def call(self, args):
        validate(args)
        tools = self.tools
        prepared = storyboards.prepare(tools.cid, tools.turn, tools.lease, args)
        if prepared.get('prior'):
            return self.prior(prepared['prior'])
        task = prepared.get('task')
        if args['action'] == 'get':
            original = prepared.get('original_operation')
            if original and original['state'] == 'completed' and original['result_ref']:
                with result_boundary(task, 'storyboard', 'completed'):
                    ref = db.decode(original['result_ref'])
                    session = self.original_result({**task, 'result_ref': ref})
                    storyboards.recover_result(tools.cid, tools.turn, tools.lease, task, session, ref)
                    return self.view(session)
            failure = db.decode(original.get('failure')) if original else None
            if (original and original.get('response_ref') and original['state'] in {'failed', 'unknown'}
                    and (not failure or failure.get('phase') in {'result_storage', 'publication', 'recovery'})):
                return self.recover_response(task, original)
            if task['status'] not in {'input-required', 'completed'}:
                failure = storyboards.original_failure(original).failure
                return {'task_id': task['task_id'], 'revision': task['revision'], 'a2a_state': task['status'],
                        'original_state': original['state'] if original else 'missing', 'error_code': failure.code,
                        'error': failure.public(), 'side_effect_state': failure.side_effect_state,
                        'message': failure.message}
            return self.view(self.get(task['session_ref']))
        settings = prepared['effective_settings']
        configuration = transport.settings(model=settings['model'])
        if task and task['session_ref']:
            session = self.get(task['session_ref'])
        else:
            session = {'model': settings['model'], 'settings_hash': settings['settings_hash'],
                       'profile_text': self.get(settings['prompt_ref'], text=True) if settings.get('prompt_ref') else None,
                       'context_bundle': dict(args.get('context', {})),
                       'clarification_limit': value('STORYBOARD_CLARIFICATION_LIMIT'), 'messages': [],
                       'images': self.images(prepared['images'])}
            if prepared.get('analysis_snapshot'):
                snapshot = prepared['analysis_snapshot']
                artifact = self.get(snapshot['artifact_ref'])
                from shared.video_analysis_facts import bound
                session['context_bundle'].update(reference_analysis=bound(artifact,snapshot),_reference_snapshot=snapshot)
            if prepared.get('writer_task'):
                from scriptwriter import Runtime as WriterRuntime
                from shared.script_confirmation import handoff_snapshot
                source = prepared['writer_task']
                snapshot = handoff_snapshot(tools.cid, source, WriterRuntime(tools).current_session(source))
                session['_script_snapshot'] = snapshot
                session['context_bundle'] = self.protocol('handoff', {'snapshot': snapshot})
            from shared.generation_settings import video_plan_constraints
            session['context_bundle']['generation_settings'] = prepared['generation_settings']
            session['context_bundle']['generation_capabilities'] = video_plan_constraints(prepared['generation_settings'])
        if session['model'] != settings['model'] or session.get('settings_hash') != settings['settings_hash']:
            raise storyboards.failed('storyboard_model_changed', '分镜对象与原冻结模型设置不一致')
        messages = self.protocol('prepare', {'session': session, 'operation': args})['messages']
        # Reserve conservative input bytes, including images and protocol overhead.
        request_bytes = len(transport.request_payload(session['model'], messages))
        if request_bytes > value('STORYBOARD_INPUT_BYTES'):
            raise storyboards.failed('storyboard_input_limit',
                                     f"分镜请求 {request_bytes} 字节，超过上限 {value('STORYBOARD_INPUT_BYTES')}")
        input_ref = self.put({'session': session, 'messages': messages})
        prepared['script_snapshot'] = session.get('_script_snapshot')
        # Do not start a paid step when preprocessing has used its response and
        # publication budget. This refusal precedes both SQL budget reservations.
        required = value('STORYBOARD_STEP_SECONDS') + 2 * value('STORYBOARD_STORAGE_SECONDS') + 105
        remaining = self.deadline - monotonic()
        if remaining < required:
            raise storyboards.failed('storyboard_deadline',
                f'分镜准备后仅余 {remaining:.1f} 秒，模型及结果处理需预留 {required} 秒；未请求模型')
        operation = storyboards.reserve(tools.cid, tools.turn, tools.lease, args, prepared, input_ref,
                                        request_bytes + value('STORYBOARD_OUTPUT_TOKENS'))
        if operation.get('prior'):
            return self.prior(operation['prior'])
        request_id = None
        started = False
        model_completed = False
        result_ref = None
        observation = {}
        phase = 'admission'
        try:
            identity = ledger.reserve(prepared['session_id'], tools.lease, tools.turn,
                                      db.fingerprint([operation['task_id'], operation['revision'], input_ref, session['model']]))
            request_id = identity['request_id']
            storyboards.started(operation, request_id)
            started = True
            phase = 'model_request'
            answer = transport.complete(messages, request_id=request_id, configuration=configuration,
                                        check=self.check, observation=observation,
                                        progress=Progress(operation, request_id, role='storyboard'))
            model_completed = True
            phase = 'response_storage'
            response_ref = self.put({'task_id': operation['task_id'], 'revision': operation['revision'],
                                     'model_request_id': request_id, 'response': answer})
            storyboards.response_receipt(operation, request_id, response_ref)
            phase = 'response_validation'
            session.update(task_id=operation['task_id'], revision=operation['revision'])
            result = self.protocol('apply', {'session': session, 'messages': messages, 'response': answer})
            phase = 'result_storage'
            result_ref = self.put(result)
            phase = 'publication'
            storyboards.publish(operation, result, result_ref)
            phase = 'presentation'
            return self.view(result)
        except Exception as error:
            if request_id and not started:
                ledger.finish(request_id, 'rejected', 'storyboard_not_sent')
            if result_ref:
                result_error(operation, 'storyboard', 'completed', phase, error,
                             lambda: storyboards.receipt(operation, result_ref=result_ref))
            failure = error.failure if isinstance(error, OperationError) else None
            model_completed = model_completed or observation.get('side_effect_state') == 'completed' or bool(
                failure and failure.side_effect_state == 'completed')
            side_effect = ('completed' if model_completed else observation.get('side_effect_state') or
                           (failure.side_effect_state if failure else 'unknown' if started else 'none'))
            unknown = side_effect == 'unknown'
            code = failure.code if failure else error.code if isinstance(error, ledger.Rejected) else 'storyboard_step_failed'
            if isinstance(error, Cancelled):
                code = 'storyboard_cancelled'
                reason = ('已停止本地分镜处理；原模型请求结果尚未确认，已暂停自动重试' if unknown else
                          '已停止本地分镜处理；模型请求已完成，禁止自动重新生成' if model_completed else
                          '已停止分镜处理；本次模型请求未提交')
            else:
                reason = (failure.message if failure else f'模型准入被拒绝：{code}' if isinstance(error, ledger.Rejected)
                          else from_exception(error, phase).message)
            detail = storyboards.failure_record(code, reason, side_effect=side_effect, phase=phase)
            detail['guidance'] = task_guidance(operation, detail)
            storyboards.fail(operation, code, unknown=unknown, failure=detail)
            obs.event('storyboard.step_failed', level=logging.ERROR, task_id=operation['task_id'],
                      revision=operation['revision'], model_request_id=request_id, error_code=code,
                      error_type=type(error).__name__, model_completed=model_completed,
                      reason=safe_reason(reason), error_phase=phase,
                      side_effect_state=side_effect, **{key: val for key, val in observation.items()
                                                      if key != 'side_effect_state'})
            if isinstance(error, (Cancelled, db.LeaseLost)):
                raise
            raise storyboards.original_failure({'failure': detail}) from error

    def completed(self, task):
        if task['status'] != 'completed':
            raise storyboards.failed('storyboard_not_completed', f"分镜任务状态为 {task['status']}，尚不能注入方案")
        result = self.get(task['session_ref'])
        if result['revision'] != task['revision'] or result['task_id'] != task['task_id']:
            raise storyboards.failed('storyboard_context_mismatch', '分镜对象与任务版本不一致，已拒绝注入')
        return result['artifact'], result.get('_script_snapshot')

    @staticmethod
    def summary_artifact(artifact):
        doc = artifact['script_doc']
        summary = {key: val for key, val in doc.items()
                   if key in {'title', 'concept_direction', 'highlights', 'tone'}}
        summary['video_specs'] = {key: val for key, val in doc.get('video_specs', {}).items()
                                  if key in {'task_type', 'style_name', 'tone'}}
        return {**{key: val for key, val in artifact.items() if key != 'script_lineage'}, 'script_doc':summary}

    def production_inputs(self, args, snapshot, *, segment=False, defaults=None):
        specs = snapshot['artifact']['script_doc']['video_specs']
        production = snapshot['production']
        fixed = {'aspect_ratio':specs['aspect_ratio'],
                 'blueprint_id' if segment else 'blueprint':production.get('blueprint_id') or 'free_create'}
        if production.get('variant_id'):
            fixed['variant_id' if segment else 'variant'] = production['variant_id']
        if 'enable_audio' in specs:
            fixed['enable_audio'] = specs['enable_audio']
        effective = {**(defaults or {}), **args}
        if any(key in effective and effective[key] != val for key, val in fixed.items()):
            raise ValueError('立项条件与编剧稿件不一致，请先修改原稿或使用一致条件')
        slots = {**((defaults or {}).get('slots') or {}), **(args.get('slots') or {})}
        return {**args, **fixed, 'slots':self.protocol('slots', {'snapshot':snapshot,'slots':slots})}
