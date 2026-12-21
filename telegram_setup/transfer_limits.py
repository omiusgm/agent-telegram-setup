"""Set the ordinary file limits on the registered tools of one MTProto account."""
import asyncio
import hashlib
from contextvars import ContextVar

PART_BYTES = 512 * 1024
MAX_DOWNLOAD = 4 * 1024**3
DEFAULT_PARTS = 4000
PREMIUM_PARTS = 8000
TRANSFER_TIMEOUT = 12 * 3600
FILE_TOOLS = frozenset({
    'download_media', 'send_file', 'upload_file', 'send_saved_video',
    'download_agent_attachment', 'download_saved_attachment', 'send_staged_saved_file',
    'agent_send_peer_file',
})
_in_transfer = ContextVar('telegram_file_transfer', default=False)


def sha256_file(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


async def upload_limit(client, me=None):
    """Use the current app configuration, retaining the protocol defaults offline."""
    if me is None:
        me = await asyncio.wait_for(client.get_me(), 10)
    premium = bool(getattr(me, 'premium', False))
    key = 'upload_max_fileparts_' + ('premium' if premium else 'default')
    parts = PREMIUM_PARTS if premium else DEFAULT_PARTS
    from telethon.tl.functions.help import GetAppConfigRequest
    try:
        result = await asyncio.wait_for(client(GetAppConfigRequest(hash=0)), 5)
        for item in result.config.value:
            if item.key == key:
                count = item.value.value
                if type(count) in (int, float) and 0 < count <= MAX_DOWNLOAD // PART_BYTES and int(count) == count:
                    parts = int(count)
                break
    except Exception:
        # Telegram still enforces the account's actual entitlement.
        pass
    return parts * PART_BYTES


def install_limits(runtime, upload):
    """Update the shared dictionary in place. Preserve the pinned upstream checkout."""
    from mcp.types import CallToolRequest
    limits = {'send_file': upload, 'upload_file': upload, 'download_media': MAX_DOWNLOAD}
    runtime.MAX_FILE_BYTES.update(limits)
    limits['send_saved_video'] = upload
    for name, maximum in limits.items():
        tool = runtime.mcp._tool_manager.get_tool(name)
        if tool is not None:
            tool.description = (tool.description or '') + (
                f'\nMaximum per file: {maximum} bytes. For long transfers use the local '
                'mcp_client.py with its extended file timeout. Do not retry uncertain sends.')
    # Apply the longer deadline only inside a file request, including concurrent calls.
    handlers = runtime.mcp._mcp_server.request_handlers
    original = handlers[CallToolRequest]
    normal_timeout = runtime._tool_timeout_seconds

    async def dispatch(req):
        token = _in_transfer.set(req.params.name in FILE_TOOLS)
        try:
            return await original(req)
        finally:
            _in_transfer.reset(token)

    def timeout(value=None):
        if value is None and _in_transfer.get():
            return TRANSFER_TIMEOUT
        return normal_timeout(value)

    runtime._tool_timeout_seconds = timeout
    handlers[CallToolRequest] = dispatch


def wait_for_file_reads(client):
    """Wait on the exact read-only MTProto part that was throttled. Never replay sends."""
    from telethon import errors, functions
    if getattr(client, "_telegram_read_waits", False):
        return
    original = client._call
    reads = (functions.upload.GetFileRequest, functions.upload.GetCdnFileRequest)
    throttled = (errors.FloodWaitError, errors.FloodPremiumWaitError)

    async def call(sender, request, *args, **kwargs):
        if not _in_transfer.get() or not isinstance(request, reads):
            return await original(sender, request, *args, **kwargs)
        deadline = asyncio.get_running_loop().time() + 300
        for attempt in range(7):
            try:
                return await original(sender, request, *args, **kwargs)
            except throttled as exc:
                delay = max(1, int(exc.seconds)) + 1
                if delay > 121 or attempt == 6 or asyncio.get_running_loop().time() + delay > deadline:
                    raise
                await asyncio.sleep(delay)

    client._call = call
    client._telegram_read_waits = True
