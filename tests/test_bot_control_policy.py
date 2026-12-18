"""Verify the shared-runtime ACL remains in force for bot actions."""

import unittest
from types import SimpleNamespace
from telegram_setup.bot_control_policy import local_authorizer


class Runtime:
    def __init__(self): self.allowed = True; self.multi = False; self.actual_id = 42
    def is_multi_mode(self): return self.multi
    def get_client(self, account): return object()
    async def ensure_connected(self, client): pass
    async def resolve_entity(self, chat_id, client): return SimpleNamespace(id=self.actual_id)
    def get_marked_id(self, entity): return entity.id
    def check_chat_access(self, chat_id, entity): return None if self.allowed else 'restricted'


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self): self.runtime = Runtime(); self.check = local_authorizer(self.runtime)

    async def test_explicit_same_peer_is_allowed_for_selected_action(self):
        await self.check(None, 42, 'callback')
        await self.check(None, 42, 'read_buttons')

    async def test_existing_chat_acl_and_peer_match_apply_to_writes_and_reads(self):
        self.runtime.allowed = False
        for action in ('read_buttons', 'callback', 'reply_text', 'inline_result_send'):
            with self.subTest(action=action), self.assertRaises(PermissionError):
                await self.check(None, 42, action)
        self.runtime.allowed = True; self.runtime.actual_id = 43
        with self.assertRaises(PermissionError): await self.check(None, 42, 'callback')

    async def test_unknown_action_multi_account_and_invalid_receipt_scope_fail(self):
        with self.assertRaises(PermissionError): await self.check(None, 42, 'unknown')
        with self.assertRaises(PermissionError): await self.check(None, 42, 'read_button_receipt')
        await self.check(None, None, 'read_button_receipt')
        self.runtime.multi = True
        with self.assertRaises(PermissionError): await self.check(None, 42, 'callback')
        await self.check('selected', 42, 'callback')


if __name__ == '__main__': unittest.main()
