"""A single approved, job-local JPEG dependency. No graph discovery or external IDs."""
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import re
from typing import TYPE_CHECKING

from . import db
from .errors import Failure, OperationError


if TYPE_CHECKING:
    from .direct_inputs import LoadedInput


MODE = 'batch_edit_image'
LIMIT = 8 * 1024 * 1024
_TARGET = re.compile('[A-Za-z0-9][A-Za-z0-9_.-]{0,95}')
# Set only in the two sibling coroutines. Do not wrap the credential-bearing transport.
INTERVALS = ContextVar('direct_chain_intervals', default=None)


def _require(ok):
    if not ok:
        raise ValueError('本批仅支持一张新设计图作为单一编辑参考，请核对本批原图、规格和依赖关系')


@dataclass(frozen=True, slots=True, repr=False)
class Parent:
    target: str
    loaded: 'LoadedInput | None' = None

    def identity(self):
        _require(type(self.target) is str and _TARGET.fullmatch(self.target))
        return dict(source='batch_design', target=self.target)

    def evidence(self):
        identity = self.loaded.identity()
        return dict(target=self.target, asset_id=identity['asset_id'], sha256=identity['sha256'], size=identity['size'])

    def check(self, owner, cid):
        from .direct_inputs import LoadedInput
        from .direct_clips import design_jpeg
        image = self.loaded
        if image is None:
            return
        _require(type(image) is LoadedInput and type(image.data) is bytes and 32 < image.size <= LIMIT)
        identity = image.bound.identity()
        _require(identity.get('source') == 'asset' and identity.get('owner_id') == owner
                 and identity.get('conversation_id') == cid and identity.get('kind') == 'image'
                 and identity.get('media_type') == image.media_type == 'image/jpeg'
                 and identity.get('size') == image.size and design_jpeg(image.data)
                 and identity.get('sha256') == image.sha256 == hashlib.sha256(image.data).hexdigest())


def symbolic(ref):
    return type(ref) is dict and ref.get('source') == 'batch_design'


def validate(targets, inputs):
    edges = [(target, ref) for target, (intent, ref) in zip(targets, inputs, strict=True) if intent.mode == MODE]
    if not edges:
        return
    _require(len(edges) == 1 and len(targets) in (2, 3))
    child, ref = edges[0]
    _require(symbolic(ref) and ref == Parent(ref.get('target')).identity()
             and ref['target'] != child and ref['target'] in targets)
    for target, (intent, source) in zip(targets, inputs, strict=True):
        _require(intent.resolution == '2048x2048' and intent.aspect_ratio == '1:1'
                 and (target == child or intent.mode == 'text_to_image' and source is None))


def select(rows, items, cursor, *, cancelled=False):
    """Only for a previously verified snapshot. The sibling may finish before or after the parent."""
    mutable = [r['target'] for r in items if r['state'] == 'frozen']
    edge = next((r for r in rows if symbolic(r['reference'])), None)
    if edge and edge['target'] in mutable and any(
            i['target'] == edge['reference']['target'] and (i['state'] == 'released' or
            i['state'] == 'frozen' and cancelled) for i in items):
        return edge['target']
    if edge and edge['reference']['target'] in mutable:
        if edge['target'] in mutable:
            mutable.remove(edge['target'])
        if len(mutable) == 2:
            # The first coroutine may win the only remaining local slot every time.
            return tuple(reversed(mutable)) if mutable[0] == cursor else tuple(mutable)
    return next((t for t in mutable if t > cursor), mutable[0])


def source(cur, e, ref, expected=None):
    """Under the active job fence; only the original asset of the same settled parent can qualify."""
    from . import direct_references, direct_takes
    target = ref['target']
    cur.execute("""SELECT i.state,b.delivery_digest FROM credit_order_items i FORCE INDEX(uk_credit_target)
                   LEFT JOIN direct_execution_bindings b FORCE INDEX(uk_direct_target)
                   ON b.job_id=%s AND b.target=i.target AND b.credit_item_id=i.id AND b.is_deleted=0
                   WHERE i.owner_id=%s AND i.order_key=%s AND i.target=%s AND i.media='image'
                     AND i.is_deleted=0 LIMIT 1""", (e.job_id, e.owner_id, e.order_key, target))
    row = cur.fetchone()
    if row and row['state'] == 'frozen':
        raise OperationError(Failure('direct_parent_pending', '正在等待同批原图交付', 'input_validation'))
    if not row or row['state'] != 'settled' or not row['delivery_digest']:
        raise OperationError(Failure('direct_input_parent', '本批原图未交付，关联编辑未发送', 'input_validation'))
    aid = direct_takes.asset_id(e.job_id, target)
    scope, bound = direct_references.sources(cur, e.owner_id, e.conversation_id, [aid], design_id=aid)
    identity = bound[aid].identity()
    ref = {'size':identity.get('size'), 'sha256':row['delivery_digest']}
    if (identity.get('ref_digest') != db.fingerprint({'object':ref,'key':None})
            or identity.get('media_type') != 'image/jpeg' or identity.get('sha256') != row['delivery_digest']
            or identity.get('size') > LIMIT or (expected is not None and expected != identity)):
        raise direct_references.changed()
    return scope, bound[aid]


def bind(cur, e, parent):
    """Once, in the original intent transaction. Recovery never calls this function."""
    from . import direct_references, direct_takes
    if (type(parent) is not Parent or parent.loaded is None
            or parent.evidence()['asset_id'] != direct_takes.asset_id(e.job_id, parent.target)):
        raise direct_references.changed()
    cur.execute("""UPDATE direct_execution_bindings SET diagnostics=%s
                   WHERE job_id=%s AND target=%s AND diagnostics IS NULL AND is_deleted=0""",
                (db.encode(dict(batch_parent=parent.evidence())), e.job_id, e.target))
    if cur.rowcount != 1:
        raise direct_references.changed()


def overlap(intervals, requests):
    if len(intervals) != 2 or set(intervals) != set(requests):
        return 0
    return max(0, min(end for _, end in intervals.values()) - max(start for start, _ in intervals.values()))
