"""Вспомогательные функции: извлечение медиа и доставка уведомлений владельцу."""
from __future__ import annotations

import html
import logging
import os
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

try:
    from aiogram.types import CopyTextButton
except ImportError:  # aiogram < 3.15 (до Bot API 7.11)
    CopyTextButton = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

# Тип медиа -> имя метода Bot.send_* для пересылки по file_id.
SENDERS: dict[str, str] = {
    "photo": "send_photo",
    "video": "send_video",
    "animation": "send_animation",
    "voice": "send_voice",
    "audio": "send_audio",
    "document": "send_document",
    "video_note": "send_video_note",
    "sticker": "send_sticker",
}

# Типы, которые нельзя сопроводить подписью (caption).
NO_CAPTION = {"sticker", "video_note"}

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096


def extract_media(message: Message) -> tuple[str | None, str | None]:
    """Возвращает (media_type, file_id) для самого «тяжёлого» вложения."""
    if message.photo:
        return "photo", message.photo[-1].file_id
    if message.video:
        return "video", message.video.file_id
    if message.animation:
        return "animation", message.animation.file_id
    if message.voice:
        return "voice", message.voice.file_id
    if message.video_note:
        return "video_note", message.video_note.file_id
    if message.audio:
        return "audio", message.audio.file_id
    if message.document:
        return "document", message.document.file_id
    if message.sticker:
        return "sticker", message.sticker.file_id
    return None, None


def user_title(user: User | None) -> str:
    if user is None:
        return "неизвестно"
    name = user.full_name or "без имени"
    if user.username:
        return f"{name} (@{user.username})"
    return f"{name} (id {user.id})"


def parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on", "да"}


def esc(text: str | None) -> str:
    return html.escape(text) if text else ""


def esc_split(text: str | None, max_escaped: int) -> tuple[str, int]:
    """Возвращает (экранированный_префикс_<=_max_escaped, сколько_символов_взято)."""
    if not text or max_escaped <= 0:
        return "", 0
    raw = text[:max_escaped]
    out = html.escape(raw)
    if len(out) <= max_escaped:
        return out, len(raw)
    lo, hi = 0, len(raw)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(html.escape(raw[:mid])) + 1 <= max_escaped:
            lo = mid
        else:
            hi = mid - 1
    if lo <= 0:
        return "", 0
    return html.escape(raw[:lo]) + "…", lo


def esc_limit(text: str | None, max_escaped: int) -> str:
    """Экранирует строку для HTML, гарантируя длину <= max_escaped без обрыва &...;."""
    return esc_split(text, max_escaped)[0]


_bot_username_cache: dict[int, str | None] = {}


async def get_bot_username(bot: Bot) -> str | None:
    """Возвращает и кэширует username бота (без '@')."""
    if bot.id in _bot_username_cache:
        return _bot_username_cache[bot.id]
    try:
        me = await bot.get_me()
    except Exception as exc:
        logger.warning("Не удалось получить username бота: %s", exc)
        return None
    _bot_username_cache[bot.id] = me.username
    return me.username


def build_connect_guide(bot_username: str | None = None) -> str:
    """Краткая инструкция по подключению бота к аккаунту через «Автоматизация чатов»."""
    clean = (bot_username or "").strip().lstrip("@")
    handle = f"<code>@{esc(clean)}</code>" if clean else "username этого бота"
    return (
        "🚀 <b>Как подключить бота (3 шага):</b>\n"
        "<blockquote>"
        "1. Откройте свой профиль и нажмите <b>«Изм.»</b>\n"
        "2. Прокрутите вниз и найдите <b>«Автоматизация чатов»</b>.\n"
        f"3. Введите {handle} и нажмите <b>«Добавить»</b> (выберите <b>«Все чаты»</b>)."
        "</blockquote>\n"
        "<i>В старой версии Telegram: Настройки → Telegram Business → Чат-боты.</i>\n"
        "После добавления бот пришлёт сюда подтверждение."
    )


def build_connect_markup(bot_username: str | None = None) -> InlineKeyboardMarkup | None:
    """Кнопка быстрого копирования @username (если доступна в установленном aiogram)."""
    clean = (bot_username or "").strip().lstrip("@")
    if not clean or CopyTextButton is None:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Скопировать @username",
                    copy_text=CopyTextButton(text=f"@{clean}"),
                )
            ]
        ]
    )


def admin_support_note(admin_contact: str = "") -> str:
    """Строка про обращение к администратору в критичных и важных случаях."""
    contact = admin_contact.strip()
    base = (
        "🆘 В критических и важных случаях (сбой оплаты, потеря доступа, ошибки "
        "выгрузки или работы бота) обращайтесь к администратору"
    )
    if contact:
        return f"{base}: {esc(contact)}."
    return f"{base}."


def fmt_ts(ts: int) -> str:
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return "—"


def human_size(num: int) -> str:
    size = float(num)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ"


def is_location_message(message: Message) -> bool:
    """Геопозиция/трансляция (шлёт десятки edited-апдейтов). Venue статичен."""
    return (
        getattr(message, "location", None) is not None
        and getattr(message, "venue", None) is None
    )


def special_message_text(message: Message) -> str | None:
    """Человекочитаемое описание для сообщений без текста (гео, контакт и т.п.)."""
    venue = getattr(message, "venue", None)
    if venue is not None:
        return f"📍 {venue.title}, {venue.address}"
    loc = getattr(message, "location", None)
    if loc is not None:
        if getattr(loc, "live_period", None):
            return "📍 Трансляция геопозиции"
        return "📍 Геопозиция"
    contact = getattr(message, "contact", None)
    if contact is not None:
        name = " ".join(filter(None, [contact.first_name, contact.last_name]))
        return f"👤 Контакт: {name} {contact.phone_number}".strip()
    poll = getattr(message, "poll", None)
    if poll is not None:
        return f"📊 Опрос: {poll.question}"
    dice = getattr(message, "dice", None)
    if dice is not None:
        return f"🎲 {dice.emoji}"
    return None


def extract_message_text(message: Message) -> str | None:
    return message.text or message.caption or special_message_text(message)


def forward_origin_label(message: Message) -> str | None:
    """Источник пересланного сообщения (откуда его переслали в наш чат)."""
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        otype = str(getattr(origin, "type", ""))
        if otype == "user":
            return user_title(getattr(origin, "sender_user", None))
        if otype == "hidden_user":
            return getattr(origin, "sender_user_name", None) or "скрытый пользователь"
        if otype in {"chat", "channel"}:
            chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
            if chat is not None:
                return getattr(chat, "title", None) or getattr(chat, "full_name", None)
    if getattr(message, "forward_from", None):
        return user_title(message.forward_from)
    if getattr(message, "forward_from_chat", None):
        return getattr(message.forward_from_chat, "title", None)
    if getattr(message, "forward_sender_name", None):
        return message.forward_sender_name
    return None


async def _send_safe_html_text(
    bot: Bot, chat_id: int, header: str, text: str | None, suffix: str = ""
) -> None:
    """Отправляет HTML с безопасной разбивкой/обрезкой без обрыва тегов и сущностей."""
    if not text:
        body = (header + suffix)[:TEXT_LIMIT]
        await bot.send_message(chat_id, body or "(пустое сообщение)")
        return

    remaining = text
    cur_header = header
    for _ in range(8):
        sep = "\n\n" if cur_header else ""
        full_budget = TEXT_LIMIT - len(cur_header) - len(sep) - len(suffix)
        escaped = esc(remaining)
        if len(escaped) <= full_budget:
            await bot.send_message(chat_id, f"{cur_header}{sep}{escaped}{suffix}")
            return
        chunk_budget = max(0, TEXT_LIMIT - len(cur_header) - len(sep))
        chunk_html, consumed = esc_split(remaining, chunk_budget)
        if consumed <= 0:
            break
        await bot.send_message(chat_id, f"{cur_header}{sep}{chunk_html}")
        remaining = remaining[consumed:].lstrip()
        if not remaining:
            break
        cur_header = "<i>(продолжение)</i>"


async def deliver(
    bot: Bot,
    chat_id: int,
    header: str,
    text: str | None,
    media_type: str | None,
    file_id: str | None,
    local_path: str | None = None,
) -> None:
    """Отправляет владельцу уведомление с сохранённым содержимым.

    header уже должен быть в HTML-разметке; text — «сырой» текст сообщения,
    он экранируется здесь. Если есть локальная копия (local_path) — шлём её
    с диска (при сбое пробуем file_id), иначе пересылаем по file_id.
    """
    use_local = bool(local_path) and os.path.exists(local_path or "")
    if media_type and (file_id or use_local):
        method_name = SENDERS.get(media_type)
        if method_name is not None:
            sender = getattr(bot, method_name)
            sources = []
            if use_local and local_path:
                sources.append(("local", FSInputFile(local_path)))
            if file_id:
                sources.append(("file_id", file_id))

            for idx, (kind, source) in enumerate(sources):
                try:
                    if media_type in NO_CAPTION:
                        await sender(chat_id, source)
                        await _send_safe_html_text(bot, chat_id, header, text)
                        return
                    sep = "\n\n" if text else ""
                    cap_budget = max(0, CAPTION_LIMIT - len(header) - len(sep))
                    if text and len(esc(text)) <= cap_budget:
                        await sender(chat_id, source, caption=f"{header}{sep}{esc(text)}")
                        return
                    if text and cap_budget >= 40:
                        cap_part = esc_limit(text, cap_budget)
                        await sender(chat_id, source, caption=f"{header}{sep}{cap_part}")
                        await _send_safe_html_text(bot, chat_id, "💬 <b>Полный текст:</b>", text)
                        return
                    await sender(chat_id, source, caption=header[:CAPTION_LIMIT])
                    if text:
                        await _send_safe_html_text(bot, chat_id, "", text)
                    return
                except Exception as exc:
                    logger.warning(
                        "Не удалось отправить медиа (%s, %s, попытка %s): %s",
                        media_type, kind, idx + 1, exc,
                    )

            note = "\n\n⚠️ Медиа не удалось переслать (возможно, самоуничтожающееся)."
            await _send_safe_html_text(bot, chat_id, header, text, suffix=note)
            return

    await _send_safe_html_text(bot, chat_id, header, text)
