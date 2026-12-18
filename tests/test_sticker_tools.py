"""Exercise MCP framing and sticker wrappers without Telegram or account files."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_test_root = Path(__file__).resolve().parent
sys.path.insert(0, str(_test_root.parent))
if (_test_root.parent / 'buttons').is_dir():
    sys.path.insert(0, str(_test_root.parent / 'buttons'))

from mcp.server.fastmcp import FastMCP
from telegram_setup.sticker_tools import register_sticker_tools


class FakeControls:
    def __init__(self): self.calls = []
    async def resolve_target(self, chat_id): return {'chat_id': '111', 'peer_type': 'user', 'is_self': chat_id == 'me'}
    async def read_pack(self, pack):
        return {'short_name': pack, 'title': 'mcp_token=synthetic-secret',
                'documents': [{'document_id': '123', 'format': 'video'}]}
    async def preview(self, pack, document_id):
        return {'status': 'ready', 'document_id': document_id, 'mime_type': 'image/png',
                'data': b'\x89PNG\r\n\x1a\nsynthetic', 'sha256': 'synthetic'}
    async def prepare(self, operation_id, pack, document_id, chat_id):
        self.calls.append(('prepare', operation_id, pack, document_id, chat_id))
        return {'operation_id': operation_id, 'fingerprint': 'synthetic-fingerprint', 'status': 'prepared'}
    async def send(self, operation_id, fingerprint):
        self.calls.append(('send', operation_id, fingerprint))
        return {'operation_id': operation_id, 'status': 'verified', 'message_id': 42}
    async def receipt(self, operation_id): return {'operation_id': operation_id, 'status': 'verified'}
    async def reconcile(self, operation_id): return {'operation_id': operation_id, 'status': 'verified', 'readback': True}
    async def cancel_prepared(self, operation_id): return {'operation_id': operation_id, 'status': 'cancelled'}


class StickerToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.mcp = FastMCP('sticker-fixture'); self.controls = FakeControls()
        register_sticker_tools(SimpleNamespace(mcp=self.mcp), Path(self.tmp.name), controls=self.controls)

    async def test_catalog_marks_send_and_exposes_readable_preview(self):
        tools = {x.name: x for x in await self.mcp.list_tools()}
        self.assertEqual(set(tools), {'list_sticker_pack', 'resolve_sticker_target', 'preview_pack_sticker', 'prepare_bot_sticker',
                                      'send_pack_sticker', 'send_bot_sticker', 'get_bot_sticker_receipt',
                                      'cancel_sticker_preparation'})
        self.assertFalse(tools['send_bot_sticker'].annotations.readOnlyHint)
        self.assertFalse(tools['send_pack_sticker'].annotations.readOnlyHint)
        self.assertTrue(tools['preview_pack_sticker'].annotations.readOnlyHint)

    async def test_untrusted_pack_metadata_redacts_known_credential_shapes(self):
        result = await self.mcp.call_tool('list_sticker_pack', {'pack': 'synthetic_pack'})
        blocks = result[0] if isinstance(result, tuple) else result
        value = json.loads(blocks[0].text)
        self.assertNotIn('synthetic-secret', value['title'])
        self.assertIn('[REDACTED]', value['title'])

    async def test_send_pins_the_same_operation_and_selection_without_human_roundtrip(self):
        result = await self.mcp.call_tool('send_pack_sticker', {
            'pack': 'synthetic_pack', 'document_id': '123', 'chat_id': '@ExampleBot',
            'operation_id': 'fixture-operation-001'})
        blocks = result[0] if isinstance(result, tuple) else result
        self.assertEqual(json.loads(blocks[0].text)['status'], 'verified')
        self.assertEqual(self.controls.calls, [('prepare', 'fixture-operation-001', 'synthetic_pack', '123', '@ExampleBot'),
                                               ('send', 'fixture-operation-001', 'synthetic-fingerprint')])

    async def test_resolve_target_does_not_prepare_or_send(self):
        result = await self.mcp.call_tool('resolve_sticker_target', {'chat_id': 'me'})
        blocks = result[0] if isinstance(result, tuple) else result
        self.assertTrue(json.loads(blocks[0].text)['is_self'])
        self.assertEqual(self.controls.calls, [])

    async def test_cancel_preparation_does_not_send(self):
        result = await self.mcp.call_tool('cancel_sticker_preparation', {'operation_id': 'fixture-operation-004'})
        blocks = result[0] if isinstance(result, tuple) else result
        self.assertEqual(json.loads(blocks[0].text)['status'], 'cancelled')
        self.assertEqual(self.controls.calls, [])

    async def test_preview_returns_native_image_and_metadata(self):
        result = await self.mcp.call_tool('preview_pack_sticker', {'pack': 'synthetic_pack', 'document_id': '123'})
        blocks = result[0] if isinstance(result, tuple) else result
        self.assertEqual([b.type for b in blocks], ['text', 'image'])
        self.assertEqual(json.loads(blocks[0].text)['status'], 'ready')
        self.assertEqual(blocks[1].mimeType, 'image/png')

    async def test_actionable_known_error_and_no_raw_unknown_error(self):
        async def missing(*_args): raise ValueError('Document not in the exact requested pack')
        self.controls.prepare = missing
        result = await self.mcp.call_tool('send_pack_sticker', {'pack': 'p', 'document_id': '1',
            'chat_id': 'me', 'operation_id': 'fixture-operation-002'})
        blocks = result[0] if isinstance(result, tuple) else result
        self.assertEqual(json.loads(blocks[0].text)['reason'], 'sticker_not_in_pack')

        async def private_failure(*_args): raise ValueError('synthetic-private-detail')
        self.controls.prepare = private_failure
        result = await self.mcp.call_tool('send_pack_sticker', {'pack': 'p', 'document_id': '1',
            'chat_id': 'me', 'operation_id': 'fixture-operation-003'})
        blocks = result[0] if isinstance(result, tuple) else result
        self.assertNotIn('synthetic-private-detail', blocks[0].text)


if __name__ == '__main__': unittest.main()
