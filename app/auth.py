"""Авторизация пользователей и безопасный выбор получателей уведомлений."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.config import Config
    from app.database import Database


async def is_authorized_user(
    user_id: int,
    db: Database,
    config: Config,
    *,
    allow_unbound: bool = False,
) -> bool:
    """Проверяет, может ли пользователь пользоваться ботом.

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
