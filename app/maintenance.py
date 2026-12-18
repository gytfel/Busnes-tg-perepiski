"""Авто-выгрузка: когда файл БД подходит к лимиту, бот сам делает экспорт и
освобождает место. Чистит только при ПОЛНОЙ выгрузке (без обрезки по размеру),
чтобы ничего не потерять.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.types import FSInputFile

from app.auth import check_group_access, is_authorized_user, notification_targets
from app.config import Config
from app.database import Database
from app.export import (
    build_export_parts,
    cleanup_export_parts,
    part_caption,
    part_filename,
)
from app.platesh_client import PlateshClient
from app.utils import human_size

logger = logging.getLogger(__name__)

TRIGGER_FRACTION = 0.9      # срабатывать на 90% от лимита
FAIL_BACKOFF_SEC = 3600.0   # при неудачной попытке — не чаще раза в час


async def run_maintenance(
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> None:
    """Фоновый цикл: следит за размером БД и запускает авто-выгрузку.

    Значения лимита/интервала читаются из config на КАЖДОЙ итерации, поэтому
    включение/выключение и смена лимита через перечитку .env применяются на лету.
    """
    logger.info(
        "Фоновое обслуживание запущено (авто-выгрузка: %s).",
        "включена" if config.auto_export_mb else "выключена",
    )
    backoff_until = 0.0

    while True:
        await asyncio.sleep(max(30, config.auto_export_check_sec))
        try:
            if not config.auto_export_mb:
                continue  # выключено — ждём (может включиться перечиткой .env)
            trigger = int(config.auto_export_mb * 1024 * 1024 * TRIGGER_FRACTION)
            if db.db_size_bytes() < trigger:
                continue
            if time.monotonic() < backoff_until:
                continue
            logger.info("БД %s ≥ порога %s — запускаю авто-выгрузку.",
                        human_size(db.db_size_bytes()), human_size(trigger))
            if not await _auto_export_all(bot, db, config, platesh):
                backoff_until = time.monotonic() + FAIL_BACKOFF_SEC
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка авто-выгрузки")
            backoff_until = time.monotonic() + FAIL_BACKOFF_SEC


async def _auto_export_all(
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None = None,
) -> bool:
    freed_any = False
    for owner_id in await db.distinct_owners():
        if not await is_authorized_user(owner_id, db, config):
            continue
        try:
            if await _auto_export_owner(bot, db, config, owner_id):
                freed_any = True
        except Exception:
            logger.exception("Авто-выгрузка для %s не удалась", owner_id)
    for chat_id in await db.active_group_ids():
        try:
            if await _auto_export_group(bot, db, config, platesh, chat_id):
                freed_any = True
        except Exception:
            logger.exception("Авто-выгрузка группы %s не удалась", chat_id)
    return freed_any


async def _notify(bot: Bot, chat_id: int, text: str) -> None:
    try:
        await bot.send_message(chat_id, text)
    except Exception as exc:
        logger.warning("Авто-выгрузка: не удалось уведомить %s: %s", chat_id, exc)


async def _auto_export_owner(
    bot: Bot, db: Database, config: Config, owner_id: int
) -> bool:
    """Экспорт + отправка + (при полной выгрузке) очистка сообщений владельца.
    Возвращает True, если место освобождено."""
    messages = await db.all_messages(owner_id)
    if not messages:
        return False

    exported_keys = [(m.connection_id, m.chat_id, m.message_id) for m in messages]
    budget = config.export_media_mb * 1024 * 1024
    parts, stats = await build_export_parts(
        bot,
        messages,
        budget,
        max_parts=config.export_max_parts,
        max_file_bytes=config.export_part_file_bytes(),
    )
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M")
    targets = notification_targets(owner_id, config)

    base_caption = (
        "🗄 <b>Авто-выгрузка</b>: база подошла к лимиту.\n"
        f"{len(messages)} сообщений, встроено медиа: {stats.embedded}."
    )
    total_parts = len(parts)

    try:
        for chat_id in targets:
            for idx, part in enumerate(parts, start=1):
                await bot.send_document(
                    chat_id,
                    FSInputFile(
                        part.path,
                        filename=part_filename("auto_perepiska", stamp, idx, total_parts),
                    ),
                    caption=part_caption(base_caption, part, idx, total_parts, stats),
                )
    except Exception as exc:
        logger.warning("Авто-выгрузка: отправка не удалась: %s", exc)
        await _notify(bot, owner_id,
                      "⚠️ Авто-выгрузка не удалась (ошибка отправки). "
                      "База НЕ очищена — сделайте «Экспорт и очистку» вручную.")
        return False
    finally:
        cleanup_export_parts(parts)

    # Чистим только если в файл попало ВСЁ (иначе потеряли бы данные).
    if stats.truncated_msgs:
        await _notify(bot, owner_id,
                      "⚠️ Авто-выгрузка частичная: данных больше, чем влезает в лимит "
                      "частей. База НЕ очищена — сделайте «Экспорт и очистку» вручную.")
        return False

    count, freed = await db.clear_messages(owner_id, keys=exported_keys)
    await _notify(bot, owner_id,
                  f"🧹 Авто-очистка: выгрузка отправлена, удалено {count} сообщений, "
                  f"освобождено ~{human_size(freed)}. Подключение сохранено, "
                  "бот продолжает работать.")
    logger.info("Авто-выгрузка для %s: %s сообщений, освобождено %s",
                owner_id, count, human_size(freed))
    return True


async def _auto_export_group(
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None,
    chat_id: int,
) -> bool:
    messages = await db.all_group_messages(chat_id)
    if not messages:
        return False

    allowed, sponsor_id, _ = await check_group_access(
        bot, db, config, platesh, chat_id
    )
    if not allowed:
        return False

    target = sponsor_id or chat_id
    exported_keys = [(m.connection_id, m.chat_id, m.message_id) for m in messages]
    budget = config.export_media_mb * 1024 * 1024
    parts, stats = await build_export_parts(
        bot,
        messages,
        budget,
        max_parts=config.export_max_parts,
        max_file_bytes=config.export_part_file_bytes(),
    )
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M")
    base_caption = (
        "🗄 <b>Авто-выгрузка группы</b>: база подошла к лимиту.\n"
        f"{len(messages)} сообщений, встроено медиа: {stats.embedded}."
    )
    total_parts = len(parts)
    try:
        try:
            for idx, part in enumerate(parts, start=1):
                await bot.send_document(
                    target,
                    FSInputFile(
                        part.path,
                        filename=part_filename("auto_group", stamp, idx, total_parts),
                    ),
                    caption=part_caption(base_caption, part, idx, total_parts, stats),
                )
        except Exception:
            if target != chat_id:
                target = chat_id
                for idx, part in enumerate(parts, start=1):
                    await bot.send_document(
                        chat_id,
                        FSInputFile(
                            part.path,
                            filename=part_filename("auto_group", stamp, idx, total_parts),
                        ),
                        caption=part_caption(base_caption, part, idx, total_parts, stats),
                    )
            else:
                raise
    except Exception as exc:
        logger.warning("Авто-выгрузка группы %s: отправка не удалась: %s", chat_id, exc)
        return False
    finally:
        cleanup_export_parts(parts)

    if stats.truncated_msgs:
        return False

    count, freed = await db.purge_group_messages(chat_id, keys=exported_keys)
    await _notify(
        bot,
        target,
        f"🧹 Авто-очистка архива группы: выгрузка отправлена, удалено {count} сообщений, "
        f"освобождено ~{human_size(freed)}.",
    )
    return True