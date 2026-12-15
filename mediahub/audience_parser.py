import asyncio
import csv
import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterable, Optional

from telethon import TelegramClient
from telethon.errors import (
    ChatAdminRequiredError,
    ChannelPrivateError,
    FloodWaitError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import Channel, Chat, User

from .config import settings

DEFAULT_MAX_MEMBERS = int(os.getenv("AUDIENCE_MAX_MEMBERS", "5000"))
DEFAULT_MESSAGES_TO_SCAN = int(os.getenv("AUDIENCE_MESSAGES_TO_SCAN", "50"))
DEFAULT_COMMENTS_PER_MESSAGE = int(os.getenv("AUDIENCE_COMMENTS_PER_MESSAGE", "50"))
DEFAULT_MAX_COMMENTERS = int(os.getenv("AUDIENCE_MAX_COMMENTERS", "2000"))
COLLECT_TIMEOUT = int(os.getenv("AUDIENCE_TIMEOUT", "180"))


@dataclass
class AudienceUser:
    user_id: int
    username: str = ""
    first_name: str = ""
    last_name: str = ""
    is_premium: bool = False
    is_bot: bool = False
    is_verified: bool = False
    is_deleted: bool = False
    source: str = ""          # "admin" | "member" | "commenter"
    messages_count: int = 0

    def as_row(self):
        return asdict(self)

    def as_dict(self):
        return asdict(self)


CSV_FIELDS = [
    "user_id", "username", "first_name", "last_name",
    "is_premium", "is_bot", "is_verified", "is_deleted",
    "source", "messages_count",
]


def _user_to_audience(user: User, source: str, messages_count: int = 0) -> AudienceUser:
    return AudienceUser(
        user_id=user.id,
        username=user.username or "",
        first_name=user.first_name or "",
        last_name=user.last_name or "",
        is_premium=bool(getattr(user, "premium", False)),
        is_bot=bool(getattr(user, "bot", False)),
        is_verified=bool(getattr(user, "verified", False)),
        is_deleted=bool(getattr(user, "deleted", False)),
        source=source,
        messages_count=messages_count,
    )


async def resolve_entity(client: TelegramClient, target: str):
    target = (target or "").strip()
    if not target:
        raise ValueError("Пустая ссылка на канал.")
    if "t.me/" in target:
        target = target.split("t.me/")[-1]
        target = target.split("?")[0].split("/")[0].strip("/")
        if target.startswith("+"):
            return await client.get_entity(target)
        target = "@" + target
    if target.isdigit():
        target = int(target)
    try:
        return await client.get_entity(target)
    except UsernameNotOccupiedError:
        raise RuntimeError(f"Канал {target} не найден.")
    except UsernameInvalidError:
        raise RuntimeError(f"Некорректный username: {target}")


async def _collect_admins(client: TelegramClient, entity) -> dict:
    users = {}
    try:
        full = await client(GetFullChannelRequest(channel=entity))
        for p in full.chat.participants.participants:
            if isinstance(p, User):
                users[p.id] = _user_to_audience(p, "admin")
    except Exception as error:
        print(f"Ошибка сбора админов: {type(error).__name__}: {error}")
    return users


async def collect_members(client: TelegramClient, entity, limit: int = DEFAULT_MAX_MEMBERS):
    users = {}
    source = "member" if (isinstance(entity, (Chat, Channel)) and not getattr(entity, "broadcast", False)) else "admin"

    try:
        async for user in client.iter_participants(entity, limit=limit):
            if isinstance(user, User):
                users.setdefault(user.id, _user_to_audience(user, source))
    except ChatAdminRequiredError:
        users.update(await _collect_admins(client, entity))
    except ChannelPrivateError:
        raise RuntimeError("Канал закрытый — публичные данные недоступны.")
    except FloodWaitError as error:
        raise RuntimeError(f"Telegram ограничил запросы. Подожди {error.seconds} сек.")
    except Exception as error:
        print(f"Ошибка сбора участников: {type(error).__name__}: {error}")

    return list(users.values())


async def collect_commenters(
    client: TelegramClient,
    entity,
    messages_scan: int = DEFAULT_MESSAGES_TO_SCAN,
    comments_per_message: int = DEFAULT_COMMENTS_PER_MESSAGE,
    max_commenters: int = DEFAULT_MAX_COMMENTERS,
):
    users = {}

    linked_chat_id = None
    try:
        full = await client(GetFullChannelRequest(channel=entity))
        linked_chat_id = full.chat.linked_chat_id
    except Exception:
        linked_chat_id = getattr(entity, "linked_chat_id", None)

    target_chat = None
    if linked_chat_id:
        try:
            target_chat = await client.get_entity(linked_chat_id)
        except Exception as error:
            print(f"Не удалось открыть обсуждение: {type(error).__name__}: {error}")
            return []
    elif getattr(entity, "megagroup", False):
        target_chat = entity
    else:
        return []

    total_limit = min(messages_scan * comments_per_message, 5000)
    try:
        async for message in client.iter_messages(target_chat, limit=total_limit):
            if len(users) >= max_commenters:
                break

            sender = getattr(message, "sender", None)
            if not isinstance(sender, User):
                from_id = getattr(message, "from_id", None)
                user_id = getattr(from_id, "user_id", None) if from_id else None
                if not user_id:
                    continue
                try:
                    sender = await client.get_entity(user_id)
                except Exception:
                    continue
                if not isinstance(sender, User):
                    continue

            if sender.id in users:
                users[sender.id].messages_count += 1
            else:
                users[sender.id] = _user_to_audience(sender, "commenter", messages_count=1)

    except FloodWaitError as error:
        print(f"FloodWait {error.seconds}s при обходе обсуждения.")
    except Exception as error:
        print(f"Ошибка обхода комментариев: {type(error).__name__}: {error}")

    return list(users.values())


def merge_users(*lists: Iterable[AudienceUser]) -> list:
    priority = {"commenter": 3, "member": 2, "admin": 1}
    merged = {}
    for user_list in lists:
        for user in user_list:
            existing = merged.get(user.user_id)
            if existing is None:
                merged[user.user_id] = user
                continue
            existing.messages_count += user.messages_count
            if priority.get(user.source, 0) > priority.get(existing.source, 0):
                existing.source = user.source
    return list(merged.values())


def apply_filters(
    users: list,
    *,
    exclude_bots: bool = True,
    exclude_deleted: bool = True,
    only_username: bool = False,
    only_premium: bool = False,
    only_verified: bool = False,
    min_messages: int = 0,
    sources: Optional[set] = None,
):
    result = []
    for user in users:
        if exclude_bots and user.is_bot:
            continue
        if exclude_deleted and user.is_deleted:
            continue
        if only_username and not user.username:
            continue
        if only_premium and not user.is_premium:
            continue
        if only_verified and not user.is_verified:
            continue
        if user.messages_count < min_messages:
            continue
        if sources and user.source not in sources:
            continue
        result.append(user)
    return result


def export_csv(users: list, path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for user in users:
            writer.writerow(user.as_row())
    return path


def save_raw(users: list, path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump([u.as_dict() for u in users], f, ensure_ascii=False)
    return path


def load_raw(path) -> list:
    with open(path, "r", encoding="utf-8") as f:
        rows = json.load(f)
    return [AudienceUser(**row) for row in rows]


async def collect_audience(
    target: str,
    *,
    max_members: int = DEFAULT_MAX_MEMBERS,
    messages_scan: int = DEFAULT_MESSAGES_TO_SCAN,
    max_commenters: int = DEFAULT_MAX_COMMENTERS,
):
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    if not api_id or not api_hash:
        raise RuntimeError("Не заданы TELEGRAM_API_ID и TELEGRAM_API_HASH")

    session_path = Path(settings.telegram_session_path)
    session_path.parent.mkdir(parents=True, exist_ok=True)

    client = TelegramClient(str(session_path), int(api_id), api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram не авторизован. Запусти python auth_telegram.py")

        entity = await resolve_entity(client, target)
        members = await collect_members(client, entity, limit=max_members)
        commenters = await collect_commenters(
            client, entity,
            messages_scan=messages_scan,
            max_commenters=max_commenters,
        )
        merged = merge_users(members, commenters)

        entity_summary = {
            "id": entity.id,
            "title": getattr(entity, "title", "") or getattr(entity, "first_name", "") or "",
            "username": getattr(entity, "username", "") or "",
            "is_broadcast": bool(getattr(entity, "broadcast", False)),
            "is_group": bool(getattr(entity, "megagroup", False)),
            "participants_count": getattr(entity, "participants_count", None),
        }
        return entity_summary, merged
    finally:
        await client.disconnect()
