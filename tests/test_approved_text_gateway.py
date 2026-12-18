"""Test the actual MCP contract with a synthetic writer and no Telegram I/O."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import anyio
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from telethon.tl.types import Channel, ChatPhotoEmpty
from telethon.utils import get_peer_id

from telegram_setup.approved_text import ApprovedTextDenied, ApprovedTextService, ApprovedTextStore
from telegram_setup.approved_text_transport import ApprovedTelegramTransport
from telegram_setup.agents import PEER_TEXT_ACTION
from telegram_setup.client import text_payload
from telegram_setup.gateway import create_gateway


class FixtureTelegram:
    def __init__(self):
        self.peer = Channel(id=42, title='Fixture', photo=ChatPhotoEmpty(),
                            date=datetime.now(timezone.utc), megagroup=True)
        self.chat_id = get_peer_id(self.peer)
        self.sends = []
        self.reply_chat_id = self.chat_id

    async def get_me(self):
        return SimpleNamespace(id=123, bot=False)

    async def resolve(self, _chat_id, _client):
        return self.peer

    async def get_messages(self, _peer, *, ids):
        if ids == 17:
            return SimpleNamespace(id=17, chat_id=self.reply_chat_id)
        return SimpleNamespace(id=52, chat_id=self.chat_id, sender_id=123, out=True,
                               message='Здравствуйте! Запишите меня на игру.',
                               reply_to=SimpleNamespace(reply_to_msg_id=17))

    async def send_message(self, peer, text, **kwargs):
        self.sends.append((get_peer_id(peer), text, kwargs))
        return SimpleNamespace(id=52)

    def transport(self):
        runtime = SimpleNamespace(get_client=lambda _: self, resolve_entity=self.resolve,
                                  get_marked_id=get_peer_id, is_chat_allowlist_enabled=lambda: False)
        return ApprovedTelegramTransport(runtime, owner_id=123,
                                         authorize_chat=lambda chat_id: chat_id == self.chat_id)


@asynccontextmanager
async def upstream():
    yield object()


@asynccontextmanager
async def client_for(gateway):
    server = gateway._mcp_server
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as group:
            group.start_soon(server.run, *server_streams, server.create_initialization_options())
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                yield client
            group.cancel_scope.cancel()


class ApprovedTextGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_writer_calls_only_approval_bound_backend(self):
        backend_calls = []

        class Backend:
            available_tools = {'agent_send_peer_text', 'agent_get_approved_text_receipt', 'agent_get_peer_text_approval',
                               'agent_send_first_messages'}

            async def call(self, name, arguments):
                backend_calls.append((name, arguments))
                return {'error': 'owner_approval_required', 'sent': False}

        @asynccontextmanager
        async def factory():
            yield Backend()

        registry = SimpleNamespace(profile=lambda agent: {
            'agent': agent, 'actions': [PEER_TEXT_ACTION], 'all_chats': True,
        })
        gateway = create_gateway(registry, 'dot', factory, enable_peer_text=True)
        params = {'chat_id': 900, 'text': 'Synthetic draft', 'request_id': 'fixture-12345'}
        async with client_for(gateway) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            self.assertIn('send_peer_text', names)
            self.assertIn('send_first_messages', names)
            self.assertNotIn('send_message', names)
            self.assertIn('get_peer_text_approval', names)
            await client.call_tool('get_peer_text_approval', {'request_id': params['request_id']})
            result = await client.call_tool('send_peer_text', params)
            self.assertEqual(text_payload(result), {'error': 'owner_approval_required', 'sent': False})
            reply = await client.call_tool('send_peer_text', {**params, 'reply_to': 17})
            self.assertEqual(text_payload(reply), {'error': 'peer_text_replies_not_allowed', 'sent': False})
            batch = {'request_id': params['request_id'], 'chat_ids': [900, 901]}
            result = await client.call_tool('send_first_messages', batch)
            self.assertEqual(text_payload(result), {'error': 'owner_approval_required', 'sent': False})
            self.assertTrue((await client.call_tool('send_first_messages', {**batch, 'text': 'forged'})).isError)
            invalid = await client.call_tool('send_first_messages', {**batch, 'chat_ids': [900, 900]})
            self.assertEqual(text_payload(invalid), {'error': 'invalid_outreach_recipients', 'sent': False})
        self.assertEqual(backend_calls, [
            ('agent_get_peer_text_approval', {'request_id': params['request_id']}),
            ('agent_send_peer_text', {**params, 'reply_to': None}),
            ('agent_send_first_messages', batch),
        ])

    async def test_default_off_and_fixed_agent_required(self):
        gateway = create_gateway(None, 'dot', upstream)
        async with client_for(gateway) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
        self.assertNotIn('send_peer_text', names)
        self.assertNotIn('send_first_messages', names)
        self.assertNotIn('get_approved_text_receipt', names)
        for wrong_agent in ('ezh', None):
            with self.assertRaisesRegex(ValueError, 'requires_fixed_dot'):
                create_gateway(None, wrong_agent, upstream, approved_text_service=object())
        registry = SimpleNamespace(profile=lambda agent: {'agent': agent, 'actions': ['history']})
        ungranted = create_gateway(registry, 'dot', upstream, approved_text_service=object())
        async with client_for(ungranted) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
        self.assertNotIn('send_peer_text', names)
        self.assertNotIn('get_approved_text_receipt', names)

    async def test_confirmation_cannot_be_forged_or_payload_changed(self):
        fixture = FixtureTelegram()
        actions = [PEER_TEXT_ACTION]
        registry = SimpleNamespace(profile=lambda agent: {'agent': agent, 'actions': actions, 'all_chats': True})
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'AGENT_TELEGRAM_HOME': folder}):
            store = ApprovedTextStore(Path(folder) / 'approvals')
            service = ApprovedTextService(store, fixture.transport())
            gateway = create_gateway(registry, 'dot', upstream, approved_text_service=service)
            async with client_for(gateway) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                self.assertFalse(tools['send_peer_text'].annotations.readOnlyHint)
                self.assertTrue(tools['send_peer_text'].annotations.destructiveHint)
                self.assertEqual(set(tools['send_peer_text'].inputSchema['required']),
                                 {'chat_id', 'text', 'request_id'})
                self.assertTrue(tools['get_approved_text_receipt'].annotations.readOnlyHint)
                self.assertNotIn('send_message', tools)
                text = 'Здравствуйте! Запишите меня на игру.'
                params = {'request_id': 'approval-1', 'chat_id': fixture.chat_id, 'text': text, 'reply_to': 17}
                self.assertTrue((await client.call_tool('send_peer_text', params)).isError)
                store.issue(request_id='approval-1', chat_id=fixture.chat_id, text=text, reply_to=17)
                for forged in ({'chat_id': 900}, {'text': 'changed'}, {'reply_to': 18}, {'approved': True}):
                    result = await client.call_tool('send_peer_text', {**params, **forged})
                    self.assertTrue(result.isError)
                self.assertEqual(fixture.sends, [])
                actions.clear()
                self.assertTrue((await client.call_tool('send_peer_text', params)).isError)
                self.assertEqual(fixture.sends, [])
                actions.append(PEER_TEXT_ACTION)
                sent = await client.call_tool('send_peer_text', params)
                self.assertFalse(sent.isError)
                self.assertEqual(text_payload(sent)['status'], 'delivered_verified')
                self.assertEqual(text_payload(sent)['message_id'], 52)
                receipt = await client.call_tool('get_approved_text_receipt', {'request_id': 'approval-1'})
                self.assertEqual(text_payload(receipt), text_payload(sent))
                repeated = await client.call_tool('send_peer_text', params)
                self.assertEqual(text_payload(repeated), text_payload(sent))
                self.assertTrue((await client.call_tool('send_peer_text', {**params, 'text': 'changed'})).isError)
                self.assertEqual(fixture.sends, [(fixture.chat_id, text, {
                    'parse_mode': None, 'link_preview': False, 'reply_to': 17, 'send_as': 'me',
                })])

    async def test_reply_to_different_chat_cannot_dispatch(self):
        fixture = FixtureTelegram()
        fixture.reply_chat_id = -900
        with self.assertRaisesRegex(ApprovedTextDenied, 'reply_target_not_in_approved_chat'):
            await fixture.transport().send_text(chat_id=fixture.chat_id, text='Fixture', reply_to=17)
        self.assertEqual(fixture.sends, [])
