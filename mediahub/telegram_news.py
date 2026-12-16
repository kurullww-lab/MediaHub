import asyncio
import os
from pathlib import Path

from telethon import TelegramClient

from .ad_detector import fast_ad_check
from .ai_editor import preprocess_text, rewrite_news
from .config import settings
from .db import (
    add_draft,
    fingerprint_seen,
    mark_fingerprint_seen,
    mark_url_seen,
    set_ad_result,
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
MAX_VIDEO_BYTES = 50 * 1024 * 1024


async def collect_telegram_news():
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not api_id or not api_hash:
        raise RuntimeError(
            "Не заданы TELEGRAM_API_ID и TELEGRAM_API_HASH в .env"
        )

    session_path = Path(settings.telegram_session_path)
    session_path.parent.mkdir(parents=True, exist_ok=True)
    media_dir = Path(settings.database_path).parent / "media" / "telegram"
    media_dir.mkdir(parents=True, exist_ok=True)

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
                    has_video = bool(message.video)
                    has_photo = bool(message.photo) and not has_video
                    has_media = has_video or has_photo
                    media_only_post = not original_body and has_media
                    if not original_body and not has_media:
                        continue

                    raw_url = f"https://t.me/{channel}/{message.id}"
                    norm_url = normalize_url(raw_url)
                    if url_seen(raw_url) or (norm_url and url_seen(norm_url)):
                        continue

                    lines = [line.strip() for line in original_body.splitlines() if line.strip()]
                    original_title = lines[0][:180] if lines else f"Публикация из @{channel}"
                    if media_only_post:
                        media_kind = "видео" if has_video else "фотография"
                        original_body = (
                            f"В исходной публикации @{channel} есть {media_kind}, "
                            "но нет текста. Добавь описание вручную перед публикацией."
                        )

                    fingerprint = build_fingerprint(original_title, original_body)
                    if fingerprint_seen(fingerprint):
                        mark_url_seen(raw_url)
                        if norm_url and norm_url != raw_url:
                            mark_url_seen(norm_url)
                        continue

                    photo_path = None
                    video_path = None

                    if has_video:
                        target = media_dir / f"{channel}_{message.id}.mp4"
                        doc = getattr(message, "document", None)
                        size = getattr(doc, "size", None) if doc else None
                        if size and size > MAX_VIDEO_BYTES:
                            print(
                                f"Пропуск видео {raw_url}: {size // (1024 * 1024)} МБ "
                                f"> {MAX_VIDEO_BYTES // (1024 * 1024)} МБ"
                            )
                        else:
                            try:
                                downloaded = await client.download_media(
                                    message, file=str(target)
                                )
                                if downloaded:
                                    video_path = str(Path(downloaded).resolve())
                                else:
                                    print(f"Не удалось скачать видео из {raw_url}")
                            except Exception as error:
                                print(
                                    f"Ошибка скачивания видео {raw_url}: "
                                    f"{type(error).__name__}: {str(error)[:200]}"
                                )
                    elif has_photo:
                        target = media_dir / f"{channel}_{message.id}.jpg"
                        try:
                            downloaded = await client.download_media(
                                message, file=str(target)
                            )
                            if downloaded:
                                photo_path = str(Path(downloaded).resolve())
                            else:
                                print(f"Не удалось скачать фото из {raw_url}")
                        except Exception as error:
                            print(
                                f"Ошибка скачивания фото {raw_url}: "
                                f"{type(error).__name__}: {str(error)[:200]}"
                            )

                    is_ad, ad_reason = fast_ad_check(original_title, original_body)

                    try:
                        if is_ad:
                            draft_id = await asyncio.to_thread(
                                add_draft,
                                "news",
                                original_title[:250],
                                original_body[:3500],
                                raw_url,
                                category,
                                ai_status="ad_skipped",
                                content_fingerprint=fingerprint,
                                photo_path=photo_path,
                                video_path=video_path,
                            )
                            await asyncio.to_thread(
                                set_ad_result, draft_id, True, ad_reason, "fast"
                            )
                            await asyncio.to_thread(mark_url_seen, raw_url)
                            if norm_url and norm_url != raw_url:
                                await asyncio.to_thread(mark_url_seen, norm_url)
                            await asyncio.to_thread(
                                mark_fingerprint_seen,
                                fingerprint,
                                sample_title=original_title,
                            )
                            created += 1
                        else:
                            if not media_only_post:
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
                                        f"{preprocess_text(original_title)}"
                                    )
                                    new_body = preprocess_text(original_body[:3500])
                                    ai_status = "manual"
                            else:
                                new_title = original_title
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
                                photo_path=photo_path,
                                video_path=video_path,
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
                    finally:
                        still_referenced = False
                        try:
                            from .db import connect
                            with connect() as conn:
                                row = conn.execute(
                                    "SELECT 1 FROM drafts WHERE photo_path=? OR video_path=? LIMIT 1",
                                    (photo_path, video_path),
                                ).fetchone()
                                still_referenced = row is not None
                        except Exception:
                            still_referenced = True

                        if not still_referenced:
                            for path in (photo_path, video_path):
                                if path:
                                    Path(path).unlink(missing_ok=True)

                await asyncio.sleep(0.5)

            except Exception as error:
                print(f"Ошибка чтения @{channel}: {error}")

    finally:
        await client.disconnect()

    return created
