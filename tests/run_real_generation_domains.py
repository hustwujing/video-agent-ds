"""Paid deployed Media Worker canaries with exact SQL scope and real artifacts.

Owned artificial director sessions exercise the compiler, confirmation tools,
queue, workers, provider and object store. They do not certify LLM direction or
semantic audio quality. Persist identities before submission; never replay an
interrupted run. Each output file is an exclusive, durable invocation journal.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from shared import agent_settings, db, generation_scope, generation_settings, library_paths, materials, script_confirmation, turns, workspace_projection
from shared.credit_pricing import credit_units, format_credits
import generation_duration as duration_cases
from generation_domain_direct import credits, originals, preflight, stages, verify_quote, verify_takes
from shared.business import run_cli
from shared.objects import ObjectStore
from shared.settings import DATA, ROOT
from shared.workspace import metadata, read_state
from run_real_material_shoot import create_case, select_items, require_enabled, wait_job, cleanup, confirm_fixture_script

sys.path.insert(0, str(ROOT / 'dsh-worker'))
from tools import Tools

CASES = ('image', 'image_then_video', 'video', 'image_repair', 'video_repair', 'duration_audio',
         'image_parallel_chain', 'native_bgm', 'native_subtitles', 'retimed_video')
MAX_CANARY_CREDITS = 100000


def credit_limit(text):
    """CLI input only; this bound is not an authorization or a price guarantee."""
    if (not isinstance(text, str) or not text.isascii() or not text.isdecimal()
            or len(text) > 6 or not 1 <= int(text) <= MAX_CANARY_CREDITS):
        raise argparse.ArgumentTypeError('max-credits must be an integer from 1 to 100000')
    return int(text)


class Canary:
    def __init__(self, name, output, *, max_credits=None):
        if max_credits is not None and (type(max_credits) is not int or not 1 <= max_credits <= MAX_CANARY_CREDITS):
            raise ValueError('Invalid total canary credit budget')
        self.name, self.output = name, output
        self.report = {'case': 'generation_domain_' + name, 'passed': False, 'jobs': [],
                       'scope': 'real deployed backend and supplier; explicit owned test consent; no director/model simulation'}
        if max_credits is not None:
            self.report['credit_budget'] = {'max_credits': max_credits, 'reserved_credits': 0,
                                            'remaining_credits': max_credits, 'blocked': False,
                                            'refund_policy': 'never_automatically_release'}
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('x') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(self.report, stream)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        self.case = None
        self.store = ObjectStore()

    def remaining_credits(self):
        budget = self.report['credit_budget']
        if budget['blocked']:
            raise RuntimeError('Original stage needs reconciliation; budget cannot be reused')
        remaining = credit_units(budget['max_credits']) - credit_units(budget['reserved_credits'])
        if remaining != credit_units(budget['remaining_credits']) or remaining <= 0:
            raise RuntimeError('No remaining canary credit budget; no new submission')
        return credits(remaining)

    def save(self):
        temporary = self.output.with_suffix('.tmp')
        with temporary.open('w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps(self.report, ensure_ascii=False, indent=2) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.output)
        directory = os.open(self.output.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def start(self):
        if 'fixture_intent' in self.report:
            raise RuntimeError('Original fixture already recorded; reconcile instead of restarting')
        items = select_items((('shared', 'platform'), ('shared', 'shared_assets')))
        uid, cid, tid, lease = (db.ident() for _ in range(4))
        original = {'uid': uid, 'cid': cid, 'tid': tid, 'lease': lease,
                    'username': 'real-material-' + uid[:12]}
        self.report['fixture_intent'] = original
        self.save()
        self.case = create_case(items, original_identity=original)
        self.report['fixture'] = self.case
        self.save()
        from direct_fixture_credits import grant_for_case
        maximum = self.report.get('credit_budget', self.report).get('max_credits')
        grant_for_case(self.case['uid'], maximum)
        self.report['fixture_credits'] = maximum
        self.save()

    @contextmanager
    def workspace(self):
        with db.tx() as cur:
            row = db.fence(cur, self.case['cid'], self.case['lease'])
            # Renew only this artificial owned fixture between stages. Each
            # original provider observation is bounded below one hour.
            if row['owner_id'] != self.case['uid']:
                raise RuntimeError('Canary owner changed')
            cur.execute('UPDATE conversations SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s AND lease=%s',
                        (self.case['cid'], self.case['lease']))
            manifest = db.decode(row['workspace']) or {}
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as folder, \
                library_paths.pinned_task('turn', self.case['tid'], self.case['cid']):
            root = Path(folder) / self.case['cid']
            root.mkdir()
            self.store.hydrate(metadata(manifest), root, portable=True)
            yield root, manifest

    def settings(self):
        with db.tx() as cur:
            frozen = generation_settings.resolve(cur, db.fence(cur, self.case['cid'], self.case['lease']))
        for role in dict(stages(self.name)):
            model = {'image':'seedream-5.0-pro', 'video':'sed2'}[role]
            provider = None
            if self.name in duration_cases.DURATIONS:
                goal = duration_cases.DURATIONS[self.name]
                model, provider = goal.model, goal.provider
            if frozen[role]['model'] != model or provider and frozen[role].get('provider', provider) != provider:
                agent_settings.save_selection(self.case['uid'], self.case['cid'], role, model=model, profile=None,
                                              provider=provider,
                                              expected_revision=frozen[role]['selection_revision'], request_id=db.ident())
        with db.tx() as cur:
            return generation_settings.resolve(cur, db.fence(cur, self.case['cid'], self.case['lease']))

    def compile(self):
        frozen = self.settings()
        duration = {'duration_audio': 22, 'retimed_video': 5, 'native_bgm': 5, 'native_subtitles': 5}.get(self.name, 4)
        audio = self.name in {'duration_audio', 'native_bgm', 'native_subtitles'}
        shot = {'duration_sec': duration, 'prompt': '固定镜头，雨后窗边一只蓝色陶瓷花瓶，柔和自然光。',
                'enable_audio': audio, 'dialogue': '', 'dialogue_mode': 'none'}
        if audio:
            shot['voice_direction'] = duration_cases.AUDIO_DIRECTION
        if self.name == 'native_bgm':
            shot.update(native_bgm=True, native_subtitles=False)
        elif self.name == 'native_subtitles':
            shot.update(native_bgm=False, native_subtitles=True, dialogue='雨停了，天亮了。',
                        dialogue_mode='voiceover',
                        voice_direction=duration_cases.VOICE_DIRECTION)
        with self.workspace() as (root, previous):
            plan = run_cli(['plan-init', '--blueprint', 'free_create', '--max-shots', '1',
                            '--generation-settings-json', db.encode(frozen), '--resolution', '480p', '--aspect-ratio', '16:9',
                            '--script-shots-json', json.dumps([shot], ensure_ascii=False),
                            '--enable-audio', 'true' if audio else 'false'], root)
            rid = plan['run_id']
            if self.name in {'image', 'image_then_video', 'image_repair'}:
                plan = run_cli(['plan-patch', '--run-id', rid, '--stage', 'add_ref_image',
                    '--payload-json', json.dumps({'design_id':'vase', 'aspect_ratio':'1:1', 'image_resolution':'2K', 'title': '蓝色陶瓷花瓶', 'prompt': 'A blue ceramic vase on a plain white table, soft daylight',
                                                 'bind_to_shots': 'all'})], root)
            if self.name == 'image_parallel_chain':
                for name, source, prompt in (
                    ('parent', None, 'A blue ceramic vase on a white table, soft daylight'),
                    ('sibling', None, 'An empty wooden table near a bright window'),
                    ('child', 'parent', 'The same blue vase from [参考图1], viewed from the side')):
                    run_cli(['plan-patch', '--run-id', rid, '--stage', 'add_ref_image', '--payload-json',
                             json.dumps({'design_id': name, 'aspect_ratio':'1:1', 'image_resolution':'2K', 'title': name, 'prompt': prompt, 'bind_to_shots': 'all',
                                         'source_refs': ['design:' + source] if source else []})], root)
            if self.name == 'retimed_video':
                initial, = read_state(root, rid)['video_shots']
                if initial['duration_sec'] != 5 or initial.get('takes'):
                    raise ValueError('Expected the untouched original five-second script')
                self.report['initial_duration'] = 5
                duration = 8
                run_cli(['plan-patch', '--run-id', rid, '--stage', 'shot_refs', '--payload-json',
                         json.dumps({'shot_id': 'shot_01', 'duration_sec': duration})], root)
            state = read_state(root, rid)
            if self.name == 'retimed_video':
                assert state['script_doc']['video_specs']['duration_sec'] == duration
                assert sum(row['target_duration_ms'] for row in state['post_assembly']['video_sequence']) == duration * 1000
            if state.get('generation_settings') != frozen:
                raise RuntimeError('Compiler changed the original generation settings')
            self.report.update(run_id=rid, expected_duration=duration)
            self.save()
            self.report['profiles'] = preflight(self.name, state, previous, root, self.case)
            self.publish(root, state, previous)
        self.save()

    def repair(self, role):
        first, = self.report['jobs']
        if not first.get('budget_verified_completed') or first['domain'] != role:
            raise RuntimeError('Only an independently verified original Take can be repaired')
        target, = first['selected']
        field = 'design_id' if role == 'image' else 'shot_id'
        payload = {field:target, 'issue':'需要调整构图', 'prompt':'浅蓝陶瓷花瓶位于画面正中，固定镜头，柔和自然光。'}
        with self.workspace() as (root, previous):
            rid = self.report['run_id']
            run_cli(['plan-patch','--run-id',rid,'--stage','qc_repair','--payload-json',db.encode(payload)],root)
            state = read_state(root, rid)
            row, = state['design_image_stage' if role == 'image' else 'video_shots']
            if row[field] != target or row['status'] != 'pending_repair' or row['takes'][0]['media_job_id'] != first['job_id']:
                raise RuntimeError('Repair does not preserve the original Take')
            self.publish(root, state, previous)

    def publish(self, root, state, previous):
        rid = state['run_id']
        manifest = previous | self.store.snapshot(root, portable=True, previous=previous)
        if len(manifest) > 256:
            raise RuntimeError('Canary workspace exceeded its file limit')
        generation = generation_scope.prepare(state, manifest, root)
        creative = script_confirmation.prepare(state)
        with db.tx() as cur:
            row = db.fence(cur, self.case['cid'], self.case['lease'])
            if db.fingerprint(db.decode(row['workspace']) or {}) != db.fingerprint(previous):
                raise RuntimeError('Owned fixture workspace changed while compiling')
            cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s',
                        (db.encode(manifest), rid, self.case['cid']))
            workspace_projection.replace(cur, self.case['cid'], manifest)
            script_confirmation.sync(cur, self.case['cid'], creative)
            generation_scope.sync(cur, self.case['cid'], generation)

    # Single-request video cases additionally validate the post-quote routes.
    check_paid_workspace = None

    def generate(self, domain, phase, *, selected=None, max_credits=None):
        budget = self.report.get('credit_budget')
        if budget is not None:
            remaining = self.remaining_credits()
            if not 0 < credit_units(max_credits) <= credit_units(remaining):
                raise ValueError('Explicit stage budget must fit the remaining total')
            # Persist the stop fence before even creating a pending approval.
            # A write failure or interrupted/unknown stage must not permit a
            # later stage, even when its quote would fit the unused balance.
            budget['blocked'] = True
            self.save()
        rid = self.report['run_id']
        if phase == 'repair':
            self.repair(domain)
        with self.workspace() as (root, manifest):
            plan = run_cli(['run-get', '--run-id', rid], root)
            if domain == 'video':
                confirm_fixture_script(self.case, plan, manifest)
                if self.name == 'image_then_video':
                    from generation_design_consent import review
                    review(self, manifest)
            else:
                with db.tx() as cur:
                    row = script_confirmation.read(cur, self.case['cid'], rid)
                    if row['script_confirmed']:
                        raise RuntimeError('Image-only canary unexpectedly has creative consent')
            state = read_state(root, rid)
            if selected is None:
                selected = (([d['design_id'] for d in state['design_image_stage']] if self.name == 'image_parallel_chain'
                            else [state['design_image_stage'][0]['design_id']]) if domain == 'image' else ['shot_01'])
            elif not isinstance(selected, list) or not selected or len(selected) != len(set(selected)):
                raise ValueError('Explicit canary targets must be a nonempty unique list')
            context = Tools({'id': self.case['cid'], 'lease': self.case['lease']},
                            {'id': self.case['tid']}, root, store=self.store)
            context.manifest = manifest
            approval = context.approval(rid, {'phase': phase, 'shot_ids': selected, 'summary': '已授权的隔离真机生成验收'})
            attempt = {'domain': domain, 'phase': phase, 'approval_id': approval['approval_id'],
                       'selected': selected, 'quote': approval['quote'], 'state': 'intent_recorded'}
            self.report['jobs'].append(attempt)
            self.save()
            if self.check_paid_workspace:
                self.check_paid_workspace(read_state(root, rid), selected)
                quoted_workspace = db.fingerprint(context.manifest)
        amount = approval['quote']['estimated_credits']
        try:
            quoted = credit_units(amount)
        except ValueError:
            raise RuntimeError('Invalid quoted price') from None
        if (approval['quote']['domain'] != domain or quoted <= 0
                or isinstance(amount, str) and amount != format_credits(quoted)):
            raise RuntimeError('Wrong domain or missing price in the actual confirmation tool')
        if max_credits is not None and quoted > credit_units(max_credits):
            raise RuntimeError('Actual quoted credits exceed this invocation budget; no submission')
        if budget is not None:
            if self.name == 'image_then_video' and domain == 'video':
                from generation_domain_direct import reviewed_original
                verify_quote(approval['quote'], self.report['profiles'], domain, phase, selected,
                             original=reviewed_original(self.report))
            else:
                verify_quote(approval['quote'], self.report['profiles'], domain, phase, selected)
            attempt['reserved_credits'] = credits(quoted)
            budget['reserved_credits'] = credits(credit_units(budget['reserved_credits']) + quoted)
            budget['remaining_credits'] = credits(credit_units(budget['remaining_credits']) - quoted)
            # The exact approval, targets and original quote are already in
            # this journal. No SQL approval or submission precedes this fsync.
            self.save()
        # Explicit paid fixture consent, restricted to this owned session and
        # the just-created pending approval. No historic/user approval is edited.
        with db.tx() as cur:
            current = db.fence(cur, self.case['cid'], self.case['lease'])
            if self.check_paid_workspace and (current.get('director_cancel_requested')
                    or db.fingerprint(db.decode(current['workspace']) or {}) != quoted_workspace):
                raise RuntimeError('Quoted workspace changed or was cancelled before consent')
            cur.execute('SELECT scope,status FROM approvals WHERE id=%s AND conversation_id=%s '
                        'AND run_id=%s AND phase=%s AND is_deleted=0 LIMIT 1 FOR UPDATE',
                        (approval['approval_id'], self.case['cid'], rid, phase))
            row = cur.fetchone()
            if not row or row['status'] != 'pending':
                raise RuntimeError('Fixture confirmation is not pending')
            scope = db.decode(row['scope'])
            if ('direct_batch' not in scope or scope['domain'] != domain or scope['shot_ids'] != sorted(selected)):
                raise RuntimeError('Original direct approval scope changed before consent')
            if self.name == 'image_parallel_chain' or self.name == 'image_then_video' and domain == 'video':
                attempt['quote_digest'] = scope['quote_digest']
            if self.name == 'image_parallel_chain' or self.name in duration_cases.DURATIONS:
                profile, = self.report['profiles']
                if scope.get('quote_digest') != profile['quote_digest']:
                    raise RuntimeError('Paid scope differs from the original plan')
            generation_scope.require_current(cur, self.case['cid'], rid, scope)
            cur.execute("UPDATE approvals SET status='approved' WHERE id=%s AND conversation_id=%s "
                        "AND status='pending' AND is_deleted=0", (approval['approval_id'], self.case['cid']))
            if cur.rowcount != 1:
                raise RuntimeError('Original approval no longer pending')
            db.event(cur, self.case['cid'], 'test.fixture_scope_confirmed',
                     {'id': approval['approval_id'], 'domain': domain, 'phase': phase, 'targets': selected})
        from run_real_material_shoot import submit_when_admitted
        args = {'phase': phase, 'shot_ids': selected, 'approval_id': approval['approval_id']}
        submitted = submit_when_admitted(self.case, rid, args)
        attempt.update(job_id=submitted['job_id'], state='submitted')
        self.save()
        result = wait_job(submitted['job_id'], min(2400, max(1, int(os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT', '2400')))))
        attempt.update(state=result['status'], result=result['result'])
        self.save()
        if result['status'] != 'completed':
            raise RuntimeError('Original paid canary did not complete; retained for reconciliation')
        self.verify_original(attempt)
        if budget is not None:
            attempt['budget_verified_completed'] = True
            budget['blocked'] = False
            try:
                self.save()
            except BaseException:
                # The durable result is unknown: keep the in-memory fence too,
                # so callers cannot catch an I/O error and spend again.
                budget['blocked'] = True
                attempt['budget_verified_completed'] = False
                raise

    def verify_original(self, attempt):
        """Verify only an existing owned job; this path never submits generation."""
        domain = attempt['domain']
        with db.tx() as cur:
            receipts, assets = originals(cur, self.case, self.report['run_id'], attempt)
            attempt['provider_receipts'] = receipts
            snapshot = None
            if self.name == 'image_parallel_chain':
                import generation_chain
                snapshot = generation_chain.original(cur, attempt, self.case, assets)
                generation_chain.ledger(cur, self.case['uid'], attempt, self.report['credit_budget'],
                                        self.report['profiles'][0])
            if self.name == 'image_then_video' and domain == 'video':
                from generation_domain_direct import verify_design_reference
                verify_design_reference(cur, self.case, self.report, attempt)
            if self.name in duration_cases.DURATIONS:
                snapshot = duration_cases.ledger(cur, self.case['uid'], attempt, self.report['credit_budget'],
                                                 self.report['profiles'][0])
        with self.workspace() as (root, _):
            state = read_state(root, self.report['run_id'])
            verify_takes(state, attempt, self.report['jobs'])
        if self.name in duration_cases.DURATIONS:
            duration_cases.verify(self, state, attempt, assets, snapshot)
        else:
            attempt['artifacts'] = self.probe(assets, domain, snapshot=snapshot, attempt=attempt)
        self.save()

    def probe(self, assets, domain, *, snapshot=None, attempt=None):
        evidence = []
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as folder:
            for index, asset in enumerate(assets):
                path = Path(folder) / str(index)
                self.store.get(db.decode(asset['object_ref']), path)
                if domain == 'image':
                    run = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                        '-show_entries', 'stream=width,height', '-of', 'json', str(path)],
                        check=True, capture_output=True, text=True, timeout=30)
                    detail = json.loads(run.stdout)['streams'][0]
                    assert (detail['width'], detail['height']) == (2048, 2048)
                    if self.name in ('image_then_video', 'image_parallel_chain'):
                        import hashlib
                        ref = db.decode(asset['object_ref'])
                        maximum = 8 * 1024 * 1024 if self.name == 'image_then_video' else 18_000_000
                        if not 32 < path.stat().st_size == ref['size'] <= maximum:
                            raise RuntimeError('Design original exceeds the tested size')
                        with path.open('rb') as stream:
                            sha = hashlib.file_digest(stream, 'sha256').hexdigest()
                        if sha != ref['sha256']:
                            raise RuntimeError('Design original and asset bytes differ')
                        detail.update(sha256=sha, bytes=ref['size'])
                        if snapshot and asset['id'] == attempt['parent_binding']['asset_id']:
                            import generation_chain
                            with path.open('rb') as fh:
                                original = fh.read(8 * 1024 * 1024 + 1)
                            attempt['wire_expected'] = generation_chain.expected(snapshot, attempt, self.case, original)
                    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-threads', '1', '-i', str(path),
                        '-frames:v', '1', '-f', 'null', '-'], check=True, capture_output=True, timeout=30)
                else:
                    run = subprocess.run(['ffprobe', '-v', 'error', '-count_packets', '-show_streams',
                        '-show_format', '-of', 'json', str(path)], check=True, capture_output=True, text=True, timeout=30)
                    probe = json.loads(run.stdout)
                    video = next(row for row in probe['streams'] if row['codec_type'] == 'video')
                    seconds = float(probe['format']['duration'])
                    assert int(video.get('nb_read_packets') or 0) > 0
                    assert abs(seconds - self.report['expected_duration']) < 1.0, (seconds, self.report['expected_duration'])
                    audio = [row for row in probe['streams'] if row['codec_type'] == 'audio']
                    assert (video['width'],video['height']) == (864,496)
                    if self.name in {'duration_audio', 'native_bgm', 'native_subtitles'}:
                        assert audio and all(int(row.get('nb_read_packets') or 0) > 0 for row in audio)
                    detail = {'duration': seconds, 'audio_streams': len(audio),
                              'width': video['width'], 'height': video['height'], 'semantic_audio_review': 'not_certified'}
                evidence.append({'id': asset['id'], 'name': asset['name'], **detail})
        return evidence

    def finish(self):
        with db.tx() as cur:
            turns.assert_running(cur, self.case['cid'], self.case['tid'], self.case['lease'])
            if self.name == 'image_then_video':
                from generation_design_consent import finish_review
                finish_review(cur, self.case, self.report['design_receipt'])
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s AND conversation_id=%s "
                        "AND status='running' AND is_deleted=0", (self.case['tid'], self.case['cid']))
            if cur.rowcount != 1:
                raise RuntimeError('Original artificial director turn changed')
            materials.release(cur, 'turn', self.case['tid'])
        self.report['cleanup_complete'] = cleanup(self.case)
        if not self.report['cleanup_complete']:
            raise RuntimeError('Canary cleanup deferred; reconcile before marking passed')
        if self.name == 'image_parallel_chain' or self.name in duration_cases.DURATIONS:
            self.report['business_passed'] = True
            self.save()
            return  # The process capture checks the original request before marking passed.
        self.report['passed'] = True
        self.save()
        print(json.dumps({'case': self.report['case'], 'passed': True}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=CASES, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-credits', type=credit_limit, required=True,
                        help='Total quoted-credit ceiling across all stages; failures never refund it automatically')
    parser.add_argument('--process-log', type=Path, action='append')
    args = parser.parse_args()
    require_enabled()
    if args.case == 'image_parallel_chain' and not args.process_log:
        parser.error('NEXT-007 requires the real worker process log')
    from generation_domain_direct import unsupported_goal, record_blocker
    if blocker := unsupported_goal(args.case):
        record_blocker(args.output, 'generation_domain_' + args.case, blocker)
    if args.case in duration_cases.DURATIONS and not args.process_log:
        parser.error('Original duration cases require the media worker process log before admission')
    flow = Canary(args.case, args.output, max_credits=args.max_credits)
    capture = None
    if args.process_log:
        from generation_domain_capture import DomainCapture
        capture = DomainCapture(flow, args.process_log)

    def generate(domain, phase):
        if capture:
            capture.generate(domain, phase)
        else:
            flow.generate(domain, phase, max_credits=flow.remaining_credits())

    success = False
    try:
        if not __debug__:
            raise RuntimeError('Canary requires assertions')
        flow.start()
        flow.compile()
        for domain, phase in stages(args.case):
            generate(domain, phase)
        flow.finish()
        success = True
    except Exception as error:
        flow.report.update(error_type=type(error).__name__, error=str(error)[:2000],
                           cleanup='retained_for_reconciliation')
        try:
            flow.save()
        except Exception as journal_error:
            error.add_note('Failure journal was not durably saved: ' + type(journal_error).__name__)
        raise
    finally:
        if capture:
            primary = sys.exc_info()[1]
            try:
                capture.close_capture(success)
            except Exception as error:
                if not primary:
                    raise
                primary.add_note('Process capture incomplete: ' + type(error).__name__)


if __name__ == '__main__':
    main()
