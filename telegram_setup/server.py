"""Prepare the pinned upstream; the shared backend owns the account lock."""

from . import platform_io as host
import asyncio
import os
import sys

from .config import UPSTREAM, check_upstream, configure_environment, connection_lock, load_credentials, prepare_private
from .access_guard import enforce_transcription_engine, enforce_permission_snapshot


def prepare():
    check_upstream()
    data = load_credentials()
    if not data.get("authorized"):
        raise RuntimeError("Сначала завершите локальный вход: python -m telegram_setup.login")
    settings = configure_environment(data)
    files = prepare_private() / "files"
    host.make_directory(files)
    files.chmod(0o700)
    os.chdir(UPSTREAM)
    sys.path.insert(0, str(UPSTREAM))
    sys.argv = [str(UPSTREAM / "main.py"), str(files)]
    from telegram_mcp import runner
    from telegram_mcp import tools  # noqa: F401  # register tools before filtering
    from telegram_mcp import runtime
    from telegram_mcp.install_guard import assert_safe_distribution
    assert_safe_distribution()
    from .history_pages import register_history_page
    from .dialog_pages import register_dialog_page
    from .owned_inventory import register_owned_inventory
    from .search_pages import register_search_pages
    from .saved_files import register_saved_files
    from .photos import register_photos
    from .peer_profiles import register_peer_profiles
    from .requested_sources import register_requested_source
    from .poll_backend import register_poll_backend
    from .owned_bots import register_owned_bots
    from .newbot_backend import register_newbot_backend
    from .owner_bot_notification_backend import register_owner_bot_notifications
    from .permissions import native_telegram_transcription_enabled, peer_text_backend_enabled
    register_history_page(runtime)
    register_dialog_page(runtime)
    register_owned_inventory(runtime)
    register_search_pages(runtime)
    register_saved_files(runtime)
    register_photos(runtime)
    register_peer_profiles(runtime)
    register_requested_source(runtime)
    register_poll_backend(runtime)
    register_owned_bots(runtime)
    register_newbot_backend(runtime, creation_enabled='agent-bot-create' in settings['enabled'])
    register_owner_bot_notifications(runtime)
    voice_services = None
    active = set(settings['enabled'])
    if 'saved-video' in active:
        from .saved_video import register_saved_video
        register_saved_video(runtime, files.parent)
    if 'bot-buttons' in active:
        from .bot_buttons import register_bot_buttons
        from .bot_control_policy import local_authorizer
        register_bot_buttons(runtime, files.parent / 'bot-controls', local_authorizer(runtime))
    if 'stickers' in active:
        from .sticker_tools import register_sticker_tools
        register_sticker_tools(runtime, files.parent)
    if 'stories' in active:
        from .story_tools import register_story_tools
        register_story_tools(runtime, files.parent)
    if native_telegram_transcription_enabled() or 'agent-voice' in active:
        from .native_transcription import register_native_transcription
        voice_services = register_native_transcription(runtime, runner.clients, data['user_id'])
    if peer_text_backend_enabled() or 'agent-peer-text' in active:
        from .peer_text_backend import register_peer_text_backend
        register_peer_text_backend(runtime, owner_id=data['user_id'])
    if "agent-peer-file" in settings["enabled"]:
        from .peer_files import register_peer_file_backend
        register_peer_file_backend(runtime, owner_id=data["user_id"])
    else:
        # These optional tools do not exist unless registered above. The pinned
        # runner rejects exclusions of nonexistent tools. Never drop an actual guard.
        absent = {"agent_get_peer_file_approval","agent_get_peer_file_receipt"}
        manager = runner.mcp._tool_manager
        if any(manager.get_tool(n) is not None for n in absent | {"agent_send_peer_file"}):
            raise RuntimeError("Unexpected peer-file registration")
        # read-only is itself hyphenated. Partition after that exact prefix.
        tools = os.environ["TELEGRAM_EXPOSED_TOOLS"]
        if not tools.startswith("read-only"):
            raise RuntimeError("Unexpected Telegram policy")
        suffix, _, excluded = tools[len("read-only"):].partition("-")
        keep = [n for n in excluded.split(",") if n and n not in absent]
        os.environ["TELEGRAM_EXPOSED_TOOLS"] = "read-only"+suffix+("-"+",".join(keep) if keep else "")
    from .bounded_inspection import register as register_bounded_inspection
    register_bounded_inspection(runtime, temp_root=files)
    from .download_path_guard import install_download_path_guard
    install_download_path_guard(runner.mcp, files_root=files)
    enforce_transcription_engine(runner.mcp, settings)
    enforce_permission_snapshot(runner.mcp, settings)
    from .action_audit import ActionLog, install_audit, watch_deletions
    audit = ActionLog(prepare_private())
    from .message_deletion_mcp import register_backend as register_deletion_backend
    register_deletion_backend(runtime, data["user_id"], audit)
    install_audit(runner.mcp, audit)
    for client in runner.clients.values():
        watch_deletions(client, audit)
    from .telegram_provenance import install_provenance
    install_provenance(runner.mcp)
    runner._telegram_setup_permissions = settings

    async def serve_checked():
        try:
            for client in runner.clients.values():
                await asyncio.wait_for(client.connect(), timeout=45)
                if not await client.is_user_authorized():
                    raise RuntimeError("Сессия больше не авторизована. Выполните локальный вход.")
                me = await client.get_me()
                if me.bot or me.id != data["user_id"]:
                    raise RuntimeError("Аккаунт не совпадает с сохранённым владельцем.")
                if voice_services is not None:
                    await voice_services[id(client)].activate(me.id)
            from .transfer_limits import upload_limit, install_limits, wait_for_file_reads
            if host.WINDOWS:
                wait_for_file_reads(runtime.get_client(None))
            install_limits(runtime, await upload_limit(runtime.get_client(None), me))
            # No full-dialog cache warmer: read only on an explicit MCP call.
            await runner._serve("stdio")
        finally:
            await asyncio.gather(*(client.disconnect() for client in runner.clients.values()), return_exceptions=True)
            for lock in runner._session_locks.values():
                lock.release()
            runner._session_locks.clear()

    runner._main = serve_checked
    return runner


def main():
    try:
        with connection_lock():
            prepare().main()
        return 0
    except (ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print("MCP не запущен; тип ошибки: " + type(exc).__name__, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

