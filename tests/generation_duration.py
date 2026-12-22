"""Single original direct video cases. No alternate models, post-assembly or new supplier calls."""
import asyncio
from dataclasses import dataclass
import hashlib
from pathlib import Path
import tempfile
from time import monotonic

from shared import db, direct_archive, direct_execution, direct_outputs, direct_snapshot
from shared.credit_pricing import credit_units
from shared.direct_batch import compile_batch
from shared.direct_local import limit_io
from shared.direct_media import DirectMediaAdapter, MediaIntent
from shared.direct_storage import transfer
from shared.media_errors import Scope
from shared.media_routes import AcceptedRequest
from shared.settings import DATA
from v6_video_acceptance import media_file, require


AUDIO_DIRECTION = '只有柔和钢琴和窗外雨声，无人声。'
VOICE_DIRECTION = '音频只保留旁白，人声以外保持安静。自然轻声说话，画面下方显示与对白一致的字幕。'


@dataclass(frozen=True)
class Duration:
    route: str
    model: str
    provider: str
    seconds: int
    audio: bool
    cues: tuple[str, ...] = ()

    def validate_offer(self, offers):
        require(offers is not None, 'Original video offers not loaded')
        offer = offers.resolve('video', self.model, self.provider)
        require(offer.route.ref.route_id == self.route, 'Original video route unavailable')
        offer.policy_for(MediaIntent('text_to_video', '固定镜头，窗边的花瓶', '480p', '16:9',
                                     duration_sec=self.seconds, enable_audio=self.audio))

    def verify(self, plan):
        intent = plan.intent
        require((plan.route.ref.route_id, plan.route.model, plan.route.provider) ==
                (self.route, self.model, self.provider)
                and plan.reference is None and intent.reference_png is None
                and (intent.mode, intent.resolution, intent.aspect_ratio) == ('text_to_video', '480p', '16:9')
                and intent.duration_sec == self.seconds and intent.enable_audio is self.audio
                and all(cue in intent.prompt for cue in self.cues),
                'Original duration, model, sound direction or text-only mode changed')


# Business requirements. A row alone cannot open a sale, validate_offer checks the
# deployment's exact observed and priced combination before fixture creation.
DURATIONS = {
    'retimed_video': Duration('ark-video', 'sed2', 'ark', 8, False),
    'duration_audio': Duration('happywan', 'happywan', 'dashscope', 22, True, (AUDIO_DIRECTION,)),
    'native_bgm': Duration('ark-video', 'sed2', 'ark', 5, True, (AUDIO_DIRECTION, '按本镜要求配乐。无画面字幕。')),
    'native_subtitles': Duration('ark-video', 'sed2', 'ark', 5, True,
                                 (VOICE_DIRECTION, '旁白：“雨停了，天亮了。”无 BGM、无配乐。按本镜要求显示字幕。')),
    'duration45': Duration('happywan', 'happywan', 'dashscope', 45, False),
}


def profile(name, story, state):
    target, = state['video_shots']
    sequence, = state['post_assembly']['video_sequence']
    expected = DURATIONS[name]
    plan, = story.plans
    expected.verify(plan)
    require(target['shot_id'] == plan.target == sequence['shot_id'] == 'shot_01'
            and state['script_doc']['video_specs']['duration_sec'] == target['duration_sec'] == expected.seconds
            and sequence['target_duration_ms'] == expected.seconds * 1000 and not story.asset_ids,
            'Expected one original shot with matching script and assembly durations')
    batch = compile_batch(story.plans)
    return dict(duration_sec=expected.seconds, enable_audio=expected.audio,
                quote_digest=batch.quote_digest, quoted_units=batch.units)


def ledger(cur, uid, attempt, budget, expected):
    """One owned fixture, one quote, one order. The test grant may exceed its actual price."""
    order = 'direct.' + attempt['approval_id']
    cur.execute("""SELECT approval_id,job_id,quote_digest,total_units FROM credit_orders
                   WHERE owner_id=%s AND order_key=%s AND is_deleted=0 LIMIT 1""", (uid, order))
    sale = cur.fetchone()
    amount = credit_units(attempt['quote']['estimated_credits'])
    maximum = credit_units(budget['max_credits'])
    require(sale and sale['approval_id'] == attempt['approval_id'] and sale['job_id'] == attempt['job_id']
            and sale['quote_digest'] == expected['quote_digest']
            and 0 < sale['total_units'] == amount == expected['quoted_units'] <= maximum
            and credit_units(attempt['reserved_credits']) == amount == credit_units(budget['reserved_credits'])
            and credit_units(budget['remaining_credits']) == maximum - amount,
            'Frozen order differs from original quote or invocation budget')
    cur.execute("""SELECT account_version,kind,units,available_after,frozen_after,order_key,target
                   FROM credit_transactions FORCE INDEX(idx_credit_history)
                   WHERE owner_id=%s AND is_deleted=0 ORDER BY id LIMIT 4""", (uid,))
    rows = list(cur.fetchall())
    require([(row['account_version'], row['kind'], row['units'], row['available_after'], row['frozen_after'])
             for row in rows] == [(1, 'grant', maximum, maximum, 0),
                                   (2, 'freeze', amount, maximum - amount, amount),
                                   (3, 'settle', amount, maximum - amount, 0)]
            and rows[1]['order_key'] == rows[2]['order_key'] == order
            and [rows[2]['target']] == attempt['selected'], 'Expected original grant, freeze and one settlement')
    attempt['ledger'] = rows
    cur.execute("""SELECT payload->'$._direct_snapshot' AS snapshot FROM media_jobs
                   WHERE id=%s AND owner_id=%s AND payload->>'$.approval_id'=%s
                   AND payload->>'$.quote_digest'=%s AND JSON_STORAGE_SIZE(payload)<=262144
                   AND is_deleted=0 LIMIT 1""", (attempt['job_id'], uid, attempt['approval_id'], sale['quote_digest']))
    job = cur.fetchone()
    require(job and job['snapshot'], 'Missing original single-shot snapshot')
    return db.decode(job['snapshot'])


async def read_original(store, path, ref, original):
    """Only the immutable archived completion and published Take. No provider credentials."""
    deadline = monotonic() + 120
    require(store.bucket and 0 < ref['size'] <= 50_000_000, 'Expected a bounded BOSS video')
    async with asyncio.timeout(120):
        result = await direct_archive.async_restore_result(store, path.parent, original, deadline=deadline)
        require(result.state == 'succeeded' and result.accepted == original.accepted, 'Foreign archived task')
        async with limit_io('storage', deadline):
            await transfer(store, 'GET', ref, path, deadline)
    return dict(result.usage)


def verify(flow, state, attempt, assets, snapshot):
    """Compare the approved SQL snapshot with the real Take, BOSS bytes and worker's submit digest."""
    expected, = flow.report['profiles']
    shot, = state['video_shots']
    plan = direct_snapshot.decode_one(snapshot, expected_quote_digest=expected['quote_digest'], target=shot['shot_id'])
    DURATIONS[flow.name].verify(plan)
    require(plan.target == 'shot_01', 'Single original target differs')
    verify_material(flow, attempt, assets, shot, plan)


def verify_material(flow, attempt, assets, shot, plan):
    receipt, = attempt['provider_receipts']
    asset, = assets
    take, = shot['takes']
    ref = db.decode(asset['object_ref'])
    require(plan.owner_id == flow.case['uid'] and plan.conversation_id == flow.case['cid']
            and plan.run_id == flow.report['run_id'] and plan.target == receipt['item_id'] == shot['shot_id']
            and take['input_history_status'] == 'recorded' and take['prompt'] == plan.intent.prompt
            and take['route_used'] == plan.route.ref.route_id and take['model'] == plan.route.model
            and ref['sha256'] == take['sha256'] == receipt['delivery_digest'] and ref['size'] == take['size'],
            'Paid video no longer matches its original owner, shot or Take')
    scope = Scope(plan.owner_id, attempt['job_id'], plan.target, plan.compile().quote.scope_digest,
                  str(receipt['attempt_id']), receipt['request_key'], plan.route.ref.version)
    adapter = DirectMediaAdapter(plan.route, scope)
    body = adapter.prepare(plan.intent, clips=tuple(clip.data for clip in plan.reference or ())).body
    accepted = AcceptedRequest(plan.route, scope.request, receipt['task_id'])
    original = direct_execution.Attempt(False, receipt['state'], scope, accepted, receipt['result_ref'], False, None)
    with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as folder:
        path = Path(folder).resolve() / 'original.mp4'
        usage = asyncio.run(read_original(flow.store, path, ref, original))
        checked = direct_outputs.verify_output(adapter, plan.intent, path, deadline=monotonic()+180,
                                               expected_sha256=ref['sha256'])
        artifact = media_file(path, plan.intent.duration_sec)
        if plan.intent.enable_audio:
            # Only owned synthetic audio fixtures, for separate human semantic review.
            import os
            import shutil
            review = flow.output.with_suffix('.review.mp4')
            with path.open('rb') as src, review.open('xb') as dest:
                os.fchmod(dest.fileno(), 0o600)
                shutil.copyfileobj(src, dest, length=65536)
            attempt['review_sha256'] = ref['sha256']
    require(artifact['bytes'] == ref['size'] and artifact['sha256'] == ref['sha256']
            and artifact['audio_streams'] == int(plan.intent.enable_audio)
            and checked.has_audio is plan.intent.enable_audio, 'Original video bytes or audio changed')
    attempt['artifacts'] = [dict(artifact, id=asset['id'], name=asset['name'], frames=checked.frames,
                                 duration=artifact['duration_seconds'], semantic_audio_review='not_certified')]
    attempt['archived_usage'] = usage
    attempt['wire_expected'] = dict(direct=True, job_id=scope.job, request_key=scope.request, attempt=scope.attempt,
                                    conversation_id=plan.conversation_id, turn_id=flow.case['tid'],
                                    route=plan.route.ref.route_id, duration=plan.intent.duration_sec,
                                    body_sha256=hashlib.sha256(body).hexdigest(), body_bytes=len(body),
                                    upstream_id_sha256=hashlib.sha256(receipt['task_id'].encode()).hexdigest())
