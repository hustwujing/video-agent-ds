"""Paid deployed Media Worker canaries with exact SQL scope and real artifacts.

Owned artificial director sessions exercise the compiler, confirmation tools,
queue, workers, provider and object store. They do not certify LLM direction or
semantic audio quality. Persist identities before submission; never replay an
interrupted run. Each output file is an exclusive, durable invocation journal.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from shared import db, generation_scope, library_paths, materials, media, script_confirmation, turns, workspace_projection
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
        remaining = budget['max_credits'] - budget['reserved_credits']
        if remaining != budget['remaining_credits'] or remaining <= 0:
            raise RuntimeError('No remaining canary credit budget; no new submission')
        return remaining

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

    def compile(self):
        duration = 22 if self.name == 'duration_audio' else 5
        audio = self.name in {'duration_audio', 'native_bgm', 'native_subtitles'}
        shot = {'duration_sec': duration, 'prompt': '固定镜头，雨后窗边一只蓝色陶瓷花瓶，柔和自然光。',
                'enable_audio': audio, 'dialogue': '', 'dialogue_mode': 'none',
                'voice_direction': '只有柔和钢琴和窗外雨声，无人声。'}
        if self.name == 'native_bgm':
            shot.update(native_bgm=True, native_subtitles=False)
        elif self.name == 'native_subtitles':
            shot.update(native_bgm=False, native_subtitles=True, dialogue='雨停了，天亮了。',
                        dialogue_mode='voiceover',
                        voice_direction='自然轻声说话，画面下方显示与对白一致的字幕。')
        with self.workspace() as (root, previous):
            plan = run_cli(['plan-init', '--blueprint', 'free_create', '--max-shots', '1',
                            '--script-shots-json', json.dumps([shot], ensure_ascii=False),
                            '--enable-audio', 'true' if audio else 'false'], root)
            rid = plan['run_id']
            if self.name in {'image', 'image_then_video', 'image_repair'}:
                plan = run_cli(['plan-patch', '--run-id', rid, '--stage', 'add_ref_image',
                    '--payload-json', json.dumps({'title': '蓝色陶瓷花瓶', 'prompt': 'A blue ceramic vase on a plain white table, soft daylight',
                                                 'bind_to_shots': 'all'})], root)
            if self.name == 'image_parallel_chain':
                for name, source, prompt in (
                    ('parent', None, 'A blue ceramic vase on a white table, soft daylight'),
                    ('sibling', None, 'An empty wooden table near a bright window'),
                    ('child', 'parent', 'The same blue vase from [参考图1], viewed from the side')):
                    run_cli(['plan-patch', '--run-id', rid, '--stage', 'add_ref_image', '--payload-json',
                             json.dumps({'ref_id': name, 'title': name, 'prompt': prompt, 'bind_to_shots': 'all',
                                         'source_refs': ['design:' + source] if source else []})], root)
            if self.name == 'retimed_video':
                duration = 8
                run_cli(['plan-patch', '--run-id', rid, '--stage', 'shot_refs', '--payload-json',
                         json.dumps({'shot_id': 'shot_01', 'duration_sec': duration})], root)
            state = read_state(root, rid)
            if self.name == 'retimed_video':
                assert state['script_doc']['video_specs']['duration_sec'] == duration
                assert sum(row['target_duration_ms'] for row in state['post_assembly']['video_sequence']) == duration * 1000
            manifest = self.store.snapshot(root, portable=True, previous=previous)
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
        self.report.update(run_id=rid, expected_duration=duration)
        self.save()

    # Single-request video cases additionally validate the post-quote routes.
    check_paid_workspace = None

    def generate(self, domain, phase, *, selected=None, max_credits=None):
        budget = self.report.get('credit_budget')
        if budget is not None:
            remaining = self.remaining_credits()
            if type(max_credits) is not int or not 0 < max_credits <= remaining:
                raise ValueError('Explicit stage budget must fit the remaining total')
            # Persist the stop fence before even creating a pending approval.
            # A write failure or interrupted/unknown stage must not permit a
            # later stage, even when its quote would fit the unused balance.
            budget['blocked'] = True
            self.save()
        rid = self.report['run_id']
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
        quoted = approval['quote']['estimated_credits']
        if approval['quote']['domain'] != domain or type(quoted) is not int or quoted <= 0:
            raise RuntimeError('Wrong domain or missing price in the actual confirmation tool')
        if max_credits is not None and quoted > max_credits:
            raise RuntimeError('Actual quoted credits exceed this invocation budget; no submission')
        if budget is not None:
            attempt['reserved_credits'] = quoted
            budget['reserved_credits'] += quoted
            budget['remaining_credits'] -= quoted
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
            cur.execute('SELECT scope,status FROM approvals WHERE id=%s AND conversation_id=%s FOR UPDATE',
                        (approval['approval_id'], self.case['cid']))
            row = cur.fetchone()
            if not row or row['status'] != 'pending':
                raise RuntimeError('Fixture confirmation is not pending')
            generation_scope.require_current(cur, self.case['cid'], rid, db.decode(row['scope']))
            cur.execute("UPDATE approvals SET status='approved' WHERE id=%s", (approval['approval_id'],))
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
        selected = attempt['selected']
        jid = attempt['job_id']
        with db.tx() as cur:
            cur.execute('SELECT conversation_id,owner_id,status,run_id FROM media_jobs WHERE id=%s', (jid,))
            job = cur.fetchone()
            if (not job or job['conversation_id'] != self.case['cid'] or job['owner_id'] != self.case['uid']
                    or job['run_id'] != self.report['run_id'] or job['status'] != 'completed'):
                raise RuntimeError('Original canary identity or completion is not verified')
            cur.execute('SELECT media_kind,item_id,state,task_id FROM provider_attempts WHERE job_id=%s ORDER BY pk_id LIMIT 5',
                        (jid,))
            receipts = cur.fetchall()
            cur.execute('SELECT id,name,media_type,object_ref FROM assets WHERE conversation_id=%s '
                        'AND name LIKE %s AND is_deleted=0 ORDER BY pk_id LIMIT 33',
                        (self.case['cid'], jid[:8] + '-%'))
            assets = cur.fetchall()
        if (len(receipts) != len(selected) or {r['item_id'] for r in receipts} != set(selected)
                or any(r['media_kind'] != domain or r['state'] != 'completed' for r in receipts)):
            raise RuntimeError('Paid canary escaped its exact target domain or produced duplicate requests')
        if self.name == 'image_parallel_chain':
            with self.workspace() as (root, manifest):
                images = {d['design_id']: d for d in read_state(root, self.report['run_id'])['design_image_stage']}
                assert all(len(d.get('takes') or []) == 1 for d in images.values())
                reference = next(r for r in images['child']['ref_images'] if r.get('stage_ref') == 'design:parent')
                assert reference['local_path'] == images['parent']['local_path']
                # Recovery may upload the original image to a different CDN URL.
                # Verify actual bytes against the delivered parent, not URL spelling.
                parent_asset = next(a for a in assets if a['name'].endswith('-' + Path(images['parent']['local_path']).name))
                parent_file = root / 'verified-parent.png'
                reference_file = root / 'verified-reference.png'
                self.store.get(db.decode(parent_asset['object_ref']), parent_file)
                from shared.transfers import download
                download(reference['uploaded_url'], reference_file, 20 * 1024 * 1024)
                with parent_file.open('rb') as stream:
                    parent_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
                with reference_file.open('rb') as stream:
                    assert hashlib.file_digest(stream, 'sha256').hexdigest() == parent_hash
                attempt['reference_content_sha256'] = parent_hash
                attempt['dependency_verified'] = True
        if len(assets) > 32:
            raise RuntimeError('Unexpected canary asset count')
        attempt['provider_receipts'] = receipts
        media_assets = [row for row in assets if row['media_type'].startswith(domain + '/')]
        if not media_assets:
            raise RuntimeError('No delivered media asset')
        attempt['artifacts'] = self.probe(media_assets, domain)
        self.save()

    def probe(self, assets, domain):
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
                    assert detail['width'] > 0 and detail['height'] > 0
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
        flow.start()
        flow.compile()
        if args.case in {'image', 'image_then_video', 'image_repair', 'image_parallel_chain'}:
            generate('image', 'design')
        if args.case in {'video', 'image_then_video', 'video_repair', 'duration_audio', 'native_bgm', 'native_subtitles', 'retimed_video'}:
            generate('video', 'smoke')
        if args.case == 'image_repair':
            generate('image', 'repair')
        if args.case == 'video_repair':
            generate('video', 'repair')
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
