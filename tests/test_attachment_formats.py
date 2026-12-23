"""Attachment type metadata is stable across hosts and upload paths."""
import unittest
from unittest.mock import patch

from api import transfer


class AttachmentFormats(unittest.TestCase):
    def test_known_formats_ignore_host_database_and_case(self):
        types = {
            "image/jpeg": "jpg jpeg jfif jpe", "image/png": "png", "image/webp": "webp",
            "image/gif": "gif", "image/bmp": "bmp", "image/tiff": "tiff tif",
            "image/avif": "avif", "image/heic": "heic", "image/heif": "heif",
            "video/mp4": "mp4 m4v", "video/quicktime": "mov", "video/x-matroska": "mkv",
            "video/mp2t": "ts mts m2ts", "video/mpeg": "mpg mpeg", "video/webm": "webm",
            "video/3gpp": "3gp 3gpp", "video/x-flv": "flv", "video/x-msvideo": "avi",
            "video/x-ms-wmv": "wmv", "audio/wav": "wav", "audio/mpeg": "mp3",
            "audio/aac": "aac", "audio/mp4": "m4a", "audio/flac": "flac",
            "audio/ogg": "ogg oga opus", "audio/amr": "amr", "audio/x-ms-wma": "wma",
            "audio/aiff": "aif aiff", "audio/webm": "weba",
        }
        with patch.object(transfer.mimetypes, 'guess_type', side_effect=AssertionError):
            for mime, extensions in types.items():
                for ext in extensions.split():
                    with self.subTest(ext=ext):
                        name = transfer.upload_name('素材' * 100 + '.' + ext.upper())
                        self.assertEqual(len(name), 140)
                        self.assertTrue(name.endswith('.' + ext.upper()))
                        self.assertEqual(transfer.upload_media_type('a'*32 + '-' + name), mime)

    def test_other_attachments_and_unsafe_names(self):
        self.assertEqual(transfer.upload_name('...'), 'upload')
        self.assertEqual(transfer.upload_name('a/b\\c\n.jpg'), 'a_b_c_.jpg')
        self.assertEqual(transfer.upload_media_type('a.png.txt'), 'text/plain')
        self.assertEqual(transfer.upload_media_type('no-extension'), 'application/octet-stream')

    def test_boss_prepare_and_ticket_use_same_type_and_size(self):
        with patch.object(transfer.db, 'tx') as tx, patch.object(transfer, 'conversation'), \
             patch.object(transfer.boss, 'begin', return_value={'opaque':True}) as begin, \
             patch.object(transfer.boss, 'presign_all', return_value=[]):
            result = transfer._prepare('a'*32, 'b'*32, transfer.Prepare(name='片段.3GP', size=71))
        self.assertEqual(begin.call_args.args[1:], (71, 'video/3gpp'))
        args = tx.return_value.__enter__.return_value.execute.call_args.args[1]
        self.assertEqual(args[:4], (result['id'], 'a'*32, result['id']+'-片段.3GP', 'video/3gpp'))
