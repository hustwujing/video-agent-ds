"""Server-only direct approvals. No JSON path to opt in, no I/O outside caller SQL."""
from dataclasses import dataclass

from . import agent_settings, credit_ledger, db, direct_chain, direct_clips, direct_tail, direct_references, direct_snapshot, generation_scope, materials, turns
from .credit_pricing import format_credits
from .direct_batch import Batch, compile_batch
from .direct_design import Original
from .errors import Failure, OperationError
from .media_routes import RouteChoice, RouteRegistry
from .runtime_config import OPTIONS, value


def _changed():
    return OperationError(Failure('generation_reconfirmation_required', '本次生成方案或报价已变化',
                                  'authorization', '请重新核对生成范围和积分后再确认'))


def require_open(cur, scope):
    deadline = scope.get('direct_expires_us')
    if type(deadline) is not int or credit_ledger._clock(cur) >= deadline:
        raise OperationError(Failure('generation_quote_expired', '生成报价已过期',
                                     'authorization', '请获取新的报价并重新确认'))


@dataclass(frozen=True, slots=True, repr=False)
class Sale:
    """Construct anew from the trusted compiler, active access policy and current selection."""
    batch: Batch
    registry: RouteRegistry
    choice: RouteChoice
    snapshot: str
    workspace_digest: str | None = None
    expected_scope: str | None = None
    design: Original | None = None
    continuation: direct_tail.Original | None = None

    @classmethod
    def from_plans(cls, plans, registry, choice, *, design=None, continuation=None):
        return cls(compile_batch(plans), registry, choice, db.encode(direct_snapshot.encode(plans)), design=design, continuation=continuation)

    def __post_init__(self):
        if type(self.batch) is not Batch or type(self.registry) is not RouteRegistry or type(self.choice) is not RouteChoice:
            raise ValueError('需要服务端生成报价和路线授权')
        snapshot = db.decode(self.snapshot)
        manifest = direct_snapshot.batch_manifest(snapshot, expected_quote_digest=self.batch.quote_digest)
        uses_design = any(p['intent']['mode'] == 'design_to_video' for p in snapshot['profiles'])
        if uses_design != (self.design is not None) or (uses_design and (
                type(self.design) is not Original or self.batch.targets != (self.design.shot,))):
            raise _changed()
        uses_tail = any(p['intent']['mode'] == direct_tail.MODE for p in snapshot['profiles'])
        if uses_tail != (self.continuation is not None) or (uses_tail and (
                type(self.continuation) is not direct_tail.Original or self.batch.targets != (self.continuation.shot,)
                or direct_tail.validate(snapshot['plans'][0]['reference'][0], self.continuation.shot) != self.continuation)):
            raise _changed()
        if manifest != self.batch or len({item.ttl_seconds for item in self.batch.items}) != 1:
            raise _changed()
        if any(ref['source'] not in ('asset', 'batch_design') for refs in self.references().values() for ref in direct_references.parts(refs)):
            raise direct_references.changed()

    def references(self):
        return direct_snapshot.reference_identities(db.decode(self.snapshot),expected_quote_digest=self.batch.quote_digest)

    def key(self, cid, run_id, args):
        batch = self.batch
        if (cid != batch.conversation_id or run_id != batch.run_id
                or set(args) != {'approval_id', 'shot_ids', 'phase'}
                or args['shot_ids'] != list(batch.targets)):
            raise _changed()
        # Retries after a committed acceptance can come from another director
        # turn. The original approval, not the current lease, owns the order.
        return db.fingerprint(['direct-admission-v1', batch.owner_id, cid, run_id, args, batch.quote_digest])

    def verify(self, cur, parent, frozen):
        batch = self.batch
        if (parent['owner_id'] != batch.owner_id or parent['id'] != batch.conversation_id
                or self.registry.resolve(self.choice) != batch.route
                or self.choice.selection_revision != batch.selection_revision
                or frozen['domain'] != batch.domain or frozen['shot_ids'] != list(batch.targets)):
            raise _changed()
        if self.workspace_digest is not None:
            base = {k: v for k, v in frozen.items() if k not in (
                'direct_batch', 'direct_plan_version', 'direct_expires_us', 'quote_digest')}
            if (db.fingerprint(db.decode(parent['workspace']) or {}) != self.workspace_digest
                    or db.fingerprint(base) != self.expected_scope):
                raise _changed()
        refs = self.references()
        direct_references.verify(cur, batch.owner_id, batch.conversation_id,
                                {k:v for k,v in refs.items() if not direct_chain.symbolic(v)})
        if self.continuation:
            source = self.continuation
            source.verify(cur, batch.owner_id, batch.conversation_id, batch.run_id, refs[source.shot][0])
        if self.design:
            self.design.verify(cur, batch.owner_id, batch.conversation_id, batch.run_id, refs[self.design.shot][0])
        selected = agent_settings.resolve(cur, parent, batch.domain)
        if (selected != frozen.get('generation_settings') or selected['model'] != batch.route.model
                or selected.get('provider', batch.route.provider) != batch.route.provider
                or selected['selection_revision'] != batch.selection_revision):
            raise _changed()
        terms = credit_ledger._terms(batch.owner_id, batch.items)
        if (tuple(row[0] for row in terms) != batch.targets or tuple(row[-2] for row in terms) != batch.amounts
                or any(item.media != batch.domain for item in batch.items)
                or any(q.route != batch.route or q.selection_revision != batch.selection_revision for q in batch.quotes)):
            raise _changed()

    def freeze(self, cur, parent, approval, scope, job_id):
        batch = self.batch
        self.verify(cur, parent, scope)
        if (scope.get('direct_plan_version') != batch.revision
                or any(scope.get(k) != v for k,v in batch.scope().items())):
            raise _changed()
        # The encoded JSON size and MySQL binary JSON size can differ. Every
        # admitted order must fit the recovery reads even at the largest setting.
        cur.execute("""SELECT JSON_STORAGE_SIZE(payload) AS job_bytes
                       FROM media_jobs WHERE id=%s AND conversation_id=%s AND owner_id=%s
                       AND is_deleted=0""", (job_id, parent['id'], parent['owner_id']))
        job = cur.fetchone()
        cur.execute("""SELECT JSON_STORAGE_SIZE(scope) AS approval_bytes FROM approvals
                       WHERE id=%s AND conversation_id=%s AND consumed_job_id=%s
                       AND is_deleted=0""", (approval, parent['id'], job_id))
        consumed = cur.fetchone()
        if (not job or not consumed or type(job['job_bytes']) is not int
                or type(consumed['approval_bytes']) is not int):
            raise _changed()
        if (job['job_bytes'] > OPTIONS['GENERATION_INPUT_MAX_BYTES'][2]
                or consumed['approval_bytes'] > OPTIONS['GENERATION_SCOPE_MAX_BYTES'][2]):
            raise ValueError('生成输入过大，请减少本批目标数')
        key = 'direct.' + approval
        receipt = credit_ledger.freeze(cur, parent['owner_id'], key, approval_id=approval, job_id=job_id,
                                       quote_digest=batch.quote_digest, items=batch.items)
        if not receipt.posted:
            raise credit_ledger.LedgerError()
        # Recheck after blocking on the account. A stale sale must roll back
        # even if the queue and the debit have both been written already.
        require_open(cur, scope)
        cur.execute('SELECT 1 FROM conversations WHERE id=%s AND lease=%s '
                    'AND lease_until>NOW(6) AND is_deleted=0 FOR UPDATE', (parent['id'], parent['lease']))
        if not cur.fetchone():
            raise db.LeaseLost()
        return key


def public_quote(sale, expires, phase):
    batch,refs = sale.batch,sale.references()
    raw = db.decode(sale.snapshot)
    items = []
    for row, item, amount in zip(raw['plans'], batch.items, batch.amounts, strict=True):
        intent = raw['profiles'][row['profile']]['intent']
        spec = {k: intent[k] for k in ('mode', 'duration_sec', 'resolution', 'aspect_ratio', 'quality', 'enable_audio')
                if intent.get(k) is not None}
        if intent['mode'] == 'template_to_video':
            from .direct_gesture import BLUEPRINT
            spec.update(template_id=BLUEPRINT, original_audio_sent=True, preserve_original=False)
        elif direct_clips.dual_original_audio(batch.route.ref.route_id, spec):
            spec.update(original_audio_sent=True, preserve_original=False)
        if item.target in refs:
            entry = refs[item.target]
            converted = [ref for ref in direct_references.parts(entry) if 'original' in ref]
            if converted:
                spec['converted_references'] = [dict(source=ref['original']['media_type'],
                                                      output=ref['media_type']) for ref in converted]
            if direct_chain.symbolic(entry):
                spec['parent_design_id'] = entry['target']
            elif type(entry) is list:
                spec['references'] = [dict(kind=ref['kind'], asset_id=ref['asset_id']) for ref in entry]
            else:
                spec['reference_asset_id'] = entry['asset_id']
        items.append(dict(id=item.target, name=item.target, credits=format_credits(amount),
                          hold_seconds=item.ttl_seconds, **spec))
    return dict(model=batch.route.model, provider=batch.route.provider, price_version=batch.route.price_version,
                domain=batch.domain, phase=phase, direct=True, estimated_credits=format_credits(batch.units),
                expires_at=expires // 1000 if expires is not None else None,
                supports_cancel=batch.route.reconciliation.supports_cancel, items=items)


def approval_summary(quote, *, video_notice=''):
    summary = (f"确认后将冻结 {quote['estimated_credits']} 积分，按实际交付逐项结算。"
               "提交后无法取消的项目仍会继续生成，未交付的项目解冻积分。")
    if any(item.get('converted_references') for item in quote['items']):
        summary += '参考文件将按模型要求转码，可能等比缩放补边、调整帧率或重采样声音，原文件保留。'
    for item in quote['items']:
        if 'parent_design_id' in item:
            summary += f"「{item['id']}」将以本批「{item['parent_design_id']}」交付的原图为唯一编辑参考，原图未交付时不发送该编辑。"
    sources = {item['mode'] for item in quote['items'] if item.get('original_audio_sent') is True}
    if sources:
        if sources == {'template_to_video'}:
            summary += "确认即同意手势控舞将角色图及含音轨的完整原片发送给 HappyWan，生成视频静音。"
        else:
            summary += "确认即同意将下方标注的参考图及含音轨的完整原片发送给 HappyWan，相关镜头输出静音。"
    if video_notice and quote.get('domain') == 'image':
        warning = '本次仅生成图片。' + video_notice
        if len(warning) + len(summary) <= 500:
            return warning + summary
    return summary


def _reserve_approval(cur, cid):
    """Retire stale offers under the conversation lock without fetching full scopes."""
    limit = value('APPROVAL_ACTIVE_LIMIT')
    cur.execute("""SELECT id, JSON_EXTRACT(scope,'$.direct_expires_us') AS expires
                   FROM approvals FORCE INDEX(ix_approval_conv)
                   WHERE conversation_id=%s AND is_deleted=0 AND status IN ('pending','approved')
                   ORDER BY status,id LIMIT %s""", (cid, limit + 1))
    active = cur.fetchall()
    now = credit_ledger._clock(cur)
    stale = [r['id'] for r in active if r['expires'] and r['expires'].isdigit() and int(r['expires']) <= now]
    if len(active) > limit or len(active) - len(stale) >= limit:
        raise ValueError('当前确认记录已达上限，请先处理已有确认')
    if stale:
        marks = ','.join(['%s'] * len(stale))
        cur.execute(f"""UPDATE approvals SET status='invalidated' WHERE conversation_id=%s
                        AND status IN ('pending','approved') AND is_deleted=0 AND id IN ({marks})""", (cid,*stale))
        if cur.rowcount != len(stale):
            raise _changed()
        materials.release_approvals(cur, cid, stale)
        db.approval_invalidated_events(cur, cid, stale)


def request(cid, lease, turn, phase, sale, *, valid_seconds, video_notice=''):
    """Create a bounded pending approval and its public quote in one transaction."""
    if type(sale) is not Sale or type(valid_seconds) is not int or not 0 < valid_seconds < 2**31:
        raise ValueError('生成报价或有效期不正确')
    batch = sale.batch
    with db.tx() as cur:
        parent = turns.assert_running(cur, cid, turn, lease)
        if parent['owner_id'] != batch.owner_id or cid != batch.conversation_id:
            raise _changed()
        current = generation_scope.read(cur, cid, batch.run_id)
        if current['plan_version'] != batch.revision:
            raise _changed()
        frozen = generation_scope.freeze(current, batch.domain, phase, list(batch.targets))
        sale.verify(cur, parent, frozen)
        if batch.domain == 'video':
            from .script_confirmation import require_confirmed
            from .design_reviews import require_reviewed
            require_confirmed(cur, cid, batch.run_id)
            require_reviewed(cur, cid, batch.run_id)
        scope = dict(frozen, **batch.scope(), direct_plan_version=batch.revision)
        key = db.fingerprint(['direct-offer-v1', turn, scope, valid_seconds])
        cur.execute("""SELECT id,status,scope FROM approvals
                       WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0""", (cid, key))
        prior = cur.fetchone()
        if prior:
            original = db.decode(prior['scope'])
            if prior['status'] in ('pending','approved'):
                require_open(cur, original)
            expires = original.pop('direct_expires_us', None)
            if original != scope or type(expires) is not int:
                raise _changed()
            return dict(approval_id=prior['id'], status=prior['status'], quote=public_quote(sale, expires, phase))
        _reserve_approval(cur, cid)
        expires = credit_ledger._clock(cur) + valid_seconds * 1_000_000
        payload = db.encode(dict(scope, direct_expires_us=expires))
        if len(payload.encode()) > value('GENERATION_SCOPE_MAX_BYTES'):
            raise ValueError('确认范围过大，请减少本次生成数量')
        approval = db.ident()
        quote = public_quote(sale, expires, phase)
        summary = approval_summary(quote, video_notice=video_notice)
        cur.execute("""INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""", (approval,cid,batch.run_id,phase,key,summary,payload))
        materials.inherit(cur,'turn',turn,'approval',approval,cid)
        db.event(cur, cid, 'approval.required', dict(id=approval, phase=phase, run_id=batch.run_id,
                                                    summary=summary, quote=quote), turn)
        return dict(approval_id=approval, status='pending', quote=quote)


def enqueue(cid, lease, turn, approval_id, phase, sale):
    """After the owner's approval, reuse the exact director and media admission path."""
    from . import media
    if type(sale) is not Sale:
        raise _changed()
    args = dict(approval_id=approval_id, phase=phase, shot_ids=list(sale.batch.targets))
    return media.submit(cid, lease, turn, 'run_generation', sale.batch.run_id, args, direct=sale)
