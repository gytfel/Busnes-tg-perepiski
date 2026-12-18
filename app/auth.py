"""Авторизация пользователей, доступ в группах и выбор получателей уведомлений."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from app.platesh_client import PlateshClient, PlateshError

if TYPE_CHECKING:
    from app.config import Config
    from app.database import Database

logger = logging.getLogger(__name__)

ACTIVE_MEMBER_STATUSES = {"creator", "administrator", "member", "restricted"}
ADMIN_MEMBER_STATUSES = {"creator", "administrator"}

_GROUP_ALLOW_TTL = 120.0
_GROUP_DENY_TTL = 10.0
_GROUP_CACHE_LIMIT = 5000
_group_cache: dict[int, tuple[bool, int | None, float]] = {}


def _cache_group_result(
    chat_id: int, allowed: bool, sponsor: int | None, expires_at: float
) -> None:
    if len(_group_cache) >= _GROUP_CACHE_LIMIT:
        now = time.monotonic()
        for cid, entry in list(_group_cache.items()):
            if entry[2] <= now:
                del _group_cache[cid]
        if len(_group_cache) >= _GROUP_CACHE_LIMIT:
            _group_cache.clear()
    _group_cache[chat_id] = (allowed, sponsor, expires_at)


def invalidate_group_cache(chat_id: int | None = None) -> None:
    if chat_id is None:
        _group_cache.clear()
    else:
        _group_cache.pop(chat_id, None)


async def is_authorized_user(
    user_id: int,
    db: Database,
    config: Config,
    *,
    allow_unbound: bool = False,
) -> bool:
    """Проверяет, может ли пользователь пользоваться ботом в личке / Business.

    - При включённом Platesh доступ контролирует его paywall-middleware,
      а данные в БД изолированы по owner_id.
    - Без Platesh: если задан OWNER_ID — разрешён только он.
    - Без Platesh и без OWNER_ID — бот привязывается к первому владельцу
      Business-подключения; посторонние пользователи отклоняются.
    """
    if config.platesh_url:
        return True
    if config.owner_id is not None:
        return user_id == config.owner_id

    bound = await db.get_bound_owner()
    if bound is None:
        return allow_unbound
    return user_id == bound


def notification_targets(owner_id: int, config: Config) -> list[int]:
    """Куда слать уведомления и авто-экспорт для конкретного owner_id.

    Глобальный ARCHIVE_CHAT_ID добавляется только для явного владельца бота
    (config.owner_id) либо в одиночном бесплатном режиме (без Platesh), чтобы
    чужие переписки подписчиков никогда не утекали в архив оператора.
    """
    targets = [owner_id]
    if not config.archive_chat_id or config.archive_chat_id == owner_id:
        return targets
    if config.owner_id is not None:
        if owner_id == config.owner_id:
            targets.append(config.archive_chat_id)
    elif not config.platesh_url:
        targets.append(config.archive_chat_id)
    return targets


async def is_chat_member(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramAPIError:
        return False
    return getattr(member, "status", None) in ACTIVE_MEMBER_STATUSES


async def is_group_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramAPIError:
        return False
    return getattr(member, "status", None) in ADMIN_MEMBER_STATUSES


async def has_user_subscription(
    user_id: int,
    config: Config,
    platesh: PlateshClient | None,
    db: Database,
) -> tuple[bool, bool]:
    """Проверяет подписку/права пользователя. Возвращает (разрешён, сбой_platesh)."""
    if platesh is None:
        if config.owner_id is not None:
            return user_id == config.owner_id, False
        bound = await db.get_bound_owner()
        if bound is not None:
            return user_id == bound, False
        return True, False

    if config.owner_id is not None and user_id == config.owner_id:
        return True, False
    if user_id in platesh.admins:
        return True, False

    try:
        paid = await platesh.has_any_access(user_id, config.platesh_products or None)
        return paid, False
    except (PlateshError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning("Platesh недоступен при проверке группы для %s: %s", user_id, exc)
        return False, True


async def check_group_access(
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None,
    chat_id: int,
    *,
    actor_id: int | None = None,
    force_refresh: bool = False,
) -> tuple[bool, int | None, bool]:
    """Проверяет, есть ли в группе хотя бы один участник с активной подпиской.

    Возвращает (разрешена_ли_группа, sponsor_user_id, был_ли_сбой_platesh).
    """
    if config.archive_chat_id and chat_id == config.archive_chat_id:
        return False, None, False

    now = time.monotonic()
    if not force_refresh:
        cached = _group_cache.get(chat_id)
        if cached and cached[2] > now:
            return cached[0], cached[1], False

    group_row = await db.get_group(chat_id)

    # Бесплатный режим (без Platesh): если бот привязан к владельцу — владелец
    # должен состоять в группе, иначе любой может использовать приватного бота.
    if platesh is None:
        owner = config.owner_id or await db.get_bound_owner()
        if owner is not None:
            if await is_chat_member(bot, chat_id, owner):
                _cache_group_result(chat_id, True, owner, now + _GROUP_ALLOW_TTL)
                return True, owner, False
            _cache_group_result(chat_id, False, None, now + _GROUP_DENY_TTL)
            return False, None, False
        candidate = actor_id or (group_row.sponsor_id if group_row else None)
        if candidate and await is_chat_member(bot, chat_id, candidate):
            _cache_group_result(chat_id, True, candidate, now + _GROUP_ALLOW_TTL)
            return True, candidate, False
        _cache_group_result(chat_id, False, None, now + _GROUP_DENY_TTL)
        return False, None, False

    seen: set[int] = set()
    confirmed_in_chat: set[int] = set()
    saw_outage = False

    async def _check_candidates(uids: list[int | None]) -> int | None:
        nonlocal saw_outage
        for uid in uids:
            if not uid or uid <= 0 or uid in seen:
                continue
            seen.add(uid)
            paid, outage = await has_user_subscription(uid, config, platesh, db)
            if outage:
                saw_outage = True
                continue
            if not paid:
                continue
            if uid in confirmed_in_chat or await is_chat_member(bot, chat_id, uid):
                return uid
        return None

    # 1. Быстрые кандидаты без лишнего запроса списка админов в Telegram.
    sponsor = await _check_candidates(
        [
            actor_id,
            group_row.sponsor_id if group_row else None,
            config.owner_id,
            *sorted(platesh.admins),
        ]
    )
    if sponsor is not None:
        _cache_group_result(chat_id, True, sponsor, now + _GROUP_ALLOW_TTL)
        return True, sponsor, False

    # 2. Администраторы группы (Telegram уже подтвердил их членство в чате).
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except TelegramAPIError:
        admins = []
    admin_ids: list[int | None] = []
    for adm in admins:
        user = getattr(adm, "user", None)
        if user and not user.is_bot:
            confirmed_in_chat.add(user.id)
            admin_ids.append(user.id)
    sponsor = await _check_candidates(admin_ids)
    if sponsor is not None:
        _cache_group_result(chat_id, True, sponsor, now + _GROUP_ALLOW_TTL)
        return True, sponsor, False

    # 3. Известные участники группы и все известные пользователи бота.
    sponsor = await _check_candidates(list(await db.group_candidates(chat_id)))
    if sponsor is not None:
        _cache_group_result(chat_id, True, sponsor, now + _GROUP_ALLOW_TTL)
        return True, sponsor, False

    if saw_outage:
        if group_row and group_row.is_active:
            _cache_group_result(chat_id, True, group_row.sponsor_id, now + 30.0)
            return True, group_row.sponsor_id, True
        return False, None, True

    _cache_group_result(chat_id, False, None, now + _GROUP_DENY_TTL)
    return False, None, False


async def can_use_group_command(
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None,
    chat_id: int,
    user_id: int,
) -> bool:
    """Команды группы разрешены админам группы и пользователям с подпиской."""
    if await is_group_admin(bot, chat_id, user_id):
        return True
    paid, outage = await has_user_subscription(user_id, config, platesh, db)
    if paid:
        return True
    if outage:
        group_row = await db.get_group(chat_id)
        return bool(group_row and group_row.sponsor_id == user_id)
    return False


async def active_group_subscribers(
    bot: Bot,
    db: Database,
    config: Config,
    platesh: PlateshClient | None,
    chat_id: int,
    sponsor_id: int | None,
) -> list[int]:
    """Возвращает ID подписчиков, состоящих в этой группе (для DM-уведомлений)."""
    result: list[int] = []
    seen: set[int] = set()
    candidates = ([sponsor_id] if sponsor_id else []) + await db.group_candidates(chat_id)
    for uid in candidates:
        if not uid or uid in seen:
            continue
        seen.add(uid)
        paid, _ = await has_user_subscription(uid, config, platesh, db)
        if paid and await is_chat_member(bot, chat_id, uid):
            result.append(uid)
    return result
