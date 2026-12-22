"""Fixed, text-only canaries. Never accept external prompts or reference material."""
from shared import db, direct_story
from shared.credit_pricing import credit_units
from shared.direct_batch import compile_batch
from shared.direct_media import MediaIntent
from material_shoot_direct import CONTROL


PROMPTS = {
    'shot_01': '无人自然风景，远处雪峰倒映在静谧的高山湖面，晨雾缓慢飘动，固定镜头。仅山水，无人物、文字或建筑。',
    'shot_02': '无人静物，浅色木桌上一只素白陶瓷圆瓶，窗边树叶的光影轻轻移动。固定镜头，仅静物，无人物或文字。',
    'shot_03': '无人自然风景，林间小溪流过青苔覆盖的石块，水面泛起微小涟漪，固定镜头。仅溪流和植物，无人物或文字。',
}
TARGETS = tuple(PROMPTS)
BATCH = 'paid_control_batch'
SEQUENTIAL = 'paid_control_sequential'
SCOPES = {BATCH: (TARGETS,), SEQUENTIAL: tuple((target,) for target in TARGETS)}
PER_SHOT = 200
MAXIMUM = 1000


def require_selection(selectors, limit, logs):
    if (len(selectors) != 1 or selectors[0] not in SCOPES or not logs
            or not len(TARGETS) * PER_SHOT <= limit <= MAXIMUM):
        raise ValueError('Select exactly one neutral control with service logs and 600..1000 credits')


def script(targets):
    if targets not in SCOPES[BATCH] + SCOPES[SEQUENTIAL]:
        raise ValueError('Unexpected neutral control scope')
    return [dict(shot_id=target, prompt=PROMPTS[target], duration_sec=CONTROL['duration_sec'],
                 enable_audio=False, dialogue='', dialogue_mode='none') for target in targets]


def preflight(case, state, manifest, offer, targets):
    """Bind the exact compiled instructions to the digest checked before SQL approval."""
    route = offer.route
    if ((route.ref.route_id, route.provider, route.model) != ('ark-video', 'ark', 'sed2')
            or state.get('blueprint_id') != 'free_create'
            or tuple(row['shot_id'] for row in state['video_shots']) != targets
            or state.get('bound_characters') or state.get('design_image_stage')):
        raise ValueError('Unexpected neutral plan or route')
    story = direct_story.build(state, manifest, None, run_id=state['run_id'],
                               phase='batch' if targets == TARGETS else 'smoke',
                               shot_ids=list(targets), owner_id=case['uid'], conversation_id=case['cid'],
                               route=route, policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
    if story.asset_ids or any(plan.reference is not None or
            plan.intent != MediaIntent(prompt=PROMPTS[plan.target], **CONTROL) for plan in story.plans):
        raise ValueError('Unexpected neutral generation input')
    batch = compile_batch(story.plans)
    if batch.targets != targets or batch.amounts != (credit_units(PER_SHOT),) * len(targets):
        raise ValueError('Neutral control scope or per-shot price changed')
    return dict(quote_digest=batch.quote_digest, prompt_hashes={t:db.fingerprint(PROMPTS[t]) for t in targets})


def check_approval(attempt, expected, digest):
    if (digest != expected['quote_digest']
            or {r['id']:credit_units(r['credits']) for r in attempt['quote']['items']}
            != {target:credit_units(PER_SHOT) for target in expected['prompt_hashes']}):
        raise ValueError('Neutral approval differs from the exact original plan')
    attempt['quote_digest'] = digest


def matches(selector, report, result):
    """Additional checks beyond original job, ledger, service event and Take verification."""
    scopes = SCOPES[selector]
    attempts = report['attempts']
    fixtures = report['fixtures']
    videos = result.get('videos', [])
    if (result.get('case') != selector or len(fixtures) != len(scopes) or len(attempts) != len(scopes)
            or len({a['uid'] for a in attempts}) != len(scopes)
            or report['credit_budget']['reserved_credits'] != len(TARGETS) * PER_SHOT
            or len(result.get('provider_tasks', [])) != len(TARGETS)
            or [v['shot_id'] for v in videos] != list(TARGETS)
            or len({v['content']['sha256'] for v in videos}) != len(TARGETS)):
        return False
    for targets, attempt, fixture in zip(scopes, attempts, fixtures, strict=True):
        original = fixture['neutral']
        if (attempt['uid'] != fixture['identity']['uid'] or attempt['cid'] != fixture['identity']['cid']
                or attempt['phase'] != ('batch' if selector == BATCH else 'smoke')
                or attempt['shot_ids'] != list(targets) or attempt['quote_digest'] != original['quote_digest']
                or original['prompt_hashes'] != {t:db.fingerprint(PROMPTS[t]) for t in targets}
                or attempt['reserved_credits'] != PER_SHOT * len(targets)
                or attempt['settled_units'] != credit_units(PER_SHOT * len(targets))
                or [r['kind'] for r in attempt['credit_transactions']] != ['grant','freeze']+['settle']*len(targets)
                or attempt['credit_transactions'][-1]['frozen_after'] != 0):
            return False
    return True
