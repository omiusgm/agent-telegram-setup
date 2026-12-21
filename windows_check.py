"""Offline Windows acceptance using only synthetic data. Never connect to a Telegram account."""

from __future__ import annotations
import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from telegram_setup.client import text_payload
from telegram_setup.config import ROOT, check_upstream
from telegram_setup import platform_io as host

SAFE_ARGS = ["-E", "-s", "-B", "-X", "utf8"]


@contextlib.asynccontextmanager
async def connected(home):
    params = StdioServerParameters(
        command=sys.executable,
        args=[*SAFE_ARGS, str(ROOT / "tests/offline_shared.py")],
        env=dict(os.environ, AGENT_TELEGRAM_HOME=str(home), AGENT_TELEGRAM_MANAGED_BACKEND="1"),
        cwd=str(ROOT),
    )
    async with stdio_client(params, errlog=sys.stderr) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        yield client


async def check_fixed_profile(home):
    from telegram_setup.agents import AgentRegistry
    from telegram_setup.windows_dot import profile, gateway_parameters

    registry = AgentRegistry(home / "agents.json")
    record = profile({"enabled": ["read", "agent-attachments"]}, "-1001234567891", 1, ["agent-attachments"])
    registry.save({"schema_version": 1, "agents": {"dot": record}})
    params = StdioServerParameters(
        **gateway_parameters(),
        cwd=str(ROOT),
        env=dict(os.environ, AGENT_TELEGRAM_HOME=str(home), AGENT_TELEGRAM_MANAGED_BACKEND="1"),
    )
    async with stdio_client(params, errlog=sys.stderr) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert {"telegram_status", "download_attachment", "read_attachment_chunk"} <= names
        assert not names & {"send_peer_text", "send_peer_file", "delete_message", "send_file"}
        reply = await client.call_tool("telegram_status", {})
        status = text_payload(reply)
        assert not reply.isError and status["connected"] and not status["all_chats"]
        assert status["allowed_chat_count"] == 1 and status["attachment_max_bytes"] == 4294967296
        disabled = dict(record, enabled=False)
        registry.save({"schema_version": 1, "agents": {"dot": disabled}})
        denied = await client.call_tool("telegram_status", {})
        assert denied.isError or not text_payload(denied).get("connected")
    print("Dot local stdio profile, 4 GiB attachment limit and revocation passed.", flush=True)


async def clients(home):
    # The dedicated Windows host belongs to the user, outside the lifetime of a single MCP client.
    backend = subprocess.Popen(
        [sys.executable, *SAFE_ARGS, str(ROOT / "tests/offline_shared.py"), "--backend", "--standalone"],
        cwd=ROOT,
        env=dict(os.environ, AGENT_TELEGRAM_HOME=str(home)),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(240):
            while not (home / "backend.pipe.json").is_file():
                if backend.poll() is not None:
                    raise RuntimeError("Offline backend could not start")
                await asyncio.sleep(0.1)
            async with connected(home) as first:
                async with connected(home) as second:
                    a, b = await asyncio.gather(
                        first.call_tool("offline_backend_identity", {}),
                        second.call_tool("offline_backend_identity", {}),
                    )
                    ident = text_payload(a)
                    if a.isError or b.isError or not ident or ident != text_payload(b):
                        raise RuntimeError("Shared server identity does not match")
                    if not ident["synthetic"] or ident["pid"] != backend.pid:
                        raise RuntimeError("Unexpected server identity")
                    names = {t.name for t in (await first.list_tools()).tools}
                    if not {"get_me", "list_chats"} <= names or {"send_message", "send_file"} & names:
                        raise RuntimeError("Read-only isolation failed")
                assert text_payload(await first.call_tool("offline_backend_identity", {})) == ident
                await check_fixed_profile(home)
        backend.wait(timeout=20)
        assert backend.returncode == 0 and not (home / "backend.pipe.json").exists()
    finally:
        if backend.poll() is None:
            backend.terminate()
            backend.wait(timeout=10)
    print("Two stdio clients used one synthetic backend. Access policy passed.", flush=True)


def check_wizard(home):
    from telegram_setup.web_setup import SetupController, SetupHTTPServer
    from telegram_setup import permissions
    import http.client
    import threading

    controller = SetupController()
    server = SetupHTTPServer(controller, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:

        def status(with_auth):
            headers = {"Authorization": "Bearer " + server.token} if with_auth else {}
            c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                c.request("GET", "/api/status", headers=headers)
                r = c.getresponse()
                return r.status, json.loads(r.read())
            finally:
                c.close()

        assert status(False)[0] == 401
        code, info = status(True)
        assert code == 200 and info["windows"] and info["dependencies_ready"]
        assert not info["api_configured"]
        controller.install(dict(enabled=["read", "media", "download", "forward"]))
        deadline = time.monotonic() + 15
        while controller.status()["busy"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert controller.status()["state"] == "installed"
        assert set(permissions.load_settings()["enabled"]) == {"read", "media", "download", "forward"}
    finally:
        server.shutdown()
        server.server_close()
        controller.close()
        thread.join(3)
    child = subprocess.run(
        [sys.executable, *SAFE_ARGS, "-m", "telegram_setup.web_login"],
        cwd=ROOT,
        input=b'{"method":"synthetic-only"}\n',
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    assert b'"state": "error"' in child.stdout and b"invalid_input" in child.stdout
    assert not (home / "credentials.json").exists()
    print("Local setup, private input, selection and permission persistence passed.", flush=True)


async def check_attachments(base):
    import qrcode
    from pypdf import PdfWriter
    from telegram_setup.bounded_inspection import Limits, run_worker

    limits = Limits(worker_seconds=45)
    for kind in ("image", "text", "pdf"):
        folder = host.make_directory(base / ("Просмотр " + kind))
        raw = folder / "input.bin"
        if kind == "image":
            # This code only encodes text from the fixture, never a Telegram login.
            qrcode.make("synthetic-attachment-only").save(raw, format="PNG")
        if kind == "text":
            raw.write_text("Текст для проверки", encoding="utf-8")
        if kind == "pdf":
            doc = PdfWriter()
            doc.add_blank_page(width=320, height=240)
            with raw.open("wb") as stream:
                doc.write(stream)
        result = await run_worker(folder, kind, limits)
        assert result["kind"] == kind
        if kind == "image":
            assert result["data"][:2] == bytes((255, 216)) and result["format"] == "jpeg"
        elif kind == "text":
            assert result["text"] == "Текст для проверки"
        else:
            assert "1 of 1" in result["text"]
    print("Windows preview checks passed for QR graphics, UTF-8 text and PDF.", flush=True)


def check_codex(home):
    from telegram_setup.windows_runtime import register_codex
    import tomllib

    file = home / "config.toml"
    file.write_text('[mcp_servers.keep]\ncommand = "keep"\n', encoding="utf-8")
    assert register_codex(file) == "configured"
    assert register_codex(file) == "already_configured"
    data = tomllib.loads(file.read_text("utf-8"))
    assert data["mcp_servers"]["keep"]["command"] == "keep"
    assert data["mcp_servers"]["telegram-personal"]["args"][-1] == str(ROOT / "server.py")
    assert len(list(home.glob("*.bak"))) == 1
    print("Codex config copy, preservation and second run passed.", flush=True)


def main():
    if not host.WINDOWS or not __debug__:
        raise RuntimeError("This check requires Windows Python in normal mode")
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args()
    check_upstream()
    for name in tuple(os.environ):
        if name.startswith(("AGENT_TELEGRAM_", "TELEGRAM_")):
            os.environ.pop(name)
    with tempfile.TemporaryDirectory(prefix="telegram-check-") as temp:
        base = Path(temp)
        home = host.make_directory(base / "Тест Telegram")
        os.environ["AGENT_TELEGRAM_HOME"] = str(home)
        check_wizard(home)
        check_codex(home)
        asyncio.run(check_attachments(base))
        async_home = host.make_directory(base / "Общий сервер")
        try:
            asyncio.run(clients(async_home))
        finally:
            for _ in range(100):
                if not (async_home / "backend.pipe.json").exists():
                    break
                time.sleep(0.1)
            # Backend releases the SQLite session just after closing its pipe.
            time.sleep(0.5)
        for script in (
            [
                ["verify_mcp.py"] + (["--all-permissions"] if args.all else []),
                ["scripts/check_large_transfers.py", "boundary"],
            ]
            if args.all
            else [["verify_mcp.py"]]
        ):
            subprocess.run(
                [sys.executable, *SAFE_ARGS, str(ROOT / script[0]), *script[1:]],
                cwd=ROOT,
                check=True,
                timeout=900,
            )
    print("Windows offline checks passed. No live login, messages or changes to Codex.", flush=True)


if __name__ == "__main__":
    main()
