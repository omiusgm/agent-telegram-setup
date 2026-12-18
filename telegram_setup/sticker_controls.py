"""Isolated candidate. No login, session loading, network work on import or CLI.

Inject a backend bound to the EXISTING shared account. Do not install automatically.
Metadata is untrusted content. Transport references never enter public results/ledger.
"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


def pack_name(value):
    if not isinstance(value, str):
        raise ValueError('Expected short name or exact t.me/addstickers URL')
    if '/' in value:
        parsed = urlsplit(value if '://' in value else 'https://' + value)
        if parsed.scheme != 'https' or parsed.netloc != 't.me' or parsed.query or parsed.fragment:
            raise ValueError('Expected exact https://t.me/addstickers/NAME')
        match = re.fullmatch(r'/addstickers/([A-Za-z0-9_]{1,64})/?', parsed.path)
        if not match:
            raise ValueError('Expected ordinary sticker pack URL')
        value = match[1]
    if not re.fullmatch(r'[A-Za-z0-9_]{1,64}', value):
        raise ValueError('Invalid pack short name')
    return value.lower()


def positive_id(value):
    if type(value) not in (int, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', str(value)):
        raise ValueError('Expected positive Telegram ID')
    result = int(value)
    if result >= 2**63:
        raise ValueError('Telegram ID out of range')
    return result


def marked_chat_id(value):
    """Exact signed 64-bit marked peer ID, never float/JS-number coercion."""
    if type(value) not in (int, str) or not re.fullmatch(r'-?[1-9][0-9]{0,18}', str(value)):
        raise ValueError('Expected nonzero signed decimal marked chat ID')
    result = int(value)
    if not -(2**63) <= result < 2**63:
        raise ValueError('Marked chat ID out of signed 64-bit range')
    return result


def safe_text(value):
    return ''.join(c for c in str(value) if c >= ' ' and c != '\x7f')[:256]


def metadata(result):
    """Whitelist output: never serialize raw TL objects, hash or file_reference."""
    meta = result.set
    mapping = {}
    for pack in getattr(result, 'packs', []) or []:
        for doc_id in pack.documents:
            mapping.setdefault(doc_id, []).append(safe_text(pack.emoticon))
    documents = []
    for index, doc in enumerate(result.documents, 1):
        attrs = getattr(doc, 'attributes', []) or []
        alt = next((safe_text(a.alt) for a in attrs if hasattr(a, 'alt')), '')
        mime = getattr(doc, 'mime_type', '')
        documents.append(dict(index=index, document_id=str(positive_id(doc.id)), emoji=mapping.get(doc.id, [alt]),
                              format={'image/webp': 'static', 'application/x-tgsticker': 'animated',
                                      'video/webm': 'video'}.get(mime, 'unsupported'),
                              mime_type=mime, thumbnail_available=bool(getattr(doc, 'thumbs', None))))
    return dict(pack_id=str(positive_id(meta.id)), title=safe_text(meta.title), short_name=meta.short_name,
                is_custom_emoji=bool(getattr(meta, 'emojis', False)),
                documents=documents, count=len(documents), untrusted_metadata=True)


class StickerControls:
    """Durable ledger for an explicitly selected user, bot, group/channel or self.

    Targets are pinned signed marked peer IDs; forum topics are unsupported.
    `allow_stickers_send` is an integration policy gate, not owner approval proof.
    """
    def __init__(self, backend, ledger_path, *, allow_stickers_send=False, preview_cache=None,
                 configured_file_root=None):
        self.backend = backend
        self.allow_stickers_send = allow_stickers_send
        self.path = Path(ledger_path)
        # Integrator-fixed directory inside the existing file root, never a tool argument.
        self.preview_cache = Path(preview_cache) if preview_cache else None
        if self.preview_cache is not None:
            if configured_file_root is None:
                raise ValueError('Existing configured file root required for persisted preview')
            file_root = Path(configured_file_root).resolve(strict=True)
            if file_root not in self.preview_cache.resolve().parents:
                raise ValueError('Preview cache must be inside the existing configured file root')
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if (self.path.parent.is_symlink() or self.path.parent.stat().st_uid != os.getuid()
                or self.path.parent.stat().st_mode & 0o077):
            raise ValueError('Ledger directory must be owner-only, owned by current user, and not a symlink')
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS operations (operation_id TEXT PRIMARY KEY, '
                       'fingerprint TEXT NOT NULL, delivery_key TEXT NOT NULL, payload TEXT NOT NULL, '
                       'random_id INTEGER NOT NULL, status TEXT NOT NULL, '
                       'message_id INTEGER, error_type TEXT)')
            self._migrate_delivery_index(db)

    @staticmethod
    def _migrate_delivery_index(db):
        """Called inside BEGIN IMMEDIATE; errors roll back DDL and preserve every row."""
        expected = [('operation_id', 'TEXT', 0, 1), ('fingerprint', 'TEXT', 1, 0),
                    ('delivery_key', 'TEXT', 1, 0), ('payload', 'TEXT', 1, 0),
                    ('random_id', 'INTEGER', 1, 0), ('status', 'TEXT', 1, 0),
                    ('message_id', 'INTEGER', 0, 0), ('error_type', 'TEXT', 0, 0)]
        actual = [(r['name'], r['type'].upper(), r['notnull'], r['pk'])
                  for r in db.execute('PRAGMA table_info(operations)')]
        if actual != expected:
            raise ValueError('Incompatible ledger schema; preserve ledger for review')
        invalid = db.execute("SELECT 1 FROM operations WHERE status NOT IN "
            "('prepared','sending','awaiting_readback','uncertain_do_not_retry','verified','cancelled') "
            "OR typeof(random_id)!='integer' OR random_id<=0 "
            "OR (message_id IS NOT NULL AND (typeof(message_id)!='integer' OR message_id<=0)) "
            "OR (status IN ('prepared','cancelled') AND message_id IS NOT NULL) "
            "OR (status IN ('verified','awaiting_readback') AND message_id IS NULL) LIMIT 1").fetchone()
        if invalid:
            raise ValueError('Incompatible ledger state; preserve ledger for review')
        old_sql = ("CREATE UNIQUE INDEX unresolved_delivery ON operations(delivery_key) "
                   "WHERE status != 'verified'")
        new_sql = ("CREATE UNIQUE INDEX unresolved_delivery ON operations(delivery_key) "
                   "WHERE status NOT IN ('verified','cancelled')")
        normalize = lambda sql: re.sub(r'\s+', '', sql).lower().replace('ifnotexists', '')
        existing = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='unresolved_delivery'").fetchone()
        if existing and normalize(existing['sql']) not in (normalize(old_sql), normalize(new_sql)):
            raise ValueError('Unrecognized delivery index; preserve ledger for review')
        if any(r['unique'] and r['origin'] == 'c' and r['name'] != 'unresolved_delivery'
               for r in db.execute('PRAGMA index_list(operations)')):
            raise ValueError('Unexpected unique ledger index; preserve ledger for review')
        duplicate = db.execute("SELECT delivery_key FROM operations WHERE status NOT IN ('verified','cancelled') "
                               "GROUP BY delivery_key HAVING COUNT(*)>1 LIMIT 1").fetchone()
        if duplicate:
            raise ValueError('Conflicting unresolved deliveries; preserve ledger for review')
        if existing and normalize(existing['sql']) == normalize(new_sql):
            return
        if existing:
            db.execute('DROP INDEX unresolved_delivery')
        db.execute(new_sql)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA synchronous=FULL')
        try:
            with db:
                yield db
        finally:
            db.close()

    async def read_pack(self, pack):
        return metadata(await self.backend.get_pack(pack_name(pack)))

    async def resolve_target(self, identifier):
        if isinstance(identifier, str) and identifier == 'Избранное':
            identifier = 'me'
        if identifier == 'me':
            pass
        elif isinstance(identifier, str) and identifier.startswith('@'):
            if not re.fullmatch(r'@[A-Za-z0-9_]{1,32}', identifier):
                raise ValueError('Expected exact @username, marked numeric chat ID or me')
        else:
            identifier = marked_chat_id(identifier)
        target = await self.backend.peer_target(identifier)
        actual_id = marked_chat_id(target['chat_id'])
        peer_type = target.get('peer_type')
        if peer_type not in ('user', 'group', 'channel'):
            raise ValueError('Unsupported peer type')
        if (peer_type == 'user') != (actual_id > 0):
            raise ValueError('Peer type and marked chat ID disagree')
        if target.get('forum'):
            raise ValueError('Forum targets/topics are unsupported by this candidate')
        if isinstance(identifier, int) and actual_id != identifier:
            raise ValueError('Resolved peer differs from pinned marked chat ID')
        if identifier == 'me':
            if peer_type != 'user' or target.get('is_self') is not True:
                raise ValueError('me must resolve to the current account itself')
        elif isinstance(identifier, str) and (target.get('username') or '').lower() != identifier[1:].lower():
            raise ValueError('Resolved peer username mismatch')
        return dict(chat_id=str(actual_id), username=safe_text(target.get('username') or ''),
                    peer_type=peer_type, bot=bool(target.get('bot')),
                    is_self=bool(target.get('is_self')))

    async def _document(self, pack, document_id):
        result = await self.backend.get_pack(pack)
        positive_id(result.set.id)
        if getattr(result.set, 'emojis', False) or getattr(result.set, 'masks', False):
            raise ValueError('Ordinary sticker pack required; emoji/masks unsupported')
        doc = next((d for d in result.documents if d.id == document_id), None)
        if doc is None:
            raise ValueError('Document not in the exact requested pack')
        if getattr(doc, 'mime_type', None) not in ('image/webp', 'application/x-tgsticker', 'video/webm'):
            raise ValueError('Unsupported sticker format')
        if not any(type(a).__name__ == 'DocumentAttributeSticker' for a in doc.attributes):
            raise ValueError('Document is not an ordinary sticker')
        return result, doc

    async def preview(self, pack, document_id):
        """Thumbnail only, in memory; no root changes or animated payload fallback."""
        _, doc = await self._document(pack_name(pack), positive_id(document_id))
        if not getattr(doc, 'thumbs', None):
            return dict(status='unavailable', reason='no_static_thumbnail')
        data = await self.backend.thumbnail(doc, max_bytes=512 * 1024)
        if not data or len(data) > 512 * 1024:
            return dict(status='unavailable', reason='missing_or_oversized_thumbnail')
        mime = ('image/jpeg' if data.startswith(b'\xff\xd8\xff') else
                'image/png' if data.startswith(b'\x89PNG\r\n\x1a\n') else
                'image/webp' if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP' else None)
        if mime is None:
            return dict(status='unavailable', reason='unsupported_thumbnail_encoding')
        response = dict(status='ready', document_id=str(doc.id), mime_type=mime, data=data,
                        sha256=hashlib.sha256(data).hexdigest())
        if self.preview_cache is not None:
            if self.preview_cache.is_symlink():
                raise ValueError('Preview cache must not be a symlink')
            self.preview_cache.mkdir(mode=0o700, parents=False, exist_ok=True)
            if self.preview_cache.stat().st_uid != os.getuid():
                raise ValueError('Preview cache must be owned by the current account')
            self.preview_cache.chmod(0o700)
            suffix = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp'}[mime]
            path = self.preview_cache / (str(doc.id) + '-' + response['sha256'] + suffix)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
            except FileExistsError:
                if path.is_symlink() or path.stat().st_uid != os.getuid() or path.read_bytes() != data:
                    raise ValueError('Preview cache collision')
                path.chmod(0o600)
            response['path'] = str(path.absolute())
        return response

    async def prepare(self, operation_id, pack, document_id, chat_id):
        if not isinstance(operation_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', operation_id):
            raise ValueError('Stable operation_id of 8..128 safe characters required')
        name, doc_id = pack_name(pack), positive_id(document_id)
        target = await self.resolve_target(chat_id)
        target_id = int(target['chat_id'])
        result, doc = await self._document(name, doc_id)
        payload = dict(account_scope=await self.backend.account_binding(), pack=name, pack_id=str(result.set.id),
                       document_id=str(doc_id), chat_id=str(target_id))
        body = json.dumps(payload, sort_keys=True, separators=(',', ':'))
        fingerprint = hashlib.sha256(body.encode()).hexdigest()
        # Pack rename/alternate source must not bypass an unresolved same-document send.
        delivery_key = hashlib.sha256(json.dumps(
            [payload['account_scope'], payload['chat_id'], payload['document_id']],
            separators=(',', ':')).encode()).hexdigest()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
            if old is not None:
                if old['fingerprint'] != fingerprint:
                    raise ValueError('Operation/payload already pinned; use original operation_id, never blind retry')
            else:
                unresolved = db.execute("SELECT operation_id FROM operations WHERE delivery_key=? AND status NOT IN ('verified','cancelled')",
                                        (delivery_key,)).fetchone()
                if unresolved:
                    raise ValueError('Unresolved payload already pinned; use original operation_id, never blind retry')
                db.execute('INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
                           (operation_id, fingerprint, delivery_key, body, secrets.randbits(63) or 1, 'prepared'))
        return dict(await self.receipt(operation_id), preview=next(d for d in metadata(result)['documents']
                                                           if d['document_id'] == str(doc.id)),
                    title=safe_text(result.set.title), target=target)

    async def receipt(self, operation_id):
        with self.db() as db:
            row = db.execute('SELECT * FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown operation_id')
        payload = json.loads(row['payload'])
        if payload['account_scope'] != await self.backend.account_binding():
            raise ValueError('Ledger belongs to a different shared account binding')
        return self._public_receipt(row)

    @staticmethod
    def _public_receipt(row):
        payload = json.loads(row['payload'])
        status = row['status']
        # A crash during sending cannot be distinguished from a delivered request.
        public_status = 'uncertain_do_not_retry' if status == 'sending' else status
        return dict(operation_id=row['operation_id'], fingerprint=row['fingerprint'], status=public_status,
                    chat_id=payload['chat_id'], document_id=payload['document_id'],
                    message_id=row['message_id'], readback=status == 'verified',
                    error_type=row['error_type'])

    async def cancel_prepared(self, operation_id):
        """Cancel a local preparation, never a Telegram message or external action.

        The existing account binding is checked by get_me (a read, possibly network).
        Record/status are re-read under the same write lock used by send claim.
        """
        account_scope = await self.backend.account_binding()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown operation_id')
            if json.loads(row['payload'])['account_scope'] != account_scope:
                raise ValueError('Ledger belongs to a different shared account binding')
            if row['status'] == 'cancelled' and row['message_id'] is None:
                return self._public_receipt(row)
            if row['status'] != 'prepared' or row['message_id'] is not None:
                raise ValueError('Only an unsent prepared operation can be cancelled')
            changed = db.execute("UPDATE operations SET status='cancelled' WHERE operation_id=? "
                                 "AND status='prepared' AND message_id IS NULL", (operation_id,)).rowcount
            if changed != 1:
                raise ValueError('Preparation already claimed; cancellation refused')
            row = db.execute('SELECT * FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
            return self._public_receipt(row)

    def _update(self, operation_id, status, message_id=None, error_type=None):
        with self.db() as db:
            db.execute('UPDATE operations SET status=?, message_id=COALESCE(?,message_id), error_type=? '
                       'WHERE operation_id=?', (status, message_id, error_type, operation_id))

    async def send(self, operation_id, confirmation_fingerprint):
        if not self.allow_stickers_send:
            raise PermissionError('Sending disabled by integration policy')
        receipt = await self.receipt(operation_id)
        if confirmation_fingerprint != receipt['fingerprint']:
            raise ValueError('Confirmation must match the exact prepared selection and destination')
        if receipt['status'] != 'prepared':
            return receipt
        with self.db() as db:
            row = db.execute('SELECT * FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        payload = json.loads(row['payload'])
        # All preflight checks are read-only; refresh references immediately before sending.
        target = await self.resolve_target(payload['chat_id'])
        if target['chat_id'] != payload['chat_id']:
            raise ValueError('Peer resolution changed; no send')
        result, doc = await self._document(payload['pack'], int(payload['document_id']))
        if str(result.set.id) != payload['pack_id']:
            raise ValueError('Pack identity changed; no send')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            claimed = db.execute("UPDATE operations SET status='sending' WHERE operation_id=? AND status='prepared'",
                                 (operation_id,)).rowcount
        if not claimed:
            return await self.receipt(operation_id)
        try:
            message_id = await self.backend.send_existing(int(payload['chat_id']), doc, row['random_id'])
            message_id = positive_id(message_id)
            self._update(operation_id, 'awaiting_readback', message_id)
            return await self.reconcile(operation_id)
        except BaseException as exc:
            self._update(operation_id, 'uncertain_do_not_retry', error_type=type(exc).__name__)
            if not isinstance(exc, Exception):
                raise
            return await self.receipt(operation_id)

    async def reconcile(self, operation_id):
        """Read only. Does not send, scan history, guess an ID or invoke bot callbacks."""
        receipt = await self.receipt(operation_id)
        if receipt['status'] == 'verified' or receipt['message_id'] is None:
            return receipt
        try:
            msg = await self.backend.read_message(int(receipt['chat_id']), receipt['message_id'])
            if not (msg and msg['message_id'] == receipt['message_id'] and
                    str(msg['chat_id']) == receipt['chat_id'] and
                    str(msg['document_id']) == receipt['document_id'] and
                    msg['outgoing'] is True and msg['is_sticker'] is True and
                    not msg.get('scheduled') and not msg.get('forwarded')):
                raise ValueError('Server readback mismatch')
            self._update(operation_id, 'verified')
        except Exception as exc:
            self._update(operation_id, 'uncertain_do_not_retry', error_type=type(exc).__name__)
        return await self.receipt(operation_id)


class SharedRuntimeBackend:
    """Lazy adapter only; injected runtime owns the existing session and ACL.

    No TelegramClient instantiation, connect/login, credential reads, or .session paths.
    Account binding comes from get_me().id of that same existing client.
    """
    def __init__(self, runtime):
        self.runtime = runtime

    async def account_binding(self):
        me = await (await self._client()).get_me()
        return 'telegram-user:' + str(positive_id(me.id))

    async def _client(self):
        if self.runtime.is_multi_mode():
            raise PermissionError('Candidate supports the existing single-account runtime only')
        client = self.runtime.get_client(None)
        await self.runtime.ensure_connected(client)
        return client

    async def get_pack(self, name):
        from telethon.tl.functions.messages import GetStickerSetRequest
        from telethon.tl.types import InputStickerSetShortName
        client = await self._client()
        return await client(GetStickerSetRequest(InputStickerSetShortName(name), hash=0))

    async def _entity(self, identifier, client):
        from telethon.utils import get_peer_id
        entity = await client.get_me() if identifier == 'me' else await client.get_entity(identifier)
        if self.runtime.check_chat_access(identifier, entity):
            raise PermissionError('Target restricted by existing chat ACL')
        if isinstance(identifier, int) and get_peer_id(entity) != identifier:
            raise ValueError('Resolved entity differs from pinned marked chat ID')
        if getattr(entity, 'forum', False):
            raise ValueError('Forum targets/topics are unsupported by this candidate')
        if getattr(entity, 'migrated_to', None):
            raise ValueError('Group migrated; select the exact current peer explicitly')
        return entity

    async def peer_target(self, identifier):
        from telethon.utils import get_peer_id
        from telethon.tl.types import User, Chat, Channel
        entity = await self._entity(identifier, await self._client())
        peer_type = ('user' if isinstance(entity, User) else 'group' if isinstance(entity, Chat)
                     else 'channel' if isinstance(entity, Channel) else 'unsupported')
        return dict(chat_id=get_peer_id(entity), username=getattr(entity, 'username', ''),
                    peer_type=peer_type, bot=bool(getattr(entity, 'bot', False)),
                    is_self=bool(getattr(entity, 'is_self', False)),
                    forum=bool(getattr(entity, 'forum', False)))

    async def thumbnail(self, doc, max_bytes):
        from telethon.tl.types import PhotoSize, PhotoCachedSize, InputDocumentFileLocation
        thumbs = [t for t in doc.thumbs if isinstance(t, (PhotoSize, PhotoCachedSize))]
        if not thumbs:
            return None
        thumb = min(thumbs, key=lambda t: getattr(t, 'size', len(getattr(t, 'bytes', b''))))
        if isinstance(thumb, PhotoCachedSize):
            return thumb.bytes if len(thumb.bytes) <= max_bytes else None
        if thumb.size > max_bytes:
            return None
        client = await self._client()
        location = InputDocumentFileLocation(doc.id, doc.access_hash, doc.file_reference, thumb.type)
        data = bytearray()
        # Bounded streaming rather than allocating an entire untrusted document.
        async for chunk in client.iter_download(location, dc_id=doc.dc_id, request_size=4096):
            data.extend(chunk)
            if len(data) > max_bytes:
                return None
        return bytes(data)

    async def send_existing(self, chat_id, doc, random_id):
        from telethon.tl.functions.messages import SendMediaRequest
        from telethon.tl.types import InputDocument, InputMediaDocument, UpdateMessageID, UpdateShortSentMessage
        client = await self._client()
        entity = await self._entity(marked_chat_id(chat_id), client)
        peer = await client.get_input_entity(entity)
        from telethon.utils import get_peer_id
        if get_peer_id(peer) != chat_id:
            raise ValueError('Resolved peer differs from pinned numeric target')
        result = await client(SendMediaRequest(peer=peer,
            media=InputMediaDocument(InputDocument(doc.id, doc.access_hash, doc.file_reference)),
            message='', random_id=random_id, clear_draft=False))
        if isinstance(result, UpdateShortSentMessage):
            return result.id
        ids = {u.id for u in getattr(result, 'updates', [])
               if isinstance(u, UpdateMessageID) and u.random_id == random_id}
        if len(ids) != 1:
            raise ValueError('No unique random_id to message_id mapping; do not retry')
        return ids.pop()

    async def read_message(self, chat_id, message_id):
        from telethon.utils import get_peer_id
        from telethon.tl.types import DocumentAttributeSticker
        client = await self._client()
        entity = await self._entity(marked_chat_id(chat_id), client)
        peer = await client.get_input_entity(entity)
        if get_peer_id(peer) != chat_id:
            raise ValueError('Readback peer differs from pinned marked chat ID')
        msg = await client.get_messages(peer, ids=message_id)
        if not msg:
            return None
        doc = getattr(msg, 'document', None)
        return dict(message_id=msg.id, chat_id=get_peer_id(msg.peer_id),
                    document_id=getattr(doc, 'id', None), outgoing=msg.out,
                    is_sticker=any(isinstance(a, DocumentAttributeSticker)
                                   for a in getattr(doc, 'attributes', [])),
                    scheduled=bool(getattr(msg, 'from_scheduled', False)),
                    forwarded=bool(getattr(msg, 'fwd_from', None)))
