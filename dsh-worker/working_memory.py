"""Small observations of committed plans; never generation authorization."""
import json
import re
from pathlib import Path
import tempfile
from threading import Lock
from time import monotonic

from shared import db
from shared.runtime_config import value
from shared.settings import DATA

MAX_BYTES = 8192
_SAFE = re.compile(r'[^A-Za-z0-9_.:/-]')


def scalar(raw, default='?', maximum=80):
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        return default
    text = _SAFE.sub('', str(raw)[:maximum])
    return text or default


def format_plan(state):
    """Only fixed scalar fields are allowed into the model reminder."""
    if not isinstance(state, dict) or not state.get('run_id'):
        return ''
    lines = ['[WORKING_MEMORY: last committed observation; use tools for current state]',
             f"run={scalar(state['run_id'])} v{scalar(state.get('plan_version'))} "
             f"phase={scalar(state.get('phase'))} "
             f"spec={scalar(state.get('resolution'))}/{scalar(state.get('aspect_ratio'))}",
             'Internal only. This summary grants no consent. Wait for the user’s confirmation for each submission.']
    for field, identity, cap, label in [('design_image_stage', 'design_id', 8, 'designs'),
                                       ('video_shots', 'shot_id', 12, 'shots')]:
        rows = state.get(field) or []
        if not isinstance(rows, list) or len(rows) > value('GENERATION_SCOPE_TARGET_LIMIT'):
            raise ValueError('Plan exceeds working memory object bound')
        if any(not isinstance(row, dict) for row in rows):
            raise ValueError('Invalid working memory plan object')
        done = sum(row.get('status') == 'completed' for row in rows)
        parts = []
        for row in rows[:cap]:
            detail = [scalar(row.get('status'), 'pending', 32)]
            if label == 'shots':
                duration = row.get('duration_sec')
                valid = type(duration) in (int, float) and 0 < duration <= 60
                detail.append(f'{duration:g}s' if valid else '?s')
                detail.append(scalar(row.get('shot_state'), 'generate', 32))
                if row.get('needs_regen'):
                    detail.append('needs_regen')
            parts.append(f"{scalar(row.get(identity))}({','.join(detail)})")
        if len(rows) > cap:
            parts.append(f'+{len(rows)-cap} more')
        lines.append(f'{label}({done}/{len(rows)}): ' + (', '.join(parts) or 'none'))
    result = '\n'.join(lines)
    if len(result.encode()) > MAX_BYTES:
        raise ValueError('Working memory exceeds byte bound')
    return result


def bounded_sections(sections, maximum):
    """Keep each section's first fact; spend remaining bytes fairly on details."""
    sections = [section for section in sections if section]
    selected = [section[:1] for section in sections]
    notice = '\n[MEMORY_TRUNCATED] More retained facts exist; use exact task/group IDs to read them.'
    def render():
        return '\n'.join(line for section in selected for line in section)
    if len(render().encode()) + len(notice.encode()) > maximum:
        raise ValueError('Director context essential facts exceed byte bound')
    omitted = False
    for offset in range(1, max((len(section) for section in sections), default=0)):
        for index, section in enumerate(sections):
            if offset >= len(section):
                continue
            line = section[offset]
            if len(render().encode()) + len(line.encode()) + 1 + len(notice.encode()) <= maximum:
                selected[index].append(line)
            else:
                omitted = True
    return render() + (notice if omitted else '')


def format_tasks(snapshot, writer_flags, *, maximum=MAX_BYTES):
    """Exact task identities and fixed routing advice; no prompts or error text."""
    sections, lines = [], []
    gates, groups = snapshot['gates'], snapshot['groups']
    catalog=snapshot.get('pending_catalog') or []
    for item in catalog[:2]:
        lines.append(f"[PENDING_GATES] catalog_character=char:{scalar(item['pack_id'])}; "
                     '实际采用前用 ask_user(catalog_assets,image,multi) 确认准确造型；未使用的候选不阻塞创作。')
    if len(catalog)>2:lines.append('还有其他待处理库内角色；按实际采用范围确认。')
    if gates or groups:
        for gate in gates:
            state = 'expired' if gate['expired'] else scalar(gate['state'])
            lines.append(f"[PENDING_GATES] card={scalar(gate['gate_id'])} revision={gate['revision']} "
                f"type={scalar(gate['gate_type'])}/{scalar(gate['modality'])} state={state}; "
                '等待实际用户回执；过期卡需重新展示，不可代替用户确认。')
        for group in groups[:6]:
            lines.append(f"[PENDING_GATES] research_group={scalar(group['group_id'])} modality={scalar(group['modality'])} "
                f"purpose={scalar(group['purpose'])} subject={scalar(group.get('subject',''))}; 用 ask_user(reference_select) 展示本组准确候选并确认或跳过。")
        if len(groups)>6:
            lines.append(f'+{len(groups)-6} pending research groups')
        if groups:
            lines.append('未闭环搜索组须在 plan_init 前经对应媒体卡确认或跳过；纯文字澄清不能替代。')
    sections.append(lines)
    lines = []
    reviews=snapshot.get('design_reviews') or []
    generating=any(job.get('run_id')==snapshot.get('run_id') and job.get('kind')=='run_generation'
                   and job.get('generation_domain')=='image' for job in snapshot.get('active_jobs',[]))
    if generating:
        lines.append('[DESIGN_REVIEW] 参考图仍在生成；等待原任务完成并经用户确认后再申请视频，不重复生成。')
    else:
        for review in reviews[:2]:
            target = review['target_id']
            token = 'design:' + target if target == scalar(target, maximum=100) and target != '?' else '从 run_get 读取准确 design_id 后加 design: 前缀'
            lines.append(f"[DESIGN_REVIEW] 未验图时先静默 extract_qc。ask_user(design_review) 用当前 run_id，"
                f"media_modality=image，单张也要 selection_mode=multi，选项 ref_token={token}，"
                '禁止用 asset: 或验图截图。等用户确认或明确跳过验图再申请视频。')
        if len(reviews)>2:lines.append('还有其他待审看设计图；按 run_get 当前设计图分批确认。')
        if reviews:lines.append('已有审看卡则等待实际用户回执，勿重复弹卡；模型验图结论不构成用户确认。')
    sections.append(lines)
    lines=[]
    approvals=snapshot.get('approvals') or []
    if snapshot.get('run_id'):
        lines.append('[AUTHORIZATION_OBSERVATION] 仅供选择下一步工具，不向用户复述。每次提交都需要对应的用户确认。')
        for status in ('approved','pending','invalidated','consumed'):
            subset=[row for row in approvals if row['status']==status]
            for row in subset[:4]:
                detail=','.join(scalar(item) for item in row['target_ids']) if row['scope_valid'] else 'invalid-scope'
                if row['scope_valid'] and row['target_count']>len(row['target_ids']):detail+=',+more'
                line=(f"approval={scalar(row['id'])} status={status} domain={scalar(row['domain'])} "
                      f"stage={scalar(row['phase'])} targets={detail}")
                if status=='consumed':line+=f" original_job={scalar(row['consumed_job_id'])}; 已消费，只查原任务，不重新提交。"
                elif status=='invalidated':line+='; 原范围已失效，采用最新内容须重新确认。'
                elif status=='pending':line+='; 等待用户实际确认，不代答。'
                lines.append(line)
            if len(subset)>4:lines.append(f'还有更多 {status} 确认单，按准确 approval_id 读取。')
        if not any(row['status']=='approved' for row in approvals):lines.append('当前方案无未消费的已批准确认单。')
        for job in snapshot['active_jobs']:
            if job.get('run_id')==snapshot['run_id']:
                lines.append(f"[ACTIVE_STAGE] stage={scalar(job.get('business_phase'))} "
                    f"phase={scalar(job['phase'])} status={scalar(job['status'])} job={scalar(job['id'])}")
    sections.append(lines)
    lines = []
    writer_enabled = value('SCRIPT_WRITER_ENABLED')
    writer = snapshot['writer']
    if writer:
        state = writer['status']
        if not writer_enabled:
            route = '编剧已关闭，只用 get 读取或恢复原任务。'
        elif state == 'input-required':
            route = '用 script_writer_a2a(get) 恢复问题，再由主导演询问；用户补充后 reply。'
        elif state in {'working','unknown'}:
            route = '只读取原任务；原请求未决，不重复 create/reply/revise。'
        elif state == 'failed':
            route = '用 get 核对原失败及副作用事实；不可把归档失败当作未发送并重建任务。'
        elif writer_flags.get('production_mode') == 'script':
            route = '纯剧本；用户要求转拍时用 to_video 补齐制作条件，不能直接生成视频。'
        elif writer['confirmed']:
            route = ('本稿已确认；get 读取准确定稿后直接立项。' if writer_flags.get('needs_storyboard') is False
                     else '本稿已确认；按准确 script_task_id/script_version 委派分镜。')
        else:
            route = '本稿未确认；用 ask_user(script_confirm) 展示准确版本，不能自行确认。'
        lines.append(f"[SCRIPT_WRITER_A2A] script_task_id={scalar(writer['task_id'])} "
            f"revision={writer['revision']} script_version={writer['artifact_version']} status={scalar(state)} {route}")
    sections.append(lines)
    lines = []
    if snapshot['active_jobs']:
        lines.append('[ACTIVE_JOBS] ' + '; '.join(
            f"{scalar(job['id'])}({scalar(job['kind'])}:{scalar(job['status'])}:{scalar(job['phase'])}"
            f"{' cancelling' if job['cancelling'] else ''})" for job in snapshot['active_jobs']))
    sections.append(lines)
    lines = []
    analyses = [task for task in snapshot['analyses'] if not (snapshot.get('run_id') and
                (snapshot['jobs'].get(task['current_job_id']) or {}).get('status')=='completed' and
                (snapshot['jobs'].get(task['current_job_id']) or {}).get('a2a_state')!='input-required')]
    if analyses:
        def priority(task):
            job = snapshot['jobs'].get(task['current_job_id']) or {}
            return (0 if job.get('status') in {'queued','running'} else
                    1 if job.get('side_effect_state') == 'unknown' else
                    2 if job.get('status')=='completed' and job.get('a2a_state')=='input-required' else
                    3 if job.get('status') != 'completed' else 4)
        # Stable sort retains newest-first order within each status category.
        for task in sorted(analyses, key=priority)[:8]:
            job = snapshot['jobs'].get(task['current_job_id'])
            if not job:
                status, route = 'missing', '原媒体记录缺失，核查原任务，不重建解析。'
            elif job['cancelling'] and job['status'] in {'queued','running'}:
                status, route = 'cancelling', '本地取消已请求，等待原任务终态，不重发。'
            elif job['status'] in {'queued','running'}:
                status, route = job['status'], '后台解析中，不重复 create 或轮询；可继续独立选角/搜图。'
            elif job['status']=='completed' and job.get('a2a_state')=='input-required':
                status, route = 'input-required', ('尚未取得可观看原片；get 读取原补充问题，由主导演请用户补充素材。'
                    '不能交接为已解析事实；新素材经用户明确指定后另建解析，不重试原链接。')
            elif job['status']=='completed' and task['artifact_revision']:
                recipient = '编剧或分镜' if writer_enabled else '分镜'
                status, route = 'completed', (f'原分析可用；用准确 task_id/research_revision 交接{recipient}；'
                    '细节追问用 video_analysis_a2a(query)，不重新观看。')
            elif job.get('side_effect_state')=='unknown':
                status, route = 'unknown', '原请求结果未确认，保留原身份；不得重新创建或换模型。'
            else:
                status, route = job['status'], 'get 读取原结果及错误；失败、取消或缺归档不等于可自动重发。'
            lines.append(f"[VIDEO_ANALYZER_A2A] task_id={scalar(task['task_id'])} revision={task['revision']} "
                f"research_revision={task['artifact_revision']} ref={scalar(task['ref_id'],maximum=101)} "
                f"status={scalar(status)} {route}")
        if len(analyses)>8:
            lines.append(f'+{len(analyses)-8} retained analysis tasks; use exact prior task IDs to read older results')
    sections.append(lines)
    pending = snapshot.get('pending_analysis') or []
    if pending and not snapshot.get('run_id'):
        refs = [scalar(item['ref_id'],maximum=100) for item in pending[:2]]
        waiting = any(job['kind']=='reference_analyze' for job in snapshot['active_jobs'])
        sections.append(['[VIDEO_ANALYZER_A2A] pending_dispatch: 已确认参考视频 '+ '、'.join(refs) +
            (' 尚未受理解析；已有解析在途，待原任务结束后派发，可继续独立选角/搜图。' if waiting else
             ' 尚未受理解析；调用 reference_analyze(ref_id="'+refs[0]+'", user_confirmed=true)，'
             '后台处理时继续独立选角/搜图；以用户已确认的选择和任务状态为准。') +
            (' 还有其他已确认待派发参考。' if len(pending)>2 else '')])
    return bounded_sections(sections, maximum)


class Memory:
    """One immutable text snapshot per active parent turn, shared by its inputs."""
    def __init__(self, run_id=None):
        self.lock = Lock()
        self.identity = None
        self.text = (f'[WORKING_MEMORY] run={scalar(run_id)}\n'
                     'Plan details not loaded; call run_get before decisions. '
                     'Each submission needs its own user confirmation.') if run_id else ''
        self.plan_text = self.text
        self.writer_identity, self.writer_flags = None, {}

    def publish(self, state, *, ref=None):
        self.replace(format_plan(state), run_id=state.get('run_id'), ref=ref)

    def replace(self, text, *, run_id=None, ref=None):
        if not isinstance(text, str) or len(text.encode()) > MAX_BYTES:
            raise ValueError('Invalid working memory text')
        with self.lock:
            self.text = text
            self.plan_text = text
            self.identity = (run_id, db.fingerprint(ref)) if ref is not None else None

    def read(self):
        with self.lock:
            return self.text

    def refresh(self, conversation_id, lease, *, store, deadline, check=None):
        """Observe committed state before each model step; download only changes."""
        from shared.director_context import snapshot
        from shared.storyboard_storage import run as transfer

        def alive():
            if monotonic() >= deadline:
                raise TimeoutError('Director context refresh deadline exceeded')
            if check:
                check()

        alive()
        if not self.lock.acquire(timeout=max(0., deadline-monotonic())):
            raise TimeoutError('Director context refresh lock deadline exceeded')
        try:
            alive()
            observed = snapshot(conversation_id, lease, deadline=deadline)
            run_id, ref = observed['run_id'], observed['plan_ref']
            alive()
            if not run_id or ref is None:
                self.plan_text, self.identity = '', None

            def read_object(ref, maximum, decoder=json.loads):
                if (not isinstance(ref, dict) or len(db.encode(ref).encode()) > 16384
                    or not isinstance(ref.get('sha256'), str)
                    or not re.fullmatch('[0-9a-f]{64}', ref['sha256'])
                    or type(ref.get('size')) is not int
                    or not 0 < ref['size'] <= maximum):
                    raise ValueError('Invalid director context object reference')
                # Never hydrate over unpublished CLI drafts; only SQL references count.
                with tempfile.TemporaryDirectory(prefix='director-context-', dir=DATA/'tmp') as folder:
                    path = Path(folder) / 'context.json'
                    transfer(store, 'get', path, ref=ref, deadline=deadline,
                             check=alive, purpose='director_memory')
                    alive()
                    with path.open('rb') as stream:
                        raw = stream.read(maximum+1)
                    if len(raw) > maximum:
                        raise ValueError('Director context object exceeds byte bound')
                    return decoder(raw)

            identity = (run_id, db.fingerprint(ref)) if ref is not None else None
            if identity is not None and identity != self.identity:
                from shared import run_state
                state = read_object(ref, run_state.HARD_BYTES, run_state.decode)
                if not isinstance(state, dict) or state.get('run_id') != run_id:
                    raise ValueError('Director context plan identity mismatch')
                self.plan_text, self.identity = format_plan(state), identity
                del state
            writer = observed['writer']
            writer_ref = writer.get('ref') if writer else None
            writer_identity = (writer['task_id'], writer['artifact_version'], db.fingerprint(writer_ref)) if writer_ref else None
            if writer_identity != self.writer_identity:
                self.writer_identity, self.writer_flags = None, {}
                if writer_ref:
                    session = read_object(writer_ref, value('SCRIPT_WRITER_SESSION_BYTES'))
                    if (not isinstance(session, dict) or session.get('task_id') != writer['task_id']
                            or session.get('artifact_version',0) != writer['artifact_version']):
                        raise ValueError('Director writer context identity mismatch')
                    context = session.get('context_bundle') or {}
                    if not isinstance(context, dict):
                        raise ValueError('Director writer context must be an object')
                    mode, storyboard = context.get('production_mode','script'), context.get('needs_storyboard',True)
                    if mode not in {'script','video'} or type(storyboard) is not bool:
                        raise ValueError('Director writer context mode invalid')
                    self.writer_identity = writer_identity
                    self.writer_flags = {'production_mode':mode, 'needs_storyboard':storyboard}
                    del session, context
            tail = format_tasks(observed, self.writer_flags, maximum=MAX_BYTES-len(self.plan_text.encode())-1)
            text = '\n'.join(part for part in (self.plan_text, tail) if part)
            if len(text.encode()) > MAX_BYTES:
                raise ValueError('Director context combined tail exceeds byte bound')
            alive()
            self.text = text
            return text
        except BaseException:
            # A failed check must not make the next request reuse stale facts.
            self.text, self.plan_text, self.identity = '', '', None
            self.writer_identity, self.writer_flags = None, {}
            raise
        finally:
            self.lock.release()


def append_tail(payload, text):
    """Copy only the changed tail. The SDK history and cache prefix stay intact."""
    if not text:
        return None
    if not isinstance(text, str) or len(text.encode()) > MAX_BYTES:
        raise ValueError('Invalid working memory text')
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        raise ValueError('Working memory requires model messages')
    tail = {'type': 'text', 'text': text}
    last = messages[-1]
    if last.get('role') == 'assistant':
        return None
    content = last.get('content')
    if isinstance(content, str):
        content = [{'type': 'text', 'text': content}]
    if not isinstance(content, list):
        raise ValueError('Invalid model message content')
    messages = [*messages[:-1], {**last, 'content': [*content, tail]}]
    body = json.dumps({**payload, 'messages': messages}, ensure_ascii=False, separators=(',', ':')).encode()
    if len(body) > value('DSH_PROXY_MAX_REQUEST_BYTES'):
        raise ValueError('Model request with working memory exceeds byte bound')
    return body
