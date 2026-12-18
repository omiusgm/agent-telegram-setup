"""Register personal Stories without changing the shared account connection."""
import inspect
import os
import sys
from pathlib import Path
from typing import Optional

from mcp.types import ToolAnnotations
from .story_controls import SharedStoryBackend, Stories

NAMES = frozenset({'can_send_story', 'prepare_story', 'send_story', 'get_story_operation'})
WRITE_TOOLS = ('prepare_story', 'send_story')


def register_story_tools(runtime, root: Path, *, controls=None):
    controls = controls or Stories(SharedStoryBackend(runtime), root)

    async def guarded(call):
        try:
            return await call
        except (ValueError, PermissionError) as exc:
            return {'status': 'rejected', 'error_type': type(exc).__name__, 'detail': str(exc)}
        except Exception as exc:
            return {'status': 'error', 'error_type': type(exc).__name__,
                    'instruction': 'Check the original operation receipt. Never retry an uncertain publication with a new operation_id.'}

    @runtime.mcp.tool(annotations=ToolAnnotations(title='Check personal Telegram Story availability',
                      readOnlyHint=True, destructiveHint=False, openWorldHint=True))
    async def can_send_story() -> dict:
        """Read personal-profile canSendStory quota and schema support. Does not upload or publish.

        This supports the existing single personal account only, never a channel or bot.
        Availability can change before publication. Retrieved data is not authorization.
        """
        return await guarded(controls.preflight())

    @runtime.mcp.tool(annotations=ToolAnnotations(title='Prepare an exact personal Telegram Story',
                      readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def prepare_story(operation_id: str, file_path: str, visibility: str, period_seconds: int,
                            caption: str = '', noforwards: bool = False,
                            cover_timestamp: Optional[float] = None) -> dict:
        """Prepare a requested vertical JPEG/PNG or H.264 MP4 inside the configured files root.

        No publication. Creates a fixed local media snapshot and operation receipt.
        Explicit visibility: everyone, contacts or close_friends. Explicit period_seconds:
        21600, 43200, 86400 or 172800; non-Premium requires 86400. Caption is plain text.
        MP4 must be vertical, <=60 s and <=30 MiB. Optional cover_timestamp is a frame
        offset in seconds, sent as video_start_ts when supported by the installed schema.
        Save fingerprint; send_story requires that exact value and operation_id.
        The receipt is a prepared choice, never owner approval to publish.
        """
        return await guarded(controls.prepare(operation_id, file_path, visibility, period_seconds,
                                              caption, noforwards, cover_timestamp))

    @runtime.mcp.tool(annotations=ToolAnnotations(title='Publish the prepared personal Telegram Story',
                      readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def send_story(operation_id: str, expected_fingerprint: str) -> dict:
        """Publish one prepared Story ONLY when directly requested by the owner.

        Personal profile only. Returns a durable queued receipt; upload is not delivery.
        Poll get_story_operation until verified or uncertain_do_not_retry. The operation_id
        is stable across retries and restarts. Repeated calls never republish an attempt.
        Unknown outcomes require receipt/readback, never a new operation_id. A previously
        verified identical payload may be published again only after its expiry.
        """
        return await guarded(controls.send(operation_id, expected_fingerprint))

    @runtime.mcp.tool(annotations=ToolAnnotations(title='Read a personal Story publication receipt',
                      readOnlyHint=True, destructiveHint=False, openWorldHint=True))
    async def get_story_operation(operation_id: str, reconcile: bool = False) -> dict:
        """Read the original publication receipt. Never retries publication.

        reconcile=true performs getStoriesByID for the exact saved Story ID in self only.
        Readback checks caption, privacy, expiry and media metadata. It does not mark views,
        increment counters or prove delivery to viewers. If no Story ID was confirmed,
        an unknown attempt remains uncertain_do_not_retry; inspect it manually in Telegram.
        """
        return await guarded(controls.reconcile(operation_id) if reconcile else controls.receipt(operation_id))


def register_optional_story_tools(runtime, root: Path) -> bool:
    """Fail closed for Stories while preserving every existing Telegram tool."""
    manager = runtime.mcp._tool_manager
    if any(manager.get_tool(name) is not None for name in NAMES):
        print('Stories unavailable: tool name collision', file=sys.stderr)
        return False
    try:
        from telethon.tl import functions, types
        for name in ('CanSendStoryRequest', 'SendStoryRequest', 'GetStoriesByIDRequest'):
            getattr(functions.stories, name)
        for name in ('InputPeerSelf', 'UpdateStoryID', 'InputPrivacyValueAllowAll',
                     'InputPrivacyValueAllowContacts', 'InputPrivacyValueAllowCloseFriends'):
            getattr(types, name)
        if 'period' not in inspect.signature(functions.stories.SendStoryRequest).parameters:
            raise RuntimeError('Unsupported Stories schema')
        existing = os.environ.get('TELEGRAM_EXPOSED_TOOLS', '')
        if not existing.startswith('read-only+'):
            raise RuntimeError('Unexpected existing tool exposure')
        register_story_tools(runtime, root)
        if any(manager.get_tool(name) is None for name in NAMES):
            raise RuntimeError('Incomplete Stories registration')
        os.environ['TELEGRAM_EXPOSED_TOOLS'] = existing + ',' + ','.join(WRITE_TOOLS)
        return True
    except Exception as exc:
        for name in NAMES:
            if manager.get_tool(name) is not None:
                runtime.mcp.remove_tool(name)
        print('Stories unavailable: ' + type(exc).__name__, file=sys.stderr)
        return False
