"""Конфигурация бота. Значения берутся из переменных окружения (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(slots=True)
class Config:
    bot_token: str
    # Необязательный явный ID владельца. Если не задан — владельцем считается
    # пользователь, который подключил бота к своему Telegram Business аккаунту.
    # При платном доступе этот пользователь пользуется ботом без оплаты.
    owner_id: int | None
    db_path: str
    # Уведомлять ли владельца о сообщениях, которые он удалил сам.
    notify_own_deletions: bool
    # Необязательный ID канала/группы-«архива», куда дублировать удалённые
    # и изменённые сообщения. Бот должен быть участником/админом этого чата.
    archive_chat_id: int | None
    # Сколько МБ медиа максимум встраивать в один HTML-файл (часть экспорта).
    export_media_mb: int
    # Сколько максимум файлов-частей делать при многотомном экспорте (1–100).
    export_max_parts: int
    # Автоматически очищать базу после каждого обычного экспорта.
    purge_after_export: bool
    # Авто-выгрузка: когда файл БД подходит к этому размеру (МБ), бот сам
    # делает экспорт и очищает базу. 0 — выключено.
    auto_export_mb: int
    # Как часто (сек) проверять размер БД для авто-выгрузки.
    auto_export_check_sec: int
    # Со скольких удалённых за раз сообщений считать это удалением всей
    # переписки (одно сводное уведомление вместо потока отдельных).
    bulk_delete_threshold: int
    # Уведомлять ли об изменениях сообщений в группах: off | group | dm.
    group_notify_edits: str = "off"
    # Необязательный адрес локального Telegram Bot API Server (до 2 ГБ на файл).
    telegram_api_url: str | None = None
    telegram_api_local: bool = True
    # Платный доступ через Platesh (PLATESH_URL, PLATESH_KEY, PLATESH_BOT в .env).
    # Пусто — бот бесплатный для всех, как раньше.
    platesh_url: str | None = None
    # Какие товары Platesh открывают бота (через запятую). Пусто — любой оплаченный.
    platesh_products: tuple[str, ...] = ()
    # Ответ на /paysupport — Telegram требует его от ботов, принимающих оплату Stars.
    paysupport_text: str = "По вопросам оплаты и возвратов напишите владельцу бота."

    def export_part_file_bytes(self) -> int:
        """Потолок размера одного HTML-файла (48 МБ для обычного Telegram API)."""
        if not self.telegram_api_url:
            return 48 * 1024 * 1024
        mb = min(max(48, self.export_media_mb * 2), 1900)
        return mb * 1024 * 1024


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on", "да"}


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "BOT_TOKEN не задан. Создайте бота у @BotFather и укажите токен в .env "
            "(смотрите .env.example)."
        )

    owner_raw = os.getenv("OWNER_ID", "").strip()
    owner_id = int(owner_raw) if owner_raw else None

    archive_raw = os.getenv("ARCHIVE_CHAT_ID", "").strip()
    archive_chat_id = int(archive_raw) if archive_raw else None

    telegram_api_url = os.getenv("TELEGRAM_API_URL", "").strip() or None
    telegram_api_local = _get_bool("TELEGRAM_API_LOCAL", True)

    try:
        export_media_mb = int(os.getenv("EXPORT_MEDIA_MB", "35").strip() or "35")
    except ValueError:
        export_media_mb = 35
    # На стандартном Telegram API один файл ограничен 50 МБ, поэтому в один HTML
    # помещается до ~35 МБ «сырых» медиа (с учётом base64 ≈47–48 МБ).
    # С локальным Bot API сервером порог одной части можно поднимать выше.
    part_media_cap = 500 if telegram_api_url else 35
    export_media_mb = max(0, min(export_media_mb, part_media_cap))

    def _get_int(name: str, default: int) -> int:
        try:
            return int(os.getenv(name, str(default)).strip() or default)
        except ValueError:
            return default

    export_max_parts = max(1, min(_get_int("EXPORT_MAX_PARTS", 20), 100))

    raw_group_notify = os.getenv("GROUP_NOTIFY_EDITS", "off").strip().lower()
    if raw_group_notify in {"1", "true", "yes", "on", "да", "group", "chat"}:
        group_notify_edits = "group"
    elif raw_group_notify in {"dm", "private", "subscribers", "лс"}:
        group_notify_edits = "dm"
    else:
        group_notify_edits = "off"

    return Config(
        bot_token=token,
        owner_id=owner_id,
        db_path=os.getenv("DB_PATH", "messages.db").strip() or "messages.db",
        notify_own_deletions=_get_bool("NOTIFY_OWN_DELETIONS", True),
        archive_chat_id=archive_chat_id,
        export_media_mb=export_media_mb,
        export_max_parts=export_max_parts,
        purge_after_export=_get_bool("PURGE_AFTER_EXPORT", False),
        auto_export_mb=max(0, _get_int("AUTO_EXPORT_MB", 0)),
        auto_export_check_sec=max(30, _get_int("AUTO_EXPORT_CHECK_SEC", 300)),
        bulk_delete_threshold=max(2, _get_int("BULK_DELETE_THRESHOLD", 5)),
        group_notify_edits=group_notify_edits,
        telegram_api_url=telegram_api_url,
        telegram_api_local=telegram_api_local,
        platesh_url=os.getenv("PLATESH_URL", "").strip() or None,
        platesh_products=tuple(
            p.strip() for p in os.getenv("PLATESH_PRODUCTS", "").split(",") if p.strip()
        ),
        paysupport_text=os.getenv("PAYSUPPORT_TEXT", "").strip()
        or "По вопросам оплаты и возвратов напишите владельцу бота.",
    )


# Поля, которые можно менять «на лету» (перечиткой .env без перезапуска).
# bot_token, db_path и telegram_api_url сюда НЕ входят — для них нужен рестарт.
_RELOADABLE = (
    # При включённом Platesh список тех, кто пользуется ботом без оплаты, собирается при запуске:
    # новый OWNER_ID освободит от оплаты только после перезапуска.
    "owner_id",
    "notify_own_deletions",
    "archive_chat_id",
    "export_media_mb",
    "export_max_parts",
    "purge_after_export",
    "auto_export_mb",
    "auto_export_check_sec",
    "bulk_delete_threshold",
    "group_notify_edits",
)


def reload_into(config: Config, dotenv_path: str | None = None) -> list[str]:
    """Перечитывает .env и обновляет «горячие» поля config на месте.

    Возвращает список изменившихся полей в виде ["name=value", ...].
    Токен и путь к БД не трогаются. Если .env временно некорректен
    (напр. нет токена) — пробрасывает исключение, вызывающий его гасит.
    dotenv_path — явный путь к .env (по умолчанию авто-поиск, как при старте).
    """
    load_dotenv(dotenv_path=dotenv_path, override=True)
    fresh = load_config()
    changed: list[str] = []
    for name in _RELOADABLE:
        new_value = getattr(fresh, name)
        if getattr(config, name) != new_value:
            setattr(config, name, new_value)
            changed.append(f"{name}={new_value}")
    return changed