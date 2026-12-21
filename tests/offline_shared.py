"""Synthetic shared backend and real stdio relay; Internet is prohibited."""

import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if sys.platform == "win32" and (not os.environ.get("AGENT_TELEGRAM_HOME")
        or Path(os.environ["AGENT_TELEGRAM_HOME"]).name == "private"):
    raise RuntimeError("Synthetic home required")
original_connect = socket.socket.connect


def no_internet(self, address):
    if sys.platform == "win32" and isinstance(address, tuple) and address[0] in ("127.0.0.1","::1"):
        # Windows implements the asyncio socket pair using loopback.
        return original_connect(self, address)
    if self.family in {socket.AF_INET, socket.AF_INET6}:
        raise AssertionError('Offline test attempted an Internet connection')
    return original_connect(self, address)


socket.socket.connect = no_internet

if '--backend' in sys.argv:
    standalone = '--standalone' in sys.argv
    from mcp.types import ToolAnnotations
    from telegram_setup.config import connection_lock, save_credentials
    from telegram_setup.permissions import save_settings
    from telegram_setup.relay import socket_path
    from telegram_setup.server import prepare
    from telegram_setup.shared import serve_socket, should_keep_alive

    access = ['read', 'media', 'download', 'agent-attachments'] if standalone else ['read']
    save_settings({'schema_version': 1, 'enabled': access, 'transcription_engine': None})
    save_credentials({'api_id': 12345, 'api_hash': '0' * 32, 'authorized': True, 'user_id': 1000})
    with connection_lock():
        runner = prepare()

        if standalone:
            async def identity_only(account=None):
                return '{"type":"user","id":1000}'
            runner.mcp._tool_manager.get_tool("get_me").fn = identity_only

        identity_probed = False

        @runner.mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def offline_backend_identity() -> dict:
            global identity_probed
            identity_probed = True
            return {'pid': os.getpid(), 'synthetic': True}

        async def offline():
            await serve_socket(runner.mcp, socket_path(), idle_seconds=4 if standalone else 0.5,
                keep_alive=lambda: (standalone and not identity_probed) or should_keep_alive(runner._telegram_setup_permissions))

        runner._main = offline
        runner.main()
else:
    from telegram_setup import relay
    original_popen = subprocess.Popen

    def fake_backend(_args, **kwargs):
        return original_popen([sys.executable, str(Path(__file__).resolve()), '--backend'], **kwargs)

    relay.subprocess.Popen = fake_backend
    sys.exit(relay.main())
