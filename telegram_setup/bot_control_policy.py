"""Use the local Telegram account's existing ACL for exact bot interactions."""

_ACTIONS = frozenset({'read_buttons', 'callback', 'reply_text', 'inline_query',
                      'inline_query_bot', 'inline_result_send', 'read_button_receipt'})


def local_authorizer(runtime):
    async def authorize(account, chat_id, action):
        if action not in _ACTIONS:
            raise PermissionError('Unknown bot interaction')
        if account is None and runtime.is_multi_mode():
            raise PermissionError('Explicit account required')
        client = runtime.get_client(account)
        await runtime.ensure_connected(client)
        if action == 'read_button_receipt':
            if chat_id is not None:
                raise PermissionError('Unexpected receipt scope')
            return
        if type(chat_id) is not int or chat_id == 0:
            raise PermissionError('Exact numeric chat required')
        entity = await runtime.resolve_entity(chat_id, client)
        if entity is None or runtime.get_marked_id(entity) != chat_id:
            raise PermissionError('Chat identity unavailable')
        if runtime.check_chat_access(chat_id, entity):
            raise PermissionError('Chat restricted by existing settings')
    return authorize
