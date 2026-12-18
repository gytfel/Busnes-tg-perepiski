"""Архивация и команды бота в групповых чатах (если у участника есть подписка)."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Chat, ChatMemberUpdated, FSInputFile, Message

from app import keyboards as kb
from app.auth import (
    ACTIVE_MEMBER_STATUSES,
    active_group_subscribers,
    can_use_group_command,
    check_group_access,
    invalidate_group_cache,
)
from app.config import Config
from app.database import Database, StoredMessage
from app.export import (
    build_export_parts,
    cleanup_export_parts,
    part_caption,
    part_filename,
)
from app.media_store import save_media_copy
from app.platesh_client import PlateshClient
from app.utils import (
    admin_support_note,
    esc,
    esc_limit,
    extract_media,
    extract_message_text,
    fmt_ts,
    forward_origin_label,
    human_size,
    is_location_message,
    user_title,
)

logger = logging.getLogger(__name__)
router = Router(name="groups")

_IS_GROUP = F.chat.type.in_({"group", "supergroup"})
router.message.filter(_IS_GROUP)
router.edited_message.filter(_IS_GROUP)
router.my_chat_member.filter(_IS_GROUP)
router.chat_member.filter(_IS_GROUP)
router.callback_query.filter(F.message.chat.type.in_({"group", "supergroup"}))

_EDIT_HISTORY_MARKER = "\n\n✏️ Ранее было:\n"
_EDIT_NOTIFY_WINDOW = 5.0
_last_group_edit: dict[tuple[int, int], float] = {}
_active_group_exports: set[int] = set()

SEARCH_LIMIT = 15

def build_group_help_text(admin_contact: str = "") -> str:
    return (
        "ℹ️ <b>Работа в группе</b>\n\n"
        "Бот сохраняет сообщения и историю правок этой группы, пока хотя бы у одного "
        "участника или администратора активна подписка.\n\n"
        "<b>Команды (для админов группы и подписчиков):</b>\n"
        "• /status — статус и количество сохранённых сообщений группы\n"
        "• /search <i>слово</i> — поиск по переписке группы\n"
        "• /export — выгрузить переписку группы в HTML\n"
        "• /export_clear — выгрузить и очистить архив этой группы\n\n"
        f"{admin_support_note(admin_contact)}\n\n"
        "⚠️ В обычных группах Telegram не сообщает ботам об удалении сообщений "
        "(только новые сообщения и правки), но всё уже присланное сохраняется в архиве."
    )


GROUP_HELP_TEXT = build_group_help_text()


def _is_archive_chat(chat_id: int, config: Config) -> bool:
    return bool(config.archive_chat_id and chat_id == config.archive_chat_id)


def _group_edit_too_frequent(chat_id: int, message_id: int) -> bool:
    now = time.monotonic()
    key = (chat_id, message_id)
    last = _last_group_edit.get(key)
    _last_group_edit[key] = now
    if len(_last_group_edit) > 10000:
        cutoff = now - _EDIT_NOTIFY_WINDOW
        for k, t in list(_last_group_edit.items()):
            if t < cutoff:
                del _last_group_edit[k]
    return last is not None and (now - last) < _EDIT_NOTIFY_WINDOW


def _split_edit_history(stored_text: str | None) -> tuple[str | None, list[str]]:
    if not stored_text:
        return None, []
    if _EDIT_HISTORY_MARKER not in stored_text:
        return stored_text, []
    current, hist_block = stored_text.split(_EDIT_HISTORY_MARKER, 1)
    entries = [line[2:].strip() for line in hist_block.splitlines() if line.startswith("• ")]
    return current, entries


def _merge_edit_history(old_stored_text: str | None, new_text: str | None) -> tuple[str | None, str | None, bool]:
    """Возвращает (итоговый_текст_в_БД, старый_актуальный_текст, изменился_ли_текст)."""
    old_current, old_entries = _split_edit_history(old_stored_text)
    if old_current is None:
        return new_text, None, bool(new_text)
    if old_current == new_text:
        return old_stored_text, old_current, False

    entries = [*old_entries]
    if old_current and (not entries or entries[-1] != old_current):
        entries.append(old_current[:400])
    entries = entries[-5:]

    base = new_text if new_text is not None else "(без текста)"
    hist_lines = "\n".join(f"• {e}" for e in entries)
    merged = f"{base}{_EDIT_HISTORY_MARKER}{hist_lines}"
    return merged[:3800], old_current, True


def _sender_meta(message: Message) -> tuple[int | None, str]:
    from_user = message.from_user
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and (from_user is None or from_user.is_bot):
        name = sender_chat.title or sender_chat.full_name or str(sender_chat.id)
        return sender_chat.id, name
    return (from_user.id if from_user else None), user_title(from_user)


async def _leave_unauthorized_group(bot: Bot, chat_id: int, *, reason: str) -> None:
    if reason == "add":
        text = (
            "🔒 <b>Доступ в группы ограничен.</b>\n"
            "Добавить бота можно только в группу, где хотя бы у одного участника "
            "или администратора есть активная подписка.\n\n"
            "Если подписка у кого-то из участников уже оформлена, но он ни разу не "
            "писал боту в личные сообщения — пусть нажмёт /start в личке с ботом и "
            "добавит бота в группу снова."
        )
    else:
        text = (
            "🔒 <b>Подписка в группе больше не активна.</b>\n"
            "У известных участников и администраторов не найдено действующей подписки — "
            "сохранение переписки остановлено, бот покидает чат."
        )
    try:
        await bot.send_message(chat_id, text)
    except TelegramAPIError:
        pass
    try:
        await bot.leave_chat(chat_id)
    except TelegramAPIError as exc:
        logger.debug("Не удалось выйти из группы %s: %s", chat_id, exc)
    invalidate_group_cache(chat_id)


async def _ensure_group_ready(
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None,
    chat: Chat,
    *,
    actor_id: int | None = None,
    force_refresh: bool = False,
) -> bool:
    if _is_archive_chat(chat.id, config):
        return False

    allowed, sponsor_id, outage = await check_group_access(
        bot,
        db,
        config,
        platesh,
        chat.id,
        actor_id=actor_id,
        force_refresh=force_refresh,
    )
    if allowed:
        row = await db.get_group(chat.id)
        title = chat.title or chat.full_name
        if row is None or not row.is_active or row.sponsor_id != sponsor_id or row.title != title:
            await db.upsert_group(
                chat.id,
                title,
                sponsor_id=sponsor_id,
                is_active=True,
                added_by=actor_id,
            )
        return True

    if outage:
        return False

    await db.set_group_active(chat.id, False)
    await _leave_unauthorized_group(bot, chat.id, reason="expired")
    return False


async def _store_group_message(
    message: Message,
    db: Database,
    bot: Bot,
    *,
    override_text: str | None = None,
) -> StoredMessage:
    chat = message.chat
    from_id, from_name = _sender_meta(message)
    media_type, file_id = extract_media(message)
    conn_id = f"group:{chat.id}"
    text = override_text if override_text is not None else extract_message_text(message)
    stored = StoredMessage(
        connection_id=conn_id,
        chat_id=chat.id,
        message_id=message.message_id,
        from_id=from_id,
        from_name=from_name,
        chat_title=chat.title or chat.full_name or str(chat.id),
        outgoing=False,
        text=text,
        media_type=media_type,
        file_id=file_id,
        date=int(message.date.timestamp()) if message.date else 0,
        forward_from=forward_origin_label(message),
        media_path=None,
    )
    await db.save_group_message(stored)

    if media_type and file_id:
        media_path = await save_media_copy(
            bot, chat.id, message.message_id, media_type, file_id, connection_id=conn_id
        )
        if media_path:
            await db.update_group_media_path(chat.id, message.message_id, media_path)
            stored.media_path = media_path
    return stored


async def _record_actor(db: Database, chat_id: int, message_or_event) -> int | None:
    user = getattr(message_or_event, "from_user", None)
    if user and not user.is_bot:
        await db.record_group_member(chat_id, user.id)
        return user.id
    return None


async def _do_group_export(
    reply_target: Message,
    db: Database,
    bot: Bot,
    config: Config,
    chat_id: int,
    *,
    purge: bool = False,
) -> None:
    if chat_id in _active_group_exports:
        await reply_target.answer("⏳ Экспорт этой группы уже готовится — дождитесь завершения.")
        return

    _active_group_exports.add(chat_id)
    try:
        messages = await db.all_group_messages(chat_id)
        if not messages:
            await reply_target.answer("Пока нечего экспортировать — сохранённых сообщений группы нет.")
            return

        exported_keys = [(m.connection_id, m.chat_id, m.message_id) for m in messages]
        await reply_target.answer("⏳ Готовлю экспорт переписки группы — это может занять время…")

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
            logger.exception("Ошибка формирования экспорта группы %s", chat_id)
            await reply_target.answer(
                "❌ Не удалось сформировать экспорт группы. Данные НЕ удалены.\n"
                f"<code>{esc(str(exc)[:200])}</code>"
            )
            return

        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M")
        base_caption = (
            f"📦 Экспорт группы: {len(messages)} сообщений, встроено медиа: {stats.embedded}."
        )
        total_parts = len(parts)
        try:
            for idx, part in enumerate(parts, start=1):
                document = FSInputFile(
                    part.path,
                    filename=part_filename("group_perepiska", stamp, idx, total_parts),
                )
                caption = part_caption(base_caption, part, idx, total_parts, stats)
                await reply_target.answer_document(document, caption=caption)
        except Exception as exc:
            await reply_target.answer(
                "❌ Не удалось отправить экспорт группы. Данные НЕ удалены.\n"
                f"<code>{esc(str(exc)[:200])}</code>"
            )
            return
        finally:
            cleanup_export_parts(parts)

        if purge:
            if stats.truncated_msgs:
                await reply_target.answer(
                    "⚠️ <b>Экспорт получился неполным</b> (достигнут лимит размера/частей).\n"
                    "Данные группы НЕ удалены, чтобы ничего не потерять."
                )
                return
            deleted_msgs, freed = await db.purge_group_messages(chat_id, keys=exported_keys)
            await reply_target.answer(
                f"🧹 <b>Архив группы очищен.</b>\n"
                f"Удалено сообщений: {deleted_msgs}, освобождено ~{human_size(freed)}.\n"
                "Сохранение новых сообщений в группе продолжается."
            )
    finally:
        _active_group_exports.discard(chat_id)


# --- События состава группы ------------------------------------------------
@router.my_chat_member()
async def on_my_chat_member(
    event: ChatMemberUpdated,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    chat = event.chat
    if _is_archive_chat(chat.id, config):
        return

    new_status = getattr(event.new_chat_member, "status", None)
    if new_status in {"left", "kicked"}:
        await db.set_group_active(chat.id, False)
        invalidate_group_cache(chat.id)
        return

    if new_status not in ACTIVE_MEMBER_STATUSES:
        return

    before = await db.get_group(chat.id)
    was_active = bool(before and before.is_active)
    actor_id = await _record_actor(db, chat.id, event)

    allowed, sponsor_id, outage = await check_group_access(
        bot, db, config, platesh, chat.id, actor_id=actor_id, force_refresh=True
    )
    if allowed:
        await db.upsert_group(
            chat.id,
            chat.title or chat.full_name,
            sponsor_id=sponsor_id,
            is_active=True,
            added_by=actor_id,
        )
        if not was_active:
            admin_tip = (
                ""
                if new_status == "administrator"
                else "\n\n💡 Чтобы я видел обычные сообщения (а не только команды), "
                "назначьте меня администратором или отключите Group Privacy в @BotFather."
            )
            try:
                await bot.send_message(
                    chat.id,
                    "✅ <b>Бот активирован в группе.</b> Подписка подтверждена — "
                    "сохраняю переписку и историю правок.\n"
                    "Команды: /status, /search, /export, /export_clear, /help."
                    + admin_tip,
                )
            except TelegramAPIError:
                pass
        return

    if outage:
        try:
            await bot.send_message(
                chat.id,
                "⚠️ Сервис проверки подписки временно недоступен. Попробуйте через минуту.",
            )
        except TelegramAPIError:
            pass
        return

    await db.upsert_group(
        chat.id,
        chat.title or chat.full_name,
        sponsor_id=None,
        is_active=False,
        added_by=actor_id,
    )
    await _leave_unauthorized_group(bot, chat.id, reason="add")


@router.chat_member()
async def on_chat_member(
    event: ChatMemberUpdated,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    chat = event.chat
    if _is_archive_chat(chat.id, config):
        return
    user = getattr(event.new_chat_member, "user", None)
    if user is None or user.is_bot:
        return

    new_status = getattr(event.new_chat_member, "status", None)
    if new_status in ACTIVE_MEMBER_STATUSES:
        await db.record_group_member(chat.id, user.id)
        row = await db.get_group(chat.id)
        if row and not row.is_active:
            invalidate_group_cache(chat.id)
        return

    await db.remove_group_member(chat.id, user.id)
    row = await db.get_group(chat.id)
    if row and row.sponsor_id == user.id:
        invalidate_group_cache(chat.id)
        allowed, new_sponsor, outage = await check_group_access(
            bot, db, config, platesh, chat.id, force_refresh=True
        )
        if allowed:
            await db.upsert_group(
                chat.id, chat.title or chat.full_name, sponsor_id=new_sponsor, is_active=True
            )
        elif not outage:
            await db.set_group_active(chat.id, False)
            await _leave_unauthorized_group(bot, chat.id, reason="left")


# --- Команды и кнопки подтверждения в группе -------------------------------
async def _require_command_access(
    message: Message,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None,
) -> bool:
    actor_id = await _record_actor(db, message.chat.id, message)
    if not await _ensure_group_ready(
        bot, db, config, platesh, message.chat, actor_id=actor_id, force_refresh=True
    ):
        return False
    if actor_id is None or not await can_use_group_command(
        bot, db, config, platesh, message.chat.id, actor_id
    ):
        await message.answer(
            "⛔️ Команды группы доступны администраторам группы и участникам с активной подпиской."
        )
        return False
    return True


@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_group_help(
    message: Message,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    actor_id = await _record_actor(db, message.chat.id, message)
    if not await _ensure_group_ready(
        bot, db, config, platesh, message.chat, actor_id=actor_id, force_refresh=True
    ):
        return
    await message.answer(build_group_help_text(config.admin_contact))


@router.message(Command("status"))
async def cmd_group_status(
    message: Message,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    if not await _require_command_access(message, bot, db, config, platesh):
        return
    total = await db.count_group_messages(message.chat.id)
    await message.answer(
        f"📊 <b>Статус группы</b>\n\n"
        f"💬 Чат: {esc(message.chat.title or str(message.chat.id))}\n"
        f"🟢 Подписка подтверждена — архив активен\n"
        f"💾 Сохранено сообщений группы: <b>{total}</b>"
    )


@router.message(Command("search"))
async def cmd_group_search(
    message: Message,
    command: CommandObject,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    if not await _require_command_access(message, bot, db, config, platesh):
        return
    query = (command.args or "").strip()
    if not query:
        await message.answer("🔍 Использование в группе: <code>/search слово</code>")
        return

    results = await db.search_group_messages(message.chat.id, query, limit=SEARCH_LIMIT)
    if not results:
        await message.answer(f"🔍 По запросу «{esc(query)}» в этой группе ничего не найдено.")
        return

    header = f"🔍 Найдено в группе (до {SEARCH_LIMIT}) по «{esc_limit(query, 120)}»:\n"
    lines = [header]
    total_len = len(header)
    for m in results:
        who = m.from_name or "участник"
        block = (
            f"👤 <b>{esc_limit(who, 80)}</b> · {fmt_ts(m.date)}\n"
            + (esc_limit(m.text, 280) or "<i>(без текста)</i>")
            + "\n"
        )
        if total_len + len(block) + 1 > 4000:
            break
        lines.append(block)
        total_len += len(block) + 1
    await message.answer("\n".join(lines))


@router.message(Command("export"))
async def cmd_group_export(
    message: Message,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    if not await _require_command_access(message, bot, db, config, platesh):
        return
    await _do_group_export(message, db, bot, config, message.chat.id, purge=False)


@router.message(Command("export_clear"))
async def cmd_group_export_clear(
    message: Message,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    if not await _require_command_access(message, bot, db, config, platesh):
        return
    if message.from_user is None:
        return
    total = await db.count_group_messages(message.chat.id)
    if total == 0:
        await message.answer("Пока нечего экспортировать — сохранённых сообщений группы нет.")
        return
    await message.answer(
        "⚠️ <b>Подтверждение экспорта и очистки архива группы</b>\n\n"
        f"После отправки файла все сохранённые сообщения этой группы (<b>{total}</b>) "
        "и локальные копии её вложений будут удалены с сервера.\n\n"
        "Продолжить?",
        reply_markup=kb.confirm_group_export_clear_menu(message.from_user.id),
    )


def _parse_cb_caller(data: str | None, prefix: str) -> int | None:
    if not data or not data.startswith(prefix):
        return None
    raw = data[len(prefix) :]
    try:
        return int(raw)
    except ValueError:
        return None


@router.callback_query(F.data.startswith(kb.CB_GRP_CONFIRM_PREFIX))
async def cb_group_confirm_clear(
    callback: CallbackQuery,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    caller_id = _parse_cb_caller(callback.data, kb.CB_GRP_CONFIRM_PREFIX)
    if not isinstance(callback.message, Message) or caller_id is None:
        await callback.answer()
        return
    if callback.from_user.id != caller_id:
        await callback.answer("⛔️ Подтвердить может только инициатор команды.", show_alert=True)
        return
    if not await _ensure_group_ready(
        bot, db, config, platesh, callback.message.chat, actor_id=caller_id, force_refresh=True
    ):
        await callback.answer("⛔️ Подписка группы не активна.", show_alert=True)
        return
    if not await can_use_group_command(
        bot, db, config, platesh, callback.message.chat.id, caller_id
    ):
        await callback.answer("⛔️ Нет прав для очистки архива.", show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _do_group_export(
        callback.message, db, bot, config, callback.message.chat.id, purge=True
    )


@router.callback_query(F.data.startswith(kb.CB_GRP_CANCEL_PREFIX))
async def cb_group_cancel_clear(callback: CallbackQuery) -> None:
    caller_id = _parse_cb_caller(callback.data, kb.CB_GRP_CANCEL_PREFIX)
    if caller_id is None or callback.from_user.id != caller_id:
        await callback.answer("⛔️ Отменить может только инициатор команды.", show_alert=True)
        return
    await callback.answer("Отменено.")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text("Очистка архива группы отменена.")
        except Exception:
            pass


# --- Сохранение сообщений и правок в группе ---------------------------------
@router.message()
async def on_group_message(
    message: Message,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    if _is_archive_chat(message.chat.id, config):
        return
    if message.from_user and message.from_user.id == bot.id:
        return

    actor_id = await _record_actor(db, message.chat.id, message)
    if not await _ensure_group_ready(
        bot, db, config, platesh, message.chat, actor_id=actor_id
    ):
        return

    text = extract_message_text(message)
    media_type, _ = extract_media(message)
    if not text and not media_type:
        return  # пропускаем пустые сервисные уведомления

    try:
        await _store_group_message(message, db, bot)
    except Exception as exc:
        logger.exception("Ошибка сохранения сообщения группы %s: %s", message.chat.id, exc)
        return

    rep = message.reply_to_message
    if rep is not None and extract_media(rep)[0]:
        try:
            if await db.get_group_message(message.chat.id, rep.message_id) is None:
                await _store_group_message(rep, db, bot)
        except Exception as exc:
            logger.warning("Не удалось сохранить медиа из ответа в группе: %s", exc)


@router.edited_message()
async def on_edited_group_message(
    message: Message,
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    if _is_archive_chat(message.chat.id, config) or is_location_message(message):
        return
    if message.from_user and message.from_user.id == bot.id:
        return

    actor_id = await _record_actor(db, message.chat.id, message)
    if not await _ensure_group_ready(
        bot, db, config, platesh, message.chat, actor_id=actor_id
    ):
        return

    old = await db.get_group_message(message.chat.id, message.message_id)
    new_text = extract_message_text(message)
    merged_text, old_current, changed = _merge_edit_history(
        old.text if old else None, new_text
    )

    try:
        await _store_group_message(message, db, bot, override_text=merged_text)
    except Exception as exc:
        logger.exception("Ошибка сохранения правки в группе %s: %s", message.chat.id, exc)
        return

    if not changed or config.group_notify_edits == "off":
        return
    if not old_current and not new_text:
        return
    if _group_edit_too_frequent(message.chat.id, message.message_id):
        return

    _, sender_name = _sender_meta(message)
    chat_title = message.chat.title or message.chat.full_name or str(message.chat.id)
    old_html = esc_limit(old_current, 1600) if old_current else "<i>нет сохранённой копии</i>"
    new_html = esc_limit(new_text, 1600) if new_text else "<i>(без текста)</i>"

    body = (
        "✏️ <b>Сообщение в группе изменено</b>\n"
        f"👤 {esc_limit(sender_name, 200)}\n"
        f"💬 Чат: {esc_limit(chat_title, 200)}\n\n"
        f"<b>Было:</b>\n{old_html}\n\n"
        f"<b>Стало:</b>\n{new_html}"
    )

    if config.group_notify_edits == "group":
        try:
            await bot.send_message(message.chat.id, body)
        except TelegramAPIError as exc:
            logger.warning("Не удалось отправить уведомление о правке в группу: %s", exc)
    elif config.group_notify_edits == "dm":
        group_row = await db.get_group(message.chat.id)
        targets = await active_group_subscribers(
            bot,
            db,
            config,
            platesh,
            message.chat.id,
            group_row.sponsor_id if group_row else None,
        )
        for uid in targets:
            try:
                await bot.send_message(uid, body)
            except TelegramAPIError as exc:
                logger.warning("Не удалось отправить DM-уведомление о правке %s: %s", uid, exc)
