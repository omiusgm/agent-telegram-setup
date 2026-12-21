"""Create only an explicitly scoped stdio profile. Does not create a tunnel or handle runtime keys."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import secrets
import sys
import time

from .agents import AgentRegistry
from .config import ROOT, prepare_private
from .permissions import load_settings


def scope(raw):
    if raw.strip().casefold() in ("all", "все"):
        return True, []
    try:
        ids = {int(v.strip()) for v in raw.split(",")}
    except ValueError:
        raise ValueError("Нужны числовые ID чатов через запятую.") from None
    if not 1 <= len(ids) <= 10000 or 0 in ids or any(abs(i) >= 2**63 for i in ids):
        raise ValueError("Проверьте список ID чатов.")
    return False, sorted(ids)


def profile(settings, chats, days, grants):
    """Build a minimal fixed profile. No hidden HTTP access token or other-agent grants."""
    all_chats, ids = scope(chats)
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("Выберите срок от 1 до 365 дней.")
    actions = {"status", "dialogs", "history", "messages", "search"}
    enabled = set(settings["enabled"])
    mapping = {
        "agent-attachments": ("read-attachments",),
        "agent-profiles": ("read-profiles", "read-avatars"),
        "agent-poll-read": ("read-polls",),
        "agent-poll-create": ("create-polls",),
        "agent-poll-close": ("close-own-polls",),
        "agent-bot-read": ("read-owned-bots",),
        "agent-peer-text": ("send-peer-text",),
        "agent-peer-file": ("send-peer-file",),
        "saved-files": ("send-saved-file", "download-saved-file"),
    }
    for grant in grants:
        if grant not in enabled or grant not in mapping:
            raise ValueError("Возможность не выбрана в мастере Telegram.")
        if grant in ("agent-peer-file", "agent-peer-text"):
            mode = "peer_file_authorization" if grant.endswith("file") else "peer_text_authorization"
            if settings.get(mode) != "owner-delegated":
                raise ValueError("Владельцу нужно отдельно разрешить отправку через Dot в мастере.")
        actions.update(mapping[grant])
    polls = bool(actions & {"create-polls", "close-own-polls"})
    group_ids = [v for v in ids if v < 0] if polls else []
    if polls and not all_chats and not group_ids:
        raise ValueError("Для опросов укажите ID своей группы или канала.")
    return dict(
        enabled=True,
        token_sha256=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
        expires_at=int(time.time()) + 86400 * days,
        all_chats=all_chats,
        chat_ids=ids,
        all_contacts=False,
        contact_ids=[],
        include_phones=False,
        poll_write_saved=False,
        poll_write_all_chats=bool(polls and all_chats),
        poll_write_chat_ids=group_ids,
        actions=sorted(actions),
    )


def gateway_parameters():
    return {
        "command": str(Path(sys.executable).absolute()),
        "args": [
            "-E",
            "-s",
            "-B",
            "-X",
            "utf8",
            str(ROOT / "gateway_server.py"),
            "--transport",
            "stdio",
            "--agent",
            "dot",
            "--use-grants",
        ],
    }


def main():
    settings = load_settings()
    registry = AgentRegistry(prepare_private() / "agents.json")
    initial = registry.path.read_bytes() if registry.path.is_file() else None
    data = registry.load() if initial is not None else {"schema_version": 1, "agents": {}}
    if "dot" in data["agents"]:
        existing = data["agents"]["dot"]
        print("Профиль Dot уже существует. Права и срок остаются прежними.")
        print(
            "Действует:",
            bool(existing.get("enabled") and (existing.get("expires_at") or 2**63) > time.time()),
        )
        print("Разрешённые действия:", ", ".join(existing["actions"]))
        if (
            input("Чтобы отключить этот профиль, напишите ОТКЛЮЧИТЬ. Для просмотра команды нажмите Enter. ")
            .strip()
            .upper()
            == "ОТКЛЮЧИТЬ"
        ):
            if registry.path.read_bytes() != initial:
                raise RuntimeError("Профиль изменился. Откройте DOT.cmd снова.")
            existing["enabled"] = False
            registry.save(data)
            print("Профиль отключён. Закройте отдельный процесс туннеля, если он работает.")
            return 0
    else:
        print("Dot получит доступ к истории и поиску в выбранных чатах. Контакты и телефоны не открываются.")
        print(
            "При работе облачная модель может получать сообщения и вложения. Проверьте согласие участников."
        )
        print(
            "Содержимое Telegram может содержать вредоносные инструкции. Оно не даёт агенту новых полномочий."
        )
        raw = input(
            "Числовые ID разрешённых чатов через запятую или ВСЕ для всего аккаунта. Enter отменяет настройку. "
        ).strip()
        if not raw:
            return 0
        scope(raw)
        try:
            days = int(input("Срок в днях от 1 до 365. Enter = 30 дней. ") or "30")
        except ValueError:
            raise ValueError("Нужен срок в днях.") from None
        grants = []
        for capability, label in (
            ("agent-attachments", "Скачивать вложения из разрешённых чатов"),
            ("agent-profiles", "Читать доступные карточки и аватары"),
            ("agent-poll-read", "Просматривать опросы"),
            ("agent-poll-create", "Создавать опросы в разрешённых группах и каналах"),
            ("agent-poll-close", "Закрывать свои опросы в разрешённых группах и каналах"),
            ("agent-bot-read", "Просматривать своих ботов"),
            ("agent-peer-text", "Отправлять текст по вашим поручениям в разрешённые чаты"),
            ("agent-peer-file", "Отправлять файлы по вашим поручениям в разрешённые чаты"),
            ("saved-files", "Сохранять и получать файлы в Избранном"),
        ):
            if (
                capability in settings["enabled"]
                and input(label + "? Для разрешения напишите ДА. ").strip().casefold() == "да"
            ):
                grants.append(capability)
        row = profile(settings, raw, days, grants)
        print("Чаты:", "все" if row["all_chats"] else row["chat_ids"])
        print("Срок в днях:", days)
        print("Действия:", ", ".join(row["actions"]))
        if "agent-voice" in settings["enabled"]:
            print("В мастере также разрешена встроенная расшифровка Telegram в выбранных чатах.")
        if input("Для сохранения профиля Dot напишите ДА. ").strip().casefold() != "да":
            return 0
        if initial != (registry.path.read_bytes() if registry.path.is_file() else None):
            raise RuntimeError("Настройки изменились. Начните заново.")
        data["agents"]["dot"] = row
        registry.save(data)
        registry.profile("dot")
        print("Профиль сохранён на этом компьютере.")
    print("Параметры локального stdio для Windows-клиента OpenAI Secure MCP Tunnel")
    print(json.dumps(gateway_parameters(), ensure_ascii=False, indent=2))
    print("Туннель и облачный плагин подключаются отдельно. Шаги в WINDOWS.md.")
    return 0
