"""Интерфейс владельца в личном чате с ботом — на кнопках.

Главное меню — постоянная клавиатура снизу (app/keyboards.py). Слэш-команды
(/status, /search, /export, /help) оставлены как запасной вариант. Поиск
запрашивает текст через состояние FSM.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, Message, TelegramObject

from app import keyboards as kb
from app.auth import is_authorized_user
from app.config import Config
from app.database import Database
from app.export import (
    build_export_parts,
    cleanup_export_parts,
    part_caption,
    part_filename,
)
from app.utils import esc, esc_limit, fmt_ts, human_size

logger = logging.getLogger(__name__)
router = Router(name="commands")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")

_active_exports: set[int] = set()


class _AccessMiddleware(BaseMiddleware):
    """Ограничивает личные команды владельцем и блокирует команды вне лички."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            chat, user = event.chat, event.from_user
        elif isinstance(event, CallbackQuery):
            chat = event.message.chat if event.message else None
            user = event.from_user
        else:
            return await handler(event, data)

        if chat is None or chat.type != "private" or user is None:
            return None

        db: Database = data["db"]
        config: Config = data["config"]
        if not await is_authorized_user(user.id, db, config, allow_unbound=True):
            if isinstance(event, CallbackQuery):
                await event.answer("⛔️ Доступ запрещён.", show_alert=True)
            else:
                await event.answer("⛔️ Доступ запрещён. Бот работает только для владельца.")
            return None

        return await handler(event, data)


router.message.outer_middleware(_AccessMiddleware())
router.callback_query.outer_middleware(_AccessMiddleware())

START_TEXT = (
    "👋 <b>Привет!</b> Это бот-архиватор переписки для вашего Telegram Business.\n\n"
    "Что я умею, когда подключён к вашему аккаунту:\n"
    "• сохраняю входящие и исходящие сообщения ваших чатов;\n"
    "• присылаю сюда копию, если сообщение <b>удалили</b> (🗑);\n"
    "• показываю, что было <b>изменено</b> (✏️), — старую и новую версии.\n\n"
    "Пользуйтесь <b>кнопками снизу</b> 👇"
)

HELP_TEXT = (
    "ℹ️ <b>Справка</b>\n\n"
    "📊 <b>Статус</b> — активные подключения и число сохранённых сообщений\n"
    "🔍 <b>Поиск</b> — найти сообщение по тексту (нажмите и введите слово)\n"
    "📦 <b>Экспорт</b> — выгрузить всю переписку в HTML-файл\n"
    "🧹 <b>Экспорт и очистка</b> — выгрузить файл и затем <b>стереть</b> "
    "сохранённое с сервера (только после успешной отправки файла)\n\n"
    "Те же действия есть и командами: /status, /search, /export, /export_clear.\n\n"
    "⚠️ Бот работает только с аккаунтом, который сам его подключил, и обрабатывает "
    "вашу собственную переписку. Соблюдайте законы вашей страны о записи переписки."
)

TERMS_TEXT = (
    "📄 <b>Условия использования</b>\n\n"
    "Бот работает только с аккаунтами, которые сами подключили его через "
    "Telegram Business (или в разрешённых группах при наличии подписки), и "
    "сохраняет проходящие сообщения для последующего восстановления, поиска и экспорта.\n\n"
    "Вы самостоятельно несёте ответственность за соблюдение законов вашей страны "
    "о записи переписки и уведомлении собеседников."
)

SEARCH_LIMIT = 20


class SearchStates(StatesGroup):
    waiting_query = State()


# --- Общие действия (вызываются и кнопкой, и командой) ---------------------
async def _show_status(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    connections = await db.list_connections(message.from_user.id)
    total = await db.count_messages(message.from_user.id)

    if not connections:
        await message.answer(
            "❌ Активных подключений нет.\n"
            "Подключите бота в Settings → Telegram Business → Chatbots.",
            reply_markup=kb.main_menu(),
        )
        return

    lines = ["📊 <b>Статус</b>", ""]
    for conn in connections:
        state = "🟢 активно" if conn["is_enabled"] else "🔴 отключено"
        reply = "да" if conn["can_reply"] else "нет"
        lines.append(f"• Подключение <code>{esc(str(conn['connection_id']))}</code>: {state}")
        lines.append(f"  право отвечать от вашего имени: {reply}")
    lines.append("")
    lines.append(f"💾 Сохранено сообщений: <b>{total}</b>")
    await message.answer("\n".join(lines), reply_markup=kb.main_menu())


async def _do_search(message: Message, db: Database, query: str) -> None:
    if message.from_user is None:
        return
    query = query.strip()
    if not query:
        await message.answer("Пустой запрос. Введите слово для поиска.")
        return

    results = await db.search_messages(message.from_user.id, query, limit=SEARCH_LIMIT)
    if not results:
        await message.answer(
            f"🔍 По запросу «{esc(query)}» ничего не найдено.",
            reply_markup=kb.main_menu(),
        )
        return

    header = f"🔍 Найдено (до {SEARCH_LIMIT}) по «{esc_limit(query, 120)}»:\n"
    lines = [header]
    total_len = len(header)
    for m in results:
        who = "Вы" if m.outgoing else (m.from_name or "собеседник")
        block = (
            f"💬 <b>{esc_limit(m.chat_title or '—', 80)}</b> · "
            f"{esc_limit(who, 80)} · {fmt_ts(m.date)}\n"
            + (esc_limit(m.text, 300) or "<i>(без текста)</i>")
            + "\n"
        )
        if total_len + len(block) + 1 > 4000:
            break
        lines.append(block)
        total_len += len(block) + 1
    await message.answer("\n".join(lines), reply_markup=kb.main_menu())


async def _request_export_clear(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    total = await db.count_messages(message.from_user.id)
    if total == 0:
        await message.answer(
            "Пока нечего экспортировать — сохранённых сообщений нет.",
            reply_markup=kb.main_menu(),
        )
        return
    await message.answer(
        "⚠️ <b>Подтверждение экспорта и очистки</b>\n\n"
        f"После отправки файла все ваши сохранённые сообщения (<b>{total}</b>), "
        "локальные копии вложений и запись о подключении будут удалены с сервера.\n\n"
        "Продолжить?",
        reply_markup=kb.confirm_export_clear_menu(),
    )


async def _do_export(
    reply_target: Message,
    db: Database,
    bot: Bot,
    config: Config,
    owner_id: int,
    purge: bool = False,
) -> None:
    if owner_id in _active_exports:
        await reply_target.answer(
            "⏳ Экспорт уже готовится — дождитесь завершения.",
            reply_markup=kb.main_menu(),
        )
        return

    _active_exports.add(owner_id)
    try:
        messages = await db.all_messages(owner_id)
        if not messages:
            await reply_target.answer(
                "Пока нечего экспортировать — сохранённых сообщений нет.",
                reply_markup=kb.main_menu(),
            )
            return

        exported_keys = [(m.connection_id, m.chat_id, m.message_id) for m in messages]
        await reply_target.answer(
            "⏳ Готовлю экспорт и скачиваю медиа — это может занять время…"
        )

        budget = config.export_media_mb * 1024 * 1024
        try:
            parts, stats = await build_export_parts(
                bot,
                messages,
                budget,
                max_parts=config.export_max_parts,
                max_file_bytes=config.export_part_file_bytes(),
            )
        except Exception as exc:
            logger.exception("Ошибка формирования экспорта для %s", owner_id)
            await reply_target.answer(
                "❌ Не удалось сформировать экспорт. Данные НЕ удалены.\n"
                f"<code>{esc(str(exc)[:200])}</code>",
                reply_markup=kb.main_menu(),
            )
            return

        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M")
        base_caption = (
            f"📦 Экспорт: {len(messages)} сообщений, встроено медиа: {stats.embedded}.\n"
            "Откройте файл в браузере — фото/видео/голосовые играются прямо в нём."
        )

        # Отправляем все части. Очистку делаем ТОЛЬКО после успешной доставки —
        # иначе данные пропали бы, не дойдя до владельца.
        total_parts = len(parts)
        try:
            for idx, part in enumerate(parts, start=1):
                document = FSInputFile(
                    part.path,
                    filename=part_filename("perepiska", stamp, idx, total_parts),
                )
                caption = part_caption(base_caption, part, idx, total_parts, stats)
                await reply_target.answer_document(document, caption=caption)
        except Exception as exc:
            await reply_target.answer(
                "❌ Не удалось отправить экспорт (вероятно, файл больше лимита Telegram). "
                "Данные НЕ удалены. Уменьшите EXPORT_MEDIA_MB в .env или экспортируйте "
                f"меньше переписки.\n<code>{esc(str(exc)[:200])}</code>",
                reply_markup=kb.main_menu(),
            )
            return
        finally:
            cleanup_export_parts(parts)

        if purge or config.purge_after_export:
            if stats.truncated_msgs:
                await reply_target.answer(
                    "⚠️ <b>Экспорт получился неполным</b> (часть сообщений не влезла в лимит файла).\n"
                    "Данные НЕ удалены, чтобы вы ничего не потеряли.",
                    reply_markup=kb.main_menu(),
                )
                return

            msg_count, conn_count, freed = await db.purge_owner_messages(
                owner_id, keys=exported_keys, drop_empty_connections=True
            )
            conn_note = " и запись о подключении" if conn_count else ""
            await reply_target.answer(
                f"🧹 <b>Ваши данные очищены.</b>\n"
                f"Удалено: {msg_count} сообщений{conn_note}, освобождено ~{human_size(freed)}.\n\n"
                "Локальные копии вложений из этого экспорта также удалены с сервера.\n"
                "Бот сам восстановит подключение при следующем событии, переписка "
                "продолжит сохраняться.",
                reply_markup=kb.main_menu(),
            )
    finally:
        _active_exports.discard(owner_id)


# --- Слэш-команды ----------------------------------------------------------
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(START_TEXT, reply_markup=kb.main_menu())


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(HELP_TEXT, reply_markup=kb.main_menu())


@router.message(Command("paysupport"))
async def cmd_paysupport(message: Message, config: Config, state: FSMContext) -> None:
    await state.clear()
    await message.answer(esc(config.paysupport_text))


@router.message(Command("terms"))
async def cmd_terms(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(TERMS_TEXT)


@router.message(Command("status"))
async def cmd_status(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await _show_status(message, db)


@router.message(Command("export"))
async def cmd_export(
    message: Message, db: Database, bot: Bot, config: Config, state: FSMContext
) -> None:
    await state.clear()
    if message.from_user is not None:
        await _do_export(message, db, bot, config, owner_id=message.from_user.id)


@router.message(Command("export_clear"))
async def cmd_export_clear(
    message: Message, db: Database, state: FSMContext
) -> None:
    await state.clear()
    await _request_export_clear(message, db)


@router.message(Command("search"))
async def cmd_search(
    message: Message, command: CommandObject, db: Database, state: FSMContext
) -> None:
    await state.clear()
    query = (command.args or "").strip()
    if not query:
        await state.set_state(SearchStates.waiting_query)
        await message.answer(
            "🔍 Введите текст для поиска:", reply_markup=kb.cancel_menu()
        )
        return
    await _do_search(message, db, query)


# --- Кнопки главного меню (срабатывают в любом состоянии) ------------------
@router.message(F.text == kb.BTN_STATUS)
async def btn_status(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await _show_status(message, db)


@router.message(F.text == kb.BTN_EXPORT)
async def btn_export(
    message: Message, db: Database, state: FSMContext, bot: Bot, config: Config
) -> None:
    await state.clear()
    if message.from_user is not None:
        await _do_export(message, db, bot, config, owner_id=message.from_user.id)


@router.message(F.text == kb.BTN_EXPORT_CLEAR)
async def btn_export_clear(
    message: Message, db: Database, state: FSMContext
) -> None:
    await state.clear()
    await _request_export_clear(message, db)


@router.callback_query(F.data == kb.CB_CONFIRM_EXPORT_CLEAR)
async def cb_confirm_export_clear(
    callback: CallbackQuery, db: Database, bot: Bot, config: Config
) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    if callback.from_user.id != callback.message.chat.id:
        await callback.answer("⛔️ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _do_export(
        callback.message, db, bot, config, owner_id=callback.from_user.id, purge=True
    )


@router.callback_query(F.data == kb.CB_CANCEL_EXPORT_CLEAR)
async def cb_cancel_export_clear(callback: CallbackQuery) -> None:
    await callback.answer("Отменено.")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text("Очистка отменена.")
        except Exception:
            pass


@router.message(F.text == kb.BTN_HELP)
async def btn_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(HELP_TEXT, reply_markup=kb.main_menu())


@router.message(F.text == kb.BTN_SEARCH)
async def btn_search(message: Message, state: FSMContext) -> None:
    await state.set_state(SearchStates.waiting_query)
    await message.answer("🔍 Введите текст для поиска:", reply_markup=kb.cancel_menu())


@router.message(F.text == kb.BTN_CANCEL)
async def btn_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.", reply_markup=kb.main_menu())


# --- Ввод поискового запроса (только в состоянии ожидания) -----------------
@router.message(StateFilter(SearchStates.waiting_query), F.text)
async def on_search_query(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await _do_search(message, db, message.text or "")


# --- Любой другой текст вне состояния — показать меню ----------------------
@router.message(F.text)
async def fallback(message: Message) -> None:
    await message.answer(
        "Не понял. Выберите действие кнопками снизу 👇", reply_markup=kb.main_menu()
    )
