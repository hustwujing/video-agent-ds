"""Media-worker orchestration over frozen source bytes and the original SQL model ledger."""
from dataclasses import replace
import json
from pathlib import Path
from time import monotonic, time

from shared import db, media, storyboard_storage, video_analysis
from shared.business import options, run_cli
from shared.errors import OperationError, media_failure
from shared.objects import public
from shared.runtime_config import OPTIONS, value
from shared.storage_budget import require_space


def result_body(brief, artifact, root, limit):
    """Reuse the archive's absolute observations, independently of the suggested retake."""
    def encode(row):
        return json.dumps(row, ensure_ascii=False, allow_nan=False).encode()

    visible = public(brief, root)
    data = encode(visible)
    if len(data) > limit:
        raise ValueError('Analysis brief exceeds bound')
    shots = artifact.get('observed_shots') if artifact else None
    if not isinstance(shots, list) or not 1 <= len(shots) <= 32:
        return brief, data
    times = []
    for shot in shots:
        if not isinstance(shot, dict):
            return brief, data
        start, end = shot.get('start_sec'), shot.get('end_sec')
        if not all(type(t) in (float, int) and 0 <= t < float('inf') for t in (start, end)) or start >= end:
            return brief, data
        times.append({'start_sec': start, 'end_sec': end})
    evidence = {
        'observed_shots': times,
        'timing_note': '按镜头顺序列出原片估计起止秒数。请直接据此回答时间问题，不自动追问。'
                       'shots_preview 时长为拍摄建议，勿当作原片时间或逐帧测量值。',
    }
    # The existing receipt and its limit take priority over the additional projection.
    candidate = encode({**visible, **evidence})
    if len(candidate) > limit:
        return brief, data
    return {**brief, **evidence}, candidate


class Execution:
    def __init__(self, job, root, store, check):
        self.job, self.root, self.store, self.check = job, root, store, check
        started = job.get('processing_started_at')
        if started is None:raise video_analysis.failure('video_analysis_start_missing','解析缺少原执行起点',effect='unknown')
        self.deadline = monotonic() + value('REFERENCE_ANALYSIS_TIMEOUT_SECONDS') - max(0,time()-started/1000)
        self.scope = video_analysis.model_scope(job)

    def transfer(self, action, path, ref=None, *, large=False):
        if self.check:self.check()
        path.parent.mkdir(parents=True,exist_ok=True)
        return storyboard_storage.run(self.store,action,path,ref=ref,check=self.check,deadline=self.deadline,
                                      purpose='video_analysis_media' if large else 'video_analysis', job=self.job)

    def read(self, ref, name, maximum):
        video_analysis.object_ref(ref,maximum)
        path = self.root / name
        self.transfer('get',path,ref)
        with path.open('rb') as source:body=source.read(maximum+1)
        if len(body)>maximum:raise video_analysis.failure('video_analysis_read_limit','解析原正文超过字节上限')
        return json.loads(body)

    def profile(self):
        ref = self.scope['effective_settings'].get('prompt_ref')
        if not ref:return ''
        path = self.root / '.analysis-profile.txt'
        video_analysis.object_ref(ref,OPTIONS['AGENT_PROFILE_BYTES'][2])
        self.transfer('get',path,ref)
        return path.read_text(encoding='utf-8')

    def cli(self, command):
        if self.check:self.check()
        remaining = self.deadline-monotonic()
        if remaining<=0:raise video_analysis.failure('video_analysis_deadline','解析已到原执行期限',effect='unknown')
        result = run_cli(command,self.root,editing=True,job=self.job,timeout=remaining,check=self.check)
        failed = media_failure(result,'reference_analyze')
        if failed:raise OperationError(failed)
        return result

    def control(self, data):
        path = self.root / '.analysis-control.json'
        body = json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        if len(body)>value('VIDEO_ANALYSIS_ARTIFACT_BYTES')+OPTIONS['AGENT_PROFILE_BYTES'][2]+32768:
            raise video_analysis.failure('video_analysis_control_limit','解析输入超过宿主字节上限')
        path.write_bytes(body)
        return path

    def original_file(self, ref, name):
        if type(ref.get('size')) is not int or not 0<ref['size']<=value('MAX_UPLOAD_BYTES'):
            raise video_analysis.failure('video_analysis_source_limit','解析原片超过文件字节上限')
        require_space(self.root,2*ref['size'])
        path = self.root / 'runs/_inputs' / name
        self.transfer('get',path,ref,large=True)
        return path

    def prepare(self):
        prepared = self.scope.get('prepared')
        if prepared is None:
            operation = self.scope['operation']
            source = self.scope['source']
            command = ['reference-analyze','--prepare-only','--user-confirmed']
            original_path = None
            if self.scope['action']=='refine':
                captured = self.scope['observed_source']
                original_path = self.original_file(captured['object_ref'],'.analysis-original.mp4')
                command += ['--asset-path',str(original_path),'--start-sec',str(operation['start_sec']-captured['window'][0]),
                            '--end-sec',str(operation['end_sec']-captured['window'][0])]
            elif source.get('asset_id'):
                suffix = Path(source['name']).suffix.lower()
                if suffix not in {'.mp4','.mov','.webm','.mkv','.avi','.m4v'}:suffix='.mp4'
                original_path = self.original_file(source['object_ref'],'.analysis-original'+suffix)
                command += ['--asset-path',str(original_path)]
                command += options(operation,{'start_sec':'--start-sec','end_sec':'--end-sec'})
            else:
                path = self.root / source['record_path']
                self.transfer('get',path,source['record_ref'])
                command += ['--ref-id',source['ref_id']]
                command += options(operation,{'start_sec':'--start-sec','end_sec':'--end-sec'})
            metadata = self.cli(command)
            if metadata.get('status')=='metadata_only_cannot_watch' and self.scope['action']=='create':
                metadata = video_analysis.input_required(metadata)
                video_analysis.record_prepared(self.job,{'metadata':metadata,'files':{}},None)
                self.scope = video_analysis.model_scope(self.job)
                return metadata
            if metadata.get('status')!='prepared':
                raise video_analysis.failure('video_analysis_source_unavailable','无法读取原片画面，请提供原视频文件')
            metadata['research_ref_id'] = 'analysis_' + self.scope['task_id'] + '_r' + str(self.scope['revision'])
            if self.scope['action']=='create' and source.get('asset_id'):metadata['title']=source['name']
            if self.scope['action']=='refine':
                original = self.read(self.scope['artifact_ref'],'.analysis-original.json',value('VIDEO_ANALYSIS_ARTIFACT_BYTES'))
                metadata.update(analyzed_window=[operation['start_sec'],operation['end_sec']],
                                original_duration_sec=original['original_duration_sec'],title=original['title'])
            files = {}
            for key in ('video_path','sprite_path','gallery_first_img'):
                if not metadata.get(key):continue
                path = Path(metadata[key]).resolve()
                if not path.is_relative_to(self.root.resolve()) or not path.is_file() or path.is_symlink():
                    raise video_analysis.failure('video_analysis_source_path','解析原片不属于当前任务工作区')
                relative = path.relative_to(self.root.resolve()).as_posix()
                if relative not in files:files[relative] = self.transfer('put',path,large=True)
                metadata[key] = relative
            observed = self.scope['observed_source']
            if observed is None and metadata.get('video_path'):
                if original_path is not None:
                    observed = {'object_ref':self.transfer('put',original_path,large=True),
                                'window':[0,metadata['original_duration_sec']]}
                else:
                    observed = {'object_ref':files[metadata['video_path']],
                                'window':metadata['analyzed_window'] or [0,metadata['duration_sec']]}
            prepared = {'metadata':metadata,'files':files}
            video_analysis.record_prepared(self.job,prepared,observed)
            self.scope = video_analysis.model_scope(self.job)
        else:
            files = prepared['files']
            if len(files)>3:raise video_analysis.failure('video_analysis_source_limit','原解析准备文件超过边界')
            for relative,ref in files.items():
                path = self.root / relative
                if not path.resolve().is_relative_to(self.root.resolve()):raise ValueError('Invalid frozen analysis path')
                self.transfer('get',path,ref,large=True)
        metadata = dict(prepared['metadata'])
        for key in ('video_path','sprite_path','gallery_first_img'):
            if metadata.get(key):metadata[key]=str(self.root/metadata[key])
        return metadata

    def archive(self, brief, artifact=None):
        effect = 'none' if video_analysis.needs_input(self.scope) else 'completed'
        brief = {**brief,'a2a_state':'input-required' if effect=='none' else 'completed'}
        try:
            if artifact is not None:
                artifact = {**artifact,'analysis_task_id':self.scope['task_id'],
                            'analysis_revision':self.scope['revision'],'analysis_job_id':self.job['id']}
                path = self.root / '.analysis-artifact.json'
                data = json.dumps(public(artifact,self.root),ensure_ascii=False,allow_nan=False).encode()
                if len(data)>value('VIDEO_ANALYSIS_ARTIFACT_BYTES'):raise ValueError('Analysis artifact exceeds bound')
                path.write_bytes(data)
                artifact_ref = self.transfer('put',path)
            else:artifact_ref=self.scope['artifact_ref']
            path = self.root / '.analysis-result.json'
            brief, data = result_body(brief, artifact, self.root, value('VIDEO_ANALYSIS_QUERY_RESPONSE_BYTES'))
            path.write_bytes(data)
            result_ref = self.transfer('put',path)
        except OperationError as error:
            # A model receipt cannot establish whether the last object PUT committed.
            # Unknown writes are not eligible for defer_collection or another PUT.
            if error.failure.side_effect_state == 'unknown':
                raise
            wrapped = OperationError(replace(error.failure,side_effect_state=effect,retryable=False))
            wrapped.storage_receipt = getattr(error, 'storage_receipt', None)
            raise wrapped from error
        except (ValueError,OSError) as error:
            raise video_analysis.failure('video_analysis_archive_failed','原解析已返回，但结果归档未完成',effect=effect) from error
        self.job['_analysis_result'] = {'task_id':self.scope['task_id'],'revision':self.scope['revision'],
            'job_id':self.job['id'],'artifact_ref':artifact_ref,'result_ref':result_ref,
            'observed_source':self.scope['observed_source']}
        return {**brief,'task_id':self.scope['task_id'],'revision':self.scope['revision']}

    def run(self):
        if self.scope['action']=='query':
            profile = self.profile()
            artifact = self.read(self.scope['artifact_ref'],'.analysis-original.json',value('VIDEO_ANALYSIS_ARTIFACT_BYTES'))
            control = self.control({'analysis':artifact,'question':self.scope['operation']['question'],'profile':profile})
            media.phase(self.job,'executing')
            answer = self.cli(['video-analysis-query','--input',str(control)])
            return self.archive(answer)
        prepared = self.prepare()
        if video_analysis.needs_input(self.scope):
            return self.archive(prepared)
        profile = self.profile()
        control = self.control({'prepared':prepared,'profile':profile,
            'video_recommendation':self.scope.get('video_recommendation'),
            'focus':self.scope['operation'].get('focus',''),
            'model_call_limit':self.scope['model_call_limit']})
        command = ['reference-analyze','--ref-id',prepared['research_ref_id'],'--user-confirmed',
                   '--prepared-input',str(control)]
        operation = self.scope['operation']
        command += options(operation,{'creative_goal':'--creative-goal','max_shots':'--max-shots'})
        if operation.get('focus'):command+=['--creative-goal',operation['focus']]
        media.phase(self.job,'executing')
        brief = self.cli(command)
        try:
            path = self.root / 'runs/_research' / (prepared['research_ref_id']+'.analysis.json')
            with path.open('rb') as stream:body=stream.read(value('VIDEO_ANALYSIS_ARTIFACT_BYTES')+1)
            if len(body)>value('VIDEO_ANALYSIS_ARTIFACT_BYTES'):raise ValueError('Analysis body exceeds bound')
            artifact = json.loads(body)
        except (OSError,ValueError,TypeError) as error:
            raise video_analysis.failure('video_analysis_local_result_missing',
                '原模型已返回，但本地解析正文缺失或无效',effect='completed') from error
        return self.archive(brief,artifact)


def run(job,root,store,check=None):
    return Execution(job,root,store,check).run()
