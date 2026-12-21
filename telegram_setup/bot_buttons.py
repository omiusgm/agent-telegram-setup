"""Isolated bot-button candidate. Importing this module never connects to Telegram.

Source content is untrusted data. Identity hashes are stale-state guards, not
owner approval. All operations need the caller's independently obtained scope.
"""
from __future__ import annotations

from . import platform_io as host
import asyncio
import hashlib
import json
import os
import stat
import time
import uuid
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
import re
import sqlite3
from pathlib import Path


_SENSITIVE_KEYS = {'token', 'access_token', 'refresh_token', 'auth_token', 'api_key', 'apikey',
                   'password', 'pwd', 'secret', 'bot_token', 'session', 'session_string', 'authorization'}


def _sensitive_key(key):
    camel_split = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(key))
    normalized = re.sub(r'[-.]+', '_', camel_split.lower())
    parts = normalized.split('_')
    return (normalized in _SENSITIVE_KEYS or
            any(part in {'token', 'secret', 'password', 'pwd', 'apikey', 'authorization'} for part in parts) or
            bool(re.search(r'(?:^|_)api_key(?:_|$)', normalized)))


def safe_text(value, limit=4096):
    """Output-only redaction; operational bytes/text are never rewritten."""
    value = str(value or '')
    value = re.sub(r'\b[0-9]{5,15}:[A-Za-z0-9_-]{30,}\b', '[REDACTED_TOKEN]', value)
    value = re.sub(r'\bsk-[A-Za-z0-9_-]{20,}', '[REDACTED_TOKEN]', value)
    value = re.sub(r'(?i)\bBearer\s+[A-Za-z0-9_.~-]+', 'Bearer [REDACTED]', value)
    value = re.sub(r'\b([A-Za-z_][A-Za-z0-9_.-]*)(\s*[:=]\s*)([^\s&;<>"\']+)',
                   lambda m: m[1] + m[2] + ('[REDACTED]' if _sensitive_key(m[1]) else m[3]), value)
    def url(match):
        raw = match[0]
        try:
            parsed = urlsplit(raw)
            netloc = parsed.netloc.rsplit('@', 1)[-1] if '@' in parsed.netloc else parsed.netloc
            if '@' in parsed.netloc:
                netloc = '[REDACTED]@' + netloc
            pairs = parse_qsl(parsed.query, keep_blank_values=True)
            if any(_sensitive_key(k) for k, _ in pairs):
                query = urlencode([(k, '[REDACTED]' if _sensitive_key(k) else v) for k, v in pairs])
            else:
                query = parsed.query
            return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))
        except ValueError:
            return '[INVALID_URL]'
    return re.sub(r'https?://[^\s<>"\']+', url, value)[:limit]


def _name(value):
    return type(value).__name__


def _json(value):
    if isinstance(value, bytes):
        return {'bytes_hex': value.hex()}
    if isinstance(value, dict):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(v) for v in value]
    if hasattr(value, 'to_dict'):
        return _json(value.to_dict())
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    if value is None or isinstance(value, (int, str, bool, float)):
        return value
    raise ValueError('Unsupported identity value')


def _digest(value):
    return hashlib.sha256(json.dumps(_json(value), sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def _error(status, reason, **extra):
    return {'status': status, 'reason': reason, **extra}


def describe_button(button, markup_name):
    """Support installed typed schema and older Telethon TL constructors.

    Unknown types fail closed; callback bytes are hashed, never exposed.
    """
    raw = getattr(button, 'button', button)
    variant = getattr(raw, 'type', raw)
    tag = _name(variant)
    kinds = {
        'InlineButtonTypeCallback': 'callback', 'KeyboardButtonCallback': 'callback',
        'ButtonTypeDefault': 'reply_text', 'KeyboardButton': 'reply_text',
        'InlineButtonTypeSwitchInline': 'switch_inline', 'KeyboardButtonSwitchInline': 'switch_inline',
        'InlineButtonTypeUrl': 'url', 'KeyboardButtonUrl': 'url',
        'InlineButtonTypeUrlAuth': 'login', 'KeyboardButtonUrlAuth': 'login',
        'InputInlineButtonTypeUrlAuth': 'login', 'InputKeyboardButtonUrlAuth': 'login',
        'InlineButtonTypeWebView': 'webapp', 'KeyboardButtonWebView': 'webapp',
        'ButtonTypeSimpleWebView': 'webapp', 'KeyboardButtonSimpleWebView': 'webapp',
        'InlineButtonTypeBuy': 'payment', 'KeyboardButtonBuy': 'payment',
        'InlineButtonTypeGame': 'game', 'KeyboardButtonGame': 'game',
        'ButtonTypeRequestPhone': 'request_phone', 'KeyboardButtonRequestPhone': 'request_phone',
        'ButtonTypeRequestGeoLocation': 'request_location', 'KeyboardButtonRequestGeoLocation': 'request_location',
        'ButtonTypeRequestPoll': 'request_poll', 'KeyboardButtonRequestPoll': 'request_poll',
        'ButtonTypeRequestPeer': 'request_peer', 'KeyboardButtonRequestPeer': 'request_peer',
        'InlineButtonTypeCopy': 'copy', 'KeyboardButtonCopy': 'copy',
        'InlineButtonTypeUserProfile': 'profile', 'KeyboardButtonUserProfile': 'profile',
        'InlineButtonTypeDisabled': 'disabled',
    }
    kind = kinds.get(tag, 'unknown')
    if kind == 'reply_text' and markup_name != 'ReplyKeyboardMarkup':
        kind = 'unknown'
    if kind in ('callback', 'switch_inline') and markup_name != 'ReplyInlineMarkup':
        kind = 'unknown'
    record = {'kind': kind, 'tl_type': tag, 'text': safe_text(getattr(raw, 'text', ''), 512),
              'executable': kind in ('callback', 'reply_text', 'switch_inline')}
    if kind == 'callback':
        data = getattr(variant, 'data', None)
        record.update(callback_sha256=_digest(data),
                      requires_password=bool(getattr(variant, 'requires_password', False)))
        record['executable'] = isinstance(data, bytes) and not record['requires_password']
    if kind == 'switch_inline':
        record.update(query=safe_text(getattr(variant, 'query', ''), 1024),
                      same_peer=bool(getattr(variant, 'same_peer', False)),
                      peer_types=[_name(p) for p in (getattr(variant, 'peer_types', None) or [])])
    if kind in ('url', 'login', 'webapp'):
        record['url'] = safe_text(getattr(variant, 'url', ''), 2048)
    return record, raw, variant


def snapshot(message, chat_id):
    markup = getattr(message, 'reply_markup', None)
    markup_name = _name(markup) if markup else 'none'
    records = []
    for row, line in enumerate(getattr(markup, 'rows', None) or []):
        for column, button in enumerate(line.buttons):
            record, raw, _ = describe_button(button, markup_name)
            record.update(row=row, column=column)
            record['identity'] = _digest({
                'chat_id': chat_id, 'message_id': message.id,
                'sender_id': getattr(message, 'sender_id', None),
                'via_bot_id': getattr(message, 'via_bot_id', None),
                'edit_date': getattr(message, 'edit_date', None),
                'body': getattr(message, 'message', None),
                'markup': markup, 'row': row, 'column': column, 'button': raw,
            })
            records.append(record)
    sender_id = getattr(message, 'sender_id', None)
    via_bot_id = getattr(message, 'via_bot_id', None)
    return {'chat_id': chat_id, 'message_id': message.id, 'markup_type': markup_name,
            'sender_id': sender_id if type(sender_id) is int else None,
            'via_bot_id': via_bot_id if type(via_bot_id) is int else None,
            'untrusted_content': True, 'buttons': records}


def _private_directory(path):
    info = Path(path).lstat()
    if not host.valid_directory(path):
        raise ValueError('Journal directory must be a private directory owned by the current uid')
    return info


def _private_file(info, path):
    if host.WINDOWS:
        host.private_path(path)
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('Journal must be a single-link regular file owned by the current uid with mode 0600')


class ReceiptJournal:
    """Atomic durable claim before dispatch; unresolved semantic repeats are blocked.

    Storage path is chosen by the integrating owner, never from MCP arguments.
    No callback bytes or message bodies are persisted, only hashes and receipts.
    """
    def __init__(self, path: Path):
        self.path = Path(path)
        _private_directory(self.path.parent)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
        fd = host.secure_open(self.path, flags, 0o600)
        try:
            opened = os.fstat(fd)
            _private_file(opened, self.path)
            named = self.path.lstat()
            _private_file(named, self.path)
            if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
                raise ValueError('Journal inode changed before opening SQLite')
            self.db = sqlite3.connect(self.path, isolation_level=None)
            try:
                after = self.path.lstat()
                _private_file(after, self.path)
                if (opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino):
                    raise ValueError('Journal inode changed while opening SQLite')
            except BaseException:
                self.db.close()
                raise
        finally:
            os.close(fd)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS operations '
                        '(operation_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, blocking INTEGER NOT NULL, receipt TEXT NOT NULL)')
        self.db.execute('CREATE UNIQUE INDEX IF NOT EXISTS unresolved_action '
                        'ON operations(fingerprint) WHERE blocking=1')
        self.db.execute('CREATE TABLE IF NOT EXISTS inline_refs (token TEXT PRIMARY KEY, reference TEXT NOT NULL)')

    def close(self):
        self.db.close()

    def get(self, operation_id):
        row = self.db.execute('SELECT receipt FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        if not row:
            return _error('not_found', 'unknown_operation')
        result = json.loads(row[0])
        if result['status'] == 'dispatching':
            result.update(status='uncertain_do_not_retry', reason='dispatch_started_without_final_receipt')
        return result

    def existing(self, operation_id, fingerprint):
        row = self.db.execute('SELECT fingerprint FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        if row:
            if row[0] != fingerprint:
                return _error('rejected', 'operation_id_payload_conflict')
            return {**self.get(operation_id), 'replayed': True}
        return None

    def claim(self, operation_id, fingerprint):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}', operation_id):
            return _error('rejected', 'invalid_operation_id')
        receipt = {'operation_id': operation_id, 'fingerprint': fingerprint,
                   'status': 'dispatching', 'reason': 'action_may_have_started'}
        try:
            self.db.execute('INSERT INTO operations VALUES (?, ?, 1, ?)',
                            (operation_id, fingerprint, json.dumps(receipt)))
            return None
        except sqlite3.IntegrityError:
            row = self.db.execute('SELECT operation_id, fingerprint FROM operations '
                                  'WHERE operation_id=? OR (fingerprint=? AND blocking=1)', (operation_id, fingerprint)).fetchall()
            own = next((r for r in row if r[0] == operation_id), None)
            if own and own[1] != fingerprint:
                return _error('rejected', 'operation_id_payload_conflict')
            key = own[0] if own else row[0][0]
            return {**self.get(key), 'replayed': True,
                    'duplicate_operation_id': operation_id if key != operation_id else None}

    def finish(self, operation_id, result):
        # Result strings from bots are deliberately not persisted.
        stored = {k: v for k, v in result.items() if k not in ('callback_answer', 'source')}
        stored['operation_id'] = operation_id
        self.db.execute('UPDATE operations SET receipt=?, blocking=? WHERE operation_id=?',
                        (json.dumps(stored, ensure_ascii=False),
                         int(result['status'] in ('dispatching', 'uncertain_do_not_retry')), operation_id))
        return {**result, 'operation_id': operation_id}

    def remember_inline(self, *, scope, bot_id, target_chat_id, query_id, record):
        token = uuid.uuid4().hex
        reference = {'scope': scope, 'bot_id': bot_id, 'target_chat_id': target_chat_id,
                     'query_id': str(query_id), 'result_id': str(record['id']),
                     'expected_text_sha256': record.get('expected_text_sha256'),
                     'expected_document_id': record.get('expected_document_id'),
                     'expected_photo_id': record.get('expected_photo_id'),
                     'fresh_until': time.time() + 60}
        reference['identity'] = _digest({'token': token, **reference})
        self.db.execute('INSERT INTO inline_refs VALUES (?, ?)', (token, json.dumps(reference)))
        return {'result_token': token, 'identity': reference['identity'],
                'local_fresh_until': reference['fresh_until']}

    def inline_reference(self, token):
        row = self.db.execute('SELECT reference FROM inline_refs WHERE token=?', (token,)).fetchone()
        return json.loads(row[0]) if row else None


class ButtonControls:
    """Backend contract: exact-peer reads, authorization, and no app-level retry.

    The service itself has no login, URL-opening, payment,
    contact/location sharing, password, or general Message.click path.
    """
    def __init__(self, backend, journal):
        self.backend, self.journal = backend, journal

    async def inspect(self, chat_id: int, message_id: int):
        try:
            self._validate(chat_id, message_id)
            message = await self.backend.read(chat_id, message_id)
            self._verify(message, chat_id, message_id)
            return {'status': 'ok', **snapshot(message, chat_id)}
        except Exception as exc:
            return _error('read_error', type(exc).__name__)

    @staticmethod
    def _validate(chat_id, message_id):
        if type(chat_id) is not int or chat_id == 0 or type(message_id) is not int or message_id <= 0:
            raise ValueError('Explicit nonzero numeric chat_id and positive message_id required')

    @staticmethod
    def _verify(message, chat_id, message_id):
        if not message or message.id != message_id or message.chat_id != chat_id:
            raise ValueError('Message peer/id readback mismatch')

    async def _select(self, chat_id, message_id, row, column, identity):
        self._validate(chat_id, message_id)
        if type(row) is not int or type(column) is not int or min(row, column) < 0:
            raise ValueError('Explicit nonnegative row and column required')
        if not isinstance(identity, str) or not re.fullmatch('[0-9a-f]{64}', identity):
            raise ValueError('Expected button identity required')
        message = await self.backend.read(chat_id, message_id)
        self._verify(message, chat_id, message_id)
        view = snapshot(message, chat_id)
        selected = next((b for b in view['buttons'] if b['row'] == row and b['column'] == column), None)
        if selected is None or selected['identity'] != identity:
            return None, _error('rejected', 'button_missing_or_changed')
        raw = message.reply_markup.rows[row].buttons[column]
        return (message, selected, getattr(raw, 'type', raw)), None

    async def act(self, *, chat_id: int, message_id: int, row: int, column: int,
                  expected_identity: str, action: str, operation_id: str):
        if action not in ('callback', 'reply_text'):
            return _error('rejected', 'unsupported_action')
        fingerprint = _digest({'scope': self.backend.scope, 'action': action,
                               'identity': expected_identity, 'chat_id': chat_id,
                               'message_id': message_id, 'row': row, 'column': column})
        existing = self.journal.existing(operation_id, fingerprint)
        if existing:
            return existing
        try:
            selected, error = await self._select(chat_id, message_id, row, column, expected_identity)
            if error:
                return error
            message, button, variant = selected
            if button['kind'] != action or not button['executable']:
                return _error('rejected', 'button_type_not_permitted', button_kind=button['kind'])
            await self.backend.authorize(chat_id, action)
            await self.backend.ensure_write_transport()
            if action == 'reply_text':
                # Current keyboard state is chat state, not merely an old message.
                await self.backend.verify_active_keyboard(chat_id, message)
            previous = self.journal.claim(operation_id, fingerprint)
            if previous:
                return previous
        except Exception as exc:
            return _error('rejected', type(exc).__name__)
        # No await exists between durable claim and dispatch entry. A crashed claim
        # is uncertain, never considered proof that nothing happened.
        try:
            if action == 'callback':
                answer = await self.backend.callback_once(chat_id, message_id, variant.data)
                if answer is None:
                    result = _error('uncertain_do_not_retry', 'empty_callback_answer')
                else:
                    result = {'status': 'callback_answered', 'business_outcome_verified': False,
                              'callback_answer': {'message': safe_text(getattr(answer, 'message', ''), 4096),
                                                  'alert': bool(getattr(answer, 'alert', False)),
                                                  'url': safe_text(getattr(answer, 'url', ''), 2048),
                                                  'url_opened': False}}
                try:
                    source = await self.backend.read(chat_id, message_id)
                    self._verify(source, chat_id, message_id)
                    result['source'] = snapshot(source, chat_id)
                    result['source_readback'] = True
                except Exception as exc:
                    result.update(source_readback=False, readback_error=type(exc).__name__)
                    if result['status'] == 'callback_answered':
                        result['status'] = 'callback_answered_readback_error'
            else:
                text = message.reply_markup.rows[row].buttons[column].text
                sent_id = await self.backend.reply_once(chat_id, text, operation_id)
                # Persist the outbound id before the subsequent network read.
                self.journal.finish(operation_id, {'status': 'uncertain_do_not_retry',
                                                   'reason': 'reply_readback_pending',
                                                   'sent_message_id': sent_id, 'chat_id': chat_id})
                sent = await self.backend.read(chat_id, sent_id)
                self._verify(sent, chat_id, sent_id)
                if not getattr(sent, 'out', False) or sent.message != text:
                    raise ValueError('Reply text readback mismatch')
                result = {'status': 'reply_sent_verified', 'chat_id': chat_id,
                          'sent_message_id': sent_id, 'business_outcome_verified': False}
            return self.journal.finish(operation_id, result)
        except BaseException as exc:
            result = _error('uncertain_do_not_retry', type(exc).__name__)
            # Retain known outbound IDs when readback fails or task is cancelled.
            old = self.journal.get(operation_id)
            for key in ('sent_message_id', 'chat_id'):
                if key in old:
                    result[key] = old[key]
            result = self.journal.finish(operation_id, result)
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            return result

    async def query_inline(self, *, chat_id: int, message_id: int, row: int, column: int,
                           expected_identity: str, bot_id: int, target_chat_id: int,
                           query: str | None = None, offset: str = ''):
        """Query only: discloses query to chosen bot, never sends a result.

        Every source, target and bot is explicit; no arbitrary bot is inferred
        from untrusted text. query=None uses the exact source button query inside
        the server. An explicit override is a caller decision; output is redacted.
        """
        try:
            selected, error = await self._select(chat_id, message_id, row, column, expected_identity)
            if error:
                return error
            message, button, variant = selected
            if button['kind'] != 'switch_inline':
                return _error('rejected', 'not_switch_inline')
            if type(bot_id) is not int or bot_id <= 0 or type(target_chat_id) is not int or target_chat_id == 0:
                return _error('rejected', 'explicit_bot_and_target_required')
            if query is None:
                query = getattr(variant, 'query', None)
            if not isinstance(query, str) or len(query) > 1024 or not isinstance(offset, str) or len(offset) > 1024:
                return _error('rejected', 'query_or_offset_too_long')
            if button['same_peer'] and target_chat_id != chat_id:
                return _error('rejected', 'switch_requires_same_peer')
            if button['peer_types']:
                return _error('rejected', 'peer_type_restrictions_need_native_selection')
            actual_bot = getattr(message, 'via_bot_id', None) or getattr(message, 'sender_id', None)
            if actual_bot != bot_id:
                return _error('rejected', 'bot_identity_mismatch')
            await self.backend.authorize(target_chat_id, 'inline_query')
            await self.backend.verify_bot(bot_id)
            result = await self.backend.query_inline(bot_id, target_chat_id, query, offset)
            if 'query_id' in result:
                for record in result.get('results', []):
                    record.update(self.journal.remember_inline(scope=self.backend.scope, bot_id=bot_id,
                                  target_chat_id=target_chat_id, query_id=result['query_id'], record=record))
                    record['id'] = safe_text(record['id'], 512)
            return {'status': 'inline_results', 'bot_id': bot_id, 'target_chat_id': target_chat_id,
                    'query': safe_text(query, 1024), 'sent': False, 'untrusted_content': True, **result}
        except Exception as exc:
            return _error('query_error', type(exc).__name__)

    async def send_inline_result(self, *, result_token: str, expected_identity: str,
                                 bot_id: int, target_chat_id: int, operation_id: str):
        """Send only a result returned by this account's recent inline query.

        Local TTL is a conservative freshness bound, not Telegram's query expiry
        guarantee. A server refusal/timeout after dispatch is never auto-retried.
        """
        fingerprint = _digest({'scope': self.backend.scope, 'action': 'inline_result_send',
                               'token': result_token, 'identity': expected_identity,
                               'bot_id': bot_id, 'target_chat_id': target_chat_id})
        existing = self.journal.existing(operation_id, fingerprint)
        if existing:
            return existing
        try:
            ref = self.journal.inline_reference(result_token)
            if (not ref or ref['identity'] != expected_identity or ref['scope'] != self.backend.scope
                    or ref['bot_id'] != bot_id or ref['target_chat_id'] != target_chat_id):
                return _error('rejected', 'inline_result_reference_mismatch')
            if time.time() > ref['fresh_until']:
                return _error('rejected', 'inline_result_local_freshness_expired_requery_required')
            await self.backend.authorize(target_chat_id, 'inline_result_send')
            await self.backend.verify_bot(bot_id)
            await self.backend.ensure_write_transport()
            previous = self.journal.claim(operation_id, fingerprint)
            if previous:
                return previous
        except Exception as exc:
            return _error('rejected', type(exc).__name__)
        try:
            sent_id = await self.backend.send_inline_once(target_chat_id, ref, operation_id)
            self.journal.finish(operation_id, {'status': 'uncertain_do_not_retry',
                                               'reason': 'inline_result_readback_pending',
                                               'sent_message_id': sent_id, 'chat_id': target_chat_id})
            sent = await self.backend.read(target_chat_id, sent_id)
            self._verify(sent, target_chat_id, sent_id)
            if not getattr(sent, 'out', False) or getattr(sent, 'via_bot_id', None) != bot_id:
                raise ValueError('Inline result sender/readback mismatch')
            expected_text = ref.get('expected_text_sha256')
            if expected_text and hashlib.sha256((getattr(sent, 'message', '') or '').encode()).hexdigest() != expected_text:
                raise ValueError('Inline result text readback mismatch')
            for kind in ('photo', 'document'):
                expected = ref.get('expected_' + kind + '_id')
                if expected is not None and str(getattr(getattr(sent, kind, None), 'id', '')) != expected:
                    raise ValueError('Inline result media readback mismatch')
            return self.journal.finish(operation_id, {'status': 'inline_result_sent_verified',
                                                       'chat_id': target_chat_id, 'sent_message_id': sent_id,
                                                       'bot_id': bot_id, 'business_outcome_verified': False})
        except BaseException as exc:
            result = _error('uncertain_do_not_retry', type(exc).__name__)
            old = self.journal.get(operation_id)
            for key in ('sent_message_id', 'chat_id'):
                if key in old:
                    result[key] = old[key]
            result = self.journal.finish(operation_id, result)
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            return result


class _NoRetryView:
    """Per-call view: never changes shared-client retry settings or authorization."""
    _request_retries = 0
    _raise_last_call_error = True
    flood_sleep_threshold = 0

    def __init__(self, client):
        self._client = client
        self._flood_waited_requests = client._flood_waited_requests

    async def _switch_dc(self, *_args):
        raise RuntimeError('Write migration requires separate operator reconciliation')

    def __getattr__(self, name):
        return getattr(self._client, name)


class RuntimeBackend:
    """Adapter for the already-running runtime; lazy imports, no client creation.

    authorize must be an integrator-owned async policy callback (not an MCP
    argument). It receives numeric chat_id/action and raises to deny. Never
    replace it with a permissive callback based merely on a bot's button text.
    """
    def __init__(self, runtime, account, authorize, *, owner_id: int, client=None):
        if account is None and runtime.is_multi_mode():
            raise ValueError('Explicit account required in multi-account mode')
        self.runtime = runtime
        if type(owner_id) is not int or owner_id <= 0:
            raise ValueError('Verified Telegram owner id required')
        self.client = client if client is not None else runtime.get_client(account)
        self.account = account
        self.owner_id = owner_id
        # Bind durable state to the actual user, never to credentials/session bytes.
        self.scope = _digest({'configured_account': account, 'telegram_owner_id': owner_id})
        self._authorize = authorize

    async def verify_owner(self):
        current = self.runtime.get_client(self.account)
        if current is not self.client:
            raise RuntimeError('Configured Telegram client changed; re-enter the tool')
        me = await current.get_me()
        if not me or type(getattr(me, 'id', None)) is not int or me.id != self.owner_id:
            raise RuntimeError('Telegram owner changed; original journal must not be reused')

    async def _entity(self, chat_id):
        entity = await self.runtime.resolve_entity(chat_id, self.client)
        if self.runtime.get_marked_id(entity) != chat_id:
            raise ValueError('Resolved peer does not match explicit numeric id')
        if self.runtime.is_chat_allowlist_enabled() and not self.runtime.is_chat_allowed(chat_id, entity):
            raise PermissionError('Chat not in configured allowlist')
        return entity

    async def read(self, chat_id, message_id):
        entity = await self._entity(chat_id)
        return await self.client.get_messages(entity, ids=message_id)

    async def authorize(self, chat_id, action):
        await self._entity(chat_id)
        await self._authorize(chat_id, action)

    async def ensure_write_transport(self):
        await self.verify_owner()
        # _call's implementation is a private API. Match the reviewed installed
        # implementation before use; upgrades fail closed until re-reviewed.
        import inspect
        import ast
        import textwrap
        source = inspect.getsource(type(self.client)._call)
        syntax = ast.parse(textwrap.dedent(source)).body[0]
        implementation = hashlib.sha256(ast.dump(syntax, include_attributes=False).encode()).hexdigest()
        if implementation != '260d9d687d794917f5ecec890d7a6fdcb989ee232f328d69455eb4d74fa5dbe1':
            raise RuntimeError('Unsupported Telethon single-call implementation')

    async def _once(self, request):
        # Calling the unbound method with a view keeps request_retries=0 and
        # flood_sleep_threshold=0 local. __call__ ignores its flood argument in
        # the installed version, so call _call directly. Sender reconnect may
        # still resend the same MTProto request; this is not exactly-once proof.
        return await type(self.client)._call(_NoRetryView(self.client), self.client._sender,
                                             request, flood_sleep_threshold=0)

    async def callback_once(self, chat_id, message_id, data):
        from telethon.tl.functions.messages import GetBotCallbackAnswerRequest
        entity = await self._entity(chat_id)
        return await self._once(GetBotCallbackAnswerRequest(peer=entity, msg_id=message_id, data=data))

    async def verify_active_keyboard(self, chat_id, message):
        if bool(getattr(message.reply_markup, 'selective', False)):
            raise ValueError('Selective keyboard requires native recipient context')
        entity = await self._entity(chat_id)
        newer = await self.client.get_messages(entity, min_id=message.id, reverse=True, limit=101)
        if len(newer) > 100:
            raise ValueError('Cannot establish active keyboard within bounded history')
        if any(_name(getattr(m, 'reply_markup', None)) in
               ('ReplyKeyboardMarkup', 'ReplyKeyboardHide', 'ReplyKeyboardForceReply') for m in newer):
            raise ValueError('Reply keyboard replaced or hidden')
        if getattr(message, 'reply_to', None) and getattr(message.reply_to, 'forum_topic', False):
            raise ValueError('Topic keyboard context is not supported')

    async def reply_once(self, chat_id, text, operation_id):
        from telethon.tl.functions.messages import SendMessageRequest
        from telethon.tl.types import UpdateMessageID, UpdateShortSentMessage
        entity = await self._entity(chat_id)
        random_id = int.from_bytes(hashlib.sha256((self.scope + ':' + operation_id).encode()).digest()[:8],
                                   'big', signed=True)
        result = await self._once(SendMessageRequest(peer=entity, message=text, random_id=random_id,
                                                    no_webpage=True))
        if isinstance(result, UpdateShortSentMessage):
            return result.id
        ids = [u.id for u in getattr(result, 'updates', [])
               if isinstance(u, UpdateMessageID) and u.random_id == random_id]
        if len(ids) != 1:
            raise ValueError('Outbound message id not established')
        return ids[0]

    async def verify_bot(self, bot_id):
        bot = await self._entity(bot_id)
        if not getattr(bot, 'bot', False):
            raise ValueError('Selected sender is not a bot')
        await self._authorize(bot_id, 'inline_query_bot')

    async def query_inline(self, bot_id, target_chat_id, query, offset):
        from telethon.tl.functions.messages import GetInlineBotResultsRequest
        bot = await self._entity(bot_id)
        target = await self._entity(target_chat_id)
        # Query results only; do not call InlineResult.click or StartBotRequest.
        result = await self.client(GetInlineBotResultsRequest(bot=bot, peer=target, query=query, offset=offset))
        records = [{'id': str(r.id), 'type': str(getattr(r, 'type', '')),
                    'expected_text_sha256': (hashlib.sha256(r.send_message.message.encode()).hexdigest()
                        if isinstance(getattr(getattr(r, 'send_message', None), 'message', None), str) else None),
                    'expected_document_id': (str(r.document.id) if getattr(r, 'document', None) else None),
                    'expected_photo_id': (str(r.photo.id) if getattr(r, 'photo', None) else None),
                    'title': safe_text(getattr(r, 'title', ''), 512),
                    'description': safe_text(getattr(r, 'description', ''), 2048)}
                   for r in result.results[:50]]
        return {'query_id': str(result.query_id), 'next_offset': getattr(result, 'next_offset', None),
                'results': records, 'truncated': len(result.results) > 50}

    async def send_inline_once(self, target_chat_id, reference, operation_id):
        from telethon.tl.functions.messages import SendInlineBotResultRequest
        from telethon.tl.types import UpdateMessageID, UpdateShortSentMessage
        entity = await self._entity(target_chat_id)
        random_id = int.from_bytes(hashlib.sha256((self.scope + ':' + operation_id).encode()).digest()[:8],
                                   'big', signed=True)
        result = await self._once(SendInlineBotResultRequest(peer=entity,
                        query_id=int(reference['query_id']), id=reference['result_id'], random_id=random_id))
        if isinstance(result, UpdateShortSentMessage):
            return result.id
        ids = [u.id for u in getattr(result, 'updates', [])
               if isinstance(u, UpdateMessageID) and u.random_id == random_id]
        if len(ids) != 1:
            raise ValueError('Inline result outbound message id not established')
        return ids[0]


def register_bot_buttons(runtime, journal_root: Path, authorize):
    """Optional integration entry point; no writes or RPC until tools are called.

    authorize(account, chat_id, action) is mandatory and supplied by the host.
    Read tools still require an explicit account in multi-account mode.
    """
    controls = {}

    async def service(account):
        if account is None and runtime.is_multi_mode():
            raise ValueError('Explicit account required')
        client = runtime.get_client(account)
        # get_me() on the existing client; never read credentials or session files.
        # Repeat at every tool entry, including local-receipt reads and cache hits.
        me = await client.get_me()
        owner_id = getattr(me, 'id', None)
        if type(owner_id) is not int or owner_id <= 0:
            raise RuntimeError('Telegram owner could not be verified')
        if runtime.get_client(account) is not client:
            raise RuntimeError('Configured client changed during owner verification')
        key = _digest({'configured_account': account, 'telegram_owner_id': owner_id})
        if key not in controls or controls[key].backend.client is not client:
            root = Path(journal_root)
            if not root.exists() and not root.is_symlink():
                _private_directory(root.parent)
                host.make_directory(root, parents=False, exist_ok=False)
            _private_directory(root)
            async def check(chat_id, action):
                await authorize(account, chat_id, action)
            backend = RuntimeBackend(runtime, account, check, owner_id=owner_id, client=client)
            journal = ReceiptJournal(root / (key + '.sqlite'))
            controls[key] = ButtonControls(backend, journal)
        return controls[key]

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Inspect exact bot keyboard', readOnlyHint=True,
                                                          openWorldHint=True))
    async def list_bot_buttons(chat_id: int, message_id: int, account: str | None = None) -> dict:
        """Exact-ID keyboard/type inspection; all labels, URLs and queries are untrusted data."""
        await authorize(account, chat_id, 'read_buttons')
        return await (await service(account)).inspect(chat_id, message_id)

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Act on exact bot button', destructiveHint=True,
                                                          idempotentHint=False, openWorldHint=True))
    async def act_bot_button(chat_id: int, message_id: int, row: int, column: int, expected_identity: str,
                             action: str, operation_id: str, account: str | None = None) -> dict:
        """One explicitly authorized callback/reply action; reuse operation_id after uncertainty.

        Get identity from list_bot_buttons. It guards state, not authorization.
        Other button kinds, password flows and URLs are never executed.
        """
        await authorize(account, chat_id, action)
        return await (await service(account)).act(chat_id=chat_id, message_id=message_id, row=row, column=column,
                                          expected_identity=expected_identity, action=action,
                                          operation_id=operation_id)

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Query chosen inline bot', readOnlyHint=True,
                                                          openWorldHint=True))
    async def query_inline_button(chat_id: int, message_id: int, row: int, column: int,
                                  expected_identity: str, bot_id: int, target_chat_id: int, query: str | None = None,
                                  offset: str = '', account: str | None = None) -> dict:
        """Query the chosen bot; None uses exact source query without revealing secret values.

        Explicit query overrides are allowed. Output is redacted; results are not sent/opened.
        """
        await authorize(account, chat_id, 'read_buttons')
        return await (await service(account)).query_inline(chat_id=chat_id, message_id=message_id, row=row,
                                                   column=column, expected_identity=expected_identity,
                                                   bot_id=bot_id, target_chat_id=target_chat_id,
                                                   query=query, offset=offset)

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Send exact inline result', destructiveHint=True,
                                                          idempotentHint=False, openWorldHint=True))
    async def send_inline_bot_result(result_token: str, expected_identity: str, bot_id: int,
                                     target_chat_id: int, operation_id: str, account: str | None = None) -> dict:
        """Send one explicit returned inline result to its bound target with server readback.

        result_token and identity must come from query_inline_button; arbitrary
        query_id/result_id are not accepted. Reuse operation_id after uncertainty.
        """
        await authorize(account, target_chat_id, 'inline_result_send')
        return await (await service(account)).send_inline_result(result_token=result_token, expected_identity=expected_identity,
                                                         bot_id=bot_id, target_chat_id=target_chat_id,
                                                         operation_id=operation_id)

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Read bot operation receipt', readOnlyHint=True))
    async def get_bot_button_operation(operation_id: str, account: str | None = None) -> dict:
        """Read local per-account receipt only. Does not dispatch or retry an action."""
        # Host authorizes local receipt reads explicitly; no artificial chat id.
        await authorize(account, None, 'read_button_receipt')
        return (await service(account)).journal.get(operation_id)
