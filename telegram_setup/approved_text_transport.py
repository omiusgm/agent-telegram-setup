"""Narrow writer adapter for an existing personal Telegram connection.

Construct only inside a separately verified writer runtime. This module does
not load credentials, open a new session or register a Telegram tool.
"""
from .approved_text import ApprovedTextDenied, ObservedText
from .poll_common import numeric_chat, positive_message
from .sensitive_peer import deny_sensitive_peer


class ApprovedTelegramTransport:
    def __init__(self, runtime, *, owner_id, authorize_chat, authorize_dispatch=None, private_human_only=False,
                 delegated_single=False):
        self.runtime = runtime
        self.owner_id = positive_message(owner_id)
        self.authorize_chat = authorize_chat
        self.authorize_dispatch = authorize_dispatch
        self.private_human_only = private_human_only
        self.delegated_single = delegated_single

    def _check_destination(self, chat_id):
        if self.authorize_chat(chat_id) is not True:
            raise ApprovedTextDenied('chat_not_permitted')

    async def _resolve(self, chat_id):
        from telethon.tl.types import Channel, Chat, User

        numeric_chat(chat_id)
        deny_sensitive_peer(chat_id)
        self._check_destination(chat_id)
        client = self.runtime.get_client(None)
        owner = await client.get_me()
        if getattr(owner, 'id', None) != self.owner_id or getattr(owner, 'bot', True):
            raise ApprovedTextDenied('personal_account_mismatch')
        peer = await self.runtime.resolve_entity(chat_id, client)
        if self.runtime.get_marked_id(peer) != chat_id:
            raise ApprovedTextDenied('chat_identity_mismatch')
        if self.runtime.is_chat_allowlist_enabled() and not self.runtime.is_chat_allowed(chat_id, peer):
            raise ApprovedTextDenied('chat_not_permitted')
        if self.delegated_single and isinstance(peer, User):
            if (peer.id == 777000 or peer.support or peer.deleted or peer.bot):
                raise ApprovedTextDenied('delegated_system_or_bot_destination_not_permitted')
        if self.private_human_only and (not isinstance(peer, User) or peer.bot or peer.deleted
                                        or peer.is_self or peer.id == self.owner_id):
            raise ApprovedTextDenied('outreach_requires_private_human')
        is_group = isinstance(peer, Channel) and peer.megagroup and not peer.broadcast and not peer.forum
        if not isinstance(peer, (User, Chat)) and not is_group:
            raise ApprovedTextDenied('unsupported_text_destination')
        return client, peer, is_group

    async def validate_destination(self, chat_id):
        await self._resolve(chat_id)

    async def send_text(self, *, chat_id, text, reply_to):
        client, peer, is_group = await self._resolve(chat_id)
        if reply_to is not None:
            original = await client.get_messages(peer, ids=positive_message(reply_to))
            if getattr(original, 'id', None) != reply_to or getattr(original, 'chat_id', None) != chat_id:
                raise ApprovedTextDenied('reply_target_not_in_approved_chat')
        self._check_destination(chat_id)
        if self.authorize_dispatch is not None:
            self.authorize_dispatch()
        options = {'parse_mode': None, 'link_preview': False, 'reply_to': reply_to}
        if is_group:
            options['send_as'] = 'me'
        sent = await client.send_message(peer, text, **options)
        return positive_message(getattr(sent, 'id', None))

    async def read_text(self, *, chat_id, message_id):
        client, peer, _ = await self._resolve(chat_id)
        sent = await client.get_messages(peer, ids=positive_message(message_id))
        if getattr(sent, 'id', None) != message_id or getattr(sent, 'chat_id', None) != chat_id:
            raise ApprovedTextDenied('message_readback_mismatch')
        reply = getattr(sent, 'reply_to', None)
        return ObservedText(chat_id=chat_id, message_id=message_id, text=sent.message,
                            reply_to=getattr(reply, 'reply_to_msg_id', None),
                            outgoing=sent.out is True and sent.sender_id == self.owner_id)
