from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from telegram_setup import owner_peer_approval as owner
from telegram_setup.approved_text import ApprovedTextDenied, ApprovedTextService, ApprovedTextStore, ObservedText


DRAFT = {'request_id': 'approval-1', 'chat_id': -123, 'text': 'Synthetic exact text', 'reply_to': 17}
CHOICE_DRAFT = {'request_id': DRAFT['request_id'], 'chat_ids': [-123, -124], 'text': DRAFT['text']}
OUTREACH_DRAFT = {'request_id': DRAFT['request_id'], 'purpose': 'Find the organizer of the synthetic game',
                  'text': DRAFT['text'], 'max_recipients': 3}


class RootApprovalSourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name) / 'approvals'
        self.folder.mkdir()
        self.folder.chmod(0o750)
        self.source = owner.RootApprovalSource(self.folder, clock=lambda: 1000)
        self.path = self.folder / owner._name(DRAFT['request_id'])
        self.record = {'version': 1, **DRAFT, 'agent': 'dot', 'issued_at': 1000, 'expires_at': 1120}
        # Preserve real file type, mode, GID and link count. Simulate only root
        # ownership so tests exercise openat protections without running sudo.
        real_fstat = os.fstat

        def root_owned(fd):
            info = list(real_fstat(fd))
            info[4] = 0
            return os.stat_result(info)

        ownership = patch.object(owner.os, 'fstat', side_effect=root_owned)
        ownership.start()
        self.addCleanup(ownership.stop)

    def write(self, value=None):
        self.path.write_text(json.dumps(self.record if value is None else value), encoding='utf-8')
        self.path.chmod(0o640)

    def test_source_requires_present_exact_fresh_root_record(self):
        self.assertTrue(self.source.check_ready())
        with self.assertRaises(FileNotFoundError):
            self.source.read('approval-1')
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'invalid_request_id'):
            self.source.read('../unsafe')
        self.write()
        approval = self.source.read('approval-1')
        self.assertEqual((approval.agent, approval.chat_id, approval.text, approval.reply_to, approval.expires_at),
                         ('dot', -123, DRAFT['text'], 17, 1120))
        self.source.clock = lambda: 1120
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'owner_approval_expired'):
            self.source.read('approval-1')

    def test_source_rejects_schema_and_identity_changes(self):
        for changes in ({'version': True}, {'agent': 'ezh'}, {'request_id': 'approval-2'}, {'chat_id': True},
                        {'text': '\0'}, {'reply_to': 0}, {'expires_at': 1301}, {'owner_confirmed': True}):
            with self.subTest(changes=changes), self.assertRaises(owner.InvalidOwnerApproval):
                self.write(self.record | changes)
                self.source.read('approval-1')
        self.path.write_text('{"version":1,"version":1}', encoding='utf-8')
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'duplicate_field'):
            self.source.read('approval-1')

    def test_source_rejects_symlinks_hardlinks_and_group_write(self):
        self.write()
        alias = self.folder / 'alias.json'
        os.link(self.path, alias)
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'file_unsafe'):
            self.source.read('approval-1')
        self.path.unlink()
        self.path.symlink_to(alias)
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'file_unavailable'):
            self.source.read('approval-1')
        self.path.unlink()
        self.write()
        self.path.chmod(0o660)
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'file_unsafe'):
            self.source.read('approval-1')
        self.folder.chmod(0o770)
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'directory_unsafe'):
            self.source.check_ready()

    def run_cli(self, uid, draft, argv=()):
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(draft).encode()))
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(owner, 'APPROVAL_DIRECTORY', self.folder),
              patch.object(owner.os, 'geteuid', return_value=uid), patch.object(owner.os, 'fchown'),
              patch.object(owner.sys, 'stdin', stdin), patch.object(owner.time, 'time', return_value=1000),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            code = owner.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_non_root_and_duplicate_issuance_never_write_new_approval(self):
        denied = self.run_cli(501, DRAFT)
        self.assertEqual(denied[0], 1)
        self.assertIn('owner_operator_required', denied[2])
        self.assertFalse(self.path.exists())
        success = self.run_cli(0, DRAFT)
        self.assertEqual(success[0], 0)
        self.assertNotIn(DRAFT['text'], success[1])
        self.assertEqual(self.source.read('approval-1').text, DRAFT['text'])
        self.assertEqual(self.run_cli(0, DRAFT | {'text': 'Changed'})[0], 1)
        self.assertEqual(self.source.read('approval-1').text, DRAFT['text'])
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_choice_cli_and_source_preserve_private_file_and_absolute_deadline(self):
        self.assertEqual(self.run_cli(501, CHOICE_DRAFT)[0], 1)
        self.assertFalse(self.path.exists())
        code, stdout, stderr = self.run_cli(0, CHOICE_DRAFT)
        self.assertEqual((code, stderr), (0, ''))
        self.assertNotIn(CHOICE_DRAFT['text'], stdout)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o750)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.path.stat().st_nlink, 1)
        raw = json.loads(self.path.read_text())
        self.assertEqual(set(raw), owner.CHOICE_RECORD_FIELDS)
        self.assertEqual(raw['version'], 2)
        record = self.source.read('approval-1')
        self.assertIsInstance(record, owner.OwnerPeerChoiceApproval)
        self.assertEqual(record.chat_ids, (-123, -124))
        bound = owner.bind_approval(record, -124, CHOICE_DRAFT['text'], None)
        self.assertEqual((bound.chat_id, bound.request_id, bound.reply_to, bound.expires_at),
                         (-124, 'approval-1', None, 1120))
        for chat_id, text, reply_to in ((-125, record.text, None), (-124, record.text + ' ', None),
                                        (-124, record.text, 17), ('-124', record.text, None)):
            with self.subTest(chat_id=chat_id, reply_to=reply_to):
                with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'owner_approval_payload_mismatch'):
                    owner.bind_approval(record, chat_id, text, reply_to)
        self.source.clock = lambda: 1120
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'owner_approval_expired'):
            self.source.read('approval-1')

    def test_choice_schema_rejects_mixed_or_unbounded_authorization(self):
        for changes in ({'chat_id': -123}, {'reply_to': None}, {'agent': 'dot'}, {'chat_ids': []},
                        {'chat_ids': [-123, -123]}, {'chat_ids': [-123, True]}, {'chat_ids': ['-123']},
                        {'chat_ids': list(range(1, 10))}, {'chat_ids': [93372553]}, {'chat_ids': [0]}):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_cli(0, CHOICE_DRAFT | changes)[0], 1)
                self.assertFalse(self.path.exists())
        valid = {'version': 2, **CHOICE_DRAFT, 'agent': 'dot', 'issued_at': 1000, 'expires_at': 1120}
        self.write(valid | {'reply_to': None})
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'owner_approval_invalid_fields'):
            self.source.read('approval-1')

    def test_outreach_issues_private_record_without_preselected_recipients(self):
        self.assertEqual(self.run_cli(501, OUTREACH_DRAFT)[0], 1)
        self.assertFalse(self.path.exists())
        code, stdout, stderr = self.run_cli(0, OUTREACH_DRAFT, ['--ttl-seconds', '900'])
        self.assertEqual((code, stderr), (0, ''))
        self.assertEqual(json.loads(stdout), {'status': 'issued', 'request_id': 'approval-1', 'expires_at': 1900})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.path.stat().st_nlink, 1)
        raw = json.loads(self.path.read_text())
        self.assertEqual(raw, {'version': 3, **OUTREACH_DRAFT, 'agent': 'dot', 'issued_at': 1000,
                               'expires_at': 1900})
        record = self.source.read('approval-1')
        self.assertIsInstance(record, owner.OwnerPeerOutreachApproval)
        self.assertEqual((record.agent, record.purpose, record.text, record.max_recipients),
                         ('dot', OUTREACH_DRAFT['purpose'], DRAFT['text'], 3))
        with self.assertRaises(FrozenInstanceError):
            record.text = 'Changed'
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'owner_approval_payload_mismatch'):
            owner.bind_approval(record, 123, record.text, None)
        self.source.clock = lambda: 1900
        with self.assertRaisesRegex(owner.InvalidOwnerApproval, 'owner_approval_expired'):
            self.source.read('approval-1')

    def test_outreach_requires_exact_fields_and_bounded_purpose_and_budget(self):
        for changes in ({'chat_id': 123}, {'chat_ids': [123]}, {'reply_to': None}, {'agent': 'dot'},
                        {'owner_confirmed': True}, {'max_recipients': 0}, {'max_recipients': 9},
                        {'max_recipients': True}, {'max_recipients': '3'}, {'purpose': ' '},
                        {'purpose': '\0'}, {'purpose': '\ud800'}, {'purpose': '😸' * 513},
                        {'text': '😸' * 2049}):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_cli(0, OUTREACH_DRAFT | changes)[0], 1)
                self.assertFalse(self.path.exists())
        no_budget = {key: value for key, value in OUTREACH_DRAFT.items() if key != 'max_recipients'}
        self.assertEqual(self.run_cli(0, no_budget)[0], 1)
        valid = {'version': 3, **OUTREACH_DRAFT, 'agent': 'dot', 'issued_at': 1000, 'expires_at': 1900}
        for changes in ({'reply_to': None}, {'chat_ids': []}, {'agent': 'ezh'}, {'max_recipients': 9},
                        {'expires_at': 1901}, {'issued_at': True}):
            with self.subTest(changes=changes), self.assertRaises(owner.InvalidOwnerApproval):
                self.write(valid | changes)
                self.source.read('approval-1')

    def test_outreach_lifetime_does_not_extend_existing_versions(self):
        for draft, seconds in ((DRAFT, '301'), (CHOICE_DRAFT, '301'), (OUTREACH_DRAFT, '901')):
            with self.subTest(draft=draft, seconds=seconds):
                code, stdout, stderr = self.run_cli(0, draft, ['--ttl-seconds', seconds])
                self.assertEqual((code, stdout), (1, ''))
                self.assertIn('owner_approval_invalid_lifetime', stderr)
                self.assertFalse(self.path.exists())


class ApprovalImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.now = 1050
        self.store = ApprovedTextStore(Path(temporary.name) / 'journal', clock=lambda: self.now)
        self.record = owner.OwnerPeerApproval(agent='dot', **DRAFT, issued_at=1000, expires_at=1120)

    async def test_import_preserves_absolute_deadline_and_expired_record(self):
        self.assertEqual(self.store.import_approval(self.record)['status'], 'approved')
        self.now = 1120
        service = ApprovedTextService(self.store, object())
        receipt = await service.redeem_peer('dot', **DRAFT)
        self.assertEqual(receipt['status'], 'expired')
        self.assertEqual(self.store.import_approval(self.record), receipt)
        with self.assertRaisesRegex(ApprovedTextDenied, 'owner_approval_conflict'):
            self.store.import_approval(replace(self.record, expires_at=1121))
        with self.assertRaisesRegex(ApprovedTextDenied, 'owner_approval_expired'):
            self.store.import_approval(replace(self.record, request_id='approval-2'))

    async def test_import_does_not_overwrite_exact_claimed_receipt(self):
        class Transport:
            async def send_text(self, **kwargs):
                return 32

            async def read_text(self, **kwargs):
                return ObservedText(-123, 32, DRAFT['text'], 17, True)

        first = self.store.import_approval(self.record)
        self.assertEqual(self.store.import_approval(self.record), first)
        with self.assertRaisesRegex(ApprovedTextDenied, 'owner_approval_conflict'):
            self.store.import_approval(replace(self.record, text='Changed'))
        service = ApprovedTextService(self.store, Transport())
        receipt = await service.redeem_peer('dot', **DRAFT)
        self.assertEqual(receipt['status'], 'delivered_verified')
        self.assertEqual(self.store.import_approval(self.record), receipt)
        with self.assertRaisesRegex(ApprovedTextDenied, 'owner_approval_conflict'):
            self.store.import_approval(replace(self.record, issued_at=1001))
        self.assertEqual(self.store.receipt('dot', 'approval-1'), receipt)

    async def test_choice_spends_one_request_across_all_organizers(self):
        sent = []

        class Transport:
            async def send_text(self, **kwargs):
                sent.append(kwargs)
                return 32

            async def read_text(self, **kwargs):
                return ObservedText(-123, 32, CHOICE_DRAFT['text'], None, True)

        record = owner._draft(json.dumps(CHOICE_DRAFT).encode(), issued_at=1000, ttl_seconds=120)
        first = owner.bind_approval(record, -123, record.text, None)
        second = owner.bind_approval(record, -124, record.text, None)
        self.store.import_approval(first)
        with self.assertRaisesRegex(ApprovedTextDenied, 'owner_approval_conflict'):
            self.store.import_approval(second)
        service = ApprovedTextService(self.store, Transport())
        payload = {'request_id': record.request_id, 'chat_id': first.chat_id, 'text': record.text}
        receipt = await service.redeem_peer('dot', **payload)
        self.assertEqual(receipt['status'], 'delivered_verified')
        with self.assertRaisesRegex(ApprovedTextDenied, 'owner_approval_conflict'):
            self.store.import_approval(second)
        self.assertEqual(await service.redeem_peer('dot', **payload), receipt)
        self.assertEqual(sent, [{'chat_id': -123, 'text': record.text, 'reply_to': None}])


if __name__ == '__main__':
    unittest.main()
