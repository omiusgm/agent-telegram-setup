"""Offline fakes only. No Telethon/runtime imports, login or network calls."""
import asyncio
import hashlib
import json
import os
from unittest.mock import AsyncMock, patch
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from telegram_setup.bot_buttons import ButtonControls, ReceiptJournal, RuntimeBackend, _NoRetryView, describe_button, snapshot, safe_text


class TL:
    def to_dict(self):
        return {'_': type(self).__name__, **vars(self)}


def tl(name, **fields):
    value = type(name, (TL,), {})()
    value.__dict__.update(fields)
    return value


def button(kind='InlineButtonTypeCallback', text='Next', **fields):
    if kind == 'InlineButtonTypeCallback' and 'data' not in fields:
        fields['data'] = b'next'
    return tl('KeyboardInlineButton' if kind.startswith('Inline') else 'KeyboardButton',
              text=text, type=tl(kind, **fields))


def message(kind='InlineButtonTypeCallback', markup='ReplyInlineMarkup', **fields):
    return NS(id=7, chat_id=99, sender_id=123, via_bot_id=None, edit_date=None,
              message='Choose', out=False, reply_to=None,
              reply_markup=tl(markup, selective=False,
                              rows=[tl('KeyboardButtonRow', buttons=[button(kind, **fields)])]))


class FakeBackend:
    scope = 'test-account'
    def __init__(self, msg):
        self.msg = msg
        self.calls = []
        self.failure = None
        self.bad_readback = False
        self.permission = True
        self.stale = False
        self.block = None

    async def read(self, chat_id, message_id):
        if message_id == 8:
            if self.bad_readback:
                raise OSError('private error text must not escape')
            return NS(id=8, chat_id=chat_id, out=True, message=self.sent, via_bot_id=getattr(self, 'sent_via_bot', None))
        return self.msg

    async def authorize(self, chat_id, action):
        if not self.permission:
            raise PermissionError('denied')

    async def ensure_write_transport(self):
        pass

    async def callback_once(self, chat_id, message_id, data):
        self.calls.append(('callback', chat_id, message_id, data))
        if self.block:
            await self.block.wait()
        if self.failure:
            raise self.failure
        return NS(message='accepted', url='https://do-not-open.invalid', alert=False)

    async def verify_active_keyboard(self, chat_id, message):
        if self.stale:
            raise ValueError('keyboard hidden')

    async def reply_once(self, chat_id, text, operation_id):
        self.calls.append(('reply_text', chat_id, text, operation_id))
        self.sent = text
        return 8

    async def verify_bot(self, bot_id):
        if bot_id != 123:
            raise ValueError('not bot')

    async def query_inline(self, bot_id, target_chat_id, query, offset):
        self.calls.append(('inline_query', bot_id, target_chat_id, query, offset))
        return {'query_id': '42', 'results': [{'id': 'a', 'title': 'Untrusted result',
                'expected_text_sha256': hashlib.sha256(b'Result text').hexdigest()}]}

    async def send_inline_once(self, target_chat_id, reference, operation_id):
        self.calls.append(('inline_send', target_chat_id, reference['query_id'], reference['result_id']))
        if self.failure:
            raise self.failure
        self.sent = 'Result text'
        self.sent_via_bot = 123
        return 8


class ControlsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.path = Path(self.temp.name) / 'receipts.sqlite'
        self.journal = ReceiptJournal(self.path)
        self.backend = FakeBackend(message())
        self.controls = ButtonControls(self.backend, self.journal)

    async def asyncTearDown(self):
        self.journal.close()
        self.temp.cleanup()

    async def args(self, action='callback', operation_id='op-000001'):
        view = await self.controls.inspect(99, 7)
        return dict(chat_id=99, message_id=7, row=0, column=0,
                    expected_identity=view['buttons'][0]['identity'], action=action, operation_id=operation_id)

    async def test_callback_answer_and_source_readback(self):
        result = await self.controls.act(**await self.args())
        self.assertEqual(result['status'], 'callback_answered')
        self.assertTrue(result['source_readback'])
        self.assertFalse(result['business_outcome_verified'])
        self.assertFalse(result['callback_answer']['url_opened'])
        self.assertEqual(len(self.backend.calls), 1)

    async def test_same_operation_replays_even_after_button_removed(self):
        args = await self.args()
        await self.controls.act(**args)
        self.backend.msg.reply_markup = None
        replay = await self.controls.act(**args)
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['status'], 'callback_answered')
        self.assertEqual(len(self.backend.calls), 1)

    async def test_new_operation_allowed_after_acknowledged_callback(self):
        args = await self.args()
        await self.controls.act(**args)
        args['operation_id'] = 'op-000002'
        self.assertEqual((await self.controls.act(**args))['status'], 'callback_answered')
        self.assertEqual(len(self.backend.calls), 2)

    async def test_same_operation_different_payload_conflicts(self):
        args = await self.args()
        await self.controls.act(**args)
        args['column'] = 1
        self.assertEqual((await self.controls.act(**args))['reason'], 'operation_id_payload_conflict')
        self.assertEqual(len(self.backend.calls), 1)

    async def test_uncertainty_survives_reopen_and_blocks_new_id(self):
        self.backend.failure = TimeoutError('raw secret error')
        args = await self.args()
        self.assertEqual((await self.controls.act(**args))['status'], 'uncertain_do_not_retry')
        self.journal.close()
        self.journal = ReceiptJournal(self.path)
        self.controls = ButtonControls(self.backend, self.journal)
        args['operation_id'] = 'op-000002'
        replay = await self.controls.act(**args)
        self.assertEqual(replay['status'], 'uncertain_do_not_retry')
        self.assertEqual(replay['operation_id'], 'op-000001')
        self.assertEqual(len(self.backend.calls), 1)
        self.assertNotIn('secret', json.dumps(replay))

    async def test_changed_callback_bytes_block_before_dispatch(self):
        args = await self.args()
        self.backend.msg.reply_markup.rows[0].buttons[0].type.data = b'delete'
        self.assertEqual((await self.controls.act(**args))['reason'], 'button_missing_or_changed')
        self.assertEqual(self.backend.calls, [])

    async def test_changed_message_text_blocks_before_dispatch(self):
        args = await self.args()
        self.backend.msg.message = 'Dangerous different context'
        self.assertEqual((await self.controls.act(**args))['status'], 'rejected')
        self.assertEqual(self.backend.calls, [])

    async def test_negative_coordinates_and_wrong_message_peer(self):
        args = await self.args()
        args['row'] = -1
        self.assertEqual((await self.controls.act(**args))['status'], 'rejected')
        self.backend.msg.chat_id = 100
        self.assertEqual((await self.controls.inspect(99, 7))['status'], 'read_error')
        self.assertEqual(self.backend.calls, [])

    async def test_permission_denied(self):
        args = await self.args()
        self.backend.permission = False
        self.assertEqual((await self.controls.act(**args))['status'], 'rejected')
        self.assertEqual(self.backend.calls, [])

    async def test_reply_text_literal_and_server_readback(self):
        self.backend.msg = message('ButtonTypeDefault', 'ReplyKeyboardMarkup', text='<b>literal</b>')
        result = await self.controls.act(**await self.args('reply_text'))
        self.assertEqual(result['status'], 'reply_sent_verified')
        self.assertEqual(self.backend.calls[0][2], '<b>literal</b>')

    async def test_reply_failed_readback_retains_id(self):
        self.backend.msg = message('ButtonTypeDefault', 'ReplyKeyboardMarkup')
        self.backend.bad_readback = True
        result = await self.controls.act(**await self.args('reply_text'))
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.assertEqual(result['sent_message_id'], 8)

    async def test_replaced_keyboard_blocks_reply(self):
        self.backend.msg = message('ButtonTypeDefault', 'ReplyKeyboardMarkup')
        self.backend.stale = True
        self.assertEqual((await self.controls.act(**await self.args('reply_text')))['status'], 'rejected')
        self.assertEqual(self.backend.calls, [])

    async def test_every_nonpermitted_type_fails_closed(self):
        for kind in ('InlineButtonTypeUrl', 'InlineButtonTypeUrlAuth', 'InlineButtonTypeWebView',
                     'InlineButtonTypeBuy', 'InlineButtonTypeGame', 'ButtonTypeRequestPhone',
                     'ButtonTypeRequestGeoLocation', 'ButtonTypeRequestPoll', 'ButtonTypeRequestPeer',
                     'InlineButtonTypeCopy', 'InlineButtonTypeDisabled', 'FutureUnknownType'):
            self.backend.msg = message(kind)
            result = await self.controls.act(**await self.args())
            self.assertEqual(result['status'], 'rejected', kind)
        self.assertEqual(self.backend.calls, [])

    async def test_password_callback_blocked(self):
        self.backend.msg = message(requires_password=True)
        self.assertEqual((await self.controls.act(**await self.args()))['status'], 'rejected')
        self.assertEqual(self.backend.calls, [])

    async def inline_args(self):
        self.backend.msg = message('InlineButtonTypeSwitchInline', query='prefill', same_peer=True, peer_types=[])
        args = await self.args()
        for key in ('action', 'operation_id'):
            args.pop(key)
        return {**args, 'bot_id': 123, 'target_chat_id': 99, 'query': 'explicit owner query'}

    async def test_inline_query_only_never_sends(self):
        result = await self.controls.query_inline(**await self.inline_args())
        self.assertEqual(result['status'], 'inline_results')
        self.assertFalse(result['sent'])
        self.assertEqual(self.backend.calls, [('inline_query', 123, 99, 'explicit owner query', '')])

    async def test_inline_default_query_uses_source_raw_and_redacts_output(self):
        args = await self.inline_args()
        raw_query = 'lookup?mcp_token=private123&kind=public'
        self.backend.msg.reply_markup.rows[0].buttons[0].type.query = raw_query
        view = await self.controls.inspect(99, 7)
        self.assertNotIn('private123', json.dumps(view))
        args['expected_identity'] = view['buttons'][0]['identity']
        args.pop('query')
        result = await self.controls.query_inline(**args)
        self.assertEqual(result['status'], 'inline_results')
        self.assertEqual(self.backend.calls[0][3], raw_query)
        self.assertNotIn('private123', json.dumps(result))
        self.assertIn('kind=public', result['query'])

    async def test_inline_none_query_preserves_empty_source_query(self):
        args = await self.inline_args()
        self.backend.msg.reply_markup.rows[0].buttons[0].type.query = ''
        args['expected_identity'] = (await self.controls.inspect(99, 7))['buttons'][0]['identity']
        args['query'] = None
        result = await self.controls.query_inline(**args)
        self.assertEqual(result['status'], 'inline_results')
        self.assertEqual(self.backend.calls[0][3], '')

    async def test_switch_same_peer_and_bot_guard(self):
        args = await self.inline_args()
        args['target_chat_id'] = 100
        self.assertEqual((await self.controls.query_inline(**args))['reason'], 'switch_requires_same_peer')
        args['target_chat_id'], args['bot_id'] = 99, 124
        self.assertEqual((await self.controls.query_inline(**args))['reason'], 'bot_identity_mismatch')
        self.assertEqual(self.backend.calls, [])

    async def test_switch_peer_restrictions_fail_closed(self):
        args = await self.inline_args()
        self.backend.msg.reply_markup.rows[0].buttons[0].type.peer_types = [tl('InlineQueryPeerTypePM')]
        args['expected_identity'] = (await self.controls.inspect(99, 7))['buttons'][0]['identity']
        self.assertEqual((await self.controls.query_inline(**args))['reason'],
                         'peer_type_restrictions_need_native_selection')
        self.assertEqual(self.backend.calls, [])

    async def test_crashed_claim_never_dispatches(self):
        self.journal.claim('crash-0001', 'fake-fingerprint')
        self.assertEqual(self.journal.get('crash-0001')['status'], 'uncertain_do_not_retry')

    async def test_cancellation_records_uncertainty(self):
        self.backend.block = asyncio.Event()
        args = await self.args()
        task = asyncio.create_task(self.controls.act(**args))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.journal.get('op-000001')['status'], 'uncertain_do_not_retry')
        args['operation_id'] = 'op-000002'
        self.assertTrue((await self.controls.act(**args))['replayed'])
        self.assertEqual(len(self.backend.calls), 1)

    async def test_concurrent_same_identity_one_dispatch(self):
        args = await self.args()
        a, b = await asyncio.gather(self.controls.act(**args),
                                     self.controls.act(**{**args, 'operation_id': 'op-000002'}))
        # Acknowledged first action permits next explicit operation. Force in-flight
        # overlap using a blocking fake instead of assuming event-loop scheduling.
        self.assertEqual(a['status'], 'callback_answered')
        self.backend.block = asyncio.Event()
        t = asyncio.create_task(self.controls.act(**{**args, 'operation_id': 'op-000003'}))
        await asyncio.sleep(0)
        before = len(self.backend.calls)
        pending = await self.controls.act(**{**args, 'operation_id': 'op-000004'})
        self.assertEqual(pending['status'], 'uncertain_do_not_retry')
        self.assertEqual(len(self.backend.calls), before)
        self.backend.block.set()
        await t

    async def send_args(self):
        results = await self.controls.query_inline(**await self.inline_args())
        record = results['results'][0]
        return {'result_token': record['result_token'], 'expected_identity': record['identity'],
                'bot_id': 123, 'target_chat_id': 99, 'operation_id': 'send-000001'}

    async def test_inline_send_verified_and_same_operation_replays(self):
        args = await self.send_args()
        result = await self.controls.send_inline_result(**args)
        self.assertEqual(result['status'], 'inline_result_sent_verified')
        replay = await self.controls.send_inline_result(**args)
        self.assertTrue(replay['replayed'])
        self.assertEqual([c[0] for c in self.backend.calls], ['inline_query', 'inline_send'])

    async def test_inline_send_binds_target_bot_and_identity(self):
        args = await self.send_args()
        for key, value in [('target_chat_id', 100), ('bot_id', 124), ('expected_identity', '0' * 64)]:
            result = await self.controls.send_inline_result(**{**args, key: value})
            self.assertEqual(result['reason'], 'inline_result_reference_mismatch')
        self.assertEqual(len(self.backend.calls), 1)

    async def test_inline_expired_reference_no_dispatch(self):
        args = await self.send_args()
        ref = self.journal.inline_reference(args['result_token'])
        ref['fresh_until'] = 0
        self.journal.db.execute('UPDATE inline_refs SET reference=? WHERE token=?',
                                (json.dumps(ref), args['result_token']))
        self.assertEqual((await self.controls.send_inline_result(**args))['reason'],
                         'inline_result_local_freshness_expired_requery_required')
        self.assertEqual(len(self.backend.calls), 1)

    async def test_inline_timeout_blocks_new_operation_id(self):
        args = await self.send_args()
        self.backend.failure = TimeoutError('query id may have expired')
        result = await self.controls.send_inline_result(**args)
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        args['operation_id'] = 'send-000002'
        self.assertTrue((await self.controls.send_inline_result(**args))['replayed'])
        self.assertEqual(len(self.backend.calls), 2)

    async def test_inline_readback_error_keeps_outbound_id(self):
        args = await self.send_args()
        self.backend.bad_readback = True
        result = await self.controls.send_inline_result(**args)
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.assertEqual(result['sent_message_id'], 8)

    async def test_inline_reference_survives_reopen(self):
        args = await self.send_args()
        self.journal.close()
        self.journal = ReceiptJournal(self.path)
        self.controls = ButtonControls(self.backend, self.journal)
        self.assertEqual((await self.controls.send_inline_result(**args))['status'], 'inline_result_sent_verified')


class ProjectionTests(unittest.TestCase):
    def test_snapshot_exposes_only_numeric_sender_and_inline_bot_metadata(self):
        msg = message()
        msg.via_bot_id = 456
        view = snapshot(msg, 99)
        self.assertEqual(view['sender_id'], 123)
        self.assertEqual(view['via_bot_id'], 456)
        msg.sender_id = 'mcp_token=private123'
        msg.via_bot_id = 'unsafe nonnumeric'
        view = snapshot(msg, 99)
        self.assertIsNone(view['sender_id'])
        self.assertIsNone(view['via_bot_id'])
        self.assertNotIn('private123', json.dumps(view))

    def test_legacy_callback_and_reply(self):
        raw = tl('KeyboardButtonCallback', text='Old', data=b'old', requires_password=False)
        self.assertEqual(describe_button(raw, 'ReplyInlineMarkup')[0]['kind'], 'callback')
        self.assertEqual(describe_button(tl('KeyboardButton', text='Hi'), 'ReplyKeyboardMarkup')[0]['kind'], 'reply_text')

    def test_no_callback_bytes_in_projection_or_receipt(self):
        view = snapshot(message(data=b'not-for-output'), 99)
        self.assertNotIn('not-for-output', json.dumps(view))
        self.assertNotIn('bytes_hex', json.dumps(view))

    def test_no_retry_view_keeps_settings_local_and_flood_state_shared(self):
        client = NS(_request_retries=5, _raise_last_call_error=False, flood_sleep_threshold=60,
                    _flood_waited_requests={1: 2})
        view = _NoRetryView(client)
        self.assertEqual(view._request_retries, 0)
        view._flood_waited_requests[3] = 4
        self.assertEqual(client._request_retries, 5)
        self.assertIs(view._flood_waited_requests, client._flood_waited_requests)
        self.assertEqual(client._flood_waited_requests, {1: 2, 3: 4})

    def test_credentials_redacted_but_harmless_urls_preserved(self):
        plain = 'https://example.test/docs?q=help&lang=ru#top'
        self.assertEqual(safe_text(plain), plain)
        for text in ('https://alice:passphrase' + '@' + 'example.test/docs',
                     'https://example.test/?access_token=private123&lang=ru',
                     'https://example.test/?%74oken=private123',
                     'token=private123', 'Bearer private123',
                     '123456789:' + 'A' * 35, 'sk-' + 'z' * 30):
            output = safe_text(text)
            self.assertNotIn('private123', output)
            self.assertNotIn('passphrase', output)
            self.assertNotIn('A' * 35, output)
            self.assertNotIn('z' * 30, output)
        self.assertIn('lang=ru', safe_text('https://example.test/?access_token=private123&lang=ru'))

    def test_redaction_does_not_mutate_operational_button(self):
        msg = message('InlineButtonTypeUrl', url='https://u:private123' + '@' + 'example.test/')
        view = snapshot(msg, 99)
        self.assertNotIn('private123', json.dumps(view))
        self.assertEqual(msg.reply_markup.rows[0].buttons[0].type.url, 'https://u:private123' + '@' + 'example.test/')

    def test_composed_credential_keys_in_url_and_assignments(self):
        for key in ('mcp_token', 'mcp-token', 'MCP_TOKEN', 'runtime_access_token', 'mcp.token',
                    'tenant_client_secret', 'bot-password', 'custom_api_key', 'nested-api-key-value',
                    'mcpToken', 'clientApiKey'):
            for value in (key + '=private123', key + ': private123',
                          'https://example.test/?' + key + '=private123&lang=ru'):
                self.assertNotIn('private123', safe_text(value), key)
        encoded = 'https://example.test/?mcp%5Ftoken=private123&topic=public'
        self.assertNotIn('private123', safe_text(encoded))
        self.assertIn('topic=public', safe_text(encoded))
        ordinary = 'https://example.test/?q=api+key+docs&lang=ru&tokenization=words'
        self.assertEqual(safe_text(ordinary), ordinary)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def backend(self, newer=()):
        class Client:
            async def get_messages(self, entity, **options):
                return list(newer)
        class Runtime:
            def is_multi_mode(self): return False
            def get_client(self, account): return Client()
            async def resolve_entity(self, chat_id, client): return NS(id=chat_id)
            def get_marked_id(self, entity): return entity.id
            def is_chat_allowlist_enabled(self): return True
            def is_chat_allowed(self, chat_id, entity): return chat_id == 99
        async def authorize(chat_id, action): pass
        return RuntimeBackend(Runtime(), None, authorize, owner_id=501)

    async def test_active_keyboard_replaced_hidden_and_unknown_large_gap(self):
        source = message('ButtonTypeDefault', 'ReplyKeyboardMarkup')
        for newer in ([NS(reply_markup=tl('ReplyKeyboardHide'))],
                      [NS(reply_markup=tl('ReplyKeyboardMarkup'))],
                      [NS(reply_markup=None)] * 101):
            with self.assertRaises(ValueError):
                await self.backend(newer).verify_active_keyboard(99, source)
        await self.backend([NS(reply_markup=tl('ReplyInlineMarkup'))]).verify_active_keyboard(99, source)

    async def test_selective_keyboard_and_topic_context_rejected(self):
        source = message('ButtonTypeDefault', 'ReplyKeyboardMarkup')
        source.reply_markup.selective = True
        with self.assertRaises(ValueError):
            await self.backend().verify_active_keyboard(99, source)
        source.reply_markup.selective = False
        source.reply_to = NS(forum_topic=True)
        with self.assertRaises(ValueError):
            await self.backend().verify_active_keyboard(99, source)

    async def test_allowlist_denied_before_read(self):
        with self.assertRaises(PermissionError):
            await self.backend().read(100, 7)

    async def test_no_retry_view_forbids_shared_connection_migration(self):
        with self.assertRaises(RuntimeError):
            await _NoRetryView(NS(_flood_waited_requests={}))._switch_dc(4)

    def test_registration_has_no_connection_side_effect(self):
        from telegram_setup.bot_buttons import register_bot_buttons
        names = []
        class MCP:
            def tool(self, **kwargs):
                def wrap(fn):
                    names.append(fn.__name__)
                    return fn
                return wrap
        runtime = NS(mcp=MCP(), ToolAnnotations=lambda **kwargs: kwargs)
        async def authorize(*args): raise PermissionError()
        register_bot_buttons(runtime, Path('not-created'), authorize)
        self.assertEqual(names, ['list_bot_buttons', 'act_bot_button', 'query_inline_button',
                                 'send_inline_bot_result', 'get_bot_button_operation'])
        self.assertFalse(Path('not-created').exists())


class OwnerBindingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from telegram_setup.bot_buttons import register_bot_buttons
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name) / 'journals'
        self.tools = {}
        tools = self.tools
        class MCP:
            def tool(self, **kwargs):
                def wrap(fn):
                    tools[fn.__name__] = fn
                    return fn
                return wrap
        class Client:
            owner_id = 501
            calls = 0
            async def get_me(client):
                client.calls += 1
                return NS(id=client.owner_id)
        class Runtime:
            mcp = MCP()
            ToolAnnotations = staticmethod(lambda **kwargs: kwargs)
            client = Client()
            def is_multi_mode(runtime): return False
            def get_client(runtime, account): return runtime.client
        self.runtime = Runtime()
        async def authorize(*args): pass
        register_bot_buttons(self.runtime, self.root, authorize)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_each_receipt_entry_checks_owner_and_separates_changed_session(self):
        tool = self.tools['get_bot_button_operation']
        self.assertEqual((await tool('owner-op01'))['status'], 'not_found')
        original_path = next(self.root.glob('*.sqlite'))
        journal = ReceiptJournal(original_path)
        journal.claim('owner-op01', 'fingerprint')
        journal.finish('owner-op01', {'status': 'callback_answered'})
        journal.close()
        self.assertEqual((await tool('owner-op01'))['status'], 'callback_answered')
        self.runtime.client.owner_id = 502
        self.assertEqual((await tool('owner-op01'))['status'], 'not_found')
        self.assertEqual(len(list(self.root.glob('*.sqlite'))), 2)
        self.runtime.client.owner_id = 501
        self.assertEqual((await tool('owner-op01'))['status'], 'callback_answered')
        self.assertEqual(self.runtime.client.calls, 4)

    async def test_all_five_tool_entries_reverify_owner(self):
        with patch.object(ButtonControls, 'inspect', new=AsyncMock(return_value={})), \
             patch.object(ButtonControls, 'act', new=AsyncMock(return_value={})), \
             patch.object(ButtonControls, 'query_inline', new=AsyncMock(return_value={})), \
             patch.object(ButtonControls, 'send_inline_result', new=AsyncMock(return_value={})):
            await self.tools['list_bot_buttons'](99, 7)
            await self.tools['act_bot_button'](99, 7, 0, 0, '0' * 64, 'callback', 'owner-op01')
            await self.tools['query_inline_button'](99, 7, 0, 0, '0' * 64, 123, 99, 'query')
            await self.tools['send_inline_bot_result']('ref', '0' * 64, 123, 99, 'owner-op02')
            await self.tools['get_bot_button_operation']('owner-op01')
        self.assertEqual(self.runtime.client.calls, 5)

    async def test_configured_aliases_are_separate_even_for_same_owner(self):
        tool = self.tools['get_bot_button_operation']
        await tool('owner-op01', account='alias-a')
        await tool('owner-op01', account='alias-b')
        self.assertEqual(len(list(self.root.glob('*.sqlite'))), 2)

    async def test_unverified_owner_does_not_open_or_create_journal(self):
        self.runtime.client.owner_id = None
        with self.assertRaises(RuntimeError):
            await self.tools['get_bot_button_operation']('owner-op01')
        self.assertFalse(self.root.exists())

    async def test_runtime_backend_scope_and_reverification(self):
        async def authorize(*args): pass
        a = RuntimeBackend(self.runtime, None, authorize, owner_id=501)
        b = RuntimeBackend(self.runtime, None, authorize, owner_id=502)
        self.assertNotEqual(a.scope, b.scope)
        await a.verify_owner()
        self.runtime.client.owner_id = 502
        with self.assertRaises(RuntimeError):
            await a.verify_owner()

    async def test_nonprivate_parent_not_modified_or_used(self):
        Path(self.temp.name).chmod(0o755)
        try:
            with self.assertRaises(ValueError):
                await self.tools['get_bot_button_operation']('owner-op01')
            self.assertFalse(self.root.exists())
            self.assertEqual(Path(self.temp.name).stat().st_mode & 0o777, 0o755)
        finally:
            Path(self.temp.name).chmod(0o700)


class JournalFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.path = self.root / 'journal.sqlite'

    def tearDown(self):
        self.temp.cleanup()

    def test_new_journal_is_owner_only_and_single_link(self):
        journal = ReceiptJournal(self.path)
        journal.close()
        info = self.path.stat()
        self.assertEqual(info.st_uid, os.getuid())
        self.assertEqual(info.st_nlink, 1)
        self.assertEqual(info.st_mode & 0o7777, 0o600)

    def test_hardlink_and_symlink_rejected(self):
        self.path.touch(mode=0o600)
        linked = self.root / 'hardlink.sqlite'
        os.link(self.path, linked)
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path)
        linked.unlink()
        linked.symlink_to(self.path)
        with self.assertRaises((OSError, ValueError)):
            ReceiptJournal(linked)

    def test_group_readable_file_rejected_without_chmod(self):
        self.path.touch(mode=0o644)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)

    def test_foreign_file_uid_rejected_before_sqlite(self):
        self.path.touch(mode=0o600)
        info = self.path.stat()
        foreign = NS(st_mode=info.st_mode, st_uid=os.getuid() + 1, st_nlink=1,
                     st_dev=info.st_dev, st_ino=info.st_ino)
        with patch('telegram_setup.bot_buttons.os.fstat', return_value=foreign):
            with self.assertRaises(ValueError):
                ReceiptJournal(self.path)
        self.assertEqual(self.path.stat().st_size, 0)

    def test_foreign_parent_uid_rejected_without_creating_file(self):
        original = Path.lstat
        target = self.root
        def lstat(path):
            info = original(path)
            if path == target:
                return NS(st_mode=info.st_mode, st_uid=os.getuid() + 1)
            return info
        with patch.object(Path, 'lstat', new=lstat):
            with self.assertRaises(ValueError):
                ReceiptJournal(self.path)
        self.assertFalse(self.path.exists())

    def test_private_parent_required(self):
        self.root.chmod(0o755)
        try:
            with self.assertRaises(ValueError):
                ReceiptJournal(self.path)
            self.assertFalse(self.path.exists())
        finally:
            self.root.chmod(0o700)


if __name__ == '__main__':
    unittest.main()
