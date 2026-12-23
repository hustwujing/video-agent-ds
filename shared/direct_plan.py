"""Single paid target on a trusted, versioned direct route. No network IO."""
from dataclasses import asdict, dataclass, replace
import hashlib
import re

from . import credit_ledger, db, direct_chain, direct_clips
from .credit_pricing import CreditPolicy, price_image_units, price_video_units
from .direct_inputs import LoadedInput
from .direct_media import DirectMediaAdapter, MediaIntent
from .media_errors import Scope
from .media_routes import MediaRoute, RouteQuote


def video_policy_key(owner, conversation, run, target, route, intent, identity):
    """Block a repeat refusal. This narrower key can never grant authority."""
    if route.adapter.role != 'video':
        return None
    refs = identity if type(identity) is list else ([identity] if identity else [])
    return db.fingerprint(['direct-video-policy-v1', owner, conversation, run, target, route.model,
                           intent.mode, intent.prompt.strip(), intent.duration_sec, intent.aspect_ratio,
                           [[ref['kind'], ref['sha256']] for ref in refs]])


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class Plan:
    owner_id: str
    conversation_id: str
    run_id: str
    target: str
    revision: int
    route: MediaRoute
    selection_revision: int
    intent: MediaIntent
    policy: CreditPolicy
    ttl_seconds: int
    reference: LoadedInput | direct_chain.Parent | tuple[LoadedInput, ...] | None = None

    def compile(self):
        if (not all(type(k) is str and re.fullmatch('[0-9a-f]{32}', k)
                    for k in (self.owner_id, self.conversation_id))
                or type(self.run_id) is not str or not re.fullmatch('[A-Za-z0-9_.-]{1,80}', self.run_id)
                or type(self.revision) is not int or not 1 <= self.revision < 2**63
                or type(self.intent) is not MediaIntent or self.intent.reference_png is not None
                or type(self.ttl_seconds) is not int or not 1 <= self.ttl_seconds < 2**31):
            raise ValueError('invalid original plan')
        reference, intent = self.reference, self.intent
        identity = None
        if direct_clips.kinds(intent):
            identity = direct_clips.identities(intent, reference, self.owner_id, self.conversation_id,
                                               self.route.ref.route_id)
        elif intent.mode == direct_chain.MODE:
            if type(reference) is not direct_chain.Parent or reference.target == self.target:
                raise ValueError('本批缺少匹配的原图')
            reference.check(self.owner_id, self.conversation_id)
            identity = reference.identity()
        elif reference is not None:
            if type(reference) is not LoadedInput:
                raise ValueError('expected host-loaded reference')
            identity = reference.identity()
            if (identity['owner_id'] != self.owner_id or identity['conversation_id'] != self.conversation_id
                    or identity['kind'] != 'image' or reference.media_type != 'image/png'
                    or identity['size'] != reference.size or type(reference.data) is not bytes
                    or reference.bound.identity()['sha256'] not in (None, reference.original_sha256 or reference.sha256)
                    or hashlib.sha256(reference.data).hexdigest() != reference.sha256):
                raise ValueError('reference does not match original material')
            intent = replace(intent, reference_png=reference.data)
        scope = db.fingerprint(['direct-input-v1', self.owner_id, self.conversation_id,
                                self.run_id, self.target, self.revision, asdict(self.intent), identity])
        preview = Scope(self.owner_id, 'preview', self.target, scope, 'preview', 'preview', self.route.ref.version)
        adapter = DirectMediaAdapter(self.route, preview)
        if intent.mode == direct_chain.MODE or direct_clips.kinds(intent):
            adapter.validate_profile(intent, reference_images=direct_clips.image_count(intent))
        else:
            adapter.prepare(intent)
        media = self.route.adapter.role
        quantity = 1 if media == 'image' else intent.duration_sec
        references = int(media == "image" and reference is not None)
        units = (price_image_units(self.policy, images=quantity, reference_images=references)
                 if media == 'image' else price_video_units(self.policy, billable_seconds=quantity))
        if not units:
            raise ValueError('expected paid plan')
        item = credit_ledger.Item(self.target, media, self.policy, quantity, references, self.ttl_seconds)
        digest = db.fingerprint(['direct-quote-v1', scope, asdict(self.route), self.selection_revision,
                                 asdict(item), units])
        key = video_policy_key(self.owner_id, self.conversation_id, self.run_id, self.target,
                               self.route, self.intent, identity)
        return Compiled(intent, RouteQuote(self.route, self.selection_revision, scope, digest, key), item, units)


@dataclass(frozen=True, slots=True, repr=False)
class Compiled:
    intent: MediaIntent
    quote: RouteQuote
    item: credit_ledger.Item
    units: int
