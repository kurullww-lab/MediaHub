import asyncio
import os
import re
import time
from html import escape
from io import BytesIO
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    FSInputFile,
    Message,
)

from .ad_detector import fast_ad_check
from .ai_editor import preprocess_text, rewrite_news
from .audience_parser import (
    apply_filters,
    collect_audience,
    export_csv,
    load_raw,
    save_raw,
)
from .autopublish import (
    MAX_PER_DAY,
    MAX_PER_HOUR,
    MIN_CONFIDENCE,
    evaluate as autopublish_evaluate,
    get_mode as autopublish_get_mode,
    log_decision as autopublish_log_decision,
    rate_limit_reason as autopublish_rate_limit_reason,
    set_mode as autopublish_set_mode,
)
from .config import settings
from .db import (
    add_draft,
    clear_ad_flag,
    count_pending_ads,
    get_daily_stats,
    get_draft,
    get_queue_summary,
    latest_draft_id,
    list_autopublish_candidates,
    list_autopublish_log,
    list_drafts_after,
    list_pending,
    list_recent_processed,
    mark_autopublish_checked,
    mark_fingerprint_seen,
    remove_draft_media,
    reset_autopublish_checks,
    set_ad_result,
    set_ai_status,
    set_draft_photo,
    set_draft_video,
    set_moderation_result,
    set_status,
    update_draft_fields,
)
from .moderation import moderate_content
from .news import build_fingerprint, collect_news
from .sports import create_demo_sports_draft
from .telegram_news import collect_telegram_news


dp = Dispatcher(storage=MemoryStorage())

COLLECT_INTERVAL = 180
MAX_NOTIFICATIONS_PER_RUN = 25
AUTOPUBLISH_INTERVAL = int(os.getenv("AUTOPUBLISH_INTERVAL", "600"))
collect_lock = asyncio.Lock()

CHANNEL_SIGNATURE_SEPARATOR = "_" * 30
CHANNEL_SIGNATURE_CONTACTS = "⚡️ Будь в курсе событий!\n👉 https://t.me/srocno_newz"
CHANNEL_SIGNATURE = (
    f"{CHANNEL_SIGNATURE_SEPARATOR}\n{CHANNEL_SIGNATURE_CONTACTS}"
)
CHANNEL_SIGNATURE_HTML = (
    f"{CHANNEL_SIGNATURE_SEPARATOR}\n"
    '⚡️ Будь в курсе событий!\n'
    '👉 <a href="https://t.me/srocno_newz">https://t.me/srocno_newz</a>'
)

MANUAL_TITLE_PREFIX = "⚠️ НУЖНА РУЧНАЯ РЕДАКТУРА:"


class EditDraft(StatesGroup):
    waiting_value = State()
    confirming = State()
    waiting_media = State()


class AudienceParse(StatesGroup):
    waiting_target = State()


class ManualNews(StatesGroup):
    waiting_content = State()


def is_admin(user_id):
    return settings.admin_user_id != 0 and user_id == settings.admin_user_id


def has_draft_photo(item):
    return bool(item["photo_file_id"] or item["photo_path"])


def has_draft_video(item):
    return bool(item["video_file_id"] or item["video_path"])


def has_draft_media(item):
    return has_draft_photo(item) or has_draft_video(item)


def draft_media_input(item):
    if item["photo_file_id"]:
        return item["photo_file_id"], "photo"
    if item["video_file_id"]:
        return item["video_file_id"], "video"
    if item["photo_path"] and Path(item["photo_path"]).is_file():
        return FSInputFile(item["photo_path"]), "photo"
    if item["video_path"] and Path(item["video_path"]).is_file():
        return FSInputFile(item["video_path"]), "video"
    raise FileNotFoundError("Файл медиа черновика не найден.")


def markdown_to_html(text):
    parts = re.split(r"(\*\*.*?\*\*)", text or "", flags=re.DOTALL)
    result = []

    for i, part in enumerate(parts):
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            inner = escape(part[2:-2].strip())
            prev_part = parts[i - 1] if i > 0 else ""
            next_part = parts[i + 1] if i + 1 < len(parts) else ""
            prefix = (
                " "
                if prev_part and re.search(r"[^\W_\s]$", prev_part, flags=re.UNICODE)
                else ""
            )
            suffix = (
                " "
                if next_part and re.match(r"^[^\W_\s]", next_part, flags=re.UNICODE)
                else ""
            )
            result.append(f"{prefix}<b>{inner}</b>{suffix}")
        else:
            result.append(escape(part))

    return "".join(result)


def _append_signature(title_html, body_html, module):
    if module == "news":
        return f"{title_html}\n\n{body_html}\n\n{CHANNEL_SIGNATURE_HTML}"
    return f"{title_html}\n\n{body_html}"


def format_news(title, body, module="news"):
    title_html = f"<b>{escape(title)}</b>"
    body_html = markdown_to_html(body)
    return _append_signature(title_html, body_html, module)


def telegram_text_length(value):
    return len(value.encode("utf-16-le")) // 2


def truncate_telegram_text(value, max_units):
    result = []
    used = 0
    for character in value:
        units = telegram_text_length(character)
        if used + units > max_units:
            break
        result.append(character)
        used += units
    return "".join(result)


def make_media_caption(title, body, module="news", limit=1024):
    title_plain = (title or "").strip()
    body_plain = re.sub(r"\*\*(.*?)\*\*", r"\1", body or "", flags=re.DOTALL).strip()

    signature_plain = ""
    signature_html = ""
    if module == "news":
        signature_plain = CHANNEL_SIGNATURE
        signature_html = CHANNEL_SIGNATURE_HTML

    fixed_units = telegram_text_length(title_plain)
    if signature_plain:
        fixed_units += 2 + telegram_text_length(signature_plain)

    if fixed_units > limit:
        return None

    body_budget = limit - fixed_units
    if body_plain:
        body_budget -= 2
        if body_budget < 0:
            body_budget = 0

    if telegram_text_length(body_plain) > body_budget:
        available = max(0, body_budget - 1)
        prefix = truncate_telegram_text(body_plain, available)
        sentence_ends = [
            match.end()
            for match in re.finditer(r"[.!?…](?=\s|$)", prefix)
        ]
        if not sentence_ends:
            return None
        body_plain = prefix[:sentence_ends[-1]].rstrip() + "…"

    caption = f"<b>{escape(title_plain)}</b>"
    if body_plain:
        caption += f"\n\n{escape(body_plain)}"
    if signature_html:
        caption += f"\n\n{signature_html}"
    return caption


def _format_draft_for_edit(title, body):
    return (
        "ЗАГОЛОВОК:\n"
        f"{title}\n\n"
        "ТЕКСТ:\n"
        f"{body}"
    )


def _parse_edited_draft(text):
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Пустой текст. Пришли заголовок и текст в формате из подсказки.")

    match = re.search(
        r"ЗАГОЛОВОК\s*:\s*(.*?)\s*ТЕКСТ\s*:\s*(.*)",
        raw,
        re.DOTALL | re.IGNORECASE,
    )
    if not match:
        raise ValueError(
            "Не нашёл блоки «ЗАГОЛОВОК:» и «ТЕКСТ:». "
            "Пришли ответ в формате из подсказки."
        )

    title = match.group(1).strip()
    body = match.group(2).strip()

    if not title:
        raise ValueError("Заголовок пустой.")
    if not body:
        raise ValueError("Текст пустой.")
    if len(title) > 250:
        raise ValueError(f"Заголовок длиннее 250 символов ({len(title)}).")
    if len(body) > 3500:
        raise ValueError(f"Текст длиннее 3500 символов ({len(body)}).")

    return title, body


def ai_status_label(status):
    labels = {
        "gemini": "✅ Обработано Gemini",
        "manual": "⚠️ Требуется ручная редактура",
        "ad_skipped": "🚫 Пропущено ИИ (обнаружена реклама)",
        "unknown": "❔ Статус ИИ не определён",
    }
    return labels.get(status, "❔ Статус ИИ не определён")


def moderation_label(item):
    status = item["moderation_status"] or "unchecked"
    labels = {
        "unchecked": "⏳ Не проверено",
        "green": "🟢 Проверка пройдена",
        "yellow": "🟡 Нужна ручная проверка",
        "red": "🔴 Публикация заблокирована",
        "error": "⚠️ Проверка не выполнена",
    }
    result = labels.get(status, "⏳ Не проверено")
    reason = item["moderation_reason"]
    if reason:
        result += f"\n<b>Комментарий модерации:</b> {escape(reason[:700])}"
    return result


def ad_label(item):
    if not item["is_ad"]:
        if item["ad_source"]:
            return "✅ Не реклама (проверено)"
        return "—"
    source = item["ad_source"] or "unknown"
    source_names = {
        "fast": "регулярки",
        "llm": "Gemini",
        "manual": "вручную",
    }
    reason = item["ad_reason"] or "без пояснения"
    return (
        f"🛑 <b>РЕКЛАМА</b> ({source_names.get(source, source)})\n"
        f"<i>{escape(reason[:400])}</i>"
    )


def media_status_label(item):
    if has_draft_video(item):
        return "🎬 Видео прикреплено"
    if has_draft_photo(item):
        return "📷 Фотография прикреплена"
    return "📎 Без медиа"


def status_banner(item):
    status = item["status"]
    if status == "pending":
        if item["is_ad"]:
            return "🛑 <b>ЧЕРНОВИК · ПОМЕЧЕН КАК РЕКЛАМА</b>"
        return "🕓 <b>ЧЕРНОВИК · ОЖИДАЕТ РЕШЕНИЯ</b>"
    if status == "published":
        published_at = item["published_at"] or item["created_at"]
        return f"✅ <b>ОПУБЛИКОВАНО</b> · {escape(published_at)}"
    if status == "rejected":
        return "🗑 <b>ОТКЛОНЕНО</b>"
    return f"❔ <b>СТАТУС: {escape(status)}</b>"


def review_keyboard(draft_id, item=None, has_photo=False, has_video=False,
                    moderation_status="unchecked", module="news",
                    ai_status="unknown", is_ad=False):
    rows = [
        [InlineKeyboardButton(text="✏️ Редактировать", callback_data=f"edit:{draft_id}")],
        [InlineKeyboardButton(text="🔗 Источник", callback_data=f"edit_source:{draft_id}")],
    ]

    if is_ad:
        rows.append([
            InlineKeyboardButton(
                text="🔓 Это не реклама — разблокировать",
                callback_data=f"unflag_ad:{draft_id}",
            )
        ])

    if ai_status in {"manual", "ad_skipped"} and module == "news":
        rows.append([
            InlineKeyboardButton(
                text="🔄 Перегенерировать через Gemini",
                callback_data=f"regenerate:{draft_id}",
            )
        ])

    if has_photo or has_video:
        rows.append([
            InlineKeyboardButton(text="🔄 Заменить медиа", callback_data=f"media:add:{draft_id}"),
            InlineKeyboardButton(text="🗑 Удалить медиа", callback_data=f"media:remove:{draft_id}"),
        ])
    else:
        rows.append([
            InlineKeyboardButton(text="📷 Добавить фото", callback_data=f"media:add:{draft_id}"),
            InlineKeyboardButton(text="🎬 Добавить видео", callback_data=f"media:add:{draft_id}"),
        ])

    rows.append([InlineKeyboardButton(text="👁 Предпросмотр", callback_data=f"preview:{draft_id}")])
    if module == "news":
        rows.append([InlineKeyboardButton(text="🛡 Проверить материал", callback_data=f"moderate:{draft_id}")])
    if module == "news" and moderation_status == "yellow":
        rows.append([InlineKeyboardButton(
            text="⚠️ Подтвердить жёлтый статус",
            callback_data=f"approve_yellow:{draft_id}"
        )])
    rows.append([
        InlineKeyboardButton(text="Опубликовать", callback_data=f"approve:{draft_id}"),
        InlineKeyboardButton(text="Отклонить", callback_data=f"reject:{draft_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def edit_input_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="↩️ Отмена", callback_data="cancel_edit")
    ]])


def edit_confirm_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💾 Сохранить", callback_data="save_edit"),
        InlineKeyboardButton(text="↩️ Отмена", callback_data="cancel_edit"),
    ]])


def media_cancel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="↩️ Отмена", callback_data="cancel_media")
    ]])


def draft_message(item):
    ad_line = (
        f"\n<b>Реклама:</b> {ad_label(item)}"
        if (item["is_ad"] or item["ad_source"]) else ""
    )
    return (
        f"{status_banner(item)}\n"
        f"<b>Черновик #{item['id']} · {escape(item['module'])}</b>\n\n"
        f"{format_news(item['title'], item['body'][:2500], item['module'])}\n\n"
        f"{media_status_label(item)}\n"
        f"<b>Модерация:</b> {moderation_label(item)}\n"
        f"<b>Статус ИИ:</b> {ai_status_label(item['ai_status'])}"
        f"{ad_line}\n"
        f"<b>Категория:</b> {escape(item['category'] or '—')}\n"
        f"<b>Источник:</b> {escape(item['source_url'] or '—')}"
    )


def queue_summary_message(summary, ads_count=0):
    ad_line = (
        f"\n🛑 Помечено как реклама: <b>{ads_count}</b>"
        if ads_count else ""
    )
    return (
        "<b>Состояние очереди и публикаций</b>\n\n"
        f"📥 Ожидают проверки / публикации: <b>{summary['pending']}</b>\n"
        f"🟢 Проверено (зелёный): <b>{summary['checked_green']}</b>\n"
        f"🟡 Ждут ручного решения: <b>{summary['pending_yellow']}</b>\n"
        f"⏳ Требуют проверки / доработки: <b>{summary['needs_check']}</b>\n"
        f"✅ Опубликовано всего: <b>{summary['published']}</b>\n"
        f"🗑 Отклонено всего: <b>{summary['rejected']}</b>"
        f"{ad_line}"
    )


def daily_stats_message(today, yesterday):
    return (
        f"<b>Статистика за день ({escape(today['date'])})</b>\n\n"
        f"📥 Обработано черновиков: <b>{today['processed']}</b> "
        f"(вчера: {yesterday['processed']})\n"
        f"✅ Опубликовано: <b>{today['published']}</b> "
        f"(вчера: {yesterday['published']})\n"
        f"❌ Отклонено: <b>{today['rejected']}</b> "
        f"(вчера: {yesterday['rejected']})\n"
        f"⏳ Осталось в очереди (за сегодня): <b>{today['pending_today']}</b>\n\n"
        f"<b>ИИ-редактура за сегодня:</b> "
        f"Gemini — <b>{today['ai_gemini']}</b>, ручная — <b>{today['ai_manual']}</b>\n"
        f"<b>Модерация за сегодня:</b> "
        f"🟢 {today['mod_green']} · 🟡 {today['mod_yellow']} · 🔴 {today['mod_red']}"
    )


def draft_keyboard(item):
    return review_keyboard(
        item["id"],
        item=item,
        has_photo=has_draft_photo(item),
        has_video=has_draft_video(item),
        moderation_status=item["moderation_status"],
        module=item["module"],
        ai_status=item["ai_status"],
        is_ad=bool(item["is_ad"]),
    )


def preview_keyboard(item):
    base = draft_keyboard(item)
    rows = []
    for row in base.inline_keyboard:
        filtered = [
            btn for btn in row
            if not (getattr(btn, "callback_data", None) or "").startswith("preview:")
        ]
        if filtered:
            rows.append(filtered)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def audience_filter_keyboard(session_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Без ботов", callback_data=f"audf:nobots:{session_id}"),
            InlineKeyboardButton(text="👤 С username", callback_data=f"audf:uname:{session_id}"),
        ],
        [
            InlineKeyboardButton(text="💎 Premium", callback_data=f"audf:premium:{session_id}"),
            InlineKeyboardButton(text="💬 Активные 2+", callback_data=f"audf:active:{session_id}"),
        ],
        [
            InlineKeyboardButton(text="👑 Админы", callback_data=f"audf:admins:{session_id}"),
            InlineKeyboardButton(text="🗂 Все", callback_data=f"audf:all:{session_id}"),
        ],
    ])


async def show_pending(message):
    summary = await asyncio.to_thread(get_queue_summary)
    ads_count = await asyncio.to_thread(count_pending_ads)
    drafts = await asyncio.to_thread(list_pending, 10)

    await message.answer(
        queue_summary_message(summary, ads_count=ads_count),
        parse_mode="HTML",
    )

    if not drafts:
        await message.answer("Очередь пуста.")
        return

    for item in drafts:
        await message.answer(
            draft_message(item),
            reply_markup=draft_keyboard(item),
            disable_web_page_preview=True,
            parse_mode="HTML",
        )


async def collect_and_notify(bot):
    async with collect_lock:
        last_id = await asyncio.to_thread(latest_draft_id)

        rss_count = await asyncio.to_thread(collect_news)
        try:
            telegram_count = await collect_telegram_news()
        except Exception as error:
            print(f"Ошибка сбора из Telegram: {error}")
            telegram_count = 0

        total = rss_count + telegram_count
        new_drafts = await asyncio.to_thread(list_drafts_after, last_id)

        notified = 0
        for item in new_drafts:
            if notified >= MAX_NOTIFICATIONS_PER_RUN:
                remaining = len(new_drafts) - notified
                try:
                    await bot.send_message(
                        chat_id=settings.admin_user_id,
                        text=(
                            f"Добавлено ещё <b>{remaining}</b> черновиков. "
                            "Используй /queue, чтобы просмотреть очередь."
                        ),
                        parse_mode="HTML",
                    )
                except Exception as error:
                    print(f"Не удалось отправить сводку об оставшихся черновиках: {error}")
                break

            try:
                await bot.send_message(
                    chat_id=settings.admin_user_id,
                    text=draft_message(item),
                    reply_markup=draft_keyboard(item),
                    disable_web_page_preview=True,
                    parse_mode="HTML",
                )
                notified += 1
                await asyncio.sleep(0.5)

            except Exception as error:
                print(
                    f"Не удалось отправить уведомление "
                    f"по черновику #{item['id']}: {error}"
                )

        return total


async def automatic_monitor(bot):
    print("Автоматический мониторинг новостей запущен.")

    while True:
        try:
            count = await collect_and_notify(bot)
            print(f"Автоматическая проверка завершена. Новых черновиков: {count}")
        except Exception as error:
            print(f"Ошибка автоматического мониторинга: {error}")

        await asyncio.sleep(COLLECT_INTERVAL)


@dp.message(Command("start"))
async def start(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Доступ закрыт.")
        return

    await message.answer(
        "MediaHub запущен.\n\n"
        "Автоматическая проверка новостей — каждые 10 минут.\n\n"
        "/add — добавить новость вручную\n"
        "/collect — собрать новости сейчас\n"
        "/sports — создать демонстрационный спортивный черновик\n"
        "/queue — показать очередь и сводку\n"
        "/published — последние опубликованные и отклонённые\n"
        "/stats — статистика за день\n"
        "/autopublish — режим автопубликации (off/dry/live)\n"
        "/audience — собрать аудиторию канала (CSV)\n"
        "/cancel — отменить текущее действие"
    )


@dp.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("Текущее действие отменено.")


@dp.message(Command("collect"))
async def collect(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return

    await message.answer("Начинаю сбор новостей...")
    try:
        count = await collect_and_notify(bot)
        await message.answer(
            f"Сбор завершён. Добавлено черновиков: {count}.\n"
            "Новые новости отправлены отдельными сообщениями."
        )
    except Exception as error:
        await message.answer(f"Ошибка сбора: {error}")


@dp.message(Command("sports"))
async def sports(message: Message):
    if not is_admin(message.from_user.id):
        return
    try:
        draft_id = await asyncio.to_thread(create_demo_sports_draft)
        await message.answer(
            f"Создан спортивный черновик #{draft_id}. Используй /queue."
        )
    except Exception as error:
        await message.answer(f"Ошибка спортивного модуля: {error}")


@dp.message(Command("help"))
async def help_command(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Доступ закрыт.")
        return
    await message.answer(
        "<b>Команды MediaHub</b>\n\n"
        "/start — запуск и краткая справка\n"
        "/help — список команд\n"
        "/add — добавить новость вручную (текст, фото, видео, пересыл)\n"
        "/queue — очередь черновиков и сводка статусов\n"
        "/published — последние опубликованные и отклонённые\n"
        "/stats — статистика за день\n"
        "/collect — собрать новости сейчас\n"
        "/autopublish — авто-публикация зелёных новостей\n"
        "/audience — собрать аудиторию канала: админы, комментаторы, участники\n"
        "/cancel — отменить текущее действие\n\n"
        "Публикация выполняется только вручную после проверки.",
        parse_mode="HTML",
    )


@dp.message(Command("queue"))
async def queue(message: Message):
    if not is_admin(message.from_user.id):
        return
    await show_pending(message)


@dp.message(Command("published"))
async def published_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    items = await asyncio.to_thread(list_recent_processed, 20)

    if not items:
        await message.answer("Пока нет опубликованных или отклонённых новостей.")
        return

    lines = ["<b>Последние 20 обработанных</b>\n"]
    for item in items:
        if item["status"] == "published":
            mark = "✅"
            when = item["published_at"] or item["created_at"]
        else:
            mark = "🗑"
            when = item["created_at"]

        title = item["title"]
        if len(title) > 90:
            title = title[:90].rstrip() + "…"

        lines.append(
            f"{mark} <b>#{item['id']}</b> · {escape(item['module'])}\n"
            f"   {escape(title)}\n"
            f"   <i>{escape(when)}</i>"
        )

    chunk = ""
    for block in lines:
        if len(chunk) + len(block) + 2 > 3500:
            await message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)
            chunk = ""
        chunk += block + "\n\n"

    if chunk.strip():
        await message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)


@dp.message(Command("stats"))
async def stats_command(message: Message):
    if not is_admin(message.from_user.id):
        return
    today_stats = await asyncio.to_thread(get_daily_stats, 0)
    yesterday_stats = await asyncio.to_thread(get_daily_stats, 1)
    await message.answer(
        daily_stats_message(today_stats, yesterday_stats),
        parse_mode="HTML",
    )


@dp.message(Command("autopublish"))
async def autopublish_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)
    arg = parts[1].strip().lower() if len(parts) > 1 else ""

    if not arg:
        mode = await asyncio.to_thread(autopublish_get_mode)
        log_rows = await asyncio.to_thread(list_autopublish_log, 5)
        tail = ""
        if log_rows:
            tail = "\n\n<b>Последние решения:</b>\n" + "\n".join(
                f"• #{row['draft_id']} · <code>{escape(row['decision'])}</code> · "
                f"{escape((row['reason'] or '')[:120])}"
                for row in log_rows
            )
        await message.answer(
            f"<b>Автопубликация</b>\n"
            f"Режим: <code>{escape(mode)}</code>\n\n"
            f"<code>/autopublish off</code> — выключить\n"
            f"<code>/autopublish dry</code> — тестовый (логирует, не публикует)\n"
            f"<code>/autopublish live</code> — реальная публикация\n"
            f"<code>/autopublish log</code> — последние 20 решений\n"
            f"<code>/autopublish reset</code> — переоценить pending\n\n"
            f"Порог уверенности: <b>{MIN_CONFIDENCE:.2f}</b>\n"
            f"Лимиты: <b>{MAX_PER_HOUR}/час</b>, <b>{MAX_PER_DAY}/день</b>"
            + tail,
            parse_mode="HTML",
        )
        return

    if arg in {"off", "dry", "live"}:
        await asyncio.to_thread(autopublish_set_mode, arg)
        await message.answer(
            f"Режим автопубликации: <b>{arg}</b>", parse_mode="HTML"
        )
        return

    if arg == "log":
        rows = await asyncio.to_thread(list_autopublish_log, 20)
        if not rows:
            await message.answer("Журнал автопубликации пуст.")
            return
        lines = ["<b>Журнал автопубликации (20)</b>", ""]
        for row in rows:
            lines.append(
                f"#{row['draft_id']} · <code>{escape(row['decision'])}</code>\n"
                f"  {escape((row['reason'] or '')[:200])}\n"
                f"  <i>{escape(row['created_at'])}</i>"
            )
        text = "\n".join(lines)
        if len(text) > 3900:
            text = text[:3900] + "…"
        await message.answer(text, parse_mode="HTML")
        return

    if arg == "reset":
        count = await asyncio.to_thread(reset_autopublish_checks)
        await message.answer(
            f"Сброшено отметок автопроверки: <b>{count}</b>.\n"
            "При следующем цикле эти черновики будут оценены заново.",
            parse_mode="HTML",
        )
        return

    await message.answer("Неизвестный аргумент. Используй: off | dry | live | log | reset")


@dp.message(Command("audience"))
async def audience_command(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("Доступ закрыт.")
        return

    await state.set_state(AudienceParse.waiting_target)
    await message.answer(
        "👥 <b>Сбор аудитории канала</b>\n\n"
        "Пришли username или ссылку:\n"
        "• <code>@mash</code>\n"
        "• <code>https://t.me/mash</code>\n"
        "• <code>t.me/mash</code>\n\n"
        "⚠️ <b>Что собирается:</b>\n"
        "• Для <b>супергрупп</b> — участники (до 5000), админы, комментаторы\n"
        "• Для <b>broadcast-каналов</b> — только админы и комментаторы обсуждения\n"
        "  (Telegram не отдаёт список подписчиков канала — это ограничение API)\n\n"
        "Только публичные данные: id, username, имя, premium, активность в комментариях.\n\n"
        "Отправь /cancel для отмены.",
        parse_mode="HTML",
    )


@dp.message(AudienceParse.waiting_target)
async def audience_receive_target(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return

    target = (message.text or "").strip()
    if not target:
        await message.answer("Пришли ссылку или username.")
        return

    await state.clear()
    progress = await message.answer(
        "⏳ Собираю данные. Для больших каналов это может занять 1–2 минуты…"
    )

    async with collect_lock:
        try:
            entity_summary, users = await asyncio.wait_for(
                collect_audience(target),
                timeout=180,
            )
        except asyncio.TimeoutError:
            await progress.edit_text(
                "⏱ Сбор занял больше 3 минут и был прерван. "
                "Попробуй канал поменьше или увеличь AUDIENCE_TIMEOUT в .env."
            )
            return
        except Exception as error:
            await progress.edit_text(
                f"❌ Не удалось собрать аудиторию:\n"
                f"<code>{type(error).__name__}: {str(error)[:300]}</code>",
                parse_mode="HTML",
            )
            return

    if not users:
        await progress.edit_text(
            f"⚠️ По каналу <b>{escape(entity_summary.get('title', ''))}</b> "
            "не удалось получить публичных данных.\n\n"
            "Скорее всего, это broadcast-канал без привязанного обсуждения — "
            "Telegram не отдаёт список подписчиков таких каналов.",
            parse_mode="HTML",
        )
        return

    export_dir = Path(settings.database_path).parent / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    session_id = f"aud_{entity_summary['id']}_{int(time.time())}"
    raw_path = export_dir / f"{session_id}_raw.json"
    save_raw(users, raw_path)

    csv_path = export_dir / f"{session_id}_all.csv"
    export_csv(users, csv_path)

    by_source = {}
    for u in users:
        by_source[u.source] = by_source.get(u.source, 0) + 1
    source_lines = "\n".join(
        f"• {k}: <b>{v}</b>" for k, v in sorted(by_source.items())
    )
    bots = sum(1 for u in users if u.is_bot)
    deleted = sum(1 for u in users if u.is_deleted)
    premium = sum(1 for u in users if u.is_premium)
    with_username = sum(1 for u in users if u.username)
    commenters = sum(1 for u in users if u.source == "commenter")

    summary = (
        f"✅ <b>Собрано:</b> {escape(entity_summary.get('title', ''))}\n"
        f"Тип: {'broadcast-канал' if entity_summary['is_broadcast'] else 'супергруппа'}\n"
        f"Подписчиков (по данным Telegram): "
        f"<b>{entity_summary.get('participants_count') or '—'}</b>\n"
        f"Публичных пользователей в выборке: <b>{len(users)}</b>\n\n"
        f"<b>По источнику:</b>\n{source_lines}\n\n"
        f"<b>Статистика:</b>\n"
        f"• С username: <b>{with_username}</b>\n"
        f"• Premium: <b>{premium}</b>\n"
        f"• Боты: <b>{bots}</b>\n"
        f"• Удалённые аккаунты: <b>{deleted}</b>\n"
        f"• Активные комментаторы: <b>{commenters}</b>"
    )

    await progress.edit_text(summary, parse_mode="HTML")
    await bot.send_document(
        chat_id=message.chat.id,
        document=FSInputFile(csv_path),
        caption=f"📎 CSV: все собранные ({len(users)})",
    )
    await bot.send_message(
        chat_id=message.chat.id,
        text="<b>Фильтры:</b> нажми, чтобы получить уточнённый CSV.",
        reply_markup=audience_filter_keyboard(session_id),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("audf:"))
async def audience_filter_apply(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    _, preset, session_id = callback.data.split(":", 2)

    export_dir = Path(settings.database_path).parent / "exports"
    raw_path = export_dir / f"{session_id}_raw.json"

    if not raw_path.exists():
        await callback.answer(
            "Сессия истекла. Собери аудиторию заново: /audience",
            show_alert=True,
        )
        return

    try:
        users = load_raw(raw_path)
    except Exception as error:
        await callback.answer(f"Не удалось прочитать данные: {error}", show_alert=True)
        return

    if preset == "nobots":
        filtered = apply_filters(users, exclude_bots=True, exclude_deleted=True)
        label = "без ботов и удалённых"
    elif preset == "uname":
        filtered = apply_filters(users, only_username=True)
        label = "только с username"
    elif preset == "premium":
        filtered = apply_filters(users, only_premium=True)
        label = "только Premium"
    elif preset == "active":
        filtered = apply_filters(users, min_messages=2)
        label = "активные комментаторы (2+)"
    elif preset == "admins":
        filtered = apply_filters(
            users, sources={"admin"},
            exclude_bots=False, exclude_deleted=False,
        )
        label = "только админы"
    elif preset == "all":
        filtered = users
        label = "все пользователи"
    else:
        await callback.answer("Неизвестный фильтр")
        return

    csv_path = export_dir / f"{session_id}_{preset}.csv"
    export_csv(filtered, csv_path)

    await bot.send_document(
        chat_id=callback.from_user.id,
        document=FSInputFile(csv_path),
        caption=(
            f"📎 {label}: <b>{len(filtered)}</b> пользователей\n"
            f"Всего в выборке: {len(users)}"
        ),
        parse_mode="HTML",
    )
    await callback.answer(f"Готово: {len(filtered)}")


@dp.callback_query(F.data.startswith("unflag_ad:"))
async def unflag_ad_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[1])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    if not item["is_ad"]:
        await callback.answer("Материал уже не помечен как реклама.")
        return

    cleared = await asyncio.to_thread(clear_ad_flag, draft_id)
    if not cleared:
        await callback.answer("Не удалось снять флаг.", show_alert=True)
        return

    fresh = await asyncio.to_thread(get_draft, draft_id)
    try:
        if callback.message.caption is not None:
            await callback.message.edit_reply_markup(
                reply_markup=draft_keyboard(fresh)
            )
        else:
            await callback.message.edit_text(
                "<b>🔓 Флаг рекламы снят вручную.</b>\n\n" + draft_message(fresh),
                reply_markup=draft_keyboard(fresh),
                disable_web_page_preview=True,
                parse_mode="HTML",
            )
    except Exception:
        await callback.message.answer(
            "<b>🔓 Флаг рекламы снят вручную.</b>\n\n" + draft_message(fresh),
            reply_markup=draft_keyboard(fresh),
            disable_web_page_preview=True,
            parse_mode="HTML",
        )

    await callback.answer("Флаг снят")


@dp.callback_query(F.data.startswith("edit_source:"))
async def begin_edit_source(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[1])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    current_source = item["source_url"] or ""
    await state.set_state(EditDraft.waiting_value)
    await state.update_data(
        draft_id=draft_id,
        edit_mode="source",
        old_title=item["title"],
        old_body=item["body"],
        old_source_url=current_source,
    )

    await callback.message.answer(
        f"🔗 <b>Новый источник для черновика #{draft_id}</b> (до 500 символов).\n"
        "Отправь ссылку или <code>-</code>, чтобы очистить источник.\n\n"
        f"<b>Сейчас:</b>\n<code>{escape(current_source or '—')}</code>",
        reply_markup=edit_input_keyboard(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("edit:"))
async def begin_edit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    parts = callback.data.split(":", 1)
    if len(parts) != 2 or not parts[1].isdigit():
        await callback.answer("Устаревшая кнопка. Открой /queue.", show_alert=True)
        return

    draft_id = int(parts[1])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    await state.set_state(EditDraft.waiting_value)
    await state.update_data(
        draft_id=draft_id,
        edit_mode="content",
        old_title=item["title"],
        old_body=item["body"],
        old_source_url=item["source_url"] or "",
    )

    current_block = _format_draft_for_edit(item["title"], item["body"])
    prompt_text = (
        f"✏️ <b>Редактирование черновика #{draft_id}</b>\n\n"
        "Пришли заголовок и текст в формате:\n\n"
        "<code>ЗАГОЛОВОК:\n"
        "Короткий заголовок\n\n"
        "ТЕКСТ:\n"
        "Первый абзац.\n\n"
        "Второй абзац.</code>\n\n"
        "Заголовок — до 250 символов, текст — до 3500.\n"
        "Регистр «ЗАГОЛОВОК»/«ТЕКСТ» не важен.\n\n"
        f"<b>Сейчас:</b>\n<code>{escape(current_block[:3500])}</code>"
    )
    await callback.message.answer(
        prompt_text,
        reply_markup=edit_input_keyboard(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(EditDraft.waiting_value)
async def receive_edit(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text or not message.text.strip():
        await message.answer(
            "Нужен текст. Пришли ответ в формате из подсказки.",
            reply_markup=edit_input_keyboard(),
        )
        return

    data = await state.get_data()
    edit_mode = data.get("edit_mode", "content")

    if edit_mode == "source":
        value = message.text.strip()
        if len(value) > 500:
            await message.answer(
                "Максимум 500 символов. Отправь ссылку ещё раз.",
                reply_markup=edit_input_keyboard(),
            )
            return
        new_source_url = "" if value in {"-", "очистить", "удалить"} else value

        saved = await asyncio.to_thread(
            update_draft_fields,
            data["draft_id"],
            data["old_title"],
            data["old_body"],
            new_source_url,
        )
        await state.clear()

        if not saved:
            await message.answer("Черновик уже обработан. Изменения не сохранены.")
            return

        item = await asyncio.to_thread(get_draft, data["draft_id"])
        await message.answer(
            "<b>Источник обновлён.</b>\n\n" + draft_message(item),
            reply_markup=draft_keyboard(item),
            disable_web_page_preview=True,
            parse_mode="HTML",
        )
        return

    try:
        new_title, new_body = _parse_edited_draft(message.text)
    except ValueError as error:
        await message.answer(
            f"⚠️ {error}\n\nПопробуй ещё раз.",
            reply_markup=edit_input_keyboard(),
        )
        return

    await state.update_data(new_title=new_title, new_body=new_body)
    await state.set_state(EditDraft.confirming)

    item = await asyncio.to_thread(get_draft, data["draft_id"])
    module = item["module"] if item else "news"

    await message.answer(
        "<b>Проверь новый вариант:</b>\n\n"
        f"{format_news(new_title, new_body[:3000], module)}\n\n"
        f"<b>Источник:</b> {escape(data.get('old_source_url') or '—')}\n\n"
        "Сохранить изменения?",
        reply_markup=edit_confirm_keyboard(),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "save_edit")
async def save_edit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    if await state.get_state() != EditDraft.confirming.state:
        await callback.answer("Нет изменений для сохранения.", show_alert=True)
        return

    data = await state.get_data()
    draft_id = data["draft_id"]

    saved = await asyncio.to_thread(
        update_draft_fields,
        draft_id,
        data["new_title"],
        data["new_body"],
        data.get("old_source_url", ""),
    )

    await state.clear()

    if not saved:
        await callback.answer(
            "Черновик уже обработан. Изменения не сохранены.",
            show_alert=True,
        )
        return

    item = await asyncio.to_thread(get_draft, draft_id)
    if item:
        await callback.message.edit_text(
            "<b>Изменённый черновик:</b>\n\n" + draft_message(item),
            reply_markup=draft_keyboard(item),
            disable_web_page_preview=True,
            parse_mode="HTML",
        )
    else:
        await callback.message.edit_reply_markup(reply_markup=None)

    await callback.answer("Изменения сохранены.")


@dp.callback_query(F.data == "cancel_edit")
async def cancel_edit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text("Редактирование отменено.")
    await callback.answer("Отменено")


@dp.callback_query(F.data.startswith("media:add:"))
async def begin_media_upload(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[2])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    await state.set_state(EditDraft.waiting_media)
    await state.update_data(draft_id=draft_id)

    await callback.message.answer(
        f"📎 Отправь фотографию или видео для черновика #{draft_id}.\n\n"
        "Фото — обычным фото, видео — обычным видео. "
        "Фото и видео взаимоисключающие: новое заменит предыдущее.",
        reply_markup=media_cancel_keyboard(),
    )
    await callback.answer()


@dp.message(EditDraft.waiting_media, F.photo | F.video)
async def receive_media(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    data = await state.get_data()
    draft_id = data.get("draft_id")

    if not draft_id:
        await state.clear()
        await message.answer("Не удалось определить черновик. Попробуй ещё раз.")
        return

    item = await asyncio.to_thread(get_draft, draft_id)
    if not item or item["status"] != "pending":
        await state.clear()
        await message.answer("Этот черновик уже обработан.")
        return

    if message.video:
        file_id = message.video.file_id
        saved = await asyncio.to_thread(set_draft_video, draft_id, file_id)
        kind = "видео"
    elif message.photo:
        file_id = message.photo[-1].file_id
        saved = await asyncio.to_thread(set_draft_photo, draft_id, file_id)
        kind = "фотография"
    else:
        await message.answer("Ожидалось фото или видео.")
        return

    await state.clear()

    if not saved:
        await message.answer("Не удалось сохранить медиа: черновик уже обработан.")
        return

    item = await asyncio.to_thread(get_draft, draft_id)

    await message.answer(
        f"✅ {kind.capitalize()} прикреплено.\n\n" + draft_message(item),
        reply_markup=draft_keyboard(item),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )


@dp.message(EditDraft.waiting_media)
async def media_expected(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "Пожалуйста, отправь именно фотографию или видео через Telegram "
        "или нажми /cancel для отмены."
    )


@dp.callback_query(F.data == "cancel_media")
async def cancel_media(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    data = await state.get_data()
    draft_id = data.get("draft_id")
    await state.clear()
    await callback.message.edit_reply_markup(reply_markup=None)

    if draft_id:
        item = await asyncio.to_thread(get_draft, draft_id)
        if item and item["status"] == "pending":
            await callback.message.answer(
                "Добавление медиа отменено.",
                reply_markup=draft_keyboard(item),
            )
        else:
            await callback.message.answer("Добавление медиа отменено.")
    else:
        await callback.message.answer("Добавление медиа отменено.")

    await callback.answer("Отменено")


@dp.callback_query(F.data.startswith("media:remove:"))
async def remove_media(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[2])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    if not has_draft_media(item):
        await callback.answer("У черновика нет медиа.")
        return

    removed = await asyncio.to_thread(remove_draft_media, draft_id)

    if not removed:
        await callback.answer("Не удалось удалить медиа.", show_alert=True)
        return

    item = await asyncio.to_thread(get_draft, draft_id)

    await callback.message.edit_reply_markup(reply_markup=draft_keyboard(item))
    await callback.message.answer(
        "🗑 Медиа удалено.\n\n" + draft_message(item),
        reply_markup=draft_keyboard(item),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )
    await callback.answer("Медиа удалено")


async def _get_photo_bytes(bot, item):
    if item["photo_path"]:
        photo_path = Path(item["photo_path"])
        if not photo_path.is_file():
            raise FileNotFoundError("Файл фотографии черновика не найден.")
        return await asyncio.to_thread(photo_path.read_bytes)

    telegram_file = await bot.get_file(item["photo_file_id"])
    buffer = BytesIO()
    await bot.download_file(telegram_file.file_path, destination=buffer)
    return buffer.getvalue()


async def _run_moderation(item, bot):
    try:
        photo_bytes = None
        if has_draft_photo(item):
            photo_bytes = await _get_photo_bytes(bot, item)
        status, reason, is_ad, ad_reason = await asyncio.to_thread(
            moderate_content,
            item["title"],
            item["body"],
            photo_bytes,
            has_draft_video(item),
        )
        await asyncio.to_thread(set_moderation_result, item["id"], status, reason)
        await asyncio.to_thread(set_ad_result, item["id"], is_ad, ad_reason, "llm")
        return status, reason, is_ad, ad_reason
    except Exception as error:
        reason = f"Не удалось выполнить автоматическую проверку: {str(error)[:500]}"
        await asyncio.to_thread(set_moderation_result, item["id"], "error", reason)
        return "error", reason, False, ""


@dp.callback_query(F.data.startswith("regenerate:"))
async def regenerate_draft(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[1])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    if item["ai_status"] not in {"manual", "ad_skipped"}:
        await callback.answer(
            "Перегенерация доступна только для черновиков с ручной редактурой "
            "или пропущенных из-за рекламы.",
            show_alert=True,
        )
        return

    await callback.answer("Отправляю в Gemini…")

    source_title = item["title"]
    if source_title.startswith(MANUAL_TITLE_PREFIX):
        source_title = source_title[len(MANUAL_TITLE_PREFIX):].strip()

    source_body = item["body"]
    category = item["category"] or "Новости"
    source_url = item["source_url"] or ""

    try:
        new_title, new_body = await asyncio.to_thread(
            rewrite_news,
            title=preprocess_text(source_title),
            body=preprocess_text(source_body[:10000]),
            category=category,
            source_url=source_url,
        )
    except Exception as error:
        await callback.message.answer(
            f"⚠️ Gemini снова не справился: {type(error).__name__}: {str(error)[:200]}\n\n"
            "Можно отредактировать вручную кнопкой «✏️ Редактировать»."
        )
        return

    saved = await asyncio.to_thread(
        update_draft_fields,
        draft_id,
        new_title[:250],
        new_body[:3500],
        source_url,
    )

    if not saved:
        await callback.message.answer("Черновик уже обработан. Изменения не сохранены.")
        return

    await asyncio.to_thread(set_ai_status, draft_id, "gemini")

    if item["is_ad"]:
        await asyncio.to_thread(
            set_ad_result, draft_id, False,
            "Сброшено при перегенерации через Gemini", "manual",
        )

    fresh = await asyncio.to_thread(get_draft, draft_id)

    try:
        await callback.message.edit_text(
            "<b>🔄 Перегенерировано через Gemini</b>\n\n" + draft_message(fresh),
            reply_markup=draft_keyboard(fresh),
            disable_web_page_preview=True,
            parse_mode="HTML",
        )
    except Exception as edit_error:
        print(f"Не удалось обновить карточку после перегенерации: {edit_error}")
        await callback.message.answer(
            "<b>🔄 Перегенерировано через Gemini</b>\n\n" + draft_message(fresh),
            reply_markup=draft_keyboard(fresh),
            disable_web_page_preview=True,
            parse_mode="HTML",
        )


@dp.callback_query(F.data.startswith("moderate:"))
async def moderate_draft_callback(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[1])
    item = await asyncio.to_thread(get_draft, draft_id)
    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    await callback.answer("Проверяю текст и медиа…")
    status, reason, is_ad, ad_reason = await _run_moderation(item, bot)
    item = await asyncio.to_thread(get_draft, draft_id)
    await callback.message.answer(
        "<b>Результат модерации</b>\n\n" + draft_message(item),
        reply_markup=draft_keyboard(item),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )
    if is_ad:
        await callback.message.answer(
            f"🛑 <b>Обнаружена реклама:</b> {escape(ad_reason or 'без пояснения')}\n\n"
            "Публикация заблокирована. Если это ошибка — нажми «🔓 Это не реклама».",
            parse_mode="HTML",
        )
    if status == "green":
        await callback.message.answer(
            "🟢 Явных рисков не обнаружено. Для публикации нажми «Опубликовать»."
        )
    elif status == "yellow":
        await callback.message.answer(
            "🟡 Нужна твоя проверка. Публикация возможна только отдельным "
            "подтверждением жёлтого статуса."
        )
    elif status == "red":
        await callback.message.answer(
            "🔴 Публикация заблокирована. Исправь материал и запусти проверку заново."
        )
    else:
        await callback.message.answer(
            f"⚠️ Проверка не удалась.\n\n"
            f"Причина: {reason}\n\n"
            f"Публикация заблокирована до успешной проверки."
        )


async def publish_draft_core(bot: Bot, draft_id: int, *, allow_yellow=False):
    """Публикует черновик в целевой канал. Возвращает (ok, message)."""
    item = await asyncio.to_thread(get_draft, draft_id)
    if not item or item["status"] != "pending":
        return False, "Черновик уже обработан."

    if item["is_ad"]:
        return False, "Материал помечен как реклама."

    moderation_status = item["moderation_status"] or "unchecked"
    if item["module"] != "news":
        moderation_status = "green"
    if moderation_status in {"unchecked", "error"}:
        return False, "Сначала выполни успешную модерацию."
    if moderation_status == "red":
        return False, "Публикация заблокирована красным статусом."
    if moderation_status == "yellow" and not allow_yellow:
        return False, "Нужна ручная проверка (жёлтый статус)."
    if moderation_status == "green" and allow_yellow:
        return False, "У этого материала зелёный статус — используй обычную публикацию."

    target = settings.news_channel_id if item["module"] == "news" else settings.sports_channel_id
    if not target:
        return False, "Не задан ID канала в .env"

    try:
        if has_draft_media(item):
            caption = make_media_caption(item["title"], item["body"], item["module"])
            if caption is None:
                return False, "Не удалось уместить заголовок и подпись в лимит Telegram (1024)."
            media, kind = draft_media_input(item)
            try:
                if kind == "photo":
                    await bot.send_photo(
                        chat_id=target, photo=media,
                        caption=caption, parse_mode="HTML",
                    )
                else:
                    await bot.send_video(
                        chat_id=target, video=media,
                        caption=caption, parse_mode="HTML",
                        supports_streaming=True,
                    )
            except Exception as media_error:
                print(f"Не удалось отправить медиа ({kind}): {media_error}. Публикую текстом.")
                post_text = format_news(item["title"], item["body"], item["module"])
                if len(post_text) > 4096:
                    return False, "Медиа не ушло, а текст длиннее 4096."
                await bot.send_message(
                    chat_id=target, text=post_text,
                    disable_web_page_preview=True, parse_mode="HTML",
                )
        else:
            post_text = format_news(item["title"], item["body"], item["module"])
            if len(post_text) > 4096:
                return False, "Текст длиннее лимита Telegram (4096)."
            await bot.send_message(
                chat_id=target, text=post_text,
                disable_web_page_preview=True, parse_mode="HTML",
            )

        published = await asyncio.to_thread(set_status, draft_id, "published")
        if not published:
            return False, "Черновик уже обработан другим действием."
        return True, "Опубликовано"
    except Exception as error:
        return False, f"Ошибка публикации: {str(error)[:150]}"


async def _publish_checked_draft(callback: CallbackQuery, bot: Bot, draft_id: int, allow_yellow=False):
    ok, message = await publish_draft_core(bot, draft_id, allow_yellow=allow_yellow)
    if not ok:
        await callback.answer(message, show_alert=True)
        return

    fresh = await asyncio.to_thread(get_draft, draft_id)
    try:
        if callback.message.caption is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        else:
            await callback.message.edit_text(
                draft_message(fresh),
                reply_markup=None,
                disable_web_page_preview=True,
                parse_mode="HTML",
            )
    except Exception as edit_error:
        print(f"Не удалось обновить карточку после публикации: {edit_error}")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    await callback.answer("Опубликовано")


@dp.callback_query(F.data.startswith("approve_yellow:"))
async def approve_yellow(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    draft_id = int(callback.data.split(":")[1])
    await _publish_checked_draft(callback, bot, draft_id, allow_yellow=True)


@dp.callback_query(F.data.startswith("preview:"))
async def preview_draft(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[1])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    keyboard = preview_keyboard(item)

    try:
        if has_draft_media(item):
            caption = make_media_caption(item["title"], item["body"], item["module"])
            if caption is None:
                await callback.answer(
                    "Не удалось уместить заголовок, целое предложение и подпись канала "
                    "в лимит подписи Telegram (1024 символа). "
                    "Сократи заголовок или текст.",
                    show_alert=True,
                )
                return
            media, kind = draft_media_input(item)
            if kind == "photo":
                await bot.send_photo(
                    chat_id=callback.from_user.id, photo=media,
                    caption=caption, parse_mode="HTML",
                    reply_markup=keyboard,
                )
            else:
                await bot.send_video(
                    chat_id=callback.from_user.id, video=media,
                    caption=caption, parse_mode="HTML",
                    supports_streaming=True,
                    reply_markup=keyboard,
                )
        else:
            post_text = format_news(item["title"], item["body"], item["module"])
            await bot.send_message(
                chat_id=callback.from_user.id,
                text=post_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=keyboard,
            )

        await callback.answer("Предпросмотр отправлен. Кнопки — под сообщением.")
    except Exception as error:
        await callback.answer(
            f"Не удалось показать предпросмотр: {str(error)[:120]}",
            show_alert=True,
        )


@dp.callback_query(F.data.startswith("approve:"))
async def approve(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    draft_id = int(callback.data.split(":")[1])
    await _publish_checked_draft(callback, bot, draft_id)


@dp.callback_query(F.data.startswith("reject:"))
async def reject(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[1])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.")
        return

    rejected = await asyncio.to_thread(set_status, draft_id, "rejected")
    if not rejected:
        await callback.answer("Черновик уже был обработан другим действием.")
        return

    fresh = await asyncio.to_thread(get_draft, draft_id)
    try:
        if callback.message.caption is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        else:
            await callback.message.edit_text(
                draft_message(fresh),
                reply_markup=None,
                disable_web_page_preview=True,
                parse_mode="HTML",
            )
    except Exception as edit_error:
        print(f"Не удалось обновить карточку после отклонения: {edit_error}")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    await callback.answer("Отклонено")


# ============================================================
# РУЧНОЕ ДОБАВЛЕНИЕ НОВОСТИ (/add)
# ============================================================

@dp.message(Command("add"))
async def add_manual_news_command(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    await state.set_state(ManualNews.waiting_content)
    await message.answer(
        "📝 <b>Добавление новости вручную</b>\n\n"
        "Пришли одним сообщением:\n"
        "• <b>Текст</b> — первая строка станет заголовком, остальное — телом.\n"
        "• <b>Фото/видео</b> с подписью или без.\n"
        "• <b>Пересланное</b> сообщение из канала.\n\n"
        "Ссылку на источник можно оставить в тексте — бот возьмёт первую как источник.\n"
        "Если пришлёшь только ссылку без текста — попрошу добавить текст.\n\n"
        "После получения бот прогонит материал через проверку рекламы и Gemini "
        "(как при обычном сборе) и покажет карточку с кнопками.\n\n"
        "Отправь /cancel для отмены.",
        parse_mode="HTML",
    )


@dp.message(ManualNews.waiting_content, F.text | F.photo | F.video)
async def add_manual_news_receive(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return

    text = (message.text or message.caption or "").strip()
    photo_file_id = None
    video_file_id = None

    if message.photo:
        photo_file_id = message.photo[-1].file_id
    elif message.video:
        video_file_id = message.video.file_id

    if not text and not photo_file_id and not video_file_id:
        await message.answer("Пришли текст, фото или видео.")
        return

    # Проверка: только ссылка без текста
    urls = re.findall(r"https?://\S+|t\.me/\S+", text)
    text_without_urls = re.sub(r"https?://\S+|t\.me/\S+", "", text).strip()
    if urls and not text_without_urls and not photo_file_id and not video_file_id:
        await message.answer(
            "Пришла только ссылка. Пришли текст новости вместе со ссылкой — "
            "я не умею парсить произвольные сайты. Ссылку можно оставить в тексте как источник."
        )
        return

    # source_url — первая ссылка
    source_url = urls[0] if urls else ""

    # Разделяем на title/body
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) >= 2:
        title = lines[0][:250]
        body = "\n".join(lines[1:]).strip()[:10000]
    elif lines:
        title = lines[0][:250]
        body = lines[0]
    else:
        title = "Публикация без текста — добавь описание"
        body = title

    await state.clear()
    progress = await message.answer("⏳ Обрабатываю…")

    media_only = bool(photo_file_id or video_file_id) and not text

    is_ad = False
    ad_reason = ""
    if text:
        is_ad, ad_reason = fast_ad_check(title, body)

    ai_status = "gemini"
    new_title, new_body = title, body

    if media_only:
        ai_status = "manual"
        new_title = "Публикация без текста — добавь описание"
        new_body = new_title
    elif is_ad:
        ai_status = "ad_skipped"
    else:
        try:
            new_title, new_body = await asyncio.to_thread(
                rewrite_news,
                title=preprocess_text(title),
                body=preprocess_text(body[:10000]),
                category="Новости",
                source_url=source_url,
            )
        except Exception as error:
            print(f"Gemini не справился для ручной новости: {type(error).__name__}: {str(error)[:200]}")
            new_title = f"{MANUAL_TITLE_PREFIX} {preprocess_text(title)}"
            new_body = preprocess_text(body[:3500])
            ai_status = "manual"

    fingerprint = build_fingerprint(new_title, new_body)

    draft_id = await asyncio.to_thread(
        add_draft,
        "news",
        new_title[:250],
        new_body[:3500],
        source_url,
        "Новости",
        ai_status=ai_status,
        content_fingerprint=fingerprint or None,
    )

    if photo_file_id:
        await asyncio.to_thread(set_draft_photo, draft_id, photo_file_id)
    if video_file_id:
        await asyncio.to_thread(set_draft_video, draft_id, video_file_id)
    if is_ad:
        await asyncio.to_thread(set_ad_result, draft_id, True, ad_reason, "fast")
    if fingerprint:
        await asyncio.to_thread(mark_fingerprint_seen, fingerprint, sample_title=new_title)

    item = await asyncio.to_thread(get_draft, draft_id)

    await progress.edit_text(
        "<b>✅ Черновик создан</b>\n\n" + draft_message(item),
        reply_markup=draft_keyboard(item),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )


@dp.message(ManualNews.waiting_content)
async def add_manual_news_other(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "Пришли текст, фото или видео. Голосовые, стикеры, файлы и опросы "
        "не поддерживаются.\n\nОтправь /cancel для отмены."
    )


# ============================================================
# ФОНОВЫЕ ЗАДАЧИ
# ============================================================

async def run_autopublish_cycle(bot):
    mode = await asyncio.to_thread(autopublish_get_mode)
    if mode == "off":
        return 0

    block = await asyncio.to_thread(autopublish_rate_limit_reason)
    if block:
        return 0

    candidates = await asyncio.to_thread(list_autopublish_candidates, 10)
    if not candidates:
        return 0

    published_now = 0
    for item in candidates:
        fresh = await asyncio.to_thread(get_draft, item["id"])
        if not fresh or fresh["status"] != "pending":
            continue
        item = fresh

        decision = await asyncio.to_thread(autopublish_evaluate, item)

        if not decision.publish:
            await asyncio.to_thread(autopublish_log_decision, item, decision, "skipped")
            if decision.permanent:
                await asyncio.to_thread(mark_autopublish_checked, item["id"])
            continue

        if mode == "dry":
            await asyncio.to_thread(
                autopublish_log_decision, item, decision, "would_publish"
            )
            await asyncio.to_thread(mark_autopublish_checked, item["id"])
            try:
                await bot.send_message(
                    chat_id=settings.admin_user_id,
                    text=(
                        f"🧪 <b>DRY-RUN:</b> авто-публикация #{item['id']}\n"
                        f"<b>{escape(item['title'][:150])}</b>\n"
                        f"<i>{escape(decision.reason[:300])}</i>"
                    ),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            except Exception as err:
                print(f"Не удалось отправить dry-run уведомление: {err}")
            continue

        ok, message = await publish_draft_core(bot, item["id"])
        outcome = "published" if ok else "skipped"
        await asyncio.to_thread(autopublish_log_decision, item, decision, outcome)
        await asyncio.to_thread(mark_autopublish_checked, item["id"])

        if ok:
            published_now += 1
            try:
                await bot.send_message(
                    chat_id=settings.admin_user_id,
                    text=(
                        f"🤖 <b>Автоопубликовано:</b> #{item['id']}\n"
                        f"<b>{escape(item['title'][:200])}</b>\n"
                        f"<i>{escape(decision.reason[:300])}</i>"
                    ),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            except Exception as err:
                print(f"Не удалось отправить уведомление об автопубликации: {err}")
            break
        else:
            try:
                await bot.send_message(
                    chat_id=settings.admin_user_id,
                    text=(
                        f"⚠️ <b>Авто-публикация #{item['id']} не удалась:</b> "
                        f"{escape(message)}"
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass

    return published_now


async def automatic_autopublish(bot):
    print("Автопубликатор запущен (режим читается из БД).")
    while True:
        try:
            mode = await asyncio.to_thread(autopublish_get_mode)
            if mode != "off":
                count = await run_autopublish_cycle(bot)
                if count:
                    print(f"Автопубликация: опубликовано {count}")
        except Exception as error:
            print(f"Ошибка автопубликации: {error}")
        await asyncio.sleep(AUTOPUBLISH_INTERVAL)


async def run_bot():
    if not settings.bot_token:
        raise RuntimeError("Не задан BOT_TOKEN в файле .env")
    if not settings.admin_user_id:
        raise RuntimeError("Не задан ADMIN_USER_ID в файле .env")

    bot = Bot(settings.bot_token)
    monitor_task = None
    autopublish_task = None

    try:
        for attempt in range(1, 6):
            try:
                await bot.delete_my_commands(scope=BotCommandScopeDefault())

                try:
                    await bot.set_my_commands(
                        [
                            BotCommand(command="start", description="Запустить MediaHub"),
                            BotCommand(command="help", description="Список команд и помощь"),
                            BotCommand(command="add", description="Добавить новость вручную"),
                            BotCommand(command="queue", description="Показать очередь новостей"),
                            BotCommand(command="published", description="Последние опубликованные/отклонённые"),
                            BotCommand(command="stats", description="Статистика за день"),
                            BotCommand(command="collect", description="Собрать новости сейчас"),
                            BotCommand(command="autopublish", description="Режим автопубликации"),
                            BotCommand(command="audience", description="Собрать аудиторию канала в CSV"),
                            BotCommand(command="cancel", description="Отменить текущее действие"),
                        ],
                        scope=BotCommandScopeChat(chat_id=settings.admin_user_id),
                    )
                except Exception as error:
                    print(f"Не удалось установить меню команд для админа: {error}")

                break
            except TelegramNetworkError as error:
                if attempt == 5:
                    raise
                wait_seconds = attempt * 3
                print(
                    f"Ошибка подключения к Telegram ({error}). "
                    f"Повтор через {wait_seconds} с..."
                )
                await asyncio.sleep(wait_seconds)

        monitor_task = asyncio.create_task(automatic_monitor(bot))
        autopublish_task = asyncio.create_task(automatic_autopublish(bot))
        await dp.start_polling(bot)
    finally:
        for task in (monitor_task, autopublish_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await bot.session.close()
