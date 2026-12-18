"""Peer text backend over MCP, a fake approval source and a fake Telegram client."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from telethon.tl.types import User
from telethon.utils import get_peer_id

from telegram_setup.agents import PEER_TEXT_ACTION
from telegram_setup.approved_text import ApprovedTextDenied, ApprovedTextStore
from telegram_setup.client import text_payload
from telegram_setup.owner_peer_approval import OwnerPeerApproval, OwnerPeerChoiceApproval, OwnerPeerOutreachApproval
from telegram_setup.peer_text_backend import PeerTextBackend, register_peer_text_tools
from telegram_setup.permissions import exposed_tools

from test_approved_text_gateway import FixtureTelegram, client_for


class PeerTextBackendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.telegram = FixtureTelegram()
        async def sent_without_reply(peer, *, ids):
            result = await FixtureTelegram.get_messages(self.telegram, peer, ids=ids)
            result.reply_to = None
            return result
        self.telegram.get_messages = sent_without_reply
        self.runtime = SimpleNamespace(mcp=FastMCP('synthetic-peer-text'), ToolAnnotations=ToolAnnotations,
            get_client=lambda _: self.telegram, resolve_entity=self.telegram.resolve,
            get_marked_id=get_peer_id, is_chat_allowlist_enabled=lambda: False)
        self.profile = {'actions': [PEER_TEXT_ACTION], 'chat_ids': [self.telegram.chat_id]}
        self.files = {}
        self.source = SimpleNamespace(read=self.read_approval)
        store = ApprovedTextStore(Path(folder) / 'journal', clock=lambda: 1000)
        self.backend = PeerTextBackend(self.runtime, owner_id=123,
            registry=SimpleNamespace(profile=self.get_profile), approval_source=self.source, store=store)
        register_peer_text_tools(self.runtime, self.backend)
        self.payload = {'request_id': 'fixture-approval', 'chat_id': self.telegram.chat_id,
                        'text': 'Здравствуйте! Запишите меня на игру.', 'reply_to': None}

    def get_profile(self, agent):
        self.assertEqual(agent, 'dot')
        return self.profile

    def read_approval(self, request_id):
        if request_id not in self.files:
            raise FileNotFoundError
        return self.files[request_id]

    def approve(self):
        self.files[self.payload['request_id']] = OwnerPeerApproval(agent='dot', **self.payload,
                                                                     issued_at=995, expires_at=1100)

    async def test_exact_approval_only_and_replay_after_file_removed(self):
        async with client_for(self.runtime.mcp) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertEqual(set(tools), {
                'agent_send_peer_text', 'agent_get_approved_text_receipt', 'agent_get_peer_text_approval',
                'agent_send_first_messages',
            })
            self.assertFalse(tools['agent_send_peer_text'].annotations.readOnlyHint)
            self.assertTrue(tools['agent_get_approved_text_receipt'].annotations.readOnlyHint)
            absent = await client.call_tool('agent_send_peer_text', self.payload)
            self.assertEqual(text_payload(absent), {'error': 'owner_approval_required', 'sent': False})
            self.approve()
            for extra in ({'approved': True}, {'account': 'any'}, {'agent_id': 'dot'}, {'reply_to': '17'}):
                result = await client.call_tool('agent_send_peer_text', {**self.payload, **extra})
                self.assertTrue(result.isError)
            for changed, error in [({'chat_id': -900}, 'chat_not_permitted'),
                                   ({'text': 'changed'}, 'approval_payload_mismatch'),
                                   ({'reply_to': 18}, 'peer_text_replies_not_allowed')]:
                result = await client.call_tool('agent_send_peer_text', {**self.payload, **changed})
                self.assertEqual(text_payload(result), {'error': error, 'sent': False})
            self.assertEqual(self.telegram.sends, [])
            self.profile['actions'].clear()
            denied = await client.call_tool('agent_send_peer_text', self.payload)
            self.assertEqual(text_payload(denied), {'error': 'action_not_permitted', 'sent': False})
            self.assertEqual(self.telegram.sends, [])
            self.profile['actions'].append(PEER_TEXT_ACTION)
            sent = text_payload(await client.call_tool('agent_send_peer_text', self.payload))
            self.assertEqual(sent['status'], 'delivered_verified')
            self.assertEqual(sent['message_id'], 52)
            self.files.clear()
            self.assertEqual(text_payload(await client.call_tool('agent_send_peer_text', self.payload)), sent)
            params = {'request_id': self.payload['request_id']}
            self.assertEqual(text_payload(await client.call_tool('agent_get_approved_text_receipt', params)), sent)
            changed = await client.call_tool('agent_send_peer_text', {**self.payload, 'text': 'different'})
            self.assertEqual(text_payload(changed), {'error': 'approval_payload_mismatch', 'sent': False})
            self.assertEqual(len(self.telegram.sends), 1)

    async def test_approval_removed_during_resolution_never_dispatches(self):
        self.approve()
        resolve_entity = self.runtime.resolve_entity

        async def remove_approval(chat_id, client):
            self.files.clear()
            return await resolve_entity(chat_id, client)

        self.runtime.resolve_entity = remove_approval
        result = await self.backend.send(**self.payload)
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.assertEqual(self.telegram.sends, [])
        self.assertEqual(await self.backend.send(**self.payload), result)

    async def test_choice_preview_and_single_send_across_approved_organizers(self):
        alternative = -900
        self.profile['chat_ids'].append(alternative)
        request_id = self.payload['request_id']
        selected = {**self.payload, 'reply_to': None}
        self.files[request_id] = OwnerPeerChoiceApproval(
            agent='dot', request_id=request_id, chat_ids=(alternative, self.telegram.chat_id),
            text=selected['text'], issued_at=995, expires_at=1100)

        dispatch_started = asyncio.Event()
        finish_dispatch = asyncio.Event()
        fake_send = self.telegram.send_message

        async def blocked_send(peer, text, **kwargs):
            dispatch_started.set()
            await finish_dispatch.wait()
            return await fake_send(peer, text, **kwargs)

        self.telegram.send_message = blocked_send
        async with client_for(self.runtime.mcp) as client:
            preview = text_payload(await client.call_tool('agent_get_peer_text_approval', {'request_id': request_id}))
            self.assertEqual(preview['chat_ids'], [alternative, self.telegram.chat_id])
            self.assertEqual(preview['text'], selected['text'])
            self.assertEqual(preview['remaining_sends'], 1)
            self.assertEqual(self.telegram.sends, [])
            with self.assertRaisesRegex(ApprovedTextDenied, 'approval_payload_mismatch'):
                await self.backend.send(**{**selected, 'text': 'Changed draft'})

        first = asyncio.create_task(self.backend.send(**selected))
        try:
            await asyncio.wait_for(dispatch_started.wait(), timeout=2)
            with self.assertRaisesRegex(ApprovedTextDenied, 'approval_payload_mismatch'):
                await self.backend.send(**{**selected, 'chat_id': alternative})
        finally:
            finish_dispatch.set()
            result = await first
        self.assertEqual(result['status'], 'delivered_verified')
        self.assertEqual(await self.backend.send(**selected), result)
        self.assertEqual(self.backend.approval(request_id), result)
        self.assertEqual(len(self.telegram.sends), 1)

    async def test_outreach_requires_owner_and_locks_discovered_private_contacts(self):
        owner_text = self.payload['text']
        request_id = 'fixture-outreach'
        self.profile['chat_ids'].extend([901, 902, 903, 123])

        async def resolve(chat_id, _client):
            return User(id=chat_id, bot=chat_id == 903)

        async def readback(peer, *, ids):
            return SimpleNamespace(id=ids, chat_id=peer.id, sender_id=123, out=True, message=owner_text,
                                   reply_to=None)

        self.runtime.resolve_entity = resolve
        self.telegram.get_messages = readback
        async with client_for(self.runtime.mcp) as client:
            batch = {'request_id': request_id, 'chat_ids': [902, 901]}
            result = await client.call_tool('agent_send_first_messages', batch)
            self.assertEqual(text_payload(result), {'error': 'owner_approval_required', 'sent': False})
            self.files[request_id] = OwnerPeerOutreachApproval(agent='dot', request_id=request_id,
                purpose='Find organizers of a suitable game', text=owner_text, max_recipients=2,
                issued_at=995, expires_at=1100)
            preview = text_payload(await client.call_tool('agent_get_peer_text_approval', {'request_id': request_id}))
            self.assertEqual(preview['mode'], 'outreach')
            self.assertNotIn('chat_ids', preview)
            for selection, error in [([901, 902, 903], 'outreach_recipient_limit'),
                                     ([901, 903], 'outreach_requires_private_human'),
                                     ([901, 123], 'outreach_requires_private_human')]:
                result = await client.call_tool('agent_send_first_messages', {**batch, 'chat_ids': selection})
                self.assertEqual(text_payload(result), {'error': error, 'sent': False})
            self.assertEqual(self.telegram.sends, [])
            receipt = text_payload(await client.call_tool('agent_send_first_messages', batch))
            self.assertEqual([r['status'] for r in receipt['receipts']], ['delivered_verified'] * 2)
            self.assertEqual([(chat_id, text, opts['reply_to']) for chat_id, text, opts in self.telegram.sends],
                             [(901, owner_text, None), (902, owner_text, None)])
            self.files.clear()
            replay = await client.call_tool('agent_send_first_messages', {**batch, 'chat_ids': [901, 902]})
            self.assertEqual(text_payload(replay), receipt)
            conflict = await client.call_tool('agent_send_first_messages', {**batch, 'chat_ids': [901, 903]})
            self.assertEqual(text_payload(conflict), {'error': 'outreach_recipients_conflict', 'sent': False})
            read = await client.call_tool('agent_get_approved_text_receipt', {'request_id': request_id})
            self.assertEqual(text_payload(read), receipt)
            self.assertEqual(len(self.telegram.sends), 2)

    def test_permission_filter_does_not_add_generic_send(self):
        settings = {'schema_version': 1, 'enabled': ['read'], 'transcription_engine': None}
        with patch.dict(os.environ, {'AGENT_TELEGRAM_PEER_TEXT': '0'}):
            self.assertNotIn('agent_send_peer_text', exposed_tools(settings))
        with patch.dict(os.environ, {'AGENT_TELEGRAM_PEER_TEXT': '1'}):
            enabled = exposed_tools(settings)
            self.assertIn('agent_send_peer_text', enabled)
            self.assertIn('agent_get_approved_text_receipt', enabled)
            self.assertIn('agent_get_peer_text_approval', enabled)
            self.assertIn('agent_send_first_messages', enabled)
            self.assertNotIn('send_message', enabled)
            self.assertNotIn('reply_to_message', enabled)
