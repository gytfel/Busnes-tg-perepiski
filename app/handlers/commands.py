"""Интерфейс владельца в личном чате с ботом — на кнопках.

Главное меню — постоянная клавиатура снизу (app/keyboards.py). Слэш-команды
(/status, /search, /export, /help) оставлены как запасной вариант. Поиск
запрашивает текст через состояние FSM.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, Message, TelegramObject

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
from app.utils import admin_support_note, esc, esc_limit, fmt_ts, human_size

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

BRAND_PHOTO_B64 = Path(__file__).resolve().parent.parent / "assets" / "paywall_photo.b64"
_start_photo_file_id: str | None = None


def _load_brand_photo() -> bytes | None:
    try:
        return base64.b64decode(BRAND_PHOTO_B64.read_text(encoding="ascii"))
    except Exception as exc:
        logger.warning("Не удалось загрузить фото для /start: %s", exc)
        return None


START_TEXT = (
    "👋 <b>Добро пожаловать!</b>\n\n"
    "<blockquote><b>Бот-архив для Telegram Business</b>\n"
    "Автоматически сохраняет переписку и присылает копию того, что попытались "
    "скрыть или изменить.</blockquote>\n\n"
    "<b>Что внутри:</b>\n"
    "• <b>Удаления</b> — восстановление текста и медиа\n"
    "• <b>Правки</b> — показ «было / стало»\n"
    "• <b>Одноразовые медиа</b> — сохранение по ответу\n"
    "• <b>Чаты и экспорт</b> — выгрузка переписки в HTML\n\n"
    "<i>Для управления используйте кнопки ниже 👇</i>"
)

def build_help_text(admin_contact: str = "") -> str:
    return (
        "ℹ️ <b>Справка</b>\n\n"
        "📊 <b>Статус</b> — активные подключения и число сохранённых сообщений\n"
        "🔍 <b>Поиск</b> — найти сообщение по тексту (нажмите и введите слово)\n"
        "💬 <b>Чаты</b> — список диалогов: выгрузить и очистить чат, "
        "а также заново открыть уже выгруженные файлы из Telegram\n"
        "📦 <b>Экспорт</b> — выгрузить всю переписку в HTML (одним файлом или отдельным "
        "файлом на каждый чат) и затем <b>стереть</b> отправленное с сервера\n\n"
        "Те же действия есть и командами: /status, /search, /chats, /export_clear.\n\n"
        f"{admin_support_note(admin_contact)}\n\n"
        "⚠️ Бот работает только с аккаунтом, который сам его подключил, и обрабатывает "
        "вашу собственную переписку. Соблюдайте законы вашей страны о записи переписки."
    )


HELP_TEXT = build_help_text()

SEARCH_LIMIT = 20
CHATS_PER_PAGE = 8
ARCHIVES_PER_PAGE = 6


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
    chats_total = await db.count_chats(message.from_user.id)
    await message.answer(
        "⚠️ <b>Подтверждение экспорта и очистки</b>\n\n"
        f"Сохранено чатов: <b>{chats_total}</b>, сообщений: <b>{total}</b>.\n\n"
        "Выберите формат выгрузки:\n"
        "• <b>Одним файлом</b> — вся переписка вместе (не появляется в «💬 Чаты»)\n"
        "• <b>По файлу на чат</b> — отдельный HTML-файл на каждого собеседника "
        "(останется доступным в «💬 Чаты» даже после очистки сервера)\n\n"
        "После успешной отправки файлы останутся в Telegram, а отправленные "
        "сообщения и локальные копии вложений будут удалены с сервера.",
        reply_markup=kb.export_mode_menu(),
    )


async def _edit_or_ignore(
    message: Message, text: str, reply_markup: Any | None = None
) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


def _parse_chat_cb(data: str | None, prefix: str) -> tuple[int, int] | None:
    if not data or not data.startswith(prefix):
        return None
    parts = data[len(prefix) :].split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]), max(0, int(parts[1]))
    except ValueError:
        return None


def _parse_int_cb(data: str | None, prefix: str) -> int | None:
    if not data or not data.startswith(prefix):
        return None
    try:
        return int(data[len(prefix) :])
    except ValueError:
        return None


def _parse_arch_page_cb(data: str | None, prefix: str) -> tuple[int, int, int] | None:
    if not data or not data.startswith(prefix):
        return None
    parts = data[len(prefix) :].split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]), max(0, int(parts[1])), max(0, int(parts[2]))
    except ValueError:
        return None


async def _render_chats_page(
    owner_id: int, db: Database, page: int
) -> tuple[str, Any | None]:
    items, total = await db.list_catalog_chats(
        owner_id, limit=CHATS_PER_PAGE, offset=page * CHATS_PER_PAGE
    )
    if total == 0:
        return "💬 Пока нет сохранённых диалогов и выгрузок.", None
    total_pages = max(1, (total + CHATS_PER_PAGE - 1) // CHATS_PER_PAGE)
    if page >= total_pages:
        page = total_pages - 1
        items, total = await db.list_catalog_chats(
            owner_id, limit=CHATS_PER_PAGE, offset=page * CHATS_PER_PAGE
        )
    text = (
        f"💬 <b>Чаты и архив</b> ({total})\n"
        "• 💬 — есть невыгруженные сообщения на сервере\n"
        "• 📦 — выгруженные HTML-файлы в Telegram (сервер очищен)\n\n"
        "Выберите диалог, чтобы выгрузить новые сообщения или открыть архив."
    )
    markup = kb.chats_list_menu(
        [(c.chat_id, c.chat_title, c.msg_count, c.archive_count) for c in items],
        page,
        total_pages,
    )
    return text, markup


async def _render_chat_card(
    owner_id: int, db: Database, chat_id: int, page: int, *, arch_page: int = 0
) -> tuple[str, Any] | None:
    summary = await db.get_catalog_chat(owner_id, chat_id)
    if summary is None:
        return None
    lines = [
        f"💬 <b>{esc_limit(summary.chat_title, 150)}</b>",
        f"🆔 ID: <code>{summary.chat_id}</code>",
        "",
    ]
    if summary.msg_count > 0:
        lines.append(
            f"✉️ На сервере: <b>{summary.msg_count}</b> сообщ. "
            f"(с медиа: <b>{summary.media_count}</b>)"
        )
        lines.append(
            f"🕒 Период: {fmt_ts(summary.first_date)} — {fmt_ts(summary.last_date)} UTC"
        )
    else:
        lines.append("✅ На сервере сообщений нет — переписка очищена.")

    export_buttons: list[tuple[int, str]] = []
    arch_total_pages = 1
    if summary.archive_count > 0:
        lines.append("")
        lines.append(
            f"📦 Выгрузок в Telegram: <b>{summary.archive_count}</b> "
            f"(последняя: {fmt_ts(summary.last_exported_at)} UTC)"
        )
        lines.append(
            "<i>Нажмите на выгрузку ниже, чтобы заново получить HTML-файл из Telegram.</i>"
        )
        exports, total_exp = await db.list_chat_exports(
            owner_id, chat_id, limit=ARCHIVES_PER_PAGE, offset=arch_page * ARCHIVES_PER_PAGE
        )
        arch_total_pages = max(1, (total_exp + ARCHIVES_PER_PAGE - 1) // ARCHIVES_PER_PAGE)
        if arch_page >= arch_total_pages:
            arch_page = arch_total_pages - 1
            exports, _ = await db.list_chat_exports(
                owner_id,
                chat_id,
                limit=ARCHIVES_PER_PAGE,
                offset=arch_page * ARCHIVES_PER_PAGE,
            )
        for e in exports:
            part_note = f" ({e.part_index}/{e.part_total})" if e.part_total > 1 else ""
            export_buttons.append(
                (e.id, f"📄 {fmt_ts(e.exported_at)}{part_note} · {e.msg_count} сообщ.")
            )

    markup = kb.chat_card_menu(
        chat_id,
        page,
        has_live=(summary.msg_count > 0),
        exports=export_buttons,
        arch_page=arch_page,
        arch_total_pages=arch_total_pages,
    )
    return "\n".join(lines), markup


async def _show_chats(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    text, markup = await _render_chats_page(message.from_user.id, db, page=0)
    await message.answer(text, reply_markup=markup or kb.main_menu())


def _safe_chat_prefix(label: str) -> str:
    safe_name = re.sub(r"[^\w.-]+", "_", label)[:40].strip("_") or "chat"
    return f"perepiska_{safe_name}"


def _format_chat_list(names: list[str], limit: int = 10) -> str:
    shown = ", ".join(esc_limit(name, 50) for name in names[:limit])
    if len(names) > limit:
        shown += f" и ещё {len(names) - limit}"
    return shown


async def _send_document_with_retry(
    reply_target: Message, part_path: str, filename: str, caption: str
) -> Message:
    for attempt in range(3):
        try:
            document = FSInputFile(part_path, filename=filename)
            return await reply_target.answer_document(document, caption=caption)
        except TelegramRetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(exc.retry_after + 1)
    raise RuntimeError("unreachable")


async def _save_sent_export_records(
    db: Database,
    owner_id: int,
    chat_id: int,
    chat_title: str,
    sent_records: list[tuple[str, str, int, int, int, int, int | None]],
    exported_at: int,
) -> None:
    for file_id, filename, msg_count, media_count, part_index, part_total, tg_msg_id in sent_records:
        try:
            await db.record_chat_export(
                owner_id=owner_id,
                chat_id=chat_id,
                chat_title=chat_title,
                file_id=file_id,
                filename=filename,
                msg_count=msg_count,
                media_count=media_count,
                part_index=part_index,
                part_total=part_total,
                tg_msg_id=tg_msg_id,
                exported_at=exported_at,
            )
        except Exception as exc:
            logger.warning(
                "Не удалось записать выгрузку чата %s в каталог: %s", chat_id, exc
            )


async def _do_export_by_chat(
    reply_target: Message,
    db: Database,
    bot: Bot,
    config: Config,
    owner_id: int,
) -> None:
    if owner_id in _active_exports:
        await reply_target.answer(
            "⏳ Экспорт уже готовится — дождитесь завершения.",
            reply_markup=kb.main_menu(),
        )
        return

    _active_exports.add(owner_id)
    try:
        chats, total_chats = await db.list_chats(owner_id, limit=None)
        if not chats:
            await reply_target.answer(
                "Пока нечего экспортировать — сохранённых сообщений нет.",
                reply_markup=kb.main_menu(),
            )
            return

        await reply_target.answer(
            f"⏳ Готовлю экспорт по чатам ({total_chats}) и скачиваю медиа — это может занять время…"
        )
        now = datetime.now(tz=timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M")
        exported_at = int(now.timestamp())
        budget = config.export_media_mb * 1024 * 1024
        size_before = db.db_size_bytes()

        ok_chats = 0
        ok_msgs = 0
        failed_chats: list[str] = []
        truncated_chats: list[str] = []

        for idx_chat, chat in enumerate(chats):
            if idx_chat > 0:
                await asyncio.sleep(0.35)

            messages = await db.chat_messages(owner_id, chat.chat_id)
            if not messages:
                continue
            exported_keys = [(m.connection_id, m.chat_id, m.message_id) for m in messages]
            label = chat.chat_title or messages[-1].chat_title or str(chat.chat_id)

            parts = []
            try:
                parts, stats = await build_export_parts(
                    bot,
                    messages,
                    budget,
                    max_parts=config.export_max_parts,
                    max_file_bytes=config.export_part_file_bytes(),
                )
            except Exception as exc:
                logger.exception(
                    "Ошибка формирования экспорта чата %s для %s: %s",
                    chat.chat_id,
                    owner_id,
                    exc,
                )
                failed_chats.append(label)
                continue

            file_prefix = _safe_chat_prefix(label)
            base_caption = (
                f"📦 Чат «{esc_limit(label, 120)}»: {len(messages)} сообщений, "
                f"встроено медиа: {stats.embedded}.\n"
                "Откройте файл в браузере — фото/видео/голосовые играются прямо в нём."
            )
            total_parts = len(parts)
            sent_ok = True
            sent_records: list[tuple[str, str, int, int, int, int, int | None]] = []
            try:
                for idx, part in enumerate(parts, start=1):
                    fname = part_filename(file_prefix, stamp, idx, total_parts)
                    sent_msg = await _send_document_with_retry(
                        reply_target,
                        part.path,
                        fname,
                        part_caption(base_caption, part, idx, total_parts, stats),
                    )
                    if sent_msg.document is not None:
                        sent_records.append(
                            (
                                sent_msg.document.file_id,
                                fname,
                                part.msg_count,
                                part.embedded,
                                idx,
                                total_parts,
                                sent_msg.message_id,
                            )
                        )
            except Exception as exc:
                logger.warning(
                    "Не удалось отправить экспорт чата %s для %s: %s",
                    chat.chat_id,
                    owner_id,
                    exc,
                )
                failed_chats.append(label)
                sent_ok = False
            finally:
                cleanup_export_parts(parts)

            if not sent_ok:
                continue
            if stats.truncated_msgs:
                truncated_chats.append(label)
                continue

            await _save_sent_export_records(
                db, owner_id, chat.chat_id, label, sent_records, exported_at
            )
            deleted, _, _ = await db.purge_owner_messages(
                owner_id,
                keys=exported_keys,
                drop_empty_connections=False,
                vacuum=False,
            )
            ok_chats += 1
            ok_msgs += deleted

        deleted_conns = 0
        freed = 0
        if ok_chats > 0:
            deleted_conns, _ = await db.cleanup_empty_owner_after_export(owner_id)
            freed = max(0, size_before - db.db_size_bytes())

        if ok_chats > 0:
            conn_note = " и запись о подключении" if deleted_conns else ""
            lines = [
                "🧹 <b>Экспорт по чатам завершён.</b>",
                f"Выгружено и очищено чатов: <b>{ok_chats}</b> "
                f"(сообщений: <b>{ok_msgs}</b>{conn_note}), освобождено ~{human_size(freed)}.",
                "",
                "Файлы сохранены в Telegram и доступны в разделе «💬 Чаты» "
                "(и во вкладке «Файлы» этого чата). Сообщения и локальные копии "
                "вложений удалены с сервера.",
            ]
        else:
            lines = [
                "⚠️ <b>Ни один чат не был очищен.</b>",
                "Не удалось полностью выгрузить переписки — данные сохранены на сервере.",
            ]

        if truncated_chats:
            lines.append("")
            lines.append(
                f"⚠️ Неполный экспорт (НЕ удалены, {len(truncated_chats)}): "
                f"{_format_chat_list(truncated_chats)}"
            )
        if failed_chats:
            lines.append("")
            lines.append(
                f"❌ Ошибка отправки/сборки (НЕ удалены, {len(failed_chats)}): "
                f"{_format_chat_list(failed_chats)}"
            )

        if deleted_conns:
            lines.append("")
            lines.append(
                "Бот сам восстановит подключение при следующем событии, переписка продолжит сохраняться."
            )
        elif ok_chats > 0:
            lines.append("")
            lines.append("Подключение и оставшиеся/новые сообщения сохранены.")

        await reply_target.answer("\n".join(lines), reply_markup=kb.main_menu())
    finally:
        _active_exports.discard(owner_id)


async def _do_export(
    reply_target: Message,
    db: Database,
    bot: Bot,
    config: Config,
    owner_id: int,
    purge: bool = False,
    *,
    chat_id: int | None = None,
    chat_title: str | None = None,
) -> None:
    if owner_id in _active_exports:
        await reply_target.answer(
            "⏳ Экспорт уже готовится — дождитесь завершения.",
            reply_markup=kb.main_menu(),
        )
        return

    _active_exports.add(owner_id)
    try:
        if chat_id is None:
            messages = await db.all_messages(owner_id)
            empty_msg = "Пока нечего экспортировать — сохранённых сообщений нет."
        else:
            messages = await db.chat_messages(owner_id, chat_id)
            empty_msg = "В этом чате больше нет сохранённых сообщений."
        if not messages:
            await reply_target.answer(empty_msg, reply_markup=kb.main_menu())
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

        now = datetime.now(tz=timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M")
        exported_at = int(now.timestamp())
        label = ""
        if chat_id is None:
            file_prefix = "perepiska"
            base_caption = (
                f"📦 Экспорт: {len(messages)} сообщений, встроено медиа: {stats.embedded}.\n"
                "Откройте файл в браузере — фото/видео/голосовые играются прямо в нём."
            )
        else:
            label = chat_title or messages[-1].chat_title or str(chat_id)
            file_prefix = _safe_chat_prefix(label)
            base_caption = (
                f"📦 Чат «{esc_limit(label, 120)}»: {len(messages)} сообщений, "
                f"встроено медиа: {stats.embedded}.\n"
                "Откройте файл в браузере — фото/видео/голосовые играются прямо в нём."
            )

        # Отправляем все части. Очистку делаем ТОЛЬКО после успешной доставки —
        # иначе данные пропали бы, не дойдя до владельца.
        total_parts = len(parts)
        sent_records: list[tuple[str, str, int, int, int, int, int | None]] = []
        try:
            for idx, part in enumerate(parts, start=1):
                fname = part_filename(file_prefix, stamp, idx, total_parts)
                sent_msg = await _send_document_with_retry(
                    reply_target,
                    part.path,
                    fname,
                    part_caption(base_caption, part, idx, total_parts, stats),
                )
                if chat_id is not None and sent_msg.document is not None:
                    sent_records.append(
                        (
                            sent_msg.document.file_id,
                            fname,
                            part.msg_count,
                            part.embedded,
                            idx,
                            total_parts,
                            sent_msg.message_id,
                        )
                    )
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

            if chat_id is not None:
                await _save_sent_export_records(
                    db, owner_id, chat_id, label, sent_records, exported_at
                )
            drop_conns = chat_id is None
            msg_count, conn_count, freed = await db.purge_owner_messages(
                owner_id, keys=exported_keys, drop_empty_connections=drop_conns
            )
            if chat_id is None:
                conn_note = " и запись о подключении" if conn_count else ""
                await reply_target.answer(
                    f"🧹 <b>Ваши данные очищены.</b>\n"
                    f"Удалено: {msg_count} сообщений{conn_note}, освобождено ~{human_size(freed)}.\n\n"
                    "Локальные копии вложений из этого экспорта также удалены с сервера.\n"
                    "Бот сам восстановит подключение при следующем событии, переписка "
                    "продолжит сохраняться.",
                    reply_markup=kb.main_menu(),
                )
            else:
                await reply_target.answer(
                    f"🧹 <b>Чат очищен.</b>\n"
                    f"Удалено: {msg_count} сообщений, освобождено ~{human_size(freed)}.\n\n"
                    "Файл сохранён в Telegram и доступен в «💬 Чаты». "
                    "Локальные копии вложений из этого чата удалены с сервера; "
                    "остальные чаты и подключение сохранены.",
                    reply_markup=kb.main_menu(),
                )
    finally:
        _active_exports.discard(owner_id)


# --- Слэш-команды ----------------------------------------------------------
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    global _start_photo_file_id
    await state.clear()
    markup = kb.main_menu()
    if _start_photo_file_id:
        try:
            await message.answer_photo(_start_photo_file_id, caption=START_TEXT, reply_markup=markup)
            return
        except Exception as exc:
            logger.debug("Кэшированный file_id фото /start не сработал: %s", exc)
            _start_photo_file_id = None
    photo = _load_brand_photo()
    if photo:
        try:
            sent = await message.answer_photo(
                BufferedInputFile(photo, filename="welcome.jpg"),
                caption=START_TEXT,
                reply_markup=markup,
            )
            if sent.photo:
                _start_photo_file_id = sent.photo[-1].file_id
            return
        except Exception as exc:
            logger.warning("Не удалось отправить фото для /start, шлю текстом: %s", exc)
    await message.answer(START_TEXT, reply_markup=markup)


@router.message(Command("help"))
async def cmd_help(message: Message, config: Config, state: FSMContext) -> None:
    await state.clear()
    await message.answer(build_help_text(config.admin_contact), reply_markup=kb.main_menu())


@router.message(Command("paysupport"))
async def cmd_paysupport(message: Message, config: Config, state: FSMContext) -> None:
    await state.clear()
    await message.answer(esc(config.paysupport_text))


@router.message(Command("status"))
async def cmd_status(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await _show_status(message, db)


@router.message(Command("chats"))
async def cmd_chats(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await _show_chats(message, db)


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


@router.message(F.text == kb.BTN_CHATS)
async def btn_chats(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await _show_chats(message, db)


@router.callback_query(F.data == kb.CB_CHATS_NOOP)
async def cb_chats_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith(kb.CB_CHATS_PAGE_PREFIX))
async def cb_chats_page(callback: CallbackQuery, db: Database) -> None:
    page = _parse_int_cb(callback.data, kb.CB_CHATS_PAGE_PREFIX)
    if not isinstance(callback.message, Message) or page is None:
        await callback.answer()
        return
    if callback.from_user.id != callback.message.chat.id:
        await callback.answer("⛔️ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    text, markup = await _render_chats_page(callback.from_user.id, db, page=max(0, page))
    await _edit_or_ignore(callback.message, text, reply_markup=markup)


@router.callback_query(F.data.startswith(kb.CB_CHATS_VIEW_PREFIX))
async def cb_chats_view(callback: CallbackQuery, db: Database) -> None:
    parsed = _parse_chat_cb(callback.data, kb.CB_CHATS_VIEW_PREFIX)
    if not isinstance(callback.message, Message) or parsed is None:
        await callback.answer()
        return
    if callback.from_user.id != callback.message.chat.id:
        await callback.answer("⛔️ Доступ запрещён.", show_alert=True)
        return
    chat_id, page = parsed
    rendered = await _render_chat_card(callback.from_user.id, db, chat_id, page, arch_page=0)
    if rendered is None:
        await callback.answer("В этом чате больше нет сообщений и выгрузок.", show_alert=True)
        text, markup = await _render_chats_page(callback.from_user.id, db, page=page)
        await _edit_or_ignore(callback.message, text, reply_markup=markup)
        return
    await callback.answer()
    text, markup = rendered
    await _edit_or_ignore(callback.message, text, reply_markup=markup)


@router.callback_query(F.data.startswith(kb.CB_CHATS_ARCH_PAGE_PREFIX))
async def cb_chats_arch_page(callback: CallbackQuery, db: Database) -> None:
    parsed = _parse_arch_page_cb(callback.data, kb.CB_CHATS_ARCH_PAGE_PREFIX)
    if not isinstance(callback.message, Message) or parsed is None:
        await callback.answer()
        return
    if callback.from_user.id != callback.message.chat.id:
        await callback.answer("⛔️ Доступ запрещён.", show_alert=True)
        return
    chat_id, arch_page, page = parsed
    rendered = await _render_chat_card(
        callback.from_user.id, db, chat_id, page, arch_page=arch_page
    )
    if rendered is None:
        await callback.answer("В этом чате больше нет сообщений и выгрузок.", show_alert=True)
        text, markup = await _render_chats_page(callback.from_user.id, db, page=page)
        await _edit_or_ignore(callback.message, text, reply_markup=markup)
        return
    await callback.answer()
    text, markup = rendered
    await _edit_or_ignore(callback.message, text, reply_markup=markup)


@router.callback_query(F.data.startswith(kb.CB_CHATS_FILE_PREFIX))
async def cb_chats_file(callback: CallbackQuery, db: Database) -> None:
    export_id = _parse_int_cb(callback.data, kb.CB_CHATS_FILE_PREFIX)
    if not isinstance(callback.message, Message) or export_id is None:
        await callback.answer()
        return
    if callback.from_user.id != callback.message.chat.id:
        await callback.answer("⛔️ Доступ запрещён.", show_alert=True)
        return
    exp = await db.get_chat_export(callback.from_user.id, export_id)
    if exp is None:
        await callback.answer("Выгрузка не найдена.", show_alert=True)
        return
    part_note = f" (часть {exp.part_index}/{exp.part_total})" if exp.part_total > 1 else ""
    caption = (
        f"📦 Чат «{esc_limit(exp.chat_title, 120)}»{part_note}\n"
        f"Выгрузка от {fmt_ts(exp.exported_at)} UTC · сообщений: {exp.msg_count}, "
        f"медиа: {exp.media_count}."
    )
    try:
        await callback.message.answer_document(exp.file_id, caption=caption)
    except Exception as exc:
        logger.warning("Не удалось отправить архивный файл %s: %s", export_id, exc)
        await callback.answer(
            "Не удалось получить файл из Telegram (возможно, он был удалён).",
            show_alert=True,
        )
        return
    await callback.answer("Файл отправлен.")


@router.callback_query(F.data.startswith(kb.CB_CHATS_ASK_CLEAR_PREFIX))
async def cb_chats_ask_clear(callback: CallbackQuery, db: Database) -> None:
    parsed = _parse_chat_cb(callback.data, kb.CB_CHATS_ASK_CLEAR_PREFIX)
    if not isinstance(callback.message, Message) or parsed is None:
        await callback.answer()
        return
    if callback.from_user.id != callback.message.chat.id:
        await callback.answer("⛔️ Доступ запрещён.", show_alert=True)
        return
    chat_id, page = parsed
    summary = await db.get_chat_summary(callback.from_user.id, chat_id)
    if summary is None:
        await callback.answer("В этом чате больше нет сообщений.", show_alert=True)
        text, markup = await _render_chats_page(callback.from_user.id, db, page=page)
        await _edit_or_ignore(callback.message, text, reply_markup=markup)
        return
    await callback.answer()
    await _edit_or_ignore(
        callback.message,
        "⚠️ <b>Подтверждение выгрузки и очистки чата</b>\n\n"
        f"Чат: <b>{esc_limit(summary.chat_title, 150)}</b>\n"
        f"После отправки файла все сохранённые сообщения этого чата (<b>{summary.msg_count}</b>) "
        "и локальные копии его вложений будут удалены с сервера. Остальные чаты и подключение сохранятся.\n\n"
        "Продолжить?",
        reply_markup=kb.confirm_chat_clear_menu(chat_id, page),
    )


@router.callback_query(F.data.startswith(kb.CB_CHATS_CONFIRM_CLEAR_PREFIX))
async def cb_chats_confirm_clear(
    callback: CallbackQuery, db: Database, bot: Bot, config: Config
) -> None:
    chat_id = _parse_int_cb(callback.data, kb.CB_CHATS_CONFIRM_CLEAR_PREFIX)
    if not isinstance(callback.message, Message) or chat_id is None:
        await callback.answer()
        return
    if callback.from_user.id != callback.message.chat.id:
        await callback.answer("⛔️ Доступ запрещён.", show_alert=True)
        return
    summary = await db.get_chat_summary(callback.from_user.id, chat_id)
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _do_export(
        callback.message,
        db,
        bot,
        config,
        owner_id=callback.from_user.id,
        purge=True,
        chat_id=chat_id,
        chat_title=summary.chat_title if summary else None,
    )


@router.message(F.text.in_({kb.BTN_EXPORT, kb.BTN_LEGACY_EXPORT_CLEAR}))
async def btn_export(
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


@router.callback_query(F.data == kb.CB_CONFIRM_EXPORT_BY_CHAT)
async def cb_confirm_export_by_chat(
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
    await _do_export_by_chat(
        callback.message, db, bot, config, owner_id=callback.from_user.id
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
async def btn_help(message: Message, config: Config, state: FSMContext) -> None:
    await state.clear()
    await message.answer(build_help_text(config.admin_contact), reply_markup=kb.main_menu())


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
