"""Локальные копии медиа.

Одноразовые и самоуничтожающиеся вложения Telegram нельзя открыть повторно,
поэтому бот скачивает файл сразу, как только тот пришёл, и хранит его на диске.
Так владелец может смотреть его сколько угодно раз, даже если собеседник
удалил сообщение или файл недоступен по file_id.

Переменные окружения:
  MEDIA_DIR          папка для копий (по умолчанию media)
  FORWARD_MEDIA_NOW  присылать входящее медиа владельцу сразу (true/false, по умолчанию true)
"""
from __future__ import annotations

import hashlib
import logging
import os
import re

from aiogram import Bot
from aiogram.types import FSInputFile

from app.utils import NO_CAPTION, SENDERS

logger = logging.getLogger(__name__)
_SAFE_EXT_RE = re.compile(r"^\.[a-zA-Z0-9]{1,12}$")


def media_dir() -> str:
    return os.getenv("MEDIA_DIR", "").strip() or "media"


def forward_media_now() -> bool:
    raw = os.getenv("FORWARD_MEDIA_NOW", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _conn_prefix(connection_id: str) -> str:
    return hashlib.sha256(connection_id.encode()).hexdigest()[:10]


async def save_media_copy(
    bot: Bot,
    chat_id: int,
    message_id: int,
    media_type: str,
    file_id: str,
    connection_id: str = "",
) -> str | None:
    """Скачивает медиа на диск. Возвращает путь к файлу или None при ошибке."""
    tmp_path: str | None = None
    try:
        base_dir = media_dir()
        os.makedirs(base_dir, mode=0o700, exist_ok=True)
        key = hashlib.sha1(file_id.encode()).hexdigest()[:16]
        prefix = f"{_conn_prefix(connection_id)}_" if connection_id else ""
        tg_file = await bot.get_file(file_id)
        if not tg_file.file_path:
            return None
        raw_ext = os.path.splitext(tg_file.file_path)[1]
        ext = raw_ext if _SAFE_EXT_RE.match(raw_ext) else ""
        path = os.path.join(base_dir, f"{prefix}{chat_id}_{message_id}_{key}{ext}")
        if not os.path.exists(path):
            tmp_path = f"{path}.tmp"
            await bot.download_file(tg_file.file_path, destination=tmp_path)
            if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                os.replace(tmp_path, path)
            else:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                return None
        return path
    except Exception as exc:  # файл может быть больше 20 МБ или уже недоступен
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        logger.warning("Не удалось сохранить копию медиа (%s): %s", media_type, exc)
        return None


_UNPREFIXED_MEDIA_NAME = re.compile(r"^-?\d+_\d+_[0-9a-f]{16}(\.[A-Za-z0-9]+)?$")
_PREFIXED_MEDIA_NAME = re.compile(r"^([0-9a-f]{10})_-?\d+_\d+_[0-9a-f]{16}(\.[A-Za-z0-9]+)?$")


def sweep_media_dir(
    connection_ids: list[str] | None = None,
    *,
    include_unprefixed: bool = False,
) -> int:
    """Удаляет осиротевшие копии медиа только для указанных connection_ids."""
    folder = media_dir()
    if not os.path.isdir(folder):
        return 0
    allowed_prefixes = {_conn_prefix(cid) for cid in (connection_ids or []) if cid}
    if not allowed_prefixes and not include_unprefixed:
        return 0

    removed = 0
    for name in os.listdir(folder):
        m = _PREFIXED_MEDIA_NAME.match(name)
        matched = bool(m and m.group(1) in allowed_prefixes)
        if not matched and include_unprefixed:
            matched = bool(_UNPREFIXED_MEDIA_NAME.match(name))
        if matched:
            try:
                os.remove(os.path.join(folder, name))
                removed += 1
            except OSError:
                pass
    return removed


def remove_media_files(paths: list[str]) -> int:
    """Удаляет файлы копий (при очистке базы). Возвращает число удалённых."""
    base_abs = os.path.abspath(media_dir())
    removed = 0
    for path in paths:
        if not path:
            continue
        try:
            target_abs = os.path.abspath(path)
            if os.path.commonpath([base_abs, target_abs]) != base_abs:
                logger.warning("Пропущено удаление файла вне MEDIA_DIR: %s", path)
                continue
            os.remove(target_abs)
            removed += 1
        except (OSError, ValueError):
            pass
    return removed


async def send_saved_media(
    bot: Bot, chat_id: int, media_type: str, path: str, caption: str | None
) -> bool:
    """Отправляет сохранённый файл с диска. Возвращает True при успехе."""
    method_name = SENDERS.get(media_type)
    if method_name is None or not os.path.exists(path):
        return False
    sender = getattr(bot, method_name)
    if media_type in NO_CAPTION:
        await sender(chat_id, FSInputFile(path))
    else:
        await sender(chat_id, FSInputFile(path), caption=(caption or None) and caption[:1024])
    return True
