"""Explicit owned paid video cases. Default plan is offline; start never resumes.

observe only reads original identities/artifacts. It never submits or approves.
Unknown, timeout and process death retain the journal; never rerun start to retry.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile

from v6_video_acceptance import (SELECTORS, VideoAudit, MediaPoolProof, continuation_binding, digest,
                                frozen_parameters, media_file, original_receipt, require, MAX_MEDIA_BYTES)


def load_journal(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024**2,
            'Expected a bounded original invocation journal')
    require(path.stat().st_uid == os.getuid() and not path.stat().st_mode & 0o077,
            'Invocation journal must be private and owned by this operator')
    result = json.loads(path.read_text())
    require(isinstance(result.get('fixture'), dict) and result.get('run_id'), 'Journal has no original fixture/run')
    return result


def original_video_take(shot):
    from shared.video_continuation import selected_take
    identity = selected_take(shot)
    require(len(shot['takes']) == 1, 'Exact test shot must have one original Take')
    take = shot['takes'][shot['active_take_index']]
    require(all(take.get(key) == value for key, value in identity.items()), 'Selected Take identity changed')
    return take


def claim_child(args, saved):
    claim = args.parent_journal.with_suffix('.continuation-claim')
    prior_path = args.previous_child_journal
    prior_hash = None
    if prior_path:
        require(claim.is_file() and not claim.is_symlink() and claim.stat().st_size <= 4096
                and claim.stat().st_uid == os.getuid() and not claim.stat().st_mode & 0o077
                and claim.read_text() == str(prior_path.absolute()) + '\n',
                'Previous child is not the original exclusive claim')
        prior = load_journal(prior_path)
        prior_hash = digest(prior_path)
        parent = prior.get('reused_parent') or {}
        require(prior.get('case') == saved.get('case') == SELECTORS['continuation']
                and prior.get('parent_journal_sha256') == digest(args.parent_journal)
                and prior['fixture'] == saved['fixture'] and prior['run_id'] == saved['run_id']
                and prior.get('jobs') == [] and 'planned_targets' not in prior
                and prior.get('error_type') == 'ValueError' and prior.get('error') == 'Original child route changed'
                and prior.get('passed') is False and prior.get('max_credits') == args.max_credits
                and len(saved.get('planned_targets') or []) == 2 and len(saved.get('jobs') or []) == 1
                and parent.get('verified') is True and parent.get('selected') == [args.parent_shot]
                and all(parent.get(k) and parent[k] == saved['jobs'][0].get(k)
                        for k in ('job_id', 'approval_id', 'selected', 'domain', 'state')),
                'Only an exact pre-approval route refusal can be recovered')
        claim = args.parent_journal.with_suffix('.recovery-claim')
    with claim.open('x') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(str(args.output.absolute()) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(claim.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return prior_hash


def narrow_identical_routes(state):
    """Only after the original pending dependency and both compiled routes match."""
    parent, child = state['video_shots']
    routes = child['adapter_routes']
    primary = routes['primary']
    def canonical(value):
        return json.dumps(value, sort_keys=True, allow_nan=False)
    require(set(routes) == {'primary', 'fallback_1', 'fallback_2'}
            and canonical(routes) == canonical(parent.get('adapter_routes'))
            and all(canonical(route) == canonical(primary) for route in routes.values())
            and primary.get('model') and primary['model'] == state['generation_settings']['video']['model']
            and primary['params'].get('duration') == child.get('duration_sec') == 5
            and child.get('prefer_route') in (None, 'primary'),
            'Pending recovery requires identical frozen five-second routes')
    child['adapter_routes'] = {'primary': primary}


def pending_child(saved, state, parent_shot, *, repair=False):
    """Only the exact never-submitted second target of the original two-shot case."""
    targets, jobs = saved.get('planned_targets'), saved.get('jobs')
    require(saved.get('case') == SELECTORS['continuation'] and isinstance(targets, list)
            and len(targets) == 2 and targets[0] == parent_shot and targets[1] != parent_shot,
            'Pending-child recovery requires the original ordered two-target continuation journal')
    require(isinstance(jobs, list) and len(jobs) == 1 and jobs[0].get('selected') == [parent_shot]
            and jobs[0].get('domain') == 'video' and jobs[0].get('state') == 'completed'
            and jobs[0].get('job_id') and jobs[0].get('approval_id'),
            'Original journal must contain only one completed parent submission and no child intent')
    shots = state.get('video_shots') or []
    require(state.get('run_id') == saved['run_id'] and [shot.get('shot_id') for shot in shots] == targets,
            'Original ordered shot set changed; no new compilation or positional matching is allowed')
    child = shots[1]
    require(child.get('continue_from_shot') == parent_shot and child.get('shot_state') == 'generate'
            and child.get('status') == 'pending'
            and not any(child.get(key) for key in ('takes', 'task_id', 'active_task_id', 'continuation_binding',
                                                   'generated_local_path', 'result_url', 'attempts')),
            'Original child is not an untouched pending dependency of the exact parent')
    if repair:
        narrow_identical_routes(state)
    require(set(child.get('adapter_routes') or {}) == {'primary'}, 'Original child route changed')
    return targets[1]


def require_original_lookup(reply, task_id, *, diagnostic=None):
    from shared import provider
    from core.executor import _extract_result_url
    data, returned_id = provider.task_data(reply)
    task = data.get('task') if isinstance(data.get('task'), dict) else data
    status = str(task.get('status') or '').lower()
    matched = returned_id == task_id
    known = provider.SUCCESS | provider.TERMINAL_ERROR | {'pending', 'queued', 'running', 'processing', 'creating'}
    safe_status = status if status in known else 'missing_or_unrecognized'
    ok = reply.get('ok') if type(reply.get('ok')) is bool else None
    if diagnostic is not None:
        diagnostic.update(ok=ok, status=safe_status, task_match=matched)
    if not (ok is True and matched and status in provider.SUCCESS):
        raise ObservationValidationError('original_provider_not_positively_completed',
                                         {'ok': ok, 'status': safe_status, 'task_match': matched},
                                         f'Original supplier task is not positively completed: ok={ok}, status={safe_status}, task_match={matched}')
    url = _extract_result_url(data)
    require(url, 'Original supplier lookup has no media URL')
    return url


def save_lookup_receipt(output, attempt, reply):
    """Private original response; never expose prompts/URLs through public diagnostics."""
    import uuid
    import hashlib
    raw = (json.dumps(reply, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
    require(len(raw) <= 512 * 1024, 'Original supplier lookup receipt exceeds 512 KiB')
    directory = output.with_suffix('.provider-receipts')
    directory.mkdir(mode=0o700, exist_ok=True)
    require(not directory.is_symlink(), 'Original supplier receipt directory must not be a symlink')
    path = directory / (uuid.uuid4().hex + '.json')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    attempt['lookup_receipt'] = {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw)}


@contextmanager
def observation_material_view(task_id):
    """Read the original task's grants; never inherit, pin, renew or publish refs.

    Package leasing may populate the bounded local cache. Its optional SQL cache
    status reporter must be disabled in this standalone observation process.
    """
    from shared import library_paths, material_cache
    from shared.runtime_config import value
    if not value('LIBRARY_SYNC_ENABLED'):
        with library_paths.pinned() as root:
            yield root
        return
    if material_cache._node is not None:
        raise ObservationValidationError('material_cache_reporter_enabled', {'reporter_configured': True},
                                         'Read-only observation requires an unconfigured material cache reporter')
    views = library_paths.cache_root() / 'task-views'
    views.mkdir(parents=True, exist_ok=True)
    # Unlike task_view(), observation needs no current-release marker. Own the
    # directory before reading refs so initialization failures also clean it up.
    with tempfile.TemporaryDirectory(prefix='observation-', dir=views) as folder:
        root, handles = Path(folder), []
        token = library_paths._package_handles.set(handles)
        try:
            library_paths.attach_task_refs(root, 'turn', task_id)
            if not handles:
                raise ObservationValidationError('original_material_grants_missing', {'package_count': 0},
                                                 'Original task has no active exact material grants; observation cannot repin')
            with library_paths.bound(root):
                yield root
        finally:
            library_paths._package_handles.reset(token)
            for fd in handles:
                os.close(fd)


class ObservationValidationError(ValueError):
    def __init__(self, reason, data, message):
        super().__init__(message)
        self.reason, self.data = reason, data


def workflow_class():
    # Delayed imports keep plan/help and pure contract checks fully offline.
    from run_real_generation_domains import Canary
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
    from shared import db, generation_scope, generation_settings, library_paths, script_confirmation, workspace_projection
    from shared.business import run_cli
    from shared.settings import DATA
    from shared.workspace import metadata, read_state

    class VideoCanary(Canary):
        @contextmanager
        def workspace(self):
            # Read-only even in observe mode. No renewed lease, approval, task or provider mutation.
            if getattr(self, 'observation_only', False):
                self.report['observation']['stage'] = 'workspace_metadata_hydration'
            with db.connect() as connection, connection.cursor() as cur:
                cur.execute('SELECT owner_id,workspace FROM conversations WHERE id=%s AND is_deleted=0', (self.case['cid'],))
                row = cur.fetchone()
                require(row and row['owner_id'] == self.case['uid'], 'Original fixture owner is unavailable')
                manifest = db.decode(row['workspace']) or {}
                require(len(manifest) <= 256 and sum(ref['size'] for ref in manifest.values()) <= 2 * MAX_MEDIA_BYTES,
                        'Owned test workspace exceeds 256 files or one GiB')
            with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as folder, \
                    (observation_material_view(self.case['tid']) if getattr(self, 'observation_only', False) else
                     library_paths.pinned_task('turn', self.case['tid'], self.case['cid'])):
                root = Path(folder) / self.case['cid']
                root.mkdir()
                self.store.hydrate(metadata(manifest), root, portable=True)
                yield root, manifest

        def owned_for_submission(self):
            with db.tx() as cur:
                row = db.fence(cur, self.case['cid'], self.case['lease'])
                require(row['owner_id'] == self.case['uid'] and not row.get('director_cancel_requested'),
                        'Original fixture owner changed or director was cancelled')
                cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0', (self.case['uid'],))
                account = cur.fetchone()
                require(account and account['username'] == 'real-material-' + self.case['uid'][:12], 'Not an owned artificial test account')
                cur.execute('SELECT id,status,cancel_requested FROM turns WHERE id=%s AND conversation_id=%s AND owner_id=%s',
                            (self.case['tid'], self.case['cid'], self.case['uid']))
                turn = cur.fetchone()
                require(turn and turn['status'] == 'running' and not turn['cancel_requested'], 'Original artificial turn is not running')
                cur.execute('SELECT id,status,cancel_requested FROM media_jobs FORCE INDEX(uk_media_dedupe) WHERE conversation_id=%s ORDER BY dedupe_key LIMIT 5', (self.case['cid'],))
                jobs = cur.fetchall()
                require(len(jobs) < 5 and all(job['status'] == 'completed' and not job['cancel_requested'] for job in jobs),
                        'Original fixture has unresolved, failed or excessive work; observe original jobs only')

        def check_paid_workspace(self, state, selected):
            targets = [s for s in state['video_shots'] if s['shot_id'] in selected]
            require([s['shot_id'] for s in targets] == selected and len(selected) == 1
                    and set(targets[0]['adapter_routes']) == {'primary'}
                    and targets[0]['adapter_routes']['primary']['model'] == state['generation_settings']['video']['model']
                    and targets[0]['adapter_routes']['primary']['params']['duration'] == self.report['expected_duration'],
                    'Approval did not retain a single frozen primary with the exact duration')

        def compile_video(self, *, reuse=False, parent_shot='shot_01'):
            self.owned_for_submission()
            with self.workspace() as (root, previous):
                if reuse:
                    rid = self.report['run_id']
                    state = read_state(root, rid)
                    require(len(state['video_shots']) == 1 and state['video_shots'][0]['shot_id'] == parent_shot,
                            'Reuse requires one exact original parent shot; no nearest/position matching')
                    before = json.loads(json.dumps(state['video_shots'][0]))
                    child_id = 'v6_continuation_child'
                    run_cli(['plan-patch', '--run-id', rid, '--stage', 'add_shots', '--payload-json',
                        json.dumps({'shots': [self.shot(child_id, 5, parent_shot)]}, ensure_ascii=False)], root)
                    state = read_state(root, rid)
                    parent = next(shot for shot in state['video_shots'] if shot['shot_id'] == parent_shot)
                    require(all(parent.get(key) == before.get(key) for key in
                                ('takes', 'active_take_index', 'ref_images', 'ref_audios', 'source_clip_local',
                                 'continue_from_shot', 'adapter_routes')),
                            'Appending child changed original parent Takes or reference bindings')
                    self.report['parent_shot_id'], self.report['child_shot_id'] = parent_shot, child_id
                else:
                    shots = [self.shot('shot_01', 45 if self.name == 'duration45' else 5)]
                    if self.name == 'continuation':
                        shots.append(self.shot('shot_02', 5, 'shot_01'))
                    with db.tx() as cur:
                        frozen = generation_settings.resolve(cur, db.fence(cur, self.case['cid'], self.case['lease']))
                    plan = run_cli(['plan-init', '--generation-settings-json', db.encode(frozen), '--blueprint', 'free_create', '--max-shots', str(len(shots)),
                        '--script-shots-json', json.dumps(shots, ensure_ascii=False), '--enable-audio', 'false'], root)
                    rid = plan['run_id']
                    state = read_state(root, rid)
                    require(state.get('generation_settings') == frozen, 'Compiler did not preserve frozen model settings')
                    self.report.update(run_id=rid, parent_shot_id='shot_01', child_shot_id='shot_02')
                # Explicit test fixture narrows the compiler's existing primary route.
                # No different model, shortened duration, fallback or assembly may satisfy this case.
                for shot in state['video_shots']:
                    if reuse and shot['shot_id'] == parent_shot:
                        continue
                    require(not shot.get('takes'), 'Fresh target already has Takes')
                    primary = shot['adapter_routes']['primary']
                    require(primary.get('model') and isinstance(primary.get('params'), dict), 'Missing compiled provider route')
                    shot['adapter_routes'] = {'primary': primary}
                prepared = self.prepare_workspace(root, previous, state)
            with db.tx() as cur:
                row = db.fence(cur, self.case['cid'], self.case['lease'])
                require(db.fingerprint(db.decode(row['workspace']) or {}) == db.fingerprint(previous), 'Original workspace changed')
                self.publish_workspace(cur, rid, prepared)
            self.save()

        def prepare_workspace(self, root, previous, state):
            rid = state['run_id']
            state_file = root / 'runs' / rid / 'run_state.json'
            require(state_file.is_file(), 'Compiled state path is unavailable')
            state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n')
            # Metadata-only hydration must not drop original videos, tail frames,
            # Takes or other immutable references from the authoritative manifest.
            manifest = {**previous, **self.store.snapshot(root, portable=True, previous=previous)}
            require(len(manifest) <= 256 and sum(ref['size'] for ref in manifest.values()) <= 2 * MAX_MEDIA_BYTES,
                    'Preserved workspace exceeds the owned fixture bound')
            generation, creative = generation_scope.prepare(state, manifest, root), script_confirmation.prepare(state)
            return manifest, generation, creative

        def publish_workspace(self, cur, rid, prepared):
            manifest, generation, creative = prepared
            cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s', (db.encode(manifest), rid, self.case['cid']))
            workspace_projection.replace(cur, self.case['cid'], manifest)
            script_confirmation.sync(cur, self.case['cid'], creative)
            generation_scope.sync(cur, self.case['cid'], generation)

        def resume_pending_child(self, saved, parent_shot):
            self.owned_for_submission()
            with self.workspace() as (root, previous):
                state = read_state(root, saved['run_id'])
                repair = bool(self.report.get('previous_child_journal_sha256'))
                child_id = pending_child(saved, state, parent_shot, repair=repair)
                if repair:
                    prepared = self.prepare_workspace(root, previous, state)
            parent = saved['jobs'][0]
            with db.tx() as cur:
                row = db.fence(cur, self.case['cid'], self.case['lease'])
                require(not row.get('director_cancel_requested')
                        and db.fingerprint(db.decode(row['workspace']) or {}) == db.fingerprint(previous),
                        'Original pending-child workspace or cancellation changed')
                # Include deleted/history and all runs: any extra intent in this tiny
                # owned fixture refuses recovery. LIMIT 3 is a sentinel, not a page.
                cur.execute('SELECT id,run_id,status,consumed_job_id FROM approvals FORCE INDEX(uk_approval_dedupe) '
                            'WHERE conversation_id=%s ORDER BY dedupe_key LIMIT 3', (self.case['cid'],))
                approvals = cur.fetchall()
                require(len(approvals) == 1 and approvals[0] == {
                    'id': parent['approval_id'], 'run_id': saved['run_id'], 'status': 'consumed',
                    'consumed_job_id': parent['job_id']},
                    'Original fixture has additional or mismatched approval intent; no child may be submitted')
                cur.execute('SELECT id,status,cancel_requested FROM media_jobs FORCE INDEX(uk_media_dedupe) '
                            'WHERE conversation_id=%s ORDER BY dedupe_key LIMIT 3', (self.case['cid'],))
                jobs = cur.fetchall()
                require(len(jobs) == 1 and jobs[0]['id'] == parent['job_id']
                        and jobs[0]['status'] == 'completed' and not jobs[0]['cancel_requested'],
                        'Original fixture has additional or cancelled work; no child may be submitted')
                if repair:
                    require(row['active_run'] == saved['run_id'] and row['owner_id'] == self.case['uid']
                            and generation_settings.resolve(cur, row) == state['generation_settings'],
                            'Original frozen model or active run changed')
                    self.publish_workspace(cur, saved['run_id'], prepared)
                    self.report['primary_only_workspace_hash'] = db.fingerprint(prepared[0])
            self.report.update(parent_shot_id=parent_shot, child_shot_id=child_id,
                               recovery_mode='original_pending_child_without_recompile',
                               original_workspace_hash=db.fingerprint(previous))
            self.save()
            return child_id

        @staticmethod
        def shot(sid, seconds, parent=None):
            row = {'shot_id': sid, 'duration_sec': seconds, 'duration_explicit': True,
                   'prompt': '固定机位拍摄窗边蓝色陶瓷花瓶，阳光逐渐照亮桌面，保持连续自然动作。',
                   'enable_audio': False, 'dialogue': '', 'dialogue_mode': 'none'}
            if parent:
                row['continue_from_shot'] = parent
            return row

        def verify_original(self, attempt):
            from shared import provider, external_reconciliation
            from shared.video_continuation import selected_take
            from shared.transfers import download
            jid, sid = attempt['job_id'], attempt['selected'][0]
            if getattr(self, 'observation_only', False):
                self.report['observation']['stage'] = 'original_identity_read'
            require(len(attempt['selected']) == 1, 'One target per supplier request is required')
            with db.connect() as connection, connection.cursor() as cur:
                cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0', (self.case['uid'],))
                account = cur.fetchone()
                require(account and account['username'] == 'real-material-' + self.case['uid'][:12],
                        'Only original artificial test accounts may be observed')
                cur.execute('SELECT owner_id,conversation_id,run_id,status FROM media_jobs WHERE id=%s', (jid,))
                job = cur.fetchone()
                require(job and job['owner_id'] == self.case['uid'] and job['conversation_id'] == self.case['cid']
                        and job['run_id'] == self.report['run_id'] and job['status'] == 'completed', 'Original media job is not owned/completed')
                cur.execute('SELECT job_id,conversation_id,media_kind,item_id,request_key,state,task_id,project_id,receipt '
                            'FROM provider_attempts FORCE INDEX(uk_provider_request) WHERE job_id=%s ORDER BY request_key LIMIT 3', (jid,))
                rows = cur.fetchall()
            with self.workspace() as (root, manifest):
                def original_file(path):
                    path = Path(path)
                    require(path.resolve().is_relative_to(root.resolve()), 'Artifact escapes original workspace')
                    key = path.relative_to(root).as_posix()
                    ref = manifest.get(key)
                    require(ref and 0 < ref['size'] <= MAX_MEDIA_BYTES, 'Original immutable object reference missing or oversized')
                    path.parent.mkdir(parents=True, exist_ok=True)
                    self.store.get(ref, path)
                    require(digest(path) == ref['sha256'], 'Original immutable object digest differs')
                    return path
                state = read_state(root, self.report['run_id'])
                if getattr(self, 'observation_only', False):
                    self.report['observation']['stage'] = 'original_artifact_verification'
                shot = next(row for row in state['video_shots'] if row['shot_id'] == sid)
                take = original_video_take(shot)
                key = provider.request_key(jid, 'video', sid, 'primary')
                row = original_receipt(rows, job_id=jid, cid=self.case['cid'], shot_id=sid, request_key=key, take=take)
                receipt = db.decode(row['receipt']) or {}
                path = original_file(take['local_path'])
                require(path.resolve().is_relative_to(root.resolve()), 'Original Take escapes owned workspace')
                expected = 45 if self.name == 'duration45' else float(shot['duration_sec'])
                artifact = media_file(path, expected)
                # Compare original delivered supplier bytes, never a stitched/retimed assembly.
                command = external_reconciliation.lookup_command(row)
                require(command and command[-1] == row['task_id'], 'Original provider lookup identity unavailable')
                if getattr(self, 'observation_only', False):
                    self.report['observation'].update(stage='original_provider_query', task_id=row['task_id'])
                    self.save()
                reply = external_reconciliation.query(command)
                save_lookup_receipt(self.output, attempt, reply)
                if getattr(self, 'observation_only', False):
                    self.report['observation']['stage'] = 'original_provider_receipt_verification'
                self.save()
                lookup_diagnostic = attempt.setdefault('lookup_observation', {})
                result_url = require_original_lookup(reply, row['task_id'], diagnostic=lookup_diagnostic)
                remote = root / 'verified-original-provider.mp4'
                download(result_url, remote, MAX_MEDIA_BYTES)
                require(digest(remote) == artifact['sha256'], 'Delivered Take differs from original supplier file')
                params_path = root / 'runs' / self.report['run_id'] / 'params' / (sid + '_primary.json')
                params_ref = manifest.get(params_path.relative_to(root).as_posix())
                require(params_ref and 0 < params_ref['size'] <= 1024**2,
                        'Original immutable supplier parameters missing or oversized')
                params_path = original_file(params_path)
                params = json.loads(params_path.read_text())
                require(params.get('duration') == expected, 'Prepared supplier duration differs')
                frozen = frozen_parameters(receipt, take, params, jid, key, sid)
                attempt.update(provider_request_key=key, provider_task_id=row['task_id'], artifact=artifact,
                               workspace_params={'sha256': digest(params_path), 'size': params_path.stat().st_size},
                               wire_expected={'job_id': jid, 'request_key': key, 'task_id': row['task_id'],
                                              'duration': expected, 'generate_type': params['generate_type'],
                                              'ref_images': params.get('ref_images', []),
                                              **frozen})
                if shot.get('continue_from_shot'):
                    parent = next(item for item in state['video_shots'] if item['shot_id'] == shot['continue_from_shot'])
                    parent_take = selected_take(parent)
                    binding = {**(shot.get('continuation_binding') or {}), **(take.get('continuation_binding') or {})}
                    require(binding and receipt.get('continuation'), 'Original continuation evidence missing')
                    require(binding.get('media_job_id') == receipt['continuation'].get('media_job_id') == jid
                            and binding.get('source_shot_id') == shot['continue_from_shot'],
                            'Continuation evidence is not bound to the exact original child job and parent shot')
                    tail = original_file(root / 'runs' / self.report['run_id'] / binding['tail_path'])
                    require(tail.resolve().is_relative_to(root.resolve()), 'Tail escapes owned workspace')
                    attempt['continuation'] = continuation_binding(binding, receipt['continuation'], parent_take,
                                                                   original_file(parent_take['local_path']), tail)
                    from core.media_ops import extract_tail_frame, ensure_min_image_side
                    extracted = root / 'independently-extracted-tail.png'
                    extract_tail_frame(Path(parent_take['local_path']), extracted, tail_offset_sec=.08)
                    recomputed = Path(ensure_min_image_side(extracted, root / 'independently-padded-tail.png', min_side=320)['dst'])
                    require(digest(recomputed) == binding['tail_sha256'], 'Persisted tail is not the actual original parent tail')
                    require(params.get('ref_images'), 'Supplier request lacks original tail reference')
                    matched = 0
                    for index, url in enumerate(params['ref_images']):
                        require(index < 8, 'Too many provider image references')
                        image = root / ('verified-provider-reference-' + str(index))
                        download(url, image, 20 * 1024**2)
                        matched += digest(image) == binding['tail_sha256']
                    require(matched == 1, 'Actual supplier references must contain exactly the original tail bytes')
            attempt['verified'] = True
            self.save()

    return VideoCanary


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('action', choices=('plan', 'start', 'observe', 'close'))
    result.add_argument('--case', choices=SELECTORS, required=True)
    result.add_argument('--output', type=Path)
    result.add_argument('--max-credits', type=int)
    result.add_argument('--observation-output', type=Path)
    result.add_argument('--retain-fixture', action='store_true', help='Retain successful original fixture; cleanup remains needs_review')
    result.add_argument('--parent-journal', type=Path)
    result.add_argument('--previous-child-journal', type=Path)
    result.add_argument('--parent-shot', default='shot_01')
    result.add_argument('--process-log', type=Path, action='append', default=[])
    return result


def main():
    args = parser().parse_args()
    os.umask(0o077)
    require(not args.previous_child_journal or (args.action in ('plan', 'start') and args.parent_journal
            and args.case == 'continuation'), 'Recovery requires an explicit continuation parent')
    if args.action == 'plan':
        print(json.dumps({'case': SELECTORS[args.case], 'mode': 'offline_plan_only',
            'new_supplier_requests': 1 if args.case == 'duration45' or args.parent_journal else 2,
            'parent_reuse': 'requires exact owned completed SQL job/provider/Take/file verification' if args.parent_journal else 'no parent supplied; explicit fresh parent generation required',
            'duration_seconds': 45 if args.case == 'duration45' else 5,
            'stop_on_unknown': True, 'process_status': 'not_run'}))
        return
    require(args.output is not None, 'An explicit private invocation journal is required')
    if args.action in {'start', 'observe'}:
        require(bool(os.getenv('UPDREAM_API_KEY', '').strip()),
                'Original media CLI credentials are missing: load UPDREAM_API_KEY from the actual media service environment; operator HOME credentials are not used')
    if args.action == 'start':
        from run_real_material_shoot import require_enabled
        require_enabled()
        if args.max_credits is None:
            raw_budget = os.getenv('XIAOBAI_REAL_VIDEO_MAX_CREDITS', '')
            require(raw_budget.isdigit() and len(raw_budget) <= 12, 'Explicit total quote budget is missing or invalid')
            args.max_credits = int(raw_budget)
        if not args.process_log:
            raw_logs = os.getenv('XIAOBAI_REAL_VIDEO_PROCESS_LOGS', '[]')
            require(len(raw_logs.encode()) <= 8192, 'Process log path configuration exceeds bound')
            log_paths = json.loads(raw_logs)
            require(isinstance(log_paths, list) and 0 < len(log_paths) <= 8
                    and all(isinstance(path, str) and path and '\x00' not in path for path in log_paths),
                    'Process logs must be an explicit JSON path array with one to eight entries')
            args.process_log = [Path(path) for path in log_paths]
        require(args.max_credits is not None and args.max_credits > 0, 'An explicit total credit ceiling is required')
        require(args.case == 'continuation' or args.parent_journal is None, '45-second case cannot use a parent')
    if args.action == 'close':
        saved = load_journal(args.output)
        require(saved.get('case') == SELECTORS[args.case], 'Original case identity differs')
        require(args.observation_output is not None and not args.observation_output.exists(),
                'Close requires a new --observation-output and preserves the original journal')
        from v6_video_fixture_cleanup import cleanup
        args.observation_output.parent.mkdir(parents=True, exist_ok=True)
        with args.observation_output.open('x') as stream:
            stream.write(json.dumps({'case': saved['case'], 'source_journal_sha256': digest(args.output),
                                     'cleanup_intent': 'exact_original_fixture_only'}) + '\n')
            stream.flush(); os.fsync(stream.fileno())
        result = {**cleanup(saved), 'case': saved['case'], 'source_journal_sha256': digest(args.output)}
        args.observation_output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps({'case': saved['case'], 'passed': result['cleanup_complete'],
                          'process_status': 'needs_review', 'reason': 'separate_cleanup_does_not_replace_original_process_evidence'}))
        return
    cls = workflow_class()
    if args.action == 'observe':
        saved = load_journal(args.output)
        require(saved.get('case') == SELECTORS[args.case], 'Original case identity differs')
        require(args.observation_output is not None and not args.observation_output.exists(),
                'Observe requires a new --observation-output; original failure journal is immutable')
        args.observation_output.parent.mkdir(parents=True, exist_ok=True)
        source_hash = digest(args.output)
        source_business = saved.pop('business_passed', None)
        for key in ('passed', 'error', 'error_type', 'failure_reason'):
            saved.pop(key, None)
        for attempt in saved['jobs']:
            attempt.pop('verified', None)
        saved.update(source_journal_sha256=source_hash, source_business_passed=source_business,
                     observation_only=True, business_passed=False, process_status='needs_review',
                     observation={'status': 'running', 'stage': 'observation_initialization', 'new_submissions': 0})
        with args.observation_output.open('x') as stream:
            stream.write(json.dumps(saved, ensure_ascii=False) + '\n')
            stream.flush(); os.fsync(stream.fileno())
        # No constructor: observe never creates a new invocation or task.
        from shared.objects import ObjectStore
        flow = cls.__new__(cls)
        flow.name, flow.output, flow.report = args.case, args.observation_output, saved
        flow.case = saved['fixture']
        flow.observation_only = True
        try:
            flow.store = ObjectStore()
            for attempt in saved['jobs']:
                saved['observation']['job_id'] = attempt.get('job_id')
                require(attempt.get('job_id'), 'Submission may have committed before journal update; reconcile exact approval_id in SQL, never restart')
                flow.verify_original(attempt)
            flow.report['business_passed'] = bool(saved.get('planned_targets')) and [item['selected'][0] for item in saved['jobs']] == saved.get('planned_targets') and all(item.get('verified') for item in saved['jobs'])
            saved['observation'].update(status='completed', stage='original_verification_complete')
        except BaseException as error:
            # Exception text may contain supplier bodies/URLs. Persist only a fixed
            # reason and the stage/identities already established by this observer.
            saved['observation'].update(status='failed', error_type=type(error).__name__[:80],
                                        reason='original_observation_failed_at_recorded_stage')
            if isinstance(error, ObservationValidationError):
                saved['observation'].update(reason=error.reason, data=error.data)
            else:
                raw = str(error).encode('utf-8', errors='replace')
                saved['observation'].update(diagnostic_prefix_sha256=hashlib.sha256(raw[:8192]).hexdigest(),
                                            diagnostic_hashed_bytes=min(len(raw), 8192),
                                            diagnostic_truncated=len(raw) > 8192)
            flow.report['business_passed'] = False
            raise
        finally:
            flow.save()
        print(json.dumps({'case': saved['case'], 'observed_original_jobs': len(saved['jobs']),
                          'process_status': 'needs_review', 'new_submissions': 0}))
        return
    require(not args.output.exists(), 'Invocation already exists; observe original journal only')
    from shared.runtime_config import value
    from shared.settings import DATA
    pool = MediaPoolProof(DATA, args.process_log, value('MEDIA_WORKER_COUNT'))
    audit = VideoAudit(args.process_log, args.output.with_suffix('.evidence'), SELECTORS[args.case], pool=pool)
    flow = cls(args.case, args.output)
    flow.report.update(case=SELECTORS[args.case], max_credits=args.max_credits, expected_duration=45 if args.case == 'duration45' else 5)
    business = False
    try:
        if args.parent_journal:
            saved = load_journal(args.parent_journal)
            prior_hash = claim_child(args, saved)
            if prior_hash:
                flow.report['previous_child_journal_sha256'] = prior_hash
            flow.case = saved['fixture']
            flow.report.update(fixture=flow.case, run_id=saved['run_id'], parent_journal_sha256=digest(args.parent_journal))
            flow.save()
            flow.owned_for_submission()
            parents = [item for item in saved['jobs'] if item.get('selected') == [args.parent_shot]
                       and item.get('domain') == 'video' and item.get('state') == 'completed']
            require(len(parents) == 1, 'No exact qualifying parent; use an explicitly planned fresh invocation')
            flow.report['reused_parent'] = parents[0]
            flow.save()
            flow.verify_original(parents[0])
            if saved.get('planned_targets') == [args.parent_shot]:
                flow.compile_video(reuse=True, parent_shot=args.parent_shot)
                targets = [flow.report['child_shot_id']]
            else:
                targets = [flow.resume_pending_child(saved, args.parent_shot)]
        else:
            flow.start()
            flow.compile_video()
            targets = ['shot_01', 'shot_02'] if args.case == 'continuation' else ['shot_01']
        flow.report['planned_targets'] = targets
        flow.save()
        for sid in targets:
            flow.owned_for_submission()
            spent = sum(item['quote']['estimated_credits'] for item in flow.report['jobs'])
            remaining = args.max_credits - spent
            require(remaining > 0, 'Total explicit quote budget exhausted; no new submission')
            ids = {'conversation_id': flow.case['cid'], 'turn_id': flow.case['tid']}
            audit.call(ids, 'Canary.generate', lambda: flow.generate('video', 'smoke', selected=[sid], max_credits=remaining),
                       lambda result: {'result_category': 'original_video_verified', 'result_count': len(flow.report['jobs'])})
        business = all(item.get('verified') for item in flow.report['jobs'])
        flow.report['business_passed'] = business
        flow.save()
        if business and not args.retain_fixture:
            from v6_video_fixture_cleanup import cleanup
            result = audit.call(ids, 'close_owned_video_fixture', lambda: cleanup(flow.report),
                                lambda result: {'result_category': 'owned_cleanup_completed' if result['cleanup_complete'] else 'owned_cleanup_pending',
                                                'result_count': int(result['cleanup_complete'])})
            flow.report.update(result)
    except BaseException as error:
        flow.report.update(error_type=type(error).__name__, error=str(error)[:2000],
                           recovery='observe original journal only; no automatic new approval/request')
        raise
    finally:
        flow.report['retention'] = ('owned fixture closed through original background deletion' if flow.report.get('cleanup_complete')
                                    else 'owned fixture or original receipts retained; cleanup not certified')
        flow.save()
        ids = {'conversation_id': flow.case['cid'], 'turn_id': flow.case['tid']} if flow.case else {}
        try:
            flow.report['process_review'] = audit.finish(ids, [item['wire_expected'] for item in flow.report['jobs']
                                                               if item.get('wire_expected')], business=business, retained=not flow.report.get('cleanup_complete'))
        finally:
            flow.report['passed'] = (flow.report.get('business_passed') is True
                                     and flow.report.get('cleanup_complete') is True
                                     and flow.report.get('process_review', {}).get('status') == 'passed'
                                     and not flow.report.get('error_type'))
            flow.save()


if __name__ == '__main__':
    main()
