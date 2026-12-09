import asyncio
import os
from pathlib import Path

from telethon import TelegramClient

from .ai_editor import rewrite_news
from .config import settings
from .db import (
    add_draft,
    fingerprint_seen,
    mark_fingerprint_seen,
    mark_url_seen,
    url_seen,
)
from .news import build_fingerprint, normalize_url

CHANNELS = [
    ("rhymestg", "Общество и тренды"),
    ("ru2ch", "Новости"),
    ("toporlive", "Новости"),
    ("mash", "Новости и происшествия"),
    ("shumimmedia", "Медиа и общество"),
    ("bazabazon", "Новости и происшествия"),
    ("pravdadirty", "Новости и политика"),
    ("shot_shot", "Новости и происшествия"),
    ("techmedia", "Технологии"),
    ("streetwall", "Культура и тренды"),
]

MESSAGES_LIMIT = int(os.getenv("TG_FETCH_LIMIT", "8"))


async def collect_telegram_news():
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not api_id or not api_hash:
        raise RuntimeError(
            "Не заданы TELEGRAM_API_ID и TELEGRAM_API_HASH в .env"
        )

    session_path = Path(settings.telegram_session_path)
    session_path.parent.mkdir(parents=True, exist_ok=True)

    client = TelegramClient(str(session_path), int(api_id), api_hash)
    created = 0

    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError(
                "Telegram-аккаунт ещё не авторизован. "
                "Запусти python auth_telegram.py"
            )

        for channel, category in CHANNELS:
            try:
                entity = await client.get_entity(channel)

                async for message in client.iter_messages(entity, limit=MESSAGES_LIMIT):
                    original_body = (message.message or "").strip()
                    if not original_body:
                        continue

                    raw_url = f"https://t.me/{channel}/{message.id}"
                    norm_url = normalize_url(raw_url)
                    if url_seen(raw_url) or (norm_url and url_seen(norm_url)):
                        continue

                    lines = [
                        line.strip()
                        for line in original_body.splitlines()
                        if line.strip()
                    ]
                    original_title = (
                        lines[0][:180]
                        if lines
                        else f"Публикация из @{channel}"
                    )

                    fingerprint = build_fingerprint(original_title, original_body)
                    if fingerprint_seen(fingerprint):
                        mark_url_seen(raw_url)
                        if norm_url and norm_url != raw_url:
                            mark_url_seen(norm_url)
                        continue

                    try:
                        new_title, new_body = await asyncio.to_thread(
                            rewrite_news,
                            title=original_title,
                            body=original_body[:10000],
                            category=category,
                            source_url=raw_url,
                        )
                        ai_status = "gemini"

                    except Exception as error:
                        print(
                            f"ИИ-редактура не выполнена для {raw_url}: "
                            f"{type(error).__name__}: {str(error)[:200]}"
                        )
                        new_title = (
                            f"⚠️ НУЖНА РУЧНАЯ РЕДАКТУРА: "
                            f"{original_title}"
                        )
                        new_body = original_body[:3500]
                        ai_status = "manual"

                    final_fingerprint = build_fingerprint(new_title, new_body) or fingerprint
                    if fingerprint_seen(final_fingerprint):
                        mark_url_seen(raw_url)
                        if norm_url and norm_url != raw_url:
                            mark_url_seen(norm_url)
                        continue

                    await asyncio.to_thread(
                        add_draft,
                        "news",
                        new_title[:250],
                        new_body[:3500],
                        raw_url,
                        category,
                        ai_status=ai_status,
                        content_fingerprint=final_fingerprint,
                    )

                    await asyncio.to_thread(mark_url_seen, raw_url)
                    if norm_url and norm_url != raw_url:
                        await asyncio.to_thread(mark_url_seen, norm_url)
                    await asyncio.to_thread(
                        mark_fingerprint_seen,
                        final_fingerprint,
                        sample_title=new_title,
                    )
                    created += 1

                await asyncio.sleep(0.5)

            except Exception as error:
                print(f"Ошибка чтения @{channel}: {error}")

    finally:
        await client.disconnect()

    return created