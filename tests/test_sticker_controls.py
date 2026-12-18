"""Synthetic-only tests: no Telethon import, session, network, deletes or callbacks."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace as NS

from telegram_setup.sticker_controls import StickerControls, metadata, pack_name, positive_id, marked_chat_id

DocumentAttributeSticker = type('DocumentAttributeSticker', (), {})


class FakeBackend:
    account_scope = 'synthetic-existing-shared-account'

    def __init__(self):
        attr = DocumentAttributeSticker()
        attr.alt = '😲'
        self.doc = NS(id=1234567890123456789, mime_type='video/webm', attributes=[attr],
                      thumbs=[NS(type='s')], access_hash='NEVER_PRINT_HASH',
                      file_reference=b'NEVER_PRINT_REFERENCE')
        self.result = NS(set=NS(id=333, title='Synthetic surprise', short_name='synthetic_pack',
                                emojis=False, masks=False), documents=[self.doc],
                         packs=[NS(emoticon='😲', documents=[self.doc.id])])
        self.send_calls = []
        self.read_calls = []
        self.data = b'\x89PNG\r\n\x1a\nSYNTHETIC'
        self.fail_send = False
        self.fail_read = False
        self.cancel_send = False
        self.pause_send = None
        self.message = dict(message_id=45, chat_id=999, document_id=self.doc.id,
                            outgoing=True, is_sticker=True, scheduled=False, forwarded=False)

    async def get_pack(self, name):
        return self.result

    async def account_binding(self):
        return self.account_scope

    async def peer_target(self, identifier):
        if identifier in ('@OtherBot', 888):
            return dict(chat_id=888, username='OtherBot', peer_type='user', bot=True)
        if identifier in ('@Alice', 777):
            return dict(chat_id=777, username='Alice', peer_type='user', bot=False)
        if identifier in ('@SyntheticGroup', -456):
            return dict(chat_id=-456, username='SyntheticGroup', peer_type='group', bot=False)
        if identifier in ('@SyntheticChannel', -1001234567890):
            return dict(chat_id=-1001234567890, username='SyntheticChannel', peer_type='channel', bot=False)
        if identifier in ('me', 111):
            return dict(chat_id=111, username='SyntheticOwner', peer_type='user', bot=False, is_self=True)
        if identifier == 9007199254740993:
            return dict(chat_id=9007199254740993, username='LongIdUser', peer_type='user', bot=False)
        return dict(chat_id=999, username='Stickers', peer_type='user', bot=True)

    async def thumbnail(self, doc, max_bytes):
        return self.data

    async def send_existing(self, chat_id, doc, random_id):
        self.send_calls.append((chat_id, doc, random_id))
        if self.pause_send:
            await self.pause_send.wait()
        if self.cancel_send:
            raise asyncio.CancelledError()
        if self.fail_send:
            raise TimeoutError('NEVER_PRINT_PRIVATE_EXCEPTION_TEXT')
        return 45

    async def read_message(self, chat_id, message_id):
        self.read_calls.append((chat_id, message_id))
        if self.fail_read:
            raise ConnectionError()
        return self.message


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.backend = FakeBackend()
        self.service = self.fresh()

    def fresh(self, enabled=True):
        return StickerControls(self.backend, self.root / 'private' / 'receipts.sqlite',
                               allow_stickers_send=enabled, preview_cache=self.root / 'previews',
                               configured_file_root=self.root)

    async def plan(self, operation='operation_001', chat_id=999):
        return await self.service.prepare(operation, 'synthetic_pack', str(self.backend.doc.id), chat_id)

    async def send(self):
        plan = await self.plan()
        return await self.service.send(plan['operation_id'], plan['fingerprint'])

    async def test_metadata_has_exact_long_id_and_video_format(self):
        result = await self.service.read_pack('https://t.me/addstickers/synthetic_pack')
        self.assertEqual(result['documents'][0]['document_id'], str(self.backend.doc.id))
        self.assertEqual(result['documents'][0]['format'], 'video')
        self.assertEqual(result['documents'][0]['emoji'], ['😲'])
        self.assertNotIn('NEVER_PRINT', json.dumps(result))

    async def test_verified_only_after_exact_readback(self):
        result = await self.send()
        self.assertEqual(result['status'], 'verified')
        self.assertTrue(result['readback'])
        self.assertEqual(self.backend.read_calls, [(999, 45)])
        self.assertIs(self.backend.send_calls[0][1], self.backend.doc)

    async def test_same_operation_repeat_never_sends_twice(self):
        await self.send()
        p = await self.plan()
        await self.service.send(p['operation_id'], p['fingerprint'])
        self.assertEqual(len(self.backend.send_calls), 1)

    async def test_timeout_is_durable_and_new_operation_cannot_bypass(self):
        self.backend.fail_send = True
        result = await self.send()
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.assertNotIn('NEVER_PRINT', json.dumps(result))
        self.service = self.fresh()
        p = await self.plan()
        await self.service.send(p['operation_id'], p['fingerprint'])
        with self.assertRaises(ValueError):
            await self.plan('operation_NEW')
        await self.service.reconcile('operation_001')
        self.assertEqual(len(self.backend.send_calls), 1)
        self.assertEqual(self.backend.read_calls, [])

    async def test_receipt_does_not_persist_transport_references(self):
        await self.send()
        self.assertNotIn(b'NEVER_PRINT', self.service.path.read_bytes())
        self.assertEqual(self.service.path.stat().st_mode & 0o777, 0o600)

    async def test_readback_failure_preserves_id_and_reconcile_is_read_only(self):
        self.backend.fail_read = True
        result = await self.send()
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.assertEqual(result['message_id'], 45)
        self.backend.fail_read = False
        result = await self.fresh().reconcile('operation_001')
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(len(self.backend.send_calls), 1)

    async def test_readback_mismatches_all_fail_closed(self):
        for field, value in [('message_id', 44), ('chat_id', 998), ('document_id', 77),
                             ('outgoing', False), ('is_sticker', False),
                             ('scheduled', True), ('forwarded', True)]:
            with self.subTest(field=field):
                original = self.backend.message[field]
                self.backend.message[field] = value
                if not self.backend.send_calls:
                    result = await self.send()
                else:
                    result = await self.service.reconcile('operation_001')
                self.assertEqual(result['status'], 'uncertain_do_not_retry')
                self.backend.message[field] = original

    async def test_cancelled_send_durable_uncertain(self):
        self.backend.cancel_send = True
        with self.assertRaises(asyncio.CancelledError):
            await self.send()
        self.assertEqual((await self.fresh().receipt('operation_001'))['status'], 'uncertain_do_not_retry')

    async def test_concurrent_claim_across_service_instances(self):
        p = await self.plan()
        self.backend.pause_send = asyncio.Event()
        task = asyncio.create_task(self.service.send(p['operation_id'], p['fingerprint']))
        for _ in range(20):
            if self.backend.send_calls:
                break
            await asyncio.sleep(0)
        result = await self.fresh().send(p['operation_id'], p['fingerprint'])
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.backend.pause_send.set()
        await task
        self.assertEqual(len(self.backend.send_calls), 1)

    async def test_crash_during_sending_cannot_retry(self):
        p = await self.plan()
        self.service._update(p['operation_id'], 'sending')
        result = await self.fresh().send(p['operation_id'], p['fingerprint'])
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.assertEqual(self.backend.send_calls, [])

    async def test_existing_old_index_migrates_atomically_preserving_all_receipts(self):
        await self.plan('operation_history')
        self.service._update('operation_history', 'verified', 45)
        await self.plan('operation_pending')
        old_sql = ("CREATE UNIQUE INDEX unresolved_delivery ON operations(delivery_key) "
                   "WHERE status != 'verified'")
        with self.service.db() as db:
            db.execute('DROP INDEX unresolved_delivery')
            db.execute(old_sql)
            before = [tuple(r) for r in db.execute('SELECT * FROM operations ORDER BY operation_id')]
        migrated = self.fresh()
        with migrated.db() as db:
            after = [tuple(r) for r in db.execute('SELECT * FROM operations ORDER BY operation_id')]
            index_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='unresolved_delivery'").fetchone()[0]
        self.assertEqual(before, after)
        self.assertIn('cancelled', index_sql)
        await migrated.cancel_prepared('operation_pending')
        self.service = migrated
        p = await self.plan('operation_after_cancel')
        self.assertEqual(p['status'], 'prepared')

    async def test_incompatible_migration_rolls_back_without_losing_old_index_or_rows(self):
        await self.plan()
        with self.service.db() as db:
            db.execute('DROP INDEX unresolved_delivery')
            db.execute("CREATE UNIQUE INDEX unresolved_delivery ON operations(delivery_key) WHERE status != 'verified'")
            db.execute("UPDATE operations SET status='future_unknown_state'")
            before = [tuple(r) for r in db.execute('SELECT * FROM operations')]
            old_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='unresolved_delivery'").fetchone()[0]
        with self.assertRaises(ValueError):
            self.fresh()
        with self.service.db() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM operations')], before)
            self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='unresolved_delivery'").fetchone()[0], old_sql)

    async def test_failed_index_replacement_rolls_back_drop_and_preserves_rows(self):
        await self.plan()
        with self.service.db() as db:
            db.execute('DROP INDEX unresolved_delivery')
            db.execute("CREATE UNIQUE INDEX unresolved_delivery ON operations(delivery_key) WHERE status != 'verified'")
            old_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='unresolved_delivery'").fetchone()[0]
            before = [tuple(r) for r in db.execute('SELECT * FROM operations')]
        class RefuseIndexCreation(StickerControls):
            @contextmanager
            def db(inner_self):
                with super().db() as db:
                    def authorizer(action, *unused):
                        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_INDEX else sqlite3.SQLITE_OK
                    db.set_authorizer(authorizer)
                    yield db
        with self.assertRaises(sqlite3.DatabaseError):
            RefuseIndexCreation(self.backend, self.service.path)
        with self.service.db() as db:
            self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='unresolved_delivery'").fetchone()[0], old_sql)
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM operations')], before)

    async def test_duplicate_unresolved_without_index_is_not_silently_repaired(self):
        await self.plan()
        with self.service.db() as db:
            db.execute('DROP INDEX unresolved_delivery')
            db.execute("INSERT INTO operations SELECT 'duplicate_operation', fingerprint, delivery_key, payload, "
                       "random_id, status, message_id, error_type FROM operations LIMIT 1")
            before = [tuple(r) for r in db.execute('SELECT * FROM operations ORDER BY operation_id')]
        with self.assertRaises(ValueError):
            self.fresh()
        with self.service.db() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM operations ORDER BY operation_id')], before)
            self.assertIsNone(db.execute("SELECT sql FROM sqlite_master WHERE name='unresolved_delivery'").fetchone())

    async def test_cancel_only_reads_account_and_releases_prepared_delivery(self):
        p = await self.plan()
        async def no_network(*args, **kwargs):
            raise AssertionError('cancel must not call any backend method')
        binding_reads = []
        async def checked_account():
            binding_reads.append(True)
            return self.backend.account_scope
        self.backend.account_binding = checked_account
        for name in ('get_pack', 'peer_target', 'thumbnail', 'send_existing', 'read_message'):
            setattr(self.backend, name, no_network)
        result = await self.service.cancel_prepared(p['operation_id'])
        self.assertEqual(result['status'], 'cancelled')
        self.assertFalse(result['readback'])
        self.assertIsNone(result['message_id'])
        self.assertEqual((await self.service.cancel_prepared(p['operation_id']))['status'], 'cancelled')
        self.assertEqual(len(binding_reads), 2)
        self.backend = FakeBackend()
        self.service = self.fresh()
        new = await self.plan('operation_after_cancel')
        self.assertEqual(new['status'], 'prepared')
        self.assertEqual((await self.service.send(p['operation_id'], p['fingerprint']))['status'], 'cancelled')
        self.assertEqual(self.backend.send_calls, [])

    async def test_cancel_other_owner_cannot_change_or_read_receipt_metadata(self):
        p = await self.plan()
        original_scope = self.backend.account_scope
        self.backend.account_scope = 'different-owner'
        with self.assertRaisesRegex(ValueError, '^Ledger belongs to a different shared account binding$'):
            await self.fresh().cancel_prepared(p['operation_id'])
        with self.service.db() as db:
            self.assertEqual(db.execute('SELECT status FROM operations').fetchone()[0], 'prepared')
        self.assertEqual(self.backend.send_calls, [])
        self.backend.account_scope = original_scope
        self.assertEqual((await self.service.cancel_prepared(p['operation_id']))['status'], 'cancelled')

    async def test_cancel_unknown_or_already_sent_never_marks_cancelled(self):
        await self.plan()
        with self.assertRaises(ValueError):
            await self.service.cancel_prepared('unknown_operation')
        for status, message_id in [('sending', None), ('awaiting_readback', 45),
                                   ('uncertain_do_not_retry', 45), ('verified', 45)]:
            with self.subTest(status=status):
                self.service._update('operation_001', status, message_id)
                with self.assertRaises(ValueError):
                    await self.service.cancel_prepared('operation_001')
                with self.service.db() as db:
                    self.assertEqual(db.execute('SELECT status FROM operations').fetchone()[0], status)

    async def test_cancel_wins_race_before_send_claim(self):
        p = await self.plan()
        entered, resume = asyncio.Event(), asyncio.Event()
        async def paused_get_pack(name):
            entered.set()
            await resume.wait()
            return self.backend.result
        self.backend.get_pack = paused_get_pack
        sending = asyncio.create_task(self.service.send(p['operation_id'], p['fingerprint']))
        await entered.wait()
        cancelled = await self.fresh().cancel_prepared(p['operation_id'])
        self.assertEqual(cancelled['status'], 'cancelled')
        resume.set()
        self.assertEqual((await sending)['status'], 'cancelled')
        self.assertEqual(self.backend.send_calls, [])

    async def test_send_claim_wins_race_cancellation_is_rejected(self):
        p = await self.plan()
        self.backend.pause_send = asyncio.Event()
        sending = asyncio.create_task(self.service.send(p['operation_id'], p['fingerprint']))
        for _ in range(20):
            if self.backend.send_calls:
                break
            await asyncio.sleep(0)
        self.assertEqual(len(self.backend.send_calls), 1)
        with self.assertRaises(ValueError):
            await self.fresh().cancel_prepared(p['operation_id'])
        self.backend.pause_send.set()
        self.assertEqual((await sending)['status'], 'verified')

    async def test_wrong_confirmation(self):
        p = await self.plan()
        with self.assertRaises(ValueError):
            await self.service.send(p['operation_id'], 'wrong')
        self.assertEqual(self.backend.send_calls, [])

    async def test_wrong_target(self):
        with self.assertRaises(ValueError):
            await self.plan(chat_id=998)
        self.assertEqual(self.backend.send_calls, [])

    async def test_send_disabled_by_default(self):
        p = await self.plan()
        with self.assertRaises(PermissionError):
            await self.fresh(enabled=False).send(p['operation_id'], p['fingerprint'])

    async def test_verified_allows_deliberate_new_operation(self):
        await self.send()
        p = await self.plan('operation_002')
        result = await self.service.send(p['operation_id'], p['fingerprint'])
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(len(self.backend.send_calls), 2)
        self.assertNotEqual(self.backend.send_calls[0][2], self.backend.send_calls[1][2])
        old = await self.plan()
        self.assertEqual(old['status'], 'verified')

    async def test_pack_rename_cannot_bypass_unresolved_same_document(self):
        self.backend.fail_send = True
        await self.send()
        with self.assertRaises(ValueError):
            await self.service.prepare('operation_renamed', 'renamed_pack', self.backend.doc.id, 999)
        self.assertEqual(len(self.backend.send_calls), 1)

    async def test_any_explicit_bot_target_is_pinned_and_read_back(self):
        p = await self.service.prepare('operation_other', 'synthetic_pack', self.backend.doc.id, '@OtherBot')
        self.assertEqual(p['chat_id'], '888')
        self.backend.message['chat_id'] = 888
        result = await self.service.send(p['operation_id'], p['fingerprint'])
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(self.backend.send_calls[0][0], 888)

    async def test_username_mismatch_rejected(self):
        async def wrong_username(identifier):
            return dict(chat_id=999, username='UnrelatedBot', peer_type='user', bot=True)
        self.backend.peer_target = wrong_username
        with self.assertRaises(ValueError):
            await self.service.prepare('operation_wrong', 'synthetic_pack', self.backend.doc.id, '@Stickers')

    async def test_short_and_digit_collectible_usernames_rely_on_server_verification(self):
        calls = []
        async def exact_username(identifier):
            calls.append(identifier)
            return dict(chat_id=777, username=identifier[1:], peer_type='user', bot=False)
        self.backend.peer_target = exact_username
        for name in ('@a', '@12', '@1a', '@a_b', '@' + 'a' * 32):
            self.assertEqual((await self.service.resolve_target(name))['chat_id'], '777')
        before = list(calls)
        for name in ('@', '@a-b', '@a.b', '@a/b', '@' + 'a' * 33):
            with self.assertRaises(ValueError):
                await self.service.resolve_target(name)
        self.assertEqual(calls, before)

    async def test_user_group_channel_and_me_have_exact_pinned_readback(self):
        for index, (identifier, expected, peer_type) in enumerate([
                ('@Alice', 777, 'user'), ('-456', -456, 'group'),
                ('@SyntheticChannel', -1001234567890, 'channel'),
                ('me', 111, 'user'), ('Избранное', 111, 'user')]):
            with self.subTest(identifier=identifier):
                p = await self.plan('operation_peer_' + str(index), identifier)
                self.assertEqual(p['target']['peer_type'], peer_type)
                self.assertEqual(p['chat_id'], str(expected))
                self.backend.message['chat_id'] = expected
                result = await self.service.send(p['operation_id'], p['fingerprint'])
                self.assertEqual(result['status'], 'verified')
                self.assertEqual(self.backend.send_calls[-1][0], expected)
                self.assertEqual(self.backend.read_calls[-1], (expected, 45))

    async def test_large_decimal_chat_id_never_loses_64_bit_precision(self):
        exact = 9007199254740993
        p = await self.plan('operation_longid', str(exact))
        self.assertEqual(p['chat_id'], str(exact))
        self.backend.message['chat_id'] = exact
        result = await self.service.send(p['operation_id'], p['fingerprint'])
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(self.backend.send_calls[-1][0], exact)

    async def test_pinned_peer_change_before_send_never_mutates(self):
        p = await self.plan('operation_group', -456)
        async def wrong_peer(identifier):
            return dict(chat_id=-457, username='', peer_type='group', bot=False)
        self.backend.peer_target = wrong_peer
        with self.assertRaises(ValueError):
            await self.service.send(p['operation_id'], p['fingerprint'])
        self.assertEqual(self.backend.send_calls, [])

    async def test_group_readback_wrong_marked_peer_remains_uncertain(self):
        p = await self.plan('operation_group', -456)
        self.backend.message['chat_id'] = -457
        result = await self.service.send(p['operation_id'], p['fingerprint'])
        self.assertEqual(result['status'], 'uncertain_do_not_retry')
        self.assertFalse(result['readback'])

    async def test_forged_me_wrong_peer_kind_and_forums_rejected(self):
        for identifier, response in [
                ('me', dict(chat_id=777, username='Alice', peer_type='user', is_self=False)),
                (-456, dict(chat_id=-456, username='', peer_type='user')),
                (-456, dict(chat_id=-456, username='', peer_type='group', forum=True)),
                (-456, dict(chat_id=-456, username='', peer_type='unsupported'))]:
            with self.subTest(identifier=identifier, response=response):
                async def malformed_target(value):
                    return response
                self.backend.peer_target = malformed_target
                with self.assertRaises(ValueError):
                    await self.service.resolve_target(identifier)
        self.assertEqual(self.backend.send_calls, [])

    def test_chat_and_document_ids_have_separate_strict_ranges(self):
        for value in [1, '1', 2**63 - 1, str(2**63 - 1), -1, '-1001234567890', -(2**63)]:
            self.assertEqual(marked_chat_id(value), int(value))
        for value in [0, '0', '-0', 2**63, -(2**63)-1, True, False, 1.0,
                      9007199254740992.0, '1e6', '1.0', ' 1', '+1', '001']:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    marked_chat_id(value)
        for value in [-1, '-456', 0, 2**63, 1.0, True]:
            with self.assertRaises(ValueError):
                positive_id(value)

    async def test_negative_pack_or_document_id_rejected(self):
        with self.assertRaises(ValueError):
            await self.service.prepare('operation_negdoc', 'synthetic_pack', -123, 'me')
        self.backend.result.set.id = -333
        with self.assertRaises(ValueError):
            await self.plan('operation_negpack', 'me')

    async def test_bound_account_cannot_reuse_ledger(self):
        p = await self.plan()
        self.backend.account_scope = 'other-account'
        with self.assertRaises(ValueError):
            await self.service.send(p['operation_id'], p['fingerprint'])

    async def test_pack_changed_after_confirmation(self):
        p = await self.plan()
        self.backend.result.set.id = 334
        with self.assertRaises(ValueError):
            await self.service.send(p['operation_id'], p['fingerprint'])
        self.assertEqual(self.backend.send_calls, [])

    async def test_changed_payload_same_operation_id_rejected(self):
        await self.plan()
        self.backend.result.set.id = 334
        with self.assertRaises(ValueError):
            await self.plan()

    async def test_reject_emoji_pack_mask_or_missing_document(self):
        for field in ['emojis', 'masks']:
            setattr(self.backend.result.set, field, True)
            with self.assertRaises(ValueError):
                await self.plan()
            setattr(self.backend.result.set, field, False)
        self.backend.result.documents = []
        with self.assertRaises(ValueError):
            await self.plan()

    async def test_preview_video_uses_only_static_thumbnail_and_private_cache(self):
        result = await self.service.preview('synthetic_pack', self.backend.doc.id)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['mime_type'], 'image/png')
        self.assertEqual(Path(result['path']).read_bytes(), self.backend.data)
        self.assertEqual(Path(result['path']).stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(result['path']).parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.backend.send_calls, [])
        second = await self.service.preview('synthetic_pack', self.backend.doc.id)
        self.assertEqual(second['sha256'], result['sha256'])

    async def test_no_thumbnail_does_not_fallback_to_full_video(self):
        self.backend.doc.thumbs = []
        result = await self.service.preview('synthetic_pack', self.backend.doc.id)
        self.assertEqual(result['status'], 'unavailable')
        self.assertFalse((self.root / 'previews').exists())

    async def test_oversized_or_animated_preview_rejected(self):
        for data in [b'x' * (512 * 1024 + 1), b'\x1f\x8bTGS', b'\x1aE\xdf\xa3WEBM']:
            self.backend.data = data
            result = await self.service.preview('synthetic_pack', self.backend.doc.id)
            self.assertEqual(result['status'], 'unavailable')

    async def test_preview_symlink_rejected(self):
        (self.root / 'previews').symlink_to(self.root / 'private', target_is_directory=True)
        with self.assertRaises(ValueError):
            await self.service.preview('synthetic_pack', self.backend.doc.id)

    def test_preview_cache_cannot_expand_existing_file_root(self):
        with self.assertRaises(ValueError):
            StickerControls(self.backend, self.root / 'private' / 'receipts.sqlite',
                            preview_cache=self.root.parent / 'outside', configured_file_root=self.root)
        with self.assertRaises(ValueError):
            StickerControls(self.backend, self.root / 'private' / 'receipts.sqlite',
                            preview_cache=self.root / 'previews')

    def test_pack_parser_rejects_other_hosts_and_paths(self):
        for bad in ['https://t.me.evil/addstickers/foo', 'https://t.me/addemoji/foo',
                    'https://user' + '@' + 't.me/addstickers/foo', 'https://t.me/addstickers/foo?x=1',
                    '../foo', 'https://t.me/addstickers/foo/bar']:
            with self.assertRaises(ValueError):
                pack_name(bad)


if __name__ == '__main__':
    unittest.main()
