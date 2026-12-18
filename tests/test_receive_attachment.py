import base64
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from scripts.receive_attachment import receive_attachment


class ReceiverTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_bytes_no_sender_filename_or_replacement(self):
        payload = b'fixture' * 800000
        meta = dict(staging_id='a'*32, size=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
                    file_name='../AGENTS.md', mime_type='video/mp4')
        class Session:
            broken = False
            async def call_tool(self, name, args):
                assert name == 'read_attachment_chunk'
                pos = args['offset']
                part = payload[pos:pos+args['limit']]
                if self.broken:
                    part = b'x'*len(part)
                data = dict(meta, offset=pos, next_offset=pos+len(part), encoding='base64',
                            complete=pos+len(part)==len(payload), data_base64=base64.b64encode(part).decode())
                return SimpleNamespace(isError=False, structuredContent=data)
        session = Session()
        with tempfile.TemporaryDirectory() as folder:
            session.broken = True
            with self.assertRaisesRegex(ValueError, 'verification_failed'):
                await receive_attachment(session, meta, folder)
            self.assertEqual(list(Path(folder).iterdir()), [])
            session.broken = False
            dest = await receive_attachment(session, meta, folder)
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(dest.name, 'telegram-'+meta['sha256']+'.mp4')
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                await receive_attachment(session, meta, folder)
