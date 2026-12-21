"""Installed Windows entry point. No account files in the download directory."""

import json
import subprocess
import sys

from telegram_setup.config import ROOT, check_upstream, prepare_private
from telegram_setup.windows_runtime import config_text, server_parameters, register_codex


def main():
    action = sys.argv[1]
    check_upstream()
    private = prepare_private()
    if action == "install":
        print("Telegram MCP for Windows is installed.")
        return 0
    if action == "paths":
        print(config_text())
        print(
            json.dumps(
                {"mcpServers": {"telegram-personal": server_parameters()}}, ensure_ascii=False, indent=2
            )
        )
        print("Files:", private / "files")
        return 0
    if action == "run":
        from telegram_setup.shared import main as serve
        from telegram_setup.relay import socket_path, connect

        other = connect(socket_path())
        if other is not None:
            other.close()
            print(
                "Сервер уже работает. Для отдельного запуска закройте клиенты этой установки, подождите 10 секунд и откройте RUN.cmd заново."
            )
            return 0
        print(
            "Оставьте это окно открытым для общего сервера. Чтобы остановить его, нажмите Ctrl+C.", flush=True
        )
        return serve(["--persistent"])
    if action == "dot":
        from telegram_setup.windows_dot import main as profile

        return profile()
    if action == "codex":
        print(register_codex())
        print("Restart Codex to load the connection.")
        return 0
    if action == "setup":
        from telegram_setup.web_setup import main as setup

        sys.argv = [str(ROOT / "setup_web.py"), "--open"]
        return setup()
    cmd = [sys.executable, "-E", "-s", "-B", "-X", "utf8"]
    if action == "check":
        return subprocess.run(cmd + [str(ROOT / "windows_check.py")], cwd=ROOT).returncode
    if action == "status":
        return subprocess.run(cmd + [str(ROOT / "mcp_client.py"), "status"], cwd=ROOT).returncode
    raise ValueError("Unknown action")


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as error:
        print("Could not complete this step.", type(error).__name__, file=sys.stderr)
        if sys.argv[1] == "check":
            import traceback
            trace = traceback.extract_tb(error.__traceback__)
            print("Offline check failed in", trace[-1].name, trace[-1].lineno,
                  "error", getattr(error,"winerror",None), file=sys.stderr)
        if sys.argv[1] == "dot" and isinstance(error, (ValueError, RuntimeError)):
            print(
                "Проверьте выбор прав в START.cmd, ID чатов, срок и существующий профиль Dot.",
                file=sys.stderr,
            )
        if isinstance(error, ValueError) and str(error) in (
            "another_codex_connection",
            "custom_codex_config",
        ):
            print("Existing Codex entry was kept. Run PATHS.cmd to see the correct paths.", file=sys.stderr)
        rc = 1
    raise SystemExit(rc or 0)
