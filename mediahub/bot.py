import asyncio
import re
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
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    FSInputFile,
    Message,
)

from .config import settings
from .db import (
    get_daily_stats,
    get_draft,
    get_queue_summary,
    latest_draft_id,
    list_drafts_after,
    list_pending,
    remove_draft_photo,
    set_draft_photo,
    set_moderation_result,
    set_status,
    update_draft_fields,
)
from .moderation import moderate_content
from .news import collect_news
from .sports import create_demo_sports_draft
from .telegram_news import collect_telegram_news


dp = Dispatcher(storage=MemoryStorage())

COLLECT_INTERVAL = 180
MAX_NOTIFICATIONS_PER_RUN = 25
collect_lock = asyncio.Lock()


class EditDraft(StatesGroup):
    waiting_value = State()
    confirming = State()
    waiting_photo = State()


def is_admin(user_id):
    return settings.admin_user_id != 0 and user_id == settings.admin_user_id


def has_draft_photo(item):
    return bool(item["photo_file_id"] or item["photo_path"])


def draft_photo_input(item):
    if item["photo_file_id"]:
        return item["photo_file_id"]
    photo_path = item["photo_path"]
    if photo_path and Path(photo_path).is_file():
        return FSInputFile(photo_path)
    raise FileNotFoundError("Файл фотографии черновика не найден.")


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


def format_news(title, body):
    return f"<b>{escape(title)}</b>\n\n{markdown_to_html(body)}"


def telegram_text_length(value):
    # Telegram counts UTF-16 code units, so emoji can take two units.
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


def make_photo_caption(title, body, limit=1024):
    """Build one compact photo caption without source links; shorten only at sentence ends."""
    title_plain = (title or "").strip()
    body_plain = re.sub(r"\*\*(.*?)\*\*", r"\1", body or "", flags=re.DOTALL).strip()

    if telegram_text_length(title_plain) > limit:
        return None

    fixed_length = telegram_text_length(title_plain)
    if body_plain:
        fixed_length += 2

    body_budget = max(0, limit - fixed_length)
    if telegram_text_length(body_plain) > body_budget:
        # Reserve one UTF-16 unit for the ellipsis and keep only full sentences.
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
    return caption


def ai_status_label(status):
    labels = {
        "gemini": "✅ Обработано Gemini",
        "manual": "⚠️ Требуется ручная редактура",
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


def review_keyboard(draft_id, has_photo=False, moderation_status="unchecked", module="news"):
    rows = [
        [
            InlineKeyboardButton(text="✏️ Заголовок", callback_data=f"edit:title:{draft_id}"),
            InlineKeyboardButton(text="📝 Текст", callback_data=f"edit:body:{draft_id}"),
        ],
        [
            InlineKeyboardButton(text="🔗 Источник", callback_data=f"edit:source_url:{draft_id}"),
        ],
    ]
    if has_photo:
        rows.append([
            InlineKeyboardButton(text="🔄 Заменить фото", callback_data=f"photo:add:{draft_id}"),
            InlineKeyboardButton(text="🗑 Удалить фото", callback_data=f"photo:remove:{draft_id}"),
        ])
    else:
        rows.append([InlineKeyboardButton(text="📷 Добавить фото", callback_data=f"photo:add:{draft_id}")])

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
        InlineKeyboardButton(
            text="💾 Сохранить",
            callback_data="save_edit"
        ),
        InlineKeyboardButton(
            text="↩️ Отмена",
            callback_data="cancel_edit"
        ),
    ]])


def photo_cancel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="↩️ Отмена",
            callback_data="cancel_photo"
        )
    ]])


def draft_message(item):
    photo_status = (
        "📷 Фотография прикреплена"
        if has_draft_photo(item)
        else "📷 Без фотографии"
    )

    return (
        f"<b>Черновик #{item['id']} · "
        f"{escape(item['module'])}</b>\n\n"
        f"{format_news(item['title'], item['body'][:2500])}\n\n"
        f"{photo_status}\n"
        f"<b>Модерация:</b> {moderation_label(item)}\n"
        f"<b>Статус:</b> {ai_status_label(item['ai_status'])}\n"
        f"<b>Категория:</b> {escape(item['category'] or '—')}\n"
        f"<b>Источник:</b> {escape(item['source_url'] or '—')}"
    )


def queue_summary_message(summary):
    return (
        "<b>Состояние очереди и публикаций</b>\n\n"
        f"📥 Ожидают проверки / публикации: <b>{summary['pending']}</b>\n"
        f"🟢 Проверено (зелёный): <b>{summary['checked_green']}</b>\n"
        f"🟡 Ждут ручного решения: <b>{summary['pending_yellow']}</b>\n"
        f"⏳ Требуют проверки / доработки: <b>{summary['needs_check']}</b>\n"
        f"✅ Опубликовано всего: <b>{summary['published']}</b>\n"
        f"🗑 Отклонено всего: <b>{summary['rejected']}</b>"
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


async def show_pending(message):
    summary = await asyncio.to_thread(get_queue_summary)
    drafts = await asyncio.to_thread(list_pending, 10)

    await message.answer(
        queue_summary_message(summary),
        parse_mode="HTML",
    )

    if not drafts:
        await message.answer("Очередь пуста.")
        return

    for item in drafts:
        await message.answer(
            draft_message(item),
            reply_markup=review_keyboard(
                item["id"], has_draft_photo(item), item["moderation_status"], item["module"]
            ),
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
                    reply_markup=review_keyboard(
                        item["id"], has_draft_photo(item), item["moderation_status"], item["module"]
                    ),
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
            print(
                f"Автоматическая проверка завершена. "
                f"Новых черновиков: {count}"
            )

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
        "/collect — собрать новости сейчас\n"
        "/sports — создать демонстрационный спортивный черновик\n"
        "/queue — показать очередь и сводку\n"
        "/stats — статистика за день\n"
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
        "/queue — очередь черновиков и сводка статусов\n"
        "/stats — статистика за день\n"
        "/collect — собрать новости сейчас\n"
        "/cancel — отменить текущее действие\n\n"
        "Публикация выполняется только вручную после проверки.",
        parse_mode="HTML",
    )


@dp.message(Command("queue"))
async def queue(message: Message):
    if not is_admin(message.from_user.id):
        return

    await show_pending(message)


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


@dp.callback_query(F.data.startswith("edit:"))
async def begin_edit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    _, field, draft_id_text = callback.data.split(":", 2)
    if field not in {"title", "body", "source_url"}:
        await callback.answer("Неизвестное поле.", show_alert=True)
        return

    draft_id = int(draft_id_text)
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    current_source = item["source_url"] or ""
    await state.set_state(EditDraft.waiting_value)
    await state.update_data(
        draft_id=draft_id,
        field=field,
        old_title=item["title"],
        old_body=item["body"],
        old_source_url=current_source,
    )

    if field == "title":
        prompt = (
            f"✏️ <b>Новый заголовок для черновика #{draft_id}</b> (до 250 символов).\n\n"
            f"<b>Сейчас:</b>\n<code>{escape(item['title'])}</code>"
        )
    elif field == "body":
        prompt = (
            f"📝 <b>Новый текст для черновика #{draft_id}</b> (до 3500 символов).\n\n"
            f"<b>Сейчас:</b>\n<code>{escape(item['body'][:1200])}</code>"
        )
    else:
        prompt = (
            f"🔗 <b>Новый источник для черновика #{draft_id}</b> (до 500 символов).\n"
            "Отправь ссылку или <code>-</code>, чтобы очистить источник.\n\n"
            f"<b>Сейчас:</b>\n<code>{escape(current_source or '—')}</code>"
        )

    await callback.message.answer(prompt, reply_markup=edit_input_keyboard(), parse_mode="HTML")
    await callback.answer()


@dp.message(EditDraft.waiting_value)
async def receive_edit(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text or not message.text.strip():
        await message.answer("Нужен текст. Отправь текстовое сообщение.", reply_markup=edit_input_keyboard())
        return

    data = await state.get_data()
    field = data["field"]
    value = message.text.strip()

    new_title = data["old_title"]
    new_body = data["old_body"]
    new_source_url = data.get("old_source_url", "")

    if field == "title":
        if len(value) > 250:
            await message.answer("Максимум 250 символов. Отправь заголовок ещё раз.", reply_markup=edit_input_keyboard())
            return
        new_title = value
    elif field == "body":
        if len(value) > 3500:
            await message.answer("Максимум 3500 символов. Отправь текст ещё раз.", reply_markup=edit_input_keyboard())
            return
        new_body = value
    else:
        if len(value) > 500:
            await message.answer("Максимум 500 символов. Отправь ссылку ещё раз.", reply_markup=edit_input_keyboard())
            return
        new_source_url = "" if value in {"-", "очистить", "удалить"} else value

    await state.update_data(
        new_title=new_title,
        new_body=new_body,
        new_source_url=new_source_url,
    )
    await state.set_state(EditDraft.confirming)

    await message.answer(
        "<b>Проверь новый вариант:</b>\n\n"
        f"{format_news(new_title, new_body[:3000])}\n\n"
        f"<b>Источник:</b> {escape(new_source_url or '—')}\n\n"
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
        data.get("new_source_url", ""),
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
            reply_markup=review_keyboard(
                draft_id, has_draft_photo(item), item["moderation_status"], item["module"]
            ),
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


@dp.callback_query(F.data.startswith("photo:add:"))
async def begin_photo_upload(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[2])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    await state.set_state(EditDraft.waiting_photo)
    await state.update_data(draft_id=draft_id)

    await callback.message.answer(
        f"📷 Отправь фотографию для черновика #{draft_id} "
        "обычным фото, не как файл.\n\n"
        "Она будет прикреплена к этому черновику.",
        reply_markup=photo_cancel_keyboard(),
    )
    await callback.answer()


@dp.message(EditDraft.waiting_photo, F.photo)
async def receive_photo(message: Message, state: FSMContext):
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

    old_photo_path = item["photo_path"]
    photo_file_id = message.photo[-1].file_id
    saved = await asyncio.to_thread(set_draft_photo, draft_id, photo_file_id)
    if saved and old_photo_path:
        try:
            Path(old_photo_path).unlink(missing_ok=True)
        except OSError as error:
            print(f"Не удалось удалить прежний файл фото {old_photo_path}: {error}")
    await state.clear()

    if not saved:
        await message.answer("Не удалось сохранить фото: черновик уже обработан.")
        return

    item = await asyncio.to_thread(get_draft, draft_id)

    await message.answer(
        "✅ Фотография прикреплена.\n\n" + draft_message(item),
        reply_markup=review_keyboard(draft_id, True, item["moderation_status"], item["module"]),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )


@dp.message(EditDraft.waiting_photo)
async def photo_expected(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "Пожалуйста, отправь именно фотографию через Telegram "
        "или нажми /cancel для отмены."
    )


@dp.callback_query(F.data == "cancel_photo")
async def cancel_photo(callback: CallbackQuery, state: FSMContext):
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
                "Добавление фото отменено.",
                reply_markup=review_keyboard(
                    draft_id, has_draft_photo(item), item["moderation_status"], item["module"]
                ),
            )
        else:
            await callback.message.answer("Добавление фото отменено.")
    else:
        await callback.message.answer("Добавление фото отменено.")

    await callback.answer("Отменено")


@dp.callback_query(F.data.startswith("photo:remove:"))
async def remove_photo(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    draft_id = int(callback.data.split(":")[2])
    item = await asyncio.to_thread(get_draft, draft_id)

    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    if not has_draft_photo(item):
        await callback.answer("У черновика нет фотографии.")
        return

    old_photo_path = item["photo_path"]
    removed = await asyncio.to_thread(remove_draft_photo, draft_id)

    if not removed:
        await callback.answer("Не удалось удалить фото.", show_alert=True)
        return

    if old_photo_path:
        try:
            Path(old_photo_path).unlink(missing_ok=True)
        except OSError as error:
            print(f"Не удалось удалить файл фото {old_photo_path}: {error}")

    item = await asyncio.to_thread(get_draft, draft_id)

    await callback.message.edit_reply_markup(
        reply_markup=review_keyboard(draft_id, False, item["moderation_status"], item["module"])
    )
    await callback.message.answer(
        "🗑 Фотография удалена.\n\n" + draft_message(item),
        reply_markup=review_keyboard(draft_id, False, item["moderation_status"], item["module"]),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )
    await callback.answer("Фото удалено")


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
        status, reason = await asyncio.to_thread(
            moderate_content, item["title"], item["body"], photo_bytes
        )
        await asyncio.to_thread(set_moderation_result, item["id"], status, reason)
        return status, reason
    except Exception as error:
        reason = f"Не удалось выполнить автоматическую проверку: {str(error)[:500]}"
        await asyncio.to_thread(set_moderation_result, item["id"], "error", reason)
        return "error", reason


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

    await callback.answer("Проверяю текст и фотографию…")
    status, reason = await _run_moderation(item, bot)
    item = await asyncio.to_thread(get_draft, draft_id)
    await callback.message.answer(
        "<b>Результат модерации</b>\n\n" + draft_message(item),
        reply_markup=review_keyboard(
            draft_id, has_draft_photo(item), item["moderation_status"], item["module"]
        ),
        disable_web_page_preview=True,
        parse_mode="HTML",
    )
    if status == "green":
        await callback.message.answer("🟢 Явных рисков не обнаружено. Для публикации нажми «Опубликовать».")
    elif status == "yellow":
        await callback.message.answer("🟡 Нужна твоя проверка. Публикация возможна только отдельным подтверждением жёлтого статуса.")
    elif status == "red":
        await callback.message.answer("🔴 Публикация заблокирована. Исправь материал и запусти проверку заново.")
    else:
        await callback.message.answer(
            f"⚠️ Проверка не удалась.\n\n"
            f"Причина: {reason}\n\n"
            f"Публикация заблокирована до успешной проверки."
        )


async def _publish_checked_draft(callback: CallbackQuery, bot: Bot, draft_id: int, allow_yellow=False):
    item = await asyncio.to_thread(get_draft, draft_id)
    if not item or item["status"] != "pending":
        await callback.answer("Черновик уже обработан.", show_alert=True)
        return

    # The current moderation workflow is intentionally limited to news drafts.
    moderation_status = item["moderation_status"] or "unchecked"
    if item["module"] != "news":
        moderation_status = "green"
    if moderation_status in {"unchecked", "error"}:
        await callback.answer("Сначала выполни успешную модерацию кнопкой «Проверить материал».", show_alert=True)
        return
    if moderation_status == "red":
        await callback.answer("Публикация заблокирована красным статусом. Исправь материал и проверь заново.", show_alert=True)
        return
    if moderation_status == "yellow" and not allow_yellow:
        await callback.answer("Нужна ручная проверка. Используй отдельную кнопку подтверждения жёлтого статуса.", show_alert=True)
        return
    if moderation_status == "green" and allow_yellow:
        await callback.answer("У этого материала зелёный статус. Используй обычную публикацию.")
        return

    target = settings.news_channel_id if item["module"] == "news" else settings.sports_channel_id
    if not target:
        await callback.answer("Не задан ID канала в .env", show_alert=True)
        return

    post_text = format_news(item["title"], item["body"])
    if not has_draft_photo(item) and len(post_text) > 4096:
        await callback.answer("Текст длиннее лимита Telegram (4096 символов). Сократи его перед публикацией.", show_alert=True)
        return

    try:
        if has_draft_photo(item):
            caption = make_photo_caption(item["title"], item["body"])
            if caption is None:
                await callback.answer("Не удалось уместить заголовок и целое предложение в лимит подписи Telegram. Сократи текст.", show_alert=True)
                return
            await bot.send_photo(chat_id=target, photo=draft_photo_input(item), caption=caption, parse_mode="HTML")
        else:
            await bot.send_message(
                chat_id=target,
                text=post_text,
                disable_web_page_preview=True,
                parse_mode="HTML",
            )
        await asyncio.to_thread(set_status, draft_id, "published")
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.answer("Опубликовано")
    except Exception as error:
        await callback.answer(f"Ошибка публикации: {str(error)[:150]}", show_alert=True)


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

    post_text = format_news(item["title"], item["body"])

    try:
        if has_draft_photo(item):
            caption = make_photo_caption(item["title"], item["body"])
            if caption is None:
                await callback.answer(
                    "Не удалось уместить заголовок и целое предложение в лимит подписи Telegram (1024 символа). Сократи заголовок или текст.",
                    show_alert=True,
                )
                return
            await bot.send_photo(
                chat_id=callback.from_user.id,
                photo=draft_photo_input(item),
                caption=caption,
                parse_mode="HTML",
            )
        else:
            await bot.send_message(
                chat_id=callback.from_user.id,
                text=post_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

        await callback.answer("Предпросмотр отправлен в одном сообщении.")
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

    await asyncio.to_thread(set_status, draft_id, "rejected")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Отклонено")


async def run_bot():
    if not settings.bot_token:
        raise RuntimeError("Не задан BOT_TOKEN в файле .env")

    if not settings.admin_user_id:
        raise RuntimeError("Не задан ADMIN_USER_ID в файле .env")

    bot = Bot(settings.bot_token)
    monitor_task = None

    try:
        for attempt in range(1, 6):
            try:
                await bot.set_my_commands([
                    BotCommand(command="start", description="Запустить MediaHub"),
                    BotCommand(command="help", description="Список команд и помощь"),
                    BotCommand(command="queue", description="Показать очередь новостей"),
                    BotCommand(command="stats", description="Статистика за день"),
                    BotCommand(command="collect", description="Собрать новости сейчас"),
                    BotCommand(command="cancel", description="Отменить текущее действие"),
                ])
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
        await dp.start_polling(bot)
    finally:
        if monitor_task is not None:
            monitor_task.cancel()
            try:
                await monitor_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()
