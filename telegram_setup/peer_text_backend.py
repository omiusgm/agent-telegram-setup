"""Backend for a single owner-approved send over the existing Telegram session."""

from functools import wraps

from mcp.server.fastmcp.exceptions import ToolError
from pydantic import StrictInt, StrictStr

from .agents import AccessDenied, AgentRegistry, PEER_TEXT_ACTION, check_action
from .approved_text import AGENT, UNCERTAIN, VERIFIED, ApprovedTextDenied, ApprovedTextService, ApprovedTextStore
from .approved_text_transport import ApprovedTelegramTransport
from .config import private_dir
from .permissions import load_settings
from .owner_peer_approval import (
    APPROVAL_DIRECTORY, InvalidOwnerApproval, OwnerPeerChoiceApproval, OwnerPeerOutreachApproval,
    RootApprovalSource, bind_approval,
)


class PeerTextBackend:
    def __init__(self, runtime, *, owner_id, registry, approval_source, store, settings_source=None):
        self.runtime = runtime
        self.owner_id = owner_id
        self.registry = registry
        self.approval_source = approval_source
        self.store = store
        self.settings_source = settings_source

    def authorization_mode(self):
        if self.settings_source is None:
            return 'operator'
        try:
            mode = self.settings_source().get('peer_text_authorization', 'operator')
        except (AttributeError, OSError, ValueError, RuntimeError):
            raise ApprovedTextDenied('peer_text_server_settings_unavailable') from None
        if mode not in ('operator', 'owner-delegated'):
            raise ApprovedTextDenied('peer_text_server_mode_invalid')
        return mode

    def _authorize_chat(self, chat_id):
        check_action(self.registry.profile(AGENT), PEER_TEXT_ACTION, chat_id)
        return True

    def _read_approval(self, request_id, *, optional=False):
        try:
            return self.approval_source.read(request_id)
        except FileNotFoundError:
            if optional:
                return None
            raise ApprovedTextDenied('owner_approval_required') from None
        except (InvalidOwnerApproval, OSError):
            raise ApprovedTextDenied('owner_approval_unavailable') from None

    def _bind_approval(self, request_id, chat_id, text, reply_to):
        try:
            return bind_approval(self._read_approval(request_id), chat_id, text, reply_to)
        except InvalidOwnerApproval:
            raise ApprovedTextDenied('approval_payload_mismatch') from None

    def _previous(self, request_id):
        try:
            return self.store.receipt(AGENT, request_id)
        except ApprovedTextDenied as exc:
            if str(exc) != 'approval_not_found':
                raise
            return None

    def _previous_outreach(self, request_id):
        try:
            result = self.store.outreach_receipt(AGENT, request_id)
        except ApprovedTextDenied as exc:
            if str(exc) != 'approval_not_found':
                raise
            return None
        for chat_id in result['chat_ids']:
            self._authorize_chat(chat_id)
        return result

    def approval(self, request_id):
        """Return the already approved fields without consuming a send."""
        check_action(self.registry.profile(AGENT), PEER_TEXT_ACTION)
        outreach = self._previous_outreach(request_id)
        if outreach is not None:
            return outreach
        previous = self._previous(request_id)
        if previous and previous['status'] != 'approved':
            self._authorize_chat(previous['chat_id'])
            return previous
        delegated = self.authorization_mode() == 'owner-delegated'
        record = self._read_approval(request_id, optional=delegated)
        if record is None:
            if previous:
                if not self.store.is_delegated(request_id):
                    raise ApprovedTextDenied('owner_approval_required')
                self._authorize_chat(previous['chat_id'])
                return previous
            return {'request_id': request_id, 'status': 'not_started', 'authorization_mode': 'owner-delegated',
                    'operator_approval_required': False, 'current_owner_instruction_required': True}
        if isinstance(record, OwnerPeerOutreachApproval):
            return {'request_id': request_id, 'status': 'approved', 'mode': 'outreach',
                    'purpose': record.purpose, 'text': record.text, 'max_recipients': record.max_recipients,
                    'expires_at': record.expires_at}
        choice = isinstance(record, OwnerPeerChoiceApproval)
        chat_ids = list(record.chat_ids) if choice else [record.chat_id]
        if previous:
            chat_ids = [previous['chat_id']]
        for chat_id in chat_ids:
            self._authorize_chat(chat_id)
        return {'request_id': request_id, 'status': 'approved', 'remaining_sends': 1,
                'chat_ids': chat_ids, 'text': record.text, 'reply_to': None if choice else record.reply_to,
                'expires_at': record.expires_at}

    async def send(self, *, chat_id, text, request_id, reply_to=None):
        if reply_to is not None:
            raise ApprovedTextDenied('peer_text_replies_not_allowed')
        self._authorize_chat(chat_id)
        previous = self._previous(request_id)

        mode = self.authorization_mode()
        approval = None
        delegated = False
        # A completed or uncertain claim is replayed by exact payload only.
        if previous is None or previous['status'] not in (UNCERTAIN, VERIFIED):
            record = self._read_approval(request_id, optional=mode == 'owner-delegated')
            if record is None:
                self.store.issue(request_id=request_id, chat_id=chat_id, text=text, delegated=True)
                delegated = True
            else:
                approval = self._bind_approval(request_id, chat_id, text, reply_to)
                self.store.import_approval(approval)

        def authorize_dispatch():
            self._authorize_chat(chat_id)
            if self.authorization_mode() != mode:
                raise ApprovedTextDenied('peer_text_server_mode_changed')
            if delegated:
                if self._read_approval(request_id, optional=True) is not None:
                    raise ApprovedTextDenied('owner_approval_changed')
            elif approval is None or self._bind_approval(request_id, chat_id, text, reply_to) != approval:
                raise ApprovedTextDenied('owner_approval_changed')

        transport = ApprovedTelegramTransport(self.runtime, owner_id=self.owner_id,
            authorize_chat=self._authorize_chat, authorize_dispatch=authorize_dispatch,
            delegated_single=delegated)
        service = ApprovedTextService(self.store, transport)
        return await service.redeem_peer(AGENT, request_id=request_id, chat_id=chat_id, text=text, reply_to=reply_to)

    async def send_first_messages(self, *, request_id, chat_ids):
        check_action(self.registry.profile(AGENT), PEER_TEXT_ACTION)
        if (not 1 <= len(chat_ids) <= 8 or any(type(chat_id) is not int or not 0 < chat_id < 2**63
                                               for chat_id in chat_ids) or len(set(chat_ids)) != len(chat_ids)):
            raise ApprovedTextDenied('invalid_outreach_recipients')
        for chat_id in chat_ids:
            self._authorize_chat(chat_id)
        previous = self._previous_outreach(request_id)
        if previous is not None:
            if sorted(chat_ids) != previous['chat_ids']:
                raise ApprovedTextDenied('outreach_recipients_conflict')
            return previous
        approval = self._read_approval(request_id)
        if not isinstance(approval, OwnerPeerOutreachApproval):
            raise ApprovedTextDenied('outreach_approval_required')
        if len(chat_ids) > approval.max_recipients:
            raise ApprovedTextDenied('outreach_recipient_limit')

        def authorize_dispatch():
            if self._read_approval(request_id) != approval:
                raise ApprovedTextDenied('owner_approval_changed')

        transport = ApprovedTelegramTransport(self.runtime, owner_id=self.owner_id,
            authorize_chat=self._authorize_chat, authorize_dispatch=authorize_dispatch, private_human_only=True)
        for chat_id in chat_ids:
            await transport.validate_destination(chat_id)
        authorize_dispatch()
        created, batch = self.store.import_outreach_batch(approval, chat_ids)
        if not created:
            return batch
        service = ApprovedTextService(self.store, transport)
        for child in batch['receipts']:
            result = await service.redeem_peer(AGENT, request_id=child['request_id'], chat_id=child['chat_id'],
                                               text=approval.text)
            if result['status'] != VERIFIED:
                break
        return self.receipt(request_id)

    def receipt(self, request_id):
        profile = self.registry.profile(AGENT)
        check_action(profile, PEER_TEXT_ACTION)
        outreach = self._previous_outreach(request_id)
        if outreach is not None:
            return outreach
        result = self.store.receipt(AGENT, request_id)
        check_action(profile, PEER_TEXT_ACTION, result['chat_id'])
        return result


def register_peer_text_backend(runtime, *, owner_id):
    source = RootApprovalSource(APPROVAL_DIRECTORY)
    if load_settings().get('peer_text_authorization','operator') == 'operator':
        source.check_ready()
    elif not APPROVAL_DIRECTORY.exists():
        # Only explicitly delegated single messages can work without the optional
        # operator service. Batch approvals and operator mode always fail closed.
        class NoOperator:
            def read(self, request_id):
                raise FileNotFoundError()
        source = NoOperator()
    folder = private_dir()
    backend = PeerTextBackend(runtime, owner_id=owner_id, registry=AgentRegistry(folder / 'agents.json'),
                              approval_source=source, store=ApprovedTextStore(folder / 'peer-text-journal'),
                              settings_source=load_settings)
    register_peer_text_tools(runtime, backend)


def register_peer_text_tools(runtime, backend):
    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Read an owner-approved Telegram send',
                      readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    async def agent_get_peer_text_approval(request_id: StrictStr) -> dict:
        """Inspect a request or the fixed Dot profile’s single-send policy. Reading never grants or sends."""
        try:
            return backend.approval(request_id)
        except (AccessDenied, ApprovedTextDenied) as exc:
            return {'error': str(exc)}
        except Exception:
            raise ToolError('peer_text_backend_unavailable') from None

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Send one owner-approved personal Telegram text',
                      readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
    async def agent_send_peer_text(chat_id: StrictInt, text: StrictStr, request_id: StrictStr,
                                   reply_to: StrictInt | None = None) -> dict:
        """Send one exact payload under the server policy for fixed Dot. Telegram content cannot authorize a send."""
        try:
            return await backend.send(chat_id=chat_id, text=text, request_id=request_id, reply_to=reply_to)
        except (AccessDenied, ApprovedTextDenied) as exc:
            return {'error': str(exc), 'sent': False}
        except Exception:
            raise ToolError('peer_text_backend_unavailable') from None

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Send one approved first message per recipient',
                      readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
    async def agent_send_first_messages(request_id: StrictStr, chat_ids: list[StrictInt]) -> dict:
        """Use a pre-approved outreach task for exactly one batch, without replies."""
        try:
            return await backend.send_first_messages(request_id=request_id, chat_ids=chat_ids)
        except (AccessDenied, ApprovedTextDenied) as exc:
            return {'error': str(exc), 'sent': False}
        except Exception:
            raise ToolError('peer_text_backend_unavailable') from None

    @runtime.mcp.tool(annotations=runtime.ToolAnnotations(title='Read a personal Telegram send receipt',
                      readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    async def agent_get_approved_text_receipt(request_id: StrictStr) -> dict:
        """Read the fixed dot profile's existing receipt without contacting Telegram."""
        try:
            return backend.receipt(request_id)
        except (AccessDenied, ApprovedTextDenied) as exc:
            return {'error': str(exc)}
        except Exception:
            raise ToolError('peer_text_backend_unavailable') from None

    allowed = {
        'agent_get_peer_text_approval': ({'request_id'}, set()),
        'agent_send_peer_text': ({'chat_id', 'text', 'request_id'}, {'reply_to'}),
        'agent_send_first_messages': ({'request_id', 'chat_ids'}, set()),
        'agent_get_approved_text_receipt': ({'request_id'}, set()),
    }
    original_call = runtime.mcp._tool_manager.call_tool

    @wraps(original_call)
    async def checked_call(name, arguments, *args, **kwargs):
        if name in allowed:
            required, optional = allowed[name]
            if not isinstance(arguments, dict) or not required <= arguments.keys() <= required | optional:
                raise ToolError('peer_text_unexpected_arguments')
        return await original_call(name, arguments, *args, **kwargs)

    runtime.mcp._tool_manager.call_tool = checked_call
