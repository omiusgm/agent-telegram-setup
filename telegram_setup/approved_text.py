"""Staged one-shot text approvals for the fixed `dot` profile.

An independently trusted local operator may call issue() after verifying the
current owner's exact approval. Never expose issue() as an agent tool or derive
approval from retrieved Telegram content. Authenticated profile selection and
destination grants belong to the caller. Same-UID access can bypass this store.
Importing this module registers nothing and creates no state.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
from typing import Protocol

from .private_state import secure_directory
from .sensitive_peer import is_sensitive_peer


AGENT = 'dot'
MAX_TTL_SECONDS = 300
UNCERTAIN = 'uncertain_do_not_retry'
VERIFIED = 'delivered_verified'


class ApprovedTextDenied(PermissionError):
    """A fixed reason code safe to return without revealing any stored text."""


@dataclass(frozen=True)
class ObservedText:
    chat_id: int
    message_id: int
    text: str
    reply_to: int | None
    outgoing: bool


@dataclass(frozen=True)
class _Approval:
    chat_id: int
    text: str
    reply_to: int | None


class TextTransport(Protocol):
    """Scoped transport. Send verbatim plain text, without parsing or retries."""

    async def send_text(self, *, chat_id: int, text: str, reply_to: int | None) -> int: ...

    async def read_text(self, *, chat_id: int, message_id: int) -> ObservedText: ...


def _request_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{8,128}', value):
        raise ApprovedTextDenied('invalid_request_id')


def _positive_id(value):
    return type(value) is int and 0 < value < 2**63


def _validate_text(text):
    if not isinstance(text, str) or not text.strip() or '\0' in text:
        raise ApprovedTextDenied('text_must_be_plain_1_to_4096_utf16_units')
    try:
        size = len(text.encode('utf-16-le')) // 2
    except UnicodeEncodeError:
        size = 4097
    if size > 4096:
        raise ApprovedTextDenied('text_must_be_plain_1_to_4096_utf16_units')


def _payload_fingerprint(chat_id, text, reply_to):
    if (type(chat_id) is not int or chat_id == 0 or not -(2**63) <= chat_id < 2**63
            or is_sensitive_peer(chat_id)):
        raise ApprovedTextDenied('invalid_or_restricted_chat_id')
    if reply_to is not None and not _positive_id(reply_to):
        raise ApprovedTextDenied('invalid_reply_to')
    _validate_text(text)
    return hashlib.sha256(json.dumps([chat_id, text, reply_to]).encode()).hexdigest()


def _outreach_child_id(task_id, chat_id):
    digest = hashlib.sha256(json.dumps([task_id, chat_id]).encode()).hexdigest()
    return 'outreach-' + digest


def _public_receipt(row, *, status=None):
    status = status or row['status']
    receipt = {
        'request_id': row['request_id'],
        'chat_id': row['chat_id'],
        'reply_to': row['reply_to'],
        'status': status,
        'readback_verified': status == VERIFIED,
    }
    if row['message_id'] is not None:
        receipt['message_id'] = row['message_id']
    return receipt


class ApprovedTextStore:
    """Private SQLite journal. Every claim commits before invoking transport."""

    def __init__(self, folder, *, clock=time.time):
        self.folder = secure_directory(folder)
        self.path = self.folder / 'approved-text.sqlite3'
        self.clock = clock
        with self._db() as db:
            db.execute('''
                CREATE TABLE IF NOT EXISTS approvals (
                    request_id TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    reply_to INTEGER,
                    text TEXT,
                    fingerprint TEXT NOT NULL,
                    issued_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    message_id INTEGER
                )
            ''')
            db.execute("""CREATE TABLE IF NOT EXISTS delegated_text_requests (
                request_id TEXT PRIMARY KEY REFERENCES approvals(request_id)
            )""")
            db.execute('CREATE INDEX IF NOT EXISTS approval_payload ON approvals(fingerprint, status)')
            db.execute('''
                CREATE TABLE IF NOT EXISTS outreach_tasks (
                    request_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    max_recipients INTEGER NOT NULL,
                    expires_at REAL NOT NULL
                )
            ''')
            db.execute('''
                CREATE TABLE IF NOT EXISTS outreach_recipients (
                    task_id TEXT NOT NULL REFERENCES outreach_tasks(request_id),
                    chat_id INTEGER NOT NULL,
                    request_id TEXT NOT NULL UNIQUE REFERENCES approvals(request_id),
                    PRIMARY KEY (task_id, chat_id)
                )
            ''')

    @contextmanager
    def _db(self):
        secure_directory(self.folder, create=False)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError('unsafe_approved_text_database')
        finally:
            os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                yield db

    def _now(self):
        now = self.clock()
        if not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ApprovedTextDenied('approval_clock_unavailable')
        return now

    @staticmethod
    def _row(db, agent, request_id):
        if agent != AGENT:
            raise ApprovedTextDenied('approval_profile_not_permitted')
        _request_id(request_id)
        row = db.execute('SELECT * FROM approvals WHERE request_id = ?', (request_id,)).fetchone()
        if row is None:
            raise ApprovedTextDenied('approval_not_found')
        return row

    @staticmethod
    def _check_prior_uncertain(db, fingerprint):
        if db.execute('SELECT 1 FROM approvals WHERE fingerprint = ? AND status = ? LIMIT 1',
                      (fingerprint, UNCERTAIN)).fetchone():
            raise ApprovedTextDenied('prior_matching_approval_uncertain')

    @staticmethod
    def _outreach_id_exists(db, request_id):
        return db.execute('''SELECT 1 FROM outreach_tasks WHERE request_id = ?
            UNION ALL SELECT 1 FROM outreach_recipients WHERE request_id = ? LIMIT 1''',
            (request_id, request_id)).fetchone() is not None

    def issue(self, *, request_id, chat_id, text, reply_to=None, ttl_seconds=120, delegated=False):
        """Reserve one exact payload. Only the authenticated service chooses its authority."""
        _request_id(request_id)
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
            raise ApprovedTextDenied('invalid_approval_expiry')
        fingerprint = _payload_fingerprint(chat_id, text, reply_to)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._outreach_id_exists(db, request_id):
                raise ApprovedTextDenied('outreach_request_id_conflict')
            existing = db.execute('SELECT * FROM approvals WHERE request_id = ?', (request_id,)).fetchone()
            if existing is not None:
                if delegated and self._is_delegated(db, request_id):
                    if fingerprint != existing['fingerprint']:
                        raise ApprovedTextDenied('approval_payload_mismatch')
                    return self._receipt_at(existing, self._now() if existing['status'] == 'approved' else None)
                raise ApprovedTextDenied('request_id_already_used')
            self._check_prior_uncertain(db, fingerprint)
            now = self._now()
            db.execute("UPDATE approvals SET status = 'expired', text = NULL "
                       "WHERE status = 'approved' AND (issued_at > ? OR expires_at <= ?)", (now, now))
            db.execute('''INSERT INTO approvals
                (request_id, chat_id, reply_to, text, fingerprint, issued_at, expires_at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'approved')''',
                (request_id, chat_id, reply_to, text, fingerprint, now, now + ttl_seconds))
            if delegated:
                db.execute('INSERT INTO delegated_text_requests VALUES (?)', (request_id,))
            return _public_receipt(self._row(db, AGENT, request_id))

    @staticmethod
    def _is_delegated(db, request_id):
        return db.execute('SELECT 1 FROM delegated_text_requests WHERE request_id = ?', (request_id,)).fetchone() is not None

    def is_delegated(self, request_id):
        with self._db() as db:
            return self._is_delegated(db, request_id)

    def import_approval(self, record):
        """Import a trusted operator record with its original absolute expiry."""
        from .owner_peer_approval import OwnerPeerApproval

        if not isinstance(record, OwnerPeerApproval):
            raise ApprovedTextDenied('owner_approval_record_required')
        fingerprint = record.fingerprint()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._outreach_id_exists(db, record.request_id):
                raise ApprovedTextDenied('outreach_request_id_conflict')
            row = db.execute('SELECT * FROM approvals WHERE request_id = ?', (record.request_id,)).fetchone()
            if row is not None:
                if self._is_delegated(db, record.request_id):
                    raise ApprovedTextDenied('owner_approval_conflict')
                if (row['fingerprint'] != fingerprint or row['issued_at'] != record.issued_at
                        or row['expires_at'] != record.expires_at):
                    raise ApprovedTextDenied('owner_approval_conflict')
                expired = self._expire_if_needed(db, row)
                return _public_receipt(row, status='expired' if expired else None)
            if not record.issued_at <= self._now() < record.expires_at:
                raise ApprovedTextDenied('owner_approval_expired')
            self._check_prior_uncertain(db, fingerprint)
            db.execute('''INSERT INTO approvals
                (request_id, chat_id, reply_to, text, fingerprint, issued_at, expires_at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'approved')''',
                (record.request_id, record.chat_id, record.reply_to, record.text, fingerprint,
                 record.issued_at, record.expires_at))
            return _public_receipt(self._row(db, AGENT, record.request_id))

    @staticmethod
    def _outreach_rows(db, task_id):
        return db.execute('''SELECT approvals.* FROM outreach_recipients
            JOIN approvals USING (request_id) WHERE outreach_recipients.task_id = ?
            ORDER BY outreach_recipients.chat_id''', (task_id,)).fetchall()

    def _outreach_receipt(self, task, rows):
        now = self._now() if any(row['status'] == 'approved' for row in rows) else None
        return {'request_id': task['request_id'], 'max_recipients': task['max_recipients'],
                'reserved_recipients': len(rows), 'expires_at': task['expires_at'],
                'chat_ids': [row['chat_id'] for row in rows],
                'receipts': [self._receipt_at(row, now) for row in rows]}

    def import_outreach_batch(self, record, chat_ids):
        """Bind the first set and return (created, receipt) after the transaction commits."""
        from .owner_peer_approval import InvalidOwnerApproval, OwnerPeerOutreachApproval

        if not isinstance(record, OwnerPeerOutreachApproval):
            raise ApprovedTextDenied('owner_outreach_record_required')
        try:
            record.validate()
        except InvalidOwnerApproval:
            raise ApprovedTextDenied('owner_approval_invalid') from None
        if not isinstance(chat_ids, (list, tuple)) or not 1 <= len(chat_ids) <= record.max_recipients:
            raise ApprovedTextDenied('invalid_outreach_recipient_count')
        if any(not _positive_id(chat_id) or is_sensitive_peer(chat_id) for chat_id in chat_ids):
            raise ApprovedTextDenied('invalid_or_restricted_chat_id')
        selected = sorted(set(chat_ids))
        if len(selected) != len(chat_ids):
            raise ApprovedTextDenied('duplicate_outreach_recipient')

        task_id = record.request_id
        fingerprint = hashlib.sha256(json.dumps([
            record.agent, task_id, record.purpose, record.text, record.max_recipients,
            record.issued_at, record.expires_at,
        ]).encode()).hexdigest()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            task = db.execute('SELECT * FROM outreach_tasks WHERE request_id = ?', (task_id,)).fetchone()
            if task is not None:
                if task['fingerprint'] != fingerprint:
                    raise ApprovedTextDenied('owner_approval_conflict')
                rows = self._outreach_rows(db, task_id)
                if [row['chat_id'] for row in rows] != selected:
                    raise ApprovedTextDenied('outreach_recipients_conflict')
                return False, self._outreach_receipt(task, rows)

            if not record.issued_at <= self._now() < record.expires_at:
                raise ApprovedTextDenied('owner_approval_expired')
            if db.execute('SELECT 1 FROM approvals WHERE request_id = ?', (task_id,)).fetchone():
                raise ApprovedTextDenied('outreach_request_id_conflict')
            db.execute('''INSERT INTO outreach_tasks (request_id, fingerprint, max_recipients, expires_at)
                          VALUES (?, ?, ?, ?)''', (task_id, fingerprint, record.max_recipients, record.expires_at))
            for chat_id in selected:
                child_id = _outreach_child_id(task_id, chat_id)
                if (self._outreach_id_exists(db, child_id)
                        or db.execute('SELECT 1 FROM approvals WHERE request_id = ?', (child_id,)).fetchone()):
                    raise ApprovedTextDenied('outreach_request_id_conflict')
                payload = _payload_fingerprint(chat_id, record.text, None)
                self._check_prior_uncertain(db, payload)
                db.execute('''INSERT INTO approvals
                    (request_id, chat_id, reply_to, text, fingerprint, issued_at, expires_at, status)
                    VALUES (?, ?, NULL, ?, ?, ?, ?, 'approved')''',
                    (child_id, chat_id, record.text, payload, record.issued_at, record.expires_at))
                db.execute('INSERT INTO outreach_recipients (task_id, chat_id, request_id) VALUES (?, ?, ?)',
                           (task_id, chat_id, child_id))
            task = db.execute('SELECT * FROM outreach_tasks WHERE request_id = ?', (task_id,)).fetchone()
            return True, self._outreach_receipt(task, self._outreach_rows(db, task_id))

    def outreach_receipt(self, agent, task_id):
        """Read the original bound batch and all receipts, even after expiry."""
        if agent != AGENT:
            raise ApprovedTextDenied('approval_profile_not_permitted')
        _request_id(task_id)
        with self._db() as db:
            db.execute('BEGIN')
            task = db.execute('SELECT * FROM outreach_tasks WHERE request_id = ?', (task_id,)).fetchone()
            if task is None:
                raise ApprovedTextDenied('approval_not_found')
            return self._outreach_receipt(task, self._outreach_rows(db, task_id))

    def _expire_if_needed(self, db, row):
        if row['status'] == 'approved' and not row['issued_at'] <= self._now() < row['expires_at']:
            db.execute("UPDATE approvals SET status = 'expired', text = NULL WHERE request_id = ?",
                       (row['request_id'],))
            return True
        return False

    @staticmethod
    def _receipt_at(row, now):
        expired = row['status'] == 'approved' and not row['issued_at'] <= now < row['expires_at']
        return _public_receipt(row, status='expired' if expired else None)

    def receipt(self, agent, request_id):
        with self._db() as db:
            row = self._row(db, agent, request_id)
            return self._receipt_at(row, self._now() if row['status'] == 'approved' else None)

    def _claim(self, agent, request_id, *, fingerprint=None):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db, agent, request_id)
            if (fingerprint is None and db.execute('SELECT 1 FROM outreach_recipients WHERE request_id = ?',
                                                   (request_id,)).fetchone()):
                raise ApprovedTextDenied('approval_payload_required')
            if fingerprint is not None and fingerprint != row['fingerprint']:
                raise ApprovedTextDenied('approval_payload_mismatch')
            if row['status'] != 'approved':
                return None, _public_receipt(row)
            if self._expire_if_needed(db, row):
                return None, _public_receipt(row, status='expired')
            self._check_prior_uncertain(db, row['fingerprint'])
            approval = _Approval(row['chat_id'], row['text'], row['reply_to'])
            # Clear the plain text from active state once the one-use claim is made.
            db.execute('UPDATE approvals SET status = ?, text = NULL WHERE request_id = ?',
                       (UNCERTAIN, request_id))
            return approval, _public_receipt(row, status=UNCERTAIN)

    def _record(self, request_id, message_id, *, verified=False):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            updated = db.execute('''UPDATE approvals SET status = ?, message_id = ?
                WHERE request_id = ? AND status = ? AND (message_id IS NULL OR message_id = ?)''',
                (VERIFIED if verified else UNCERTAIN, message_id, request_id, UNCERTAIN, message_id))
            if updated.rowcount != 1:
                raise RuntimeError('approved_text_claim_not_available')
            return _public_receipt(self._row(db, AGENT, request_id))


class ApprovedTextService:
    """Redeem a request ID using a server-injected scoped transport."""

    def __init__(self, store: ApprovedTextStore, transport: TextTransport):
        self.store = store
        self.transport = transport

    async def redeem(self, agent, request_id):
        """Legacy internal redemption when the caller provides only the ID."""
        return await self._redeem(agent, request_id)

    async def redeem_peer(self, agent, *, request_id, chat_id, text, reply_to=None):
        """Match the caller's exact payload to the approval and replay receipt."""
        fingerprint = _payload_fingerprint(chat_id, text, reply_to)
        return await self._redeem(agent, request_id, fingerprint=fingerprint)

    async def _redeem(self, agent, request_id, *, fingerprint=None):
        approval, receipt = self.store._claim(agent, request_id, fingerprint=fingerprint)
        if approval is None:
            return receipt
        try:
            message_id = await self.transport.send_text(chat_id=approval.chat_id, text=approval.text,
                                                        reply_to=approval.reply_to)
            if not _positive_id(message_id):
                return receipt
            receipt = self.store._record(request_id, message_id)
            observed = await self.transport.read_text(chat_id=approval.chat_id, message_id=message_id)
            if (isinstance(observed, ObservedText) and observed.outgoing is True
                    and type(observed.chat_id) is int and observed.chat_id == approval.chat_id
                    and type(observed.message_id) is int and observed.message_id == message_id
                    and type(observed.reply_to) is type(approval.reply_to) and observed.reply_to == approval.reply_to
                    and observed.text == approval.text):
                receipt = self.store._record(request_id, message_id, verified=True)
        except Exception:
            # Keep the durable claim on transport, readback, and persistence errors.
            # Cancellation also leaves it intact and propagates to the caller.
            pass
        return receipt
