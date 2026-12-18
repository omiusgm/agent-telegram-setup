"""Default-off exact peer-file writer over the existing shared Telegram runtime."""
import asyncio
from dataclasses import asdict
import hashlib
import io
import json
import os
import stat
import time

from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt, StrictStr

from .agents import AccessDenied, AgentRegistry, check_action
from .approved_text_transport import ApprovedTelegramTransport
from .config import private_dir
from .file_transport import OpenAIFile, StagedFiles, allowed_url, fetch_host_file, validate_file_metadata
from .owner_peer_approval import APPROVAL_DIRECTORY, InvalidOwnerApproval
from .owner_peer_file_approval import OwnerPeerFileApproval, RootPeerFileApprovalSource, validate_caption
from .poll_common import numeric_chat, positive_message, valid_request_id
from .saved_files import BoundedBytesIO
from .file_transport import BUFFER_BYTES, DiskBuffer, digest_of
from .transfer_limits import upload_limit
from .saved_text import SendReceipts
from .sensitive_peer import deny_sensitive_peer

PEER_FILE_ACTION = 'send-peer-file'
RECEIPT_AGENT = 'dot:peer-file'
FILE_AUTHORIZATION_MODES = frozenset({'operator', 'owner-delegated'})


class PeerFileDenied(ValueError):
    pass


def validated_file_settings(source):
    if source is None:
        return None
    from .permissions import validate_settings
    try:
        settings = validate_settings(source())
    except (OSError, ValueError, RuntimeError):
        raise PeerFileDenied('peer_file_server_settings_unavailable') from None
    if 'agent-peer-file' not in settings['enabled']:
        raise PeerFileDenied('peer_file_backend_capability_disabled')
    return settings


def peer_file_policy(registry, agent, chat_id=None, *, settings_source=None):
    """Independent file authority plus the existing enabled profile/read scope.

    A present settings list is authoritative, including an empty revocation list.
    Only absent settings field permits the legacy peer-file action path.
    """
    if agent != 'dot':
        raise AccessDenied('peer_files_require_fixed_dot')
    profile = registry.profile(agent)
    if chat_id is not None:
        deny_sensitive_peer(chat_id)
    check_action(profile, 'history' if chat_id is not None else 'status', chat_id)
    settings = validated_file_settings(settings_source)
    if settings is not None and 'peer_file_grants' in settings:
        if agent not in settings['peer_file_grants']:
            raise AccessDenied('peer_file_settings_grant_not_permitted')
    else:
        check_action(profile, PEER_FILE_ACTION)
    return True


def unlisted_host_diagnostic(file, expected_size, expected_sha256, file_hosts):
    """Metadata-only deny result. Never echo a URL/file ID or resolve/fetch a host.

    This is not host trust verification. Allowed hosts still use the unchanged
    fetcher's DNS/public-IP/TLS/pinning checks and all its original errors.
    """
    from urllib.parse import urlsplit
    import ipaddress
    import re
    validate_file_metadata(file.file_name or 'attachment.bin', file.mime_type or 'application/octet-stream',
                           expected_size, expected_sha256)
    if not file.file_id or len(file.file_id) > 512:
        raise ValueError('host_file_reference_required')
    try:
        host = urlsplit(file.download_url).hostname
    except ValueError:
        raise ValueError('invalid_file_download_url') from None
    if not host:
        raise ValueError('invalid_file_download_url')
    if host.lower() in file_hosts:
        return None
    # Ask the existing validator to distinguish an unlisted host from an unsafe
    # URL. Its allowlist rejection occurs before DNS or a connection is attempted.
    try:
        allowed_url(file.download_url, file_hosts)
    except ValueError as exc:
        if str(exc) != 'file_download_host_not_allowed':
            raise
    else:
        return None
    host = host.lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if not address.is_global:
            raise ValueError('file_download_address_not_public')
    elif (len(host) > 253 or '.' not in host or host.endswith(('.local', '.localhost', '.internal', '.lan'))
          or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in host.split('.'))):
        raise ValueError('invalid_file_download_host')
    return dict(error='file_download_host_not_allowed', source_host=host,
                source_host_trust_verified=False, staged=False, bytes_received=0,
                telegram_sent=False, owner_approval_issued=False, host_allowlist_changed=False)


def validate_send(chat_id, staging_id, expected_sha256, expected_size, request_id, caption):
    import re
    numeric_chat(chat_id)
    deny_sensitive_peer(chat_id)
    valid_request_id(request_id)
    validate_caption(caption)
    if not isinstance(staging_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32}', staging_id):
        raise PeerFileDenied('opaque_staging_id_required')
    validate_file_metadata('validation.bin', 'application/octet-stream', expected_size, expected_sha256)


class PeerFileReceipts(SendReceipts):
    """Atomic complete claim, before the first possible send RPC."""

    def begin_file(self, request_id, fingerprint, receipt):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PeerFileDenied('unsafe_peer_file_receipt_directory')
        path = self.path_for(RECEIPT_AGENT, request_id)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            return path, self.read(path, fingerprint)
        with os.fdopen(fd, 'w') as stream:
            json.dump(dict(receipt, fingerprint=fingerprint), stream)
            stream.flush()
            os.fsync(stream.fileno())
        self.sync_folder()
        return path, None


class ExistingTelegramFileTransport:
    """Uses the same account, peer checks and account allowlist as peer-text."""

    def __init__(self, runtime, *, owner_id, authorize_chat):
        self.resolver = ApprovedTelegramTransport(runtime, owner_id=owner_id,
                                                   authorize_chat=authorize_chat)
        self.owner_id = owner_id

    async def validate_destination(self, chat_id):
        await self.resolver.validate_destination(chat_id)

    async def send_document(self, *, chat_id, data, meta, caption, authorize_dispatch):
        client, peer, is_group = await self.resolver._resolve(chat_id)
        self.resolver._check_destination(chat_id)
        if meta['size'] > 2000 * 1024**2 and meta['size'] > await upload_limit(client):
            raise PeerFileDenied('telegram_account_upload_limit_exceeded')
        authorize_dispatch()
        source = io.BytesIO(data) if isinstance(data, bytes) else data
        if isinstance(data, bytes):
            source.name = meta['file_name']
        options = dict(caption=caption, force_document=True, parse_mode=None,
                       mime_type=meta['mime_type'])
        if is_group:
            options['send_as'] = 'me'
        sent = await client.send_file(peer, source, **options)
        return positive_message(getattr(sent, 'id', None))

    async def read_document(self, *, chat_id, message_id, meta, caption):
        client, peer, _ = await self.resolver._resolve(chat_id)
        message = await client.get_messages(peer, ids=message_id)
        file = getattr(message, 'file', None)
        if (getattr(message, 'id', None) != message_id
                or getattr(message, 'chat_id', None) != chat_id
                or getattr(message, 'out', False) is not True
                or getattr(message, 'sender_id', None) != self.owner_id
                or not getattr(message, 'document', None)
                or (getattr(message, 'message', None) or '') != caption
                or getattr(file, 'size', None) != meta['size']
                or getattr(file, 'name', None) != meta['file_name']
                or getattr(file, 'mime_type', None) != meta['mime_type']):
            return False
        target = (DiskBuffer(meta['size'], private_dir() / 'files/agent-staging') if meta['size'] > BUFFER_BYTES
                  else BoundedBytesIO(meta['size']))

        def progress(received, total):
            if received > meta['size'] or total > meta['size']:
                raise PeerFileDenied('peer_file_readback_size_exceeded')

        try:
            await client.download_media(message, file=target, progress_callback=progress)
            data = target.getvalue()
            return len(data) == meta['size'] and digest_of(data) == meta['sha256']
        finally:
            target.close()


class PeerFileService:
    def __init__(self, registry, store, receipts, approval_source, transport, *, clock=time.time,
                 authorization_settings_source=None):
        self.registry, self.store, self.receipts = registry, store, receipts
        self.approval_source, self.transport, self.clock = approval_source, transport, clock
        # A server-injected private settings reader, never a tool/model argument.
        # No reader means strict operator mode, including in older integrations.
        self.authorization_settings_source = authorization_settings_source
        self.lock = asyncio.Lock()

    def authorization_mode(self):
        settings = validated_file_settings(self.authorization_settings_source)
        if settings is None:
            return 'operator'
        mode = settings.get('peer_file_authorization', 'operator')
        if mode not in FILE_AUTHORIZATION_MODES:
            raise PeerFileDenied('peer_file_server_mode_invalid')
        return mode

    def policy(self, chat_id=None):
        return peer_file_policy(self.registry, 'dot', chat_id,
                                 settings_source=self.authorization_settings_source)

    def _approval(self, request_id):
        self.policy()
        try:
            record = self.approval_source.read(request_id)
        except FileNotFoundError:
            raise PeerFileDenied('owner_file_approval_required') from None
        except (InvalidOwnerApproval, OSError):
            raise PeerFileDenied('owner_file_approval_unavailable') from None
        if (not isinstance(record, OwnerPeerFileApproval) or record.agent != 'dot'
                or record.request_id != request_id):
            raise PeerFileDenied('owner_file_approval_wrong_record')
        if not record.issued_at <= self.clock() < record.expires_at:
            raise PeerFileDenied('owner_file_approval_expired')
        self.policy(record.chat_id)
        return record

    def approval(self, request_id):
        valid_request_id(request_id)
        previous = self.receipt(request_id)
        if previous['status'] != 'not_started':
            return previous
        mode = self.authorization_mode()
        if mode == 'owner-delegated':
            return dict(previous, authorization_mode=mode, operator_approval_required=False)
        return dict(asdict(self._approval(request_id)), status='approved', remaining_sends=1)

    def receipt(self, request_id):
        self.policy()
        valid_request_id(request_id)
        path = self.receipts.path_for(RECEIPT_AGENT, request_id)
        # Read only via protected receipt helpers; fingerprint is in the complete record.
        from .private_state import read_private
        try:
            raw = json.loads(read_private(path, 16384))
        except FileNotFoundError:
            return {'request_id': request_id, 'status': 'not_started'}
        old = self.receipts.existing(RECEIPT_AGENT, request_id, raw.get('fingerprint'))
        self.policy(old['chat_id'])
        return {k: v for k, v in old.items() if k != 'fingerprint'}

    async def send(self, *, chat_id, staging_id, expected_sha256, expected_size, request_id, caption=''):
        validate_send(chat_id, staging_id, expected_sha256, expected_size, request_id, caption)
        self.policy(chat_id)
        fields = dict(chat_id=chat_id, staging_id=staging_id, sha256=expected_sha256,
                      size=expected_size, request_id=request_id, caption=caption)
        fingerprint = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
        async with self.lock:
            self.policy(chat_id)
            old = self.receipts.existing(RECEIPT_AGENT, request_id, fingerprint)
            if old is not None:
                return {k: v for k, v in old.items() if k != 'fingerprint'}
            mode = self.authorization_mode()
            record = self._approval(request_id) if mode == 'operator' else None
            meta, data = await asyncio.to_thread(self.store.upload, 'dot', staging_id)
            try:
                expected = dict(fields, file_name=meta['file_name'], mime_type=meta['mime_type'])
                if meta['sha256'] != expected_sha256 or meta['size'] != expected_size:
                    raise PeerFileDenied('peer_file_staging_payload_mismatch')
                if record is not None and any(asdict(record).get(k) != v for k, v in expected.items()):
                    raise PeerFileDenied('owner_file_approval_payload_mismatch')

                def authorize_dispatch():
                    self.policy(chat_id)
                    if self.authorization_mode() != mode:
                        raise PeerFileDenied('peer_file_server_mode_changed')
                    if mode == 'operator' and self._approval(request_id) != record:
                        raise PeerFileDenied('owner_file_approval_changed')

                await self.transport.validate_destination(chat_id)
                authorize_dispatch()
                receipt = dict(fields, file_name=meta['file_name'], mime_type=meta['mime_type'],
                               destination='approved_peer' if mode == 'operator' else 'delegated_peer',
                               authorization_mode=mode, status='uncertain_do_not_retry',
                               readback_verified=False)
                path, old = self.receipts.begin_file(request_id, fingerprint, receipt)
                if old is not None:
                    return {k: v for k, v in old.items() if k != 'fingerprint'}
                try:
                    message_id = await self.transport.send_document(chat_id=chat_id, data=data,
                        meta=meta, caption=caption, authorize_dispatch=authorize_dispatch)
                    receipt['message_id'] = positive_message(message_id)
                    self.policy(chat_id)
                    verified = await self.transport.read_document(chat_id=chat_id, message_id=message_id,
                                                                   meta=meta, caption=caption)
                    self.policy(chat_id)
                    if verified is True:
                        receipt.update(status='delivered_verified', readback_verified=True)
                except Exception as exc:
                    seconds = getattr(exc, 'seconds', None)
                    if type(seconds) is int and seconds > 0:
                        receipt['retry_after_seconds'] = seconds
                    # Dispatch may already have happened. The claim remains consumed.
            finally:
                if not isinstance(data, bytes):
                    data.close()
            self.receipts.finish(path, fingerprint, receipt)
            return receipt


def register_peer_file_backend(runtime, *, owner_id):
    """Called only from an explicitly enabled backend capability, never at import."""
    folder = private_dir()
    registry = AgentRegistry(folder / 'agents.json')
    source = RootPeerFileApprovalSource(APPROVAL_DIRECTORY)
    from .permissions import load_settings
    # The root approval directory is required only for the default strict mode.
    # The delegated mode is an explicit durable server setting, not a minted consent.
    if load_settings().get('peer_file_authorization', 'operator') == 'operator':
        source.check_ready()
    store = StagedFiles(folder / 'files/agent-staging')
    holder = {}
    transport = ExistingTelegramFileTransport(runtime, owner_id=owner_id,
                                                authorize_chat=lambda chat: holder['service'].policy(chat))
    backend = PeerFileService(registry, store, PeerFileReceipts(folder / 'peer-file-receipts'),
                               source, transport, authorization_settings_source=load_settings)
    holder['service'] = backend
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True)

    @runtime.mcp.tool(annotations=read)
    async def agent_get_peer_file_approval(request_id: StrictStr) -> dict:
        return backend.approval(request_id)

    @runtime.mcp.tool(annotations=read)
    async def agent_get_peer_file_receipt(request_id: StrictStr) -> dict:
        return backend.receipt(request_id)

    @runtime.mcp.tool(annotations=write)
    async def agent_send_peer_file(chat_id: StrictInt, staging_id: StrictStr,
                                  expected_sha256: StrictStr, expected_size: StrictInt,
                                  request_id: StrictStr, caption: StrictStr = '') -> dict:
        return await backend.send(chat_id=chat_id, staging_id=staging_id,
            expected_sha256=expected_sha256, expected_size=expected_size, request_id=request_id, caption=caption)


def register_peer_file_gateway(mcp, service, store, *, file_hosts=(), authorization_settings_source=None):
    """Fixed-dot cloud facade. No arbitrary path, recipient override or URL tool."""
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True)

    def policy(api, agent, chat_id=None):
        if authorization_settings_source is None:
            # Legacy isolated registration. Production explicitly injects the
            # existing private settings reader below in create_gateway.
            return api.policy(agent, PEER_FILE_ACTION, chat_id)
        return peer_file_policy(api.registry, agent, chat_id, settings_source=authorization_settings_source)

    from .transfer_jobs import TransferJobs, enable_pending_result
    jobs = TransferJobs()

    @mcp.tool(annotations=write, meta={'openai/fileParams': ['file']})
    async def stage_peer_file(ctx: Context, file: OpenAIFile, expected_size: StrictInt,
                             expected_sha256: StrictStr) -> dict:
        """Stage a native host-authorized file. Exact HTTPS allowlist, hash/size checked.

        No send and no owner approval is issued. Only the existing host-file schema;
        redirects/private IPs/unlisted hosts are rejected. Default host list is empty.
        """
        api, agent = service(ctx)
        if agent != 'dot':
            raise ToolError('peer_files_require_fixed_dot')
        policy(api, agent)
        diagnostic = unlisted_host_diagnostic(file, expected_size, expected_sha256, file_hosts)
        if diagnostic is not None:
            return diagnostic
        async def stage():
            data = await asyncio.to_thread(fetch_host_file, file, expected_size, expected_sha256, file_hosts,
                                           folder=store.folder)
            try:
                policy(api, agent)
                meta = await asyncio.to_thread(store.put, agent, data, file.file_name or 'attachment.bin',
                                               file.mime_type or 'application/octet-stream')
            finally:
                if isinstance(data, DiskBuffer):
                    data.close()
            return dict(meta, telegram_sent=False, owner_approval_issued=False)

        return await jobs.run((agent, file.model_dump(), expected_size, expected_sha256),
                              lambda: policy(api, agent), stage)
    enable_pending_result(mcp, 'stage_peer_file')

    async def call(ctx, name, args, chat_id=None):
        api, agent = service(ctx)
        if agent != 'dot':
            raise ToolError('peer_files_require_fixed_dot')
        policy(api, agent, chat_id)
        return await api.upstream.call(name, args)

    @mcp.tool(annotations=read)
    async def get_peer_file_approval(ctx: Context, request_id: StrictStr) -> dict:
        """Read existing operator approval or report trusted-server delegated mode.

        This never grants, switches mode or sends. A request ID is only a receipt
        identifier. In owner-delegated mode the agent must follow the owner's
        current direct task and preserve native platform approvals.
        """
        return await call(ctx, 'agent_get_peer_file_approval', {'request_id': request_id})

    @mcp.tool(annotations=read)
    async def get_peer_file_receipt(ctx: Context, request_id: StrictStr) -> dict:
        """Read original receipt after success or uncertainty. Does not retry Telegram."""
        return await call(ctx, 'agent_get_peer_file_receipt', {'request_id': request_id})

    @mcp.tool(annotations=write)
    async def send_peer_file(ctx: Context, chat_id: StrictInt, staging_id: StrictStr,
                             expected_sha256: StrictStr, expected_size: StrictInt,
                             request_id: StrictStr, caption: StrictStr = '') -> dict:
        """Send one staged original document within the owner's current direct task.

        Trusted server policy selects operator approval (default) or explicitly
        owner-delegated fixed-dot access. Tool arguments cannot choose that policy
        or identity. Native platform approval still applies. Hash, size, name/MIME,
        staging identity and receipt are checked. In operator mode exact root
        approval and its TTL also apply. A request ID is not a new owner consent.
        Reuse request_id; uncertainty must never be resent.
        No paths, URLs, usernames, reply/topic, account override or follow-up sends.
        """
        validate_send(chat_id, staging_id, expected_sha256, expected_size, request_id, caption)
        api, agent = service(ctx)
        payload = dict(chat_id=chat_id, staging_id=staging_id, expected_sha256=expected_sha256,
                       expected_size=expected_size, request_id=request_id, caption=caption)
        return await jobs.run(('peer-send', agent, payload),
                              lambda: policy(api, agent, chat_id),
                              lambda: call(ctx, 'agent_send_peer_file', payload, chat_id))
    enable_pending_result(mcp, 'send_peer_file')
