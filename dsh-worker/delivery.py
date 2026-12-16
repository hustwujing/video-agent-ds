"""Render authenticated deliveries from already-persisted completion assets."""
import re


MAX_LINKS = 20
ID = re.compile(r'[0-9a-f]{32}')


def delivery_assets(payload, cid):
    if not ID.fullmatch(str(cid or '')) or not isinstance(payload, dict):
        return []
    assets = payload.get('assets') or []
    result = payload.get('result') or {}
    if not isinstance(assets, list) or not isinstance(result, dict):
        return []
    if payload.get('kind') == 'run_generation':
        outputs = {str(row.get('local_path') or '').rsplit('/', 1)[-1][:120]
                   for group in ('video_results', 'design_results')
                   for row in (result.get(group) or [])[:100]
                   if isinstance(row, dict) and row.get('local_path')}
        generated = [asset for asset in assets[:300] if isinstance(asset, dict) and
                     re.sub(r'^(?:[0-9a-f]{32}-|[0-9a-f]{8}-\d+-)', '', str(asset.get('name') or '')) in outputs]
        # Never offer reference preprocessing files as the generated result.
        assets = generated
    selected = []
    seen = set()
    for asset in assets[:300]:
        if not isinstance(asset, dict):
            continue
        aid = asset.get('id')
        if not isinstance(aid, str) or not ID.fullmatch(aid) or aid in seen:
            continue
        seen.add(aid)
        selected.append({'id': aid, 'name': str(asset.get('name') or '文件')[:160],
                         'media_type': str(asset.get('media_type') or 'application/octet-stream')[:120],
                         'url': f'./api/conversations/{cid}/assets/{aid}'})
        if len(selected) == MAX_LINKS:
            break
    return selected


def download_links(payload, cid):
    links = []
    for asset in delivery_assets(payload, cid):
        kind = asset['media_type'].split('/')[0]
        label = {'video': '视频', 'image': '图片', 'audio': '音频'}.get(kind, '文件')
        links.append((f'下载{label} {len(links)+1}', asset['url'] + '?download=true'))
    return links


def protect_asset_links(text, cid):
    """Keep same-conversation API links clickable despite internal file labels.

    This only formats a URL; the original authenticated endpoint still verifies
    ownership. It does not create assets or claim that a model-written ID exists.
    """
    if not ID.fullmatch(str(cid or '')):
        return text, {}
    path = r'\./api/conversations/' + re.escape(cid) + r'/assets/[0-9a-f]{32}(?:\?download=true)?'
    pattern = re.compile(r'```(?:text)?\s*(' + path + r')\s*```|\[[^\]\n]{1,160}\]\((' + path +
                         r')\)|`(' + path + r')`|(' + path + r')(?![A-Za-z0-9_/?&=.-])')
    saved = {}
    prefix = '\x00DELIVERY'
    while prefix in text:
        prefix += 'X'
    def replace(match):
        url = next(value for value in match.groups() if value)
        key = prefix + str(len(saved)) + '\x00'
        saved[key] = '[下载文件](' + url.split('?', 1)[0] + '?download=true)'
        return key
    return pattern.sub(replace, text, count=MAX_LINKS), saved
