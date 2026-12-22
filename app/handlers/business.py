"""Обработчики Telegram Business: подключение, новые/изменённые/удалённые сообщения."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

from aiogram import Bot, Router
from aiogram.types import BusinessConnection, BusinessMessagesDeleted, FSInputFile, Message

from app.auth import is_authorized_user, notification_targets
from app.config import Config
from app.database import Database, StoredMessage
from app.export import (
    build_export_parts,
    cleanup_export_parts,
    part_caption,
    part_filename,
)
from app.media_store import forward_media_now, save_media_copy
from app.utils import (
    deliver,
    esc,
    esc_limit,
    extract_media,
    extract_message_text,
    forward_origin_label,
    is_location_message,
    user_title,
)

logger = logging.getLogger(__name__)
router = Router(name="business")

# Антиспам для уведомлений об изменении: одно и то же сообщение, которое правят
# пачкой (таймеры/счётчики/дашборды ботов, трансляции), не должно засыпать
# владельца. Копим КАЖДУЮ версию в БД как и раньше — глушим только уведомления.
_EDIT_NOTIFY_WINDOW = 5.0
_last_edit_notify: dict[tuple[int, int], float] = {}

# Удаления одного чата, пришедшие в течение окна, разбираем как одно событие:
# Telegram может присылать «удалить всё» несколькими пачками, и каждая пачка
# по отдельности не набирает порог массового удаления.
_DELETE_WINDOW = 3.0
_pending_deletes: dict[tuple[str, int], dict] = {}
_background_tasks: set[asyncio.Task] = set()

# Стикеры, обычные голосовые, кружки и фото сохраняем в базу/экспорт, но не
# дублируем сразу при получении (исчезающие из ответа шлём сразу отдельно).
_NO_IMMEDIATE_NOTIFY = {"sticker", "voice", "video_note", "photo"}

# Типы вложений, которые Telegram скрывает при обычной доставке и отдаёт в
# reply_to_message с has_protected_content=True (одноразовые/исчезающие).
_EPHEMERAL_REPLY_MEDIA = {"voice", "video_note", "photo", "video"}


def _edit_too_frequent(chat_id: int, message_id: int) -> bool:
    """True, если это же сообщение уведомлялось менее окна назад."""
    now = time.monotonic()
    key = (chat_id, message_id)
    last = _last_edit_notify.get(key)
    _last_edit_notify[key] = now
    if len(_last_edit_notify) > 10000:  # лёгкая очистка старых ключей
        cutoff = now - _EDIT_NOTIFY_WINDOW
        for k, t in list(_last_edit_notify.items()):
            if t < cutoff:
                del _last_edit_notify[k]
    return last is not None and (now - last) < _EDIT_NOTIFY_WINDOW


def _resolve_can_reply(conn: BusinessConnection) -> bool:
    """can_reply (старый Bot API) или rights.can_reply (новый) — читаем мягко."""
    rights = getattr(conn, "rights", None)
    if rights is not None and getattr(rights, "can_reply", None) is not None:
        return bool(rights.can_reply)
    return bool(getattr(conn, "can_reply", False))


def _fmt_date(ts: int) -> str:
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d.%m.%Y %H:%M:%S UTC")
    except Exception:
        return "—"


@router.business_connection()
async def on_business_connection(
    conn: BusinessConnection, bot: Bot, db: Database, config: Config
) -> None:
    """Пользователь подключил/обновил/отключил бота в настройках Business."""
    if not await is_authorized_user(conn.user.id, db, config, allow_unbound=True):
        logger.warning(
            "Отклонено неавторизованное подключение Business от user_id=%s", conn.user.id
        )
        return

    can_reply = _resolve_can_reply(conn)
    user_chat_id = getattr(conn, "user_chat_id", None) or conn.user.id

    await db.save_connection(
        connection_id=conn.id,
        owner_id=conn.user.id,
        user_chat_id=user_chat_id,
        is_enabled=bool(conn.is_enabled),
        can_reply=can_reply,
    )

    if conn.is_enabled:
        text = (
            "✅ <b>Бот подключён к вашему Telegram Business.</b>\n\n"
            "Теперь я сохраняю входящие и исходящие сообщения ваших чатов и "
            "пришлю сюда копию, если кто-то <b>удалит</b> или <b>изменит</b> сообщение.\n\n"
            "💡 Чтобы охватить все диалоги, в настройках подключения выберите "
            "<b>«Все чаты»</b> (Settings → Telegram Business → Chatbots)."
        )
    else:
        text = (
            "⛔️ <b>Бот отключён от вашего Telegram Business.</b>\n"
            "Новые сообщения больше не сохраняются. Уже сохранённые копии остаются в базе."
        )

    try:
        await bot.send_message(conn.user.id, text)
    except Exception as exc:
        logger.warning("Не удалось уведомить владельца о подключении: %s", exc)


async def _store(
    message: Message, db: Database, bot: Bot, connection_id: str | None = None
) -> StoredMessage:
    conn_id = connection_id or message.business_connection_id or ""
    media_type, file_id = extract_media(message)
    chat = message.chat
    # Сначала мгновенно фиксируем метаданные в БД: если собеседник удалит
    # тяжёлый файл через секунду (пока он качается), запись уже будет в базе.
    stored = StoredMessage(
        connection_id=conn_id,
        chat_id=chat.id,
        message_id=message.message_id,
        from_id=message.from_user.id if message.from_user else None,
        from_name=user_title(message.from_user),
        chat_title=chat.full_name or chat.title or str(chat.id),
        outgoing=_is_outgoing(message),
        text=extract_message_text(message),
        media_type=media_type,
        file_id=file_id,
        date=int(message.date.timestamp()) if message.date else 0,
        forward_from=forward_origin_label(message),
        media_path=None,
    )
    await db.save_message(stored)

    if media_type and file_id:
        media_path = await save_media_copy(
            bot, chat.id, message.message_id, media_type, file_id, connection_id=conn_id
        )
        if media_path:
            await db.update_media_path(conn_id, chat.id, message.message_id, media_path)
            stored.media_path = media_path
    return stored


def _is_outgoing(message: Message) -> bool:
    """Сообщение отправлено владельцем (исходящее)."""
    # В business_message от имени владельца from_user == владелец аккаунта.
    # Надёжный признак отсутствует во всех версиях API, поэтому опираемся на
    # сравнение отправителя с chat, если это личный чат.
    if message.from_user and message.chat and message.chat.type == "private":
        return message.from_user.id != message.chat.id
    return False


async def _ensure_owner(bot: Bot, db: Database, config: Config, connection_id: str):
    """Владелец подключения; если записи нет (напр. после полной очистки) —
    восстанавливаем её из Telegram через getBusinessConnection."""
    if not connection_id:
        return None
    owner = await db.get_owner(connection_id)
    if owner is not None:
        if not await is_authorized_user(owner.owner_id, db, config):
            logger.warning(
                "Отклонено событие Business для неавторизованного owner_id=%s",
                owner.owner_id,
            )
            return None
        return owner
    try:
        conn = await bot.get_business_connection(connection_id)
    except Exception as exc:
        logger.warning("Не удалось восстановить подключение %s: %s", connection_id, exc)
        return None
    if not await is_authorized_user(conn.user.id, db, config, allow_unbound=True):
        logger.warning(
            "Отклонено восстановление подключения %s для неавторизованного user_id=%s",
            connection_id,
            conn.user.id,
        )
        return None
    user_chat_id = getattr(conn, "user_chat_id", None) or conn.user.id
    await db.save_connection(
        conn.id, conn.user.id, user_chat_id,
        bool(conn.is_enabled), _resolve_can_reply(conn),
    )
    logger.info("Подключение %s восстановлено после очистки", connection_id)
    return await db.get_owner(connection_id)


async def _notify_media(
    bot: Bot, config: Config, owner_id: int, stored: StoredMessage, title: str
) -> None:
    """Присылает владельцу сохранённое вложение с диска (или по file_id)."""
    header = (
        f"{title}\n"
        f"👤 {esc(stored.from_name)}\n"
        f"💬 Чат: {esc(stored.chat_title)}\n"
        f"🕒 {_fmt_date(stored.date)}"
    )
    for chat_id in notification_targets(owner_id, config):
        try:
            await deliver(
                bot=bot,
                chat_id=chat_id,
                header=header,
                text=stored.text,
                media_type=stored.media_type,
                file_id=stored.file_id,
                local_path=stored.media_path,
            )
        except Exception as exc:
            logger.warning("Ошибка отправки вложения владельцу: %s", exc)


@router.business_message()
async def on_business_message(
    message: Message, bot: Bot, db: Database, config: Config
) -> None:
    """Новое сообщение в чате владельца — сохраняем для возможного восстановления."""
    conn_id = message.business_connection_id or ""
    try:
        owner = await _ensure_owner(bot, db, config, conn_id)
        if owner is None:
            return
        stored = await _store(message, db, bot, connection_id=conn_id)
    except Exception as exc:
        logger.exception("Ошибка сохранения business_message: %s", exc)
        return

    # Ответ на исчезающее/одноразовое вложение: Telegram не присылает его при
    # обычной доставке, но отдаёт в reply_to_message с has_protected_content=True.
    # Сохраняем такое вложение в БД/на диск (для экспорта) и сразу шлём в бота.
    rep = message.reply_to_message
    rep_media = extract_media(rep)[0] if rep is not None else None
    is_ephemeral_reply = (
        rep is not None
        and rep_media in _EPHEMERAL_REPLY_MEDIA
        and bool(getattr(rep, "has_protected_content", False))
    )
    if is_ephemeral_reply and rep is not None:
        try:
            existing = await db.get_message(
                conn_id, rep.chat.id, rep.message_id, owner_id=owner.owner_id
            )
            if existing is None:
                replied = await _store(rep, db, bot, connection_id=conn_id)
                if replied.media_path:
                    logger.info(
                        "Сохранено исчезающее вложение из ответа (%s): chat=%s msg=%s",
                        rep_media, replied.chat_id, replied.message_id,
                    )
                else:
                    logger.warning(
                        "Исчезающее вложение из ответа не скачалось (%s): chat=%s msg=%s",
                        rep_media, replied.chat_id, replied.message_id,
                    )
                if forward_media_now():
                    await _notify_media(
                        bot, config, owner.owner_id, replied,
                        "📎 <b>Сохранено исчезающее вложение (из ответа)</b>",
                    )
        except Exception as exc:
            logger.exception("Ошибка сохранения исчезающего вложения из ответа: %s", exc)

    # Входящее медиа присылаем владельцу сразу, не дожидаясь удаления.
    # Свои отправления не дублируем.
    if stored.outgoing or not stored.media_type or not forward_media_now():
        return
    if stored.media_type in _NO_IMMEDIATE_NOTIFY:
        return
    await _notify_media(
        bot, config, owner.owner_id, stored,
        "📩 <b>Новое вложение</b> (возможно одноразовое)",
    )


@router.edited_business_message()
async def on_edited_business_message(
    message: Message, bot: Bot, db: Database, config: Config
) -> None:
    """Сообщение изменено — показываем владельцу старую и новую версии."""
    conn_id = message.business_connection_id or ""
    owner = await _ensure_owner(bot, db, config, conn_id)
    if owner is None:
        return

    # Трансляция геопозиции обновляется каждые несколько секунд через
    # edited-апдейты. Тихо обновляем копию, но НЕ спамим уведомлениями.
    if is_location_message(message):
        try:
            await _store(message, db, bot, connection_id=conn_id)
        except Exception as exc:
            logger.exception("Ошибка обновления геопозиции: %s", exc)
        return

    old = await db.get_message(
        conn_id, message.chat.id, message.message_id, owner_id=owner.owner_id
    )
    # Обновляем сохранённую копию на новую версию.
    try:
        await _store(message, db, bot, connection_id=conn_id)
    except Exception as exc:
        logger.exception("Ошибка обновления изменённого сообщения: %s", exc)

    sender_name = old.from_name if old else user_title(message.from_user)
    chat_title = (
        (old.chat_title if old else None)
        or message.chat.full_name
        or message.chat.title
        or str(message.chat.id)
    )
    old_text = old.text if old else None
    new_text = extract_message_text(message)

    # Нечего показывать: нет ни старой копии, ни нового текста — не шумим.
    if not old_text and not new_text:
        return
    # Текст не изменился (частый случай «тихих» правок) — тоже не уведомляем.
    if old_text is not None and old_text == new_text:
        return
    # Антиспам по частоте: одно и то же сообщение, правленное пачкой (таймеры,
    # счётчики, дашборды ботов), не засыпает владельца уведомлениями.
    if _edit_too_frequent(message.chat.id, message.message_id):
        return

    old_html = esc_limit(old_text, 1600) if old_text else "<i>нет сохранённой копии</i>"
    new_html = esc_limit(new_text, 1600) if new_text else "<i>(без текста)</i>"
    body = (
        "✏️ <b>Сообщение изменено</b>\n"
        f"👤 {esc_limit(sender_name, 200)}\n"
        f"💬 Чат: {esc_limit(chat_title, 200)}\n\n"
        f"<b>Было:</b>\n{old_html}\n\n"
        f"<b>Стало:</b>\n{new_html}"
    )

    for chat_id in notification_targets(owner.owner_id, config):
        try:
            await bot.send_message(chat_id, body)
        except Exception as exc:
            logger.warning("Не удалось отправить уведомление об изменении: %s", exc)


async def _send_chat_export(
    bot: Bot, db: Database, config: Config, owner_id: int, chat_id: int, chat_name: str,
    targets: list[int],
) -> None:
    """Присылает HTML-файл со всей сохранённой перепиской этого чата.

    Вызывается при массовом удалении, пока копии ещё есть в базе.
    """
    messages = await db.chat_messages(owner_id, chat_id)
    logger.info("DIAG del_export: chat=%s db_msgs=%s", chat_id, len(messages))
    if not messages:
        return
    budget = config.export_media_mb * 1024 * 1024
    parts = []
    try:
        parts, stats = await build_export_parts(
            bot,
            messages,
            budget,
            max_parts=config.export_max_parts,
            max_file_bytes=config.export_part_file_bytes(),
        )
        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M")
        safe_name = re.sub(r"[^\w.-]+", "_", chat_name)[:40].strip("_") or "chat"
        base_caption = (
            f"📦 Переписка с «{esc(chat_name)}»: {len(messages)} сообщений, "
            f"встроено медиа: {stats.embedded}."
        )
        total_parts = len(parts)
        for chat_target in targets:
            for idx, part in enumerate(parts, start=1):
                try:
                    document = FSInputFile(
                        part.path,
                        filename=part_filename(f"perepiska_{safe_name}", stamp, idx, total_parts),
                    )
                    caption = part_caption(base_caption, part, idx, total_parts, stats)
                    await bot.send_document(chat_target, document, caption=caption)
                except Exception as exc:
                    logger.warning(
                        "Не удалось отправить экспорт чата (часть %s/%s): %s",
                        idx,
                        total_parts,
                        exc,
                    )
    except Exception as exc:
        logger.exception("Ошибка сборки экспорта чата %s: %s", chat_id, exc)
    finally:
        cleanup_export_parts(parts)


async def _notify_bulk_delete(
    bot: Bot, db: Database, config: Config, event: BusinessMessagesDeleted,
    owner_id: int, targets: list[int],
) -> None:
    """Сводное уведомление о массовом удалении (вся переписка/очистка чата)."""
    # Имя собеседника берём из любой сохранённой входящей копии (первые N id).
    sender = None
    for mid in event.message_ids[:20]:
        stored = await db.get_message(
            event.business_connection_id, event.chat.id, mid, owner_id=owner_id
        )
        if stored and not stored.outgoing and stored.from_name:
            sender = stored.from_name
            break

    chat_name = event.chat.full_name or event.chat.title or str(event.chat.id)
    text = (
        "🧨 <b>Удалена вся переписка</b>\n"
        f"💬 Чат: {esc(chat_name)}\n"
    )
    if sender:
        text += f"👤 Собеседник: {esc(sender)}\n"
    text += (
        f"Удалено сразу: <b>{len(event.message_ids)}</b> сообщений.\n"
        "📎 Ниже файл со всей сохранённой перепиской этого чата."
    )
    for chat_id in targets:
        try:
            await bot.send_message(chat_id, text)
        except Exception as exc:
            logger.warning("Ошибка уведомления о массовом удалении: %s", exc)

    await _send_chat_export(bot, db, config, owner_id, event.chat.id, chat_name, targets)


@router.deleted_business_messages()
async def on_deleted_business_messages(
    event: BusinessMessagesDeleted, bot: Bot, db: Database, config: Config
) -> None:
    """Удаление сообщений: копим пачки одного чата на короткое окно, затем разбираем."""
    logger.info(
        "DIAG del_in: chat=%s count=%s first=%s last=%s",
        event.chat.id,
        len(event.message_ids),
        event.message_ids[:5],
        event.message_ids[-5:],
    )
    key = (event.business_connection_id, event.chat.id)
    entry = _pending_deletes.get(key)
    if entry is None:
        entry = {"ids": [], "chat": event.chat}
        _pending_deletes[key] = entry
        task = asyncio.create_task(_flush_deletes(key, bot, db, config))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    entry["ids"].extend(event.message_ids)


async def _flush_deletes(key: tuple[str, int], bot: Bot, db: Database, config: Config) -> None:
    await asyncio.sleep(_DELETE_WINDOW)
    entry = _pending_deletes.pop(key, None)
    if entry is None:
        return
    combined = BusinessMessagesDeleted(
        business_connection_id=key[0], chat=entry["chat"], message_ids=entry["ids"],
    )
    try:
        await _process_deletes(combined, bot, db, config)
    except Exception:
        logger.exception("Ошибка обработки удаления в чате %s", key[1])


async def _process_deletes(
    event: BusinessMessagesDeleted, bot: Bot, db: Database, config: Config
) -> None:
    """Присылает владельцу сохранённые копии удалённых сообщений (или сводку)."""
    owner = await _ensure_owner(bot, db, config, event.business_connection_id)
    if owner is None:
        logger.info("DIAG del_skip: owner=None chat=%s count=%s", event.chat.id, len(event.message_ids))
        logger.info("Удаление в неизвестном или неавторизованном подключении %s", event.business_connection_id)
        return

    targets = notification_targets(owner.owner_id, config)
    logger.info(
        "DIAG del_process: chat=%s count=%s threshold=%s notify_own=%s targets=%s",
        event.chat.id,
        len(event.message_ids),
        config.bulk_delete_threshold,
        config.notify_own_deletions,
        len(targets),
    )

    # Массовое удаление (очистка/удаление всей переписки у обоих) — одно
    # сводное уведомление вместо потока отдельных.
    if len(event.message_ids) >= config.bulk_delete_threshold:
        if not config.notify_own_deletions:
            sample = [
                await db.get_message(
                    event.business_connection_id,
                    event.chat.id,
                    mid,
                    owner_id=owner.owner_id,
                )
                for mid in event.message_ids[:20]
            ]
            if sample and all(m is not None and m.outgoing for m in sample):
                logger.info(
                    "DIAG del_skip: own_bulk chat=%s sample_len=%s",
                    event.chat.id,
                    len(sample),
                )
                return
        await _notify_bulk_delete(bot, db, config, event, owner.owner_id, targets)
        return

    for message_id in event.message_ids:
        stored = await db.get_message(
            event.business_connection_id, event.chat.id, message_id, owner_id=owner.owner_id
        )

        if stored is None:
            header = (
                "🗑 <b>Удалено сообщение</b>\n"
                f"💬 Чат: {esc(event.chat.full_name or str(event.chat.id))}\n"
                "<i>Нет сохранённой копии (сообщение пришло до запуска бота).</i>"
            )
            for chat_id in targets:
                try:
                    await bot.send_message(chat_id, header)
                except Exception as exc:
                    logger.warning("Ошибка уведомления об удалении: %s", exc)
            continue

        # Пропустить удаления, сделанные самим владельцем, если так настроено.
        if stored.outgoing and not config.notify_own_deletions:
            continue

        header = (
            "🗑 <b>Удалённое сообщение</b>\n"
            f"👤 {esc(stored.from_name)}\n"
            f"💬 Чат: {esc(stored.chat_title)}\n"
            f"🕒 {_fmt_date(stored.date)}"
        )
        if stored.forward_from:
            header += f"\n↪️ Переслано от: {esc(stored.forward_from)}"
        for chat_id in targets:
            try:
                await deliver(
                    bot=bot,
                    chat_id=chat_id,
                    header=header,
                    text=stored.text,
                    media_type=stored.media_type,
                    file_id=stored.file_id,
                    local_path=stored.media_path,
                )
            except Exception as exc:
                logger.warning("Ошибка доставки удалённого сообщения: %s", exc)
