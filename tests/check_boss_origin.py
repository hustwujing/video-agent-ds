"""The documented public origin must work when only internal BOSS settings exist."""
import os
from unittest.mock import patch

from shared.objects import ObjectStore, boss_public_origin


with patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET':'fixture'}, clear=True):
    assert boss_public_origin() == 'https://boss-shjd.biliapi.net'
    with patch.dict(os.environ, {'XIAOBAI_BOS_PUBLIC_ENDPOINT':'https://files.example.com/'}):
        assert boss_public_origin() == 'https://files.example.com'
    for invalid in ('', 'http://files.example.com', 'https://files.example.com/path',
                    'https://user@files.example.com', 'https://files.example.com?q=1'):
        with patch.dict(os.environ, {'XIAOBAI_BOS_PUBLIC_ENDPOINT':invalid}):
            try:
                boss_public_origin()
            except ValueError:
                pass
            else:
                raise AssertionError('Invalid public endpoint accepted')

# Local object storage must remain usable without any BOSS configuration.
with patch.dict(os.environ, {}, clear=True):
    assert ObjectStore.attachments().bucket is None

print('PASS: default HTTPS public origin, explicit override, invalid origin rejection and local storage')
