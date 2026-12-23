"""Stage declared platform originals without changing the authored shot or granting approval."""
from shared import db, direct_gesture, direct_video_refs, run_state, template_sources, turns
from shared.errors import Failure, OperationError
from shared.runtime_config import value


def _assets(cid, prepared):
    if tuple(s.kind for s in prepared) != ('image', 'video'):
        raise ValueError('模板原件与所选生成路线的输入顺序不一致')
    rows = []
    for source in prepared:
        if not source.package_ref:
            raise ValueError('请核对当前模板素材版本')
        aid = db.fingerprint(['template-member-v1', cid, source.item_id, source.item_version,
                              source.package_sha256, source.relative_path, source.sha256])[:32]
        mime, label = ('image/png', '角色原图.png') if source.kind == 'image' else ('video/mp4', '模板原片.mp4')
        rows.append((aid, cid, aid + '-' + label, mime, dict(sha256=source.sha256, size=source.size)))
    return rows


def _binding(rows):
    return {direct_video_refs.IMAGE: rows[0][0], direct_video_refs.VIDEO: rows[1][0]}


def publish(cur, cid, prepared):
    """Under the parent fence, publish both verified BOSS references in the plan transaction."""
    rows = _assets(cid, prepared)
    cur.execute("""SELECT id,conversation_id,name,media_type,object_ref FROM assets FORCE INDEX(uk_asset_id)
                   WHERE id IN (%s,%s) AND is_deleted=0 AND JSON_STORAGE_SIZE(object_ref)<=16384
                   ORDER BY id LIMIT 2 FOR SHARE""", (rows[0][0], rows[1][0]))
    existing = {r['id']: (r['id'], r['conversation_id'], r['name'], r['media_type'], db.decode(r['object_ref']))
                for r in cur.fetchall()}
    missing = []
    for row in rows:
        if row[0] not in existing:
            missing.append((*row[:4], db.encode(row[4])))
        elif existing[row[0]] != row:
            raise ValueError('已绑定的模板原件版本发生变化，请核对原方案')
    if missing:
        cur.executemany('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,%s,%s,%s)',
                        missing)
    return _binding(rows)


def stage(host, state, run, check):
    """The caller already validated the explicit audio option and selected cast during compilation."""
    rows = state.get('video_shots')
    if type(rows) is not list or len(rows) > value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise ValueError('请核对模板镜头清单')
    targets = [r for r in rows if r.get(direct_gesture.TRANSFER) is True]
    if not targets:
        return ()
    direct_gesture.require(len(targets) == 1)
    shot = targets[0]
    direct_gesture.check_binding(shot)
    direct_gesture.require(direct_video_refs.FIELD not in shot)
    check()
    sources = template_sources.prepare(state, shot['shot_id'])
    direct_gesture.require(tuple((s.kind, s.size, s.sha256) for s in sources) == direct_gesture.ORIGINALS)
    with db.tx() as cur:
        turns.assert_running(cur, host.cid, host.turn, host.lease)
        prepared = template_sources.resolve(cur, host.cid, host.turn, sources)
    assets = _assets(host.cid, prepared)
    for source, row in zip(prepared, assets, strict=True):
        check()
        # ObjectStore's default workspace PUT runs the async, content-verified BOSS
        # transport, including reconciliation of a lost response. No transaction held.
        if host.store.put(source.path, expected=row[4]) != row[4]:
            raise OperationError(Failure('template_member_changed', '模板原件版本已变化', 'storage_write',
                                         '请核对素材库版本，无需重新上传'))
    check()
    shot[direct_video_refs.FIELD] = dict(shot_id=shot['shot_id'], **_binding(assets))
    direct_video_refs.attachments(shot)
    run_state.write(host.root/'runs'/run/'run_state.json', state)
    return prepared


def commit(cur, host, staged):
    current = template_sources.resolve(cur, host.cid, host.turn, staged)
    if current != staged:
        raise ValueError('模板版本已变更，未发布本次绑定')
    publish(cur, host.cid, current)
