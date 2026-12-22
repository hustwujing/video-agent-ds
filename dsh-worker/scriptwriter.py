"""Writer steps hosted by the existing director turn and model admission ledger."""
import json
import logging
from pathlib import Path
import tempfile
from time import monotonic

from shared import db, scriptwriters as writer, director_model_requests as ledger, telemetry as obs
from shared import storyboard_storage, storyboard_transport as transport
from shared.child_progress import Progress
from child_failure import result_boundary, result_error, task_guidance
from shared.errors import Cancelled, OperationError, from_exception, safe_reason
from shared.objects import ObjectStore
from shared.runtime_config import value


class Runtime:
    def __init__(self, tools):
        self.tools = tools
        self.store = ObjectStore.attachments()
        self.deadline = monotonic() + value('DSH_TOOL_TIMEOUT_SECONDS') - 15

    def check(self):
        if self.tools.check:
            self.tools.check()
        if monotonic() >= self.deadline:
            raise writer.failed('scriptwriter_deadline', '编剧已达到本次执行期限，保留原操作供核查')

    def encode(self, data):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        maximum = value('SCRIPT_WRITER_SESSION_BYTES')
        if len(body) > maximum:
            raise writer.failed('scriptwriter_context_limit', f'编剧对象 {len(body)} 字节，超过上限 {maximum}')
        return body

    def protocol(self, action, data):
        self.check()
        with tempfile.TemporaryDirectory(prefix='scriptwriter-', dir=self.tools.root) as folder:
            path = Path(folder) / 'input.json'
            path.write_bytes(self.encode(data))
            return self.tools.cli(['scriptwriter-protocol', '--action', action, '--input', str(path)],
                                  self.tools.root, check=self.check)

    def put(self, data):
        with tempfile.TemporaryDirectory(prefix='scriptwriter-', dir=self.tools.root) as folder:
            path = Path(folder) / 'context.json'
            path.write_bytes(self.encode(data))
            return storyboard_storage.run(self.store, 'put', path, check=self.check,
                deadline=self.deadline, purpose='script_writer')

    def get(self, ref, *, text=False):
        ref = db.decode(ref)
        maximum = 262144 if text else value('SCRIPT_WRITER_SESSION_BYTES')
        if not isinstance(ref, dict) or type(ref.get('size')) is not int or not 0 < ref['size'] <= maximum:
            raise writer.failed('scriptwriter_context_invalid', '编剧对象引用缺失或超过读取上限')
        with tempfile.TemporaryDirectory(prefix='scriptwriter-', dir=self.tools.root) as folder:
            path = Path(folder) / 'context.json'
            storyboard_storage.run(self.store, 'get', path, ref=ref, check=self.check,
                deadline=self.deadline, purpose='script_writer')
            return path.read_text() if text else json.loads(path.read_bytes())

    def view(self, session):
        return self.protocol('view', {'session': session})

    def original_result(self, operation):
        session = self.get(operation['result_ref'])
        if not isinstance(session, dict) or session.get('task_id') != operation['task_id'] or session.get('revision') != operation['revision']:
            raise writer.failed('scriptwriter_context_mismatch', '原编剧结果与操作身份不一致')
        if operation.get('artifact_version') is not None and session.get('artifact_version') != operation['artifact_version']:
            raise writer.failed('scriptwriter_artifact_conflict', '原稿版本与操作回执不一致')
        return session

    def prior(self, operation):
        if operation['state'] == 'completed' and operation['result_ref']:
            with result_boundary(operation, 'scriptwriter', operation['side_effect_state']):
                return self.view(self.original_result(operation))
        raise writer.original_failure(operation)

    def material_context(self):
        # Pin the same platform versions as the parent; character/blueprint
        # packages must already be version-bound via catalog_get. Actual user
        # consent is checked separately by catalog_selection before admission.
        from shared.materials import pin_runtime_dependencies
        with db.tx() as cur:
            writer.fence(cur, self.tools.cid, self.tools.turn, self.tools.lease)
            pin_runtime_dependencies(cur, self.tools.cid, 'turn', self.tools.turn)
            from shared.script_confirmation import material_snapshot
            refs = material_snapshot(cur, self.tools.cid)
        if value('LIBRARY_SYNC_ENABLED'):
            from shared.library_paths import attach_task_refs, current
            attach_task_refs(self.tools.library_root or current(), 'turn', self.tools.turn)
        return refs

    def recover(self, task, original):
        """Replay only pure local processing of frozen input and an original response."""
        local = original['action'] in writer.LOCAL_ACTIONS
        try:
            frozen = self.get(original['input_ref'])
            if (frozen['operation']['action'] != original['action']
                    or frozen['session']['settings_hash'] != task['effective_settings']['settings_hash']):
                raise writer.failed('scriptwriter_input_identity_mismatch', '原编剧输入身份不一致')
            session = frozen['session']
            session.update(task_id=task['task_id'], revision=task['revision'])
            if local:
                result = self.protocol('edit', {'session': session, 'operation': frozen['operation']})
            else:
                content = self.get(original['response_ref'])
                identity = {'task_id': task['task_id'], 'revision': task['revision'],
                            'model_request_id': original['model_request_id']}
                if (not isinstance(content, dict) or any(content.get(key) != val for key, val in identity.items())
                        or not isinstance(content.get('response'), str)):
                    raise writer.failed('scriptwriter_response_identity_mismatch', '原编剧响应身份不一致')
                result = self.protocol('apply', {'session': session, 'operation': frozen['operation'],
                    'messages': frozen['messages'], 'response': content['response']})
            ref = self.put(result)
            operation = {'task_id': task['task_id'], 'revision': task['revision'], 'lease': original['lease_token']}
            writer.receipt(operation, result_ref=ref,
                artifact_version=result['artifact_version'] if result['status'] == 'completed' else None)
            writer.recover_result(self.tools.cid, self.tools.turn, self.tools.lease, task, result, ref)
            return self.view(result)
        except (Cancelled, db.LeaseLost):
            raise
        except Exception as error:
            failure = from_exception(error, 'recovery')
            effect = 'none' if local else 'completed'
            obs.event('script_writer.recovery_failed', level=logging.ERROR, task_id=task['task_id'],
                revision=task['revision'], model_request_id=original['model_request_id'], error_code=failure.code,
                error_phase='recovery', reason=safe_reason(failure.message), side_effect_state=effect)
            raise writer.failed(failure.code, failure.message, side_effect=effect, phase='recovery') from error

    def get_task(self, args, prepared):
        task, original = prepared['task'], prepared.get('original_operation')
        if original and original['state'] == 'completed' and original['result_ref']:
            with result_boundary(original, 'scriptwriter', original['side_effect_state']):
                session = self.original_result(original)
                if args.get('artifact_version') is None:
                    writer.recover_result(self.tools.cid, self.tools.turn, self.tools.lease, task, session,
                                          db.decode(original['result_ref']))
                return self.view(session)
        failure = db.decode(original.get('failure')) if original else None
        if (original and original['state'] in {'failed', 'unknown'}
                and (not failure or failure.get('phase') in {'result_storage', 'publication', 'recovery'})
                and (original.get('response_ref') or original['action'] in writer.LOCAL_ACTIONS)):
            return self.recover(task, original)
        if task['status'] not in {'input-required', 'completed'}:
            detail = writer.original_failure(original).failure
            return {'task_id': task['task_id'], 'revision': task['revision'], 'a2a_state': task['status'],
                    'error_code': detail.code, 'error': detail.public(), 'side_effect_state': detail.side_effect_state,
                    'message': detail.message}
        return self.view(self.current_session(task))

    def current_session(self, task):
        session = self.get(task['session_ref'])
        if (session.get('task_id') != task['task_id'] or session.get('artifact_version') != task['artifact_version']
                or session.get('settings_hash') != task['effective_settings']['settings_hash']
                or not 1 <= session.get('revision', 0) <= task['revision']):
            raise writer.failed('scriptwriter_context_mismatch', '编剧对象与冻结任务身份、设置或版本不一致')
        return session

    def run_brief(self, source, intent, prepared, *, task_id=None):
        from shared import script_confirmation, video_analysis
        from shared.workspace import read_state
        rid = source['run_id']
        name = f'runs/{rid}/run_state.json'
        with tempfile.TemporaryDirectory(dir=self.tools.root) as folder:
            self.tools.store.hydrate({name:source['ref']},Path(folder),portable=True)
            state = read_state(Path(folder),rid)
        self.check()
        brief = script_confirmation.existing_brief(state,source,intent,task_id=task_id)
        reference = (state.get('research_reference') or {}).get('research_ref_id')
        with db.tx() as cur:
            parent = writer.fence(cur,self.tools.cid,self.tools.turn,self.tools.lease)
            script_confirmation.recheck_source(cur,parent,source)
            if reference:
                cur.execute("SELECT task_id,artifact_revision,JSON_UNQUOTE(JSON_EXTRACT(source,'$.ref_id')) AS ref_id "
                            "FROM video_analysis_tasks WHERE conversation_id=%s AND is_deleted=0 ORDER BY id DESC LIMIT 65",
                            (self.tools.cid,))
                rows = cur.fetchall()
                hits = [row for row in rows if reference in (row['task_id'],row['ref_id']) and row['artifact_revision']]
                if len(rows)>64 or len(hits)!=1:
                    raise ValueError('原片分析不存在或有多个版本来源，请先核对原片分析任务')
                task = hits[0]
                prepared['analysis_snapshot'] = video_analysis.snapshot(cur,parent,task['task_id'],task['artifact_revision'])
                brief.update(research_ref_id=task['task_id'],research_revision=task['artifact_revision'])
        return brief

    def call(self, args):
        writer.validate_args(args)
        tools = self.tools
        prepared = writer.prepare(tools.cid, tools.turn, tools.lease, args)
        if prepared.get('prior'):
            return self.prior(prepared['prior'])
        task = prepared.get('task')
        if args['action'] == 'get':
            result=self.get_task(args, prepared)
            if args.get('artifact_version') is None:
                writer.focus(tools.cid,tools.turn,tools.lease,task['task_id'],task['revision'])
            return result
        settings = prepared['effective_settings']
        model_step = args['action'] in writer.MODEL_ACTIONS
        configuration = transport.settings(role='script_writer', model=settings['model']) if model_step else None
        if task and task['session_ref']:
            session = self.current_session(task)
            if prepared.get('run_source'):
                source = prepared['run_source']
                if session.get('_run_source',source)['run_id']!=source['run_id']:
                    raise ValueError('不能把原作品的编剧任务转移到其他作品')
                current = self.run_brief(source,args['feedback'],prepared,task_id=task['task_id'])
                context = session['context_bundle']
                previous = {row['slot_id']:row.get('ref_token') for row in context.get('cast_assets') or []}
                actual = {row['slot_id']:row.get('ref_token') for row in current.get('cast_assets') or []}
                if previous!=actual:
                    raise ValueError('原作品角色槽位或素材变体已变化，不能套用旧稿')
                if (context.get('blueprint_id') or 'free_create')!=current['blueprint_id']:
                    raise ValueError('原作品蓝图已变化，不能套用旧稿')
                if context.get('_reference_snapshot')!=prepared.get('analysis_snapshot'):
                    raise ValueError('原片分析版本已变化，请先核对旧稿来源')
                context.update({k:v for k,v in current.items() if k in
                    ('existing_script_context','duration_sec','aspect_ratio','target_style','enable_audio')})
                session['_run_source'] = source
        elif task:
            raise writer.failed('scriptwriter_draft_missing', '原步骤尚未保存可修改的上下文，请读取原任务原因')
        else:
            material_refs = self.material_context()
            if prepared.get('run_source'):
                args_for_cli = {**args,'brief':self.run_brief(prepared['run_source'],args['brief']['intent'],prepared)}
            else:
                args_for_cli = args
            analysis = None
            if prepared.get('analysis_snapshot'):
                snapshot = prepared['analysis_snapshot']
                artifact = self.get(snapshot['artifact_ref'])
                from shared.video_analysis_facts import bound
                analysis = {'task_id':snapshot['task_id'],'summary':bound(artifact,snapshot),'snapshot':snapshot}
            session = self.protocol('initialize', {'operation': args_for_cli, 'settings': settings,
                'profile_text': self.get(settings['prompt_ref'], text=True) if settings.get('prompt_ref') else None,
                'analysis':analysis})
            session['context_bundle']['_material_refs'] = material_refs
            if prepared.get('run_source'):
                session['_run_source'] = prepared['run_source']
            from shared.catalog_selection import require_tokens,writer_tokens
            with db.tx() as cur:
                writer.fence(cur,tools.cid,tools.turn,tools.lease)
                require_tokens(cur,tools.cid,writer_tokens(session['context_bundle']))
        if session.get('_run_source'):
            prepared['run_source'] = session['_run_source']
        step = {'session':session,'operation':args}
        revision_prompt = prepared.get('revision_prompt')
        if revision_prompt:
            step['revision_prompt'] = revision_prompt
            if revision_prompt.get('prompt_ref'):
                step['profile_text'] = self.get(revision_prompt['prompt_ref'],text=True)
        messages = self.protocol('prepare', step)['messages'] if model_step else []
        if revision_prompt:
            session['system_prompt'] = messages[0]['content']
            session['revision_prompt_hash'] = db.fingerprint(revision_prompt)
        # Local edits validate before an intent; the authoritative operation
        # revision is attached only after SQL reservation.
        result = None if model_step else self.protocol('edit', {'session': session, 'operation': args})
        request_bytes = len(transport.request_payload(session['model'], messages, role='script_writer')) if model_step else 0
        if request_bytes > value('SCRIPT_WRITER_INPUT_BYTES'):
            raise writer.failed('scriptwriter_input_limit', f'编剧请求 {request_bytes} 字节，超过输入上限')
        input_ref = self.put({'session': session, 'messages': messages, 'operation': args})
        required = (value('SCRIPT_WRITER_STEP_SECONDS') if model_step else 0) + 2 * value('SCRIPT_WRITER_STORAGE_SECONDS') + 105
        if self.deadline - monotonic() < required:
            raise writer.failed('scriptwriter_deadline', f'编剧剩余执行时间不足 {required} 秒；没有发起新模型请求')
        operation = writer.reserve(tools.cid, tools.turn, tools.lease, args, prepared, input_ref,
            request_bytes + value('SCRIPT_WRITER_OUTPUT_TOKENS') if model_step else 0)
        if operation.get('prior'):
            return self.prior(operation['prior'])
        request_id, result_ref = None, None
        started = False
        observation = {}
        phase = 'admission'
        try:
            session.update(task_id=operation['task_id'], revision=operation['revision'])
            if model_step:
                request = ledger.reserve(prepared['session_id'], tools.lease, tools.turn,
                    db.fingerprint([operation['task_id'], operation['revision'], input_ref, session['model']]))
                request_id = request['request_id']
                writer.started(operation, request_id)
                started = True
                phase = 'model_request'
                answer = transport.complete(messages, request_id=request_id, configuration=configuration,
                    check=self.check, observation=observation, role='script_writer',
                    progress=Progress(operation, request_id, role='script_writer'))
                phase = 'response_storage'
                response_ref = self.put({'task_id': operation['task_id'], 'revision': operation['revision'],
                    'model_request_id': request_id, 'response': answer})
                writer.response_receipt(operation, request_id, response_ref)
                phase = 'response_validation'
                result = self.protocol('apply', {'session': session, 'operation': args,
                    'messages': messages, 'response': answer})
            else:
                result.update(task_id=operation['task_id'], revision=operation['revision'])
            phase = 'result_storage'
            result_ref = self.put(result)
            phase = 'publication'
            writer.publish(operation, result, result_ref)
            phase = 'presentation'
            obs.event('script_writer.published', task_id=operation['task_id'], revision=operation['revision'],
                      operation=args['action'], result_revision=result.get('artifact_version', 0),
                      result_category=result['context_bundle']['production_mode'], status=result['status'],
                      model_request_id=request_id)
            return self.view(result)
        except Exception as error:
            if request_id and not started:
                ledger.finish(request_id, 'rejected', 'scriptwriter_not_sent')
            if result_ref:
                result_error(operation, 'scriptwriter', 'completed' if model_step else 'none', phase, error,
                    lambda: writer.receipt(operation, result_ref=result_ref,
                        artifact_version=result['artifact_version'] if result['status'] == 'completed' else None))
            failure = error.failure if isinstance(error, OperationError) else None
            effect = (observation.get('side_effect_state') or (failure.side_effect_state if failure
                      else 'unknown' if started else 'none')) if model_step else 'none'
            code = failure.code if failure else error.code if isinstance(error, ledger.Rejected) else 'scriptwriter_step_failed'
            reason = failure.message if failure else ('模型准入未通过：' + code if isinstance(error, ledger.Rejected)
                      else from_exception(error, phase).message)
            if isinstance(error, Cancelled):
                code, reason = 'scriptwriter_cancelled', '已停止本地编剧处理，原请求结果按已保存的回执保留'
            detail = writer.failure_record(code, reason, side_effect=effect, phase=phase)
            detail['guidance'] = task_guidance(operation, detail)
            writer.fail(operation, code, unknown=effect == 'unknown', failure=detail)
            obs.event('script_writer.step_failed', level=logging.ERROR, task_id=operation['task_id'],
                revision=operation['revision'], model_request_id=request_id, error_code=code,
                error_phase=phase, reason=safe_reason(reason), side_effect_state=effect,
                model_completed=effect == 'completed', **{key: val for key, val in observation.items() if key != 'side_effect_state'})
            if isinstance(error, (Cancelled, db.LeaseLost)):
                raise
            raise writer.original_failure({'failure': detail}) from error
