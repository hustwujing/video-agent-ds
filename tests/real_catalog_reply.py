"""Confirm only the requested library character through the public revisioned card."""
from shared import db


def catalog_reply(client, *, reply=None):
    path = f'/api/conversations/{client.cid}/interactions'
    page = client.call('GET', path + '?limit=12')[1]
    cards = [item for item in page['items'] if item['status']=='pending'
             and item.get('gate_type')=='catalog_assets' and item.get('media_modality')=='image'
             and item.get('selection_mode')=='multi']
    if len(cards) != 1:
        raise AssertionError('Expected one current multi-select character card')
    card = cards[0]
    matches = [opt for opt in card['options'] if opt.get('ref_token') in
               ('char:char_genshin_hutao', 'char:char_genshin_hutao#default')]
    if len(matches) != 1 or not any(m.get('kind')=='image' and m.get('url') for m in matches[0].get('media', [])):
        raise AssertionError('Missing or ambiguous original character and preview')
    selected = [matches[0]['id']]
    if reply:
        _, receipt = reply(card, 'select', selected_ids=selected)
    else:
        request = dict(request_id=db.ident(), revision=card['revision'], action='select', selected_ids=selected)
        _, receipt = client.call('POST', path + '/' + card['id'] + '/responses', request, expected=(202,))
    if (receipt.get('id') != card['id'] or receipt.get('status') != 'answered'
            or receipt.get('response',{}).get('selected_ids') != selected):
        raise AssertionError('Character selection did not match the original card')
    client.last_turn_id = receipt['turn_id']
    client.ensure_journal().identity(last_turn_id=client.last_turn_id)
    client.wait_idle()
    return receipt
