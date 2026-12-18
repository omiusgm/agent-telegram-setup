"""Deterministic regression tests. No account, credentials, or network."""
import asyncio
import base64
import hashlib
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import AsyncMock
from mcp.types import CallToolRequest
from telegram_setup.file_transport import (BUFFER_BYTES, CHUNK_BYTES, DiskBuffer, StagedFiles,
                                           validate_file_metadata)
from telegram_setup.transfer_limits import (MAX_DOWNLOAD, TRANSFER_TIMEOUT, install_limits,
                                            upload_limit)
from telegram_setup.attachment_gateway import AttachmentGateway
from telegram_setup.saved_files import SavedFileBackend


class Limits(unittest.IsolatedAsyncioTestCase):
    async def test_offline_defaults_and_current_telegram_parts(self):
        client = AsyncMock(side_effect=TimeoutError())
        self.assertEqual(await upload_limit(client, NS(premium=False)), 2_097_152_000)
        self.assertEqual(await upload_limit(client, NS(premium=True)), 4_194_304_000)
        item = NS(key='upload_max_fileparts_premium', value=NS(value=8070.0))
        client = AsyncMock(return_value=NS(config=NS(value=[item])))
        self.assertEqual(await upload_limit(client, NS(premium=True)), 8070 * 524288)

    async def test_only_file_requests_get_long_timeout(self):
        async def handle(req):
            await asyncio.sleep(0)
            return runtime._tool_timeout_seconds()
        handlers = {CallToolRequest: handle}
        runtime = NS(MAX_FILE_BYTES={'send_voice': 99}, _tool_timeout_seconds=lambda _: 240,
                     mcp=NS(_tool_manager=NS(get_tool=lambda _: None),
                            _mcp_server=NS(request_handlers=handlers)))
        limits = runtime.MAX_FILE_BYTES
        install_limits(runtime, 4_194_304_000)
        self.assertIs(runtime.MAX_FILE_BYTES, limits)
        self.assertEqual(limits['send_voice'], 99)
        self.assertEqual(limits['download_media'], MAX_DOWNLOAD)
        self.assertEqual(limits['send_file'], limits['upload_file'])
        calls = (handlers[CallToolRequest](NS(params=NS(name=name)))
                 for name in ('download_media', 'get_me', 'send_file', 'search_messages'))
        self.assertEqual(await asyncio.gather(*calls), [TRANSFER_TIMEOUT, 240, TRANSFER_TIMEOUT, 240])

    def test_size_boundaries(self):
        for size in (558900897, 4194304000, 4294967296):
            validate_file_metadata('test.bin', 'application/octet-stream', size, '0'*64)
        with self.assertRaises(ValueError):
            validate_file_metadata('test.bin', 'application/octet-stream', 4294967297, '0'*64)

    def test_disk_upload_and_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StagedFiles(Path(tmp)/'stage')
            size = BUFFER_BYTES + 7
            sink = DiskBuffer(size, store.folder)
            self.addCleanup(sink.close)
            for _ in range(10):
                sink.write(b'a' * CHUNK_BYTES)
            sink.write(b'1234567')
            with self.assertRaises(ValueError):
                sink.write(b'!')
            meta = store.put('a', sink, 'transfer.mp4', 'video/mp4')
            self.assertNotIn('_stamp',meta)
            sid=meta['staging_id']
            with self.assertRaises(PermissionError):
                store.upload('b', sid)
            with self.assertRaises(ValueError):
                store.load('a', sid)
            _,source=store.upload('a',sid)
            with source:
                self.assertEqual(source.name,'transfer.mp4')
                self.assertEqual(hashlib.file_digest(source,'sha256').hexdigest(),meta['sha256'])
            with (store.entry(sid)/'blob').open('r+b') as stream:
                stream.write(b'!')
            with self.assertRaises(ValueError):
                store.upload('a', sid)

    async def test_saved_send_and_download_streams(self):
        class Client:
            async def get_me(self):
                return NS(id=123, bot=False)

            async def send_file(self, peer, source, **kwargs):
                self.name=source.name
                self.digest=hashlib.file_digest(source,'sha256').hexdigest()
                return NS(id=77)

            async def get_messages(self,peer,ids):
                return NS(chat_id=123, id=77, document=True, file=NS(size=size,name=self.name,
                          mime_type='application/octet-stream'))

            async def download_media(self, message, file, progress_callback):
                for _ in range(11):
                    file.write(b'b' * CHUNK_BYTES)
                    progress_callback(file.tell(), size)

        from telegram_setup.saved_text import SendReceipts
        with tempfile.TemporaryDirectory() as tmp:
            store = StagedFiles(Path(tmp)/'stage')
            size = CHUNK_BYTES * 11
            sink = DiskBuffer(size, store.folder)
            self.addCleanup(sink.close)
            for _ in range(11):
                sink.write(b'b' * CHUNK_BYTES)
            meta = store.put('a',sink,'big.bin','application/octet-stream')
            backend=SavedFileBackend(Client(), None, store, SendReceipts(Path(tmp)/'receipts'),self_peer='me')
            backend.policy=lambda *args: None
            receipt=await backend.send('a',meta['staging_id'],'fixture-request-1','big.bin',
                                       'application/octet-stream',size,meta['sha256'])
            self.assertEqual(receipt['status'],'delivered_verified')
            self.assertEqual(backend.client.digest,meta['sha256'])
            gateway=AttachmentGateway(NS(policy=lambda *args:None),store)
            sid=receipt['download_staging_id']
            with self.assertRaises(PermissionError):
                store.metadata('a',sid,kind='upload')
            part=gateway.chunk('a',sid,size-16,CHUNK_BYTES,allow_saved=True,allow_attachments=False)
            self.assertTrue(part['complete'])
            self.assertEqual(base64.b64decode(part['data_base64']),b'b'*16)
