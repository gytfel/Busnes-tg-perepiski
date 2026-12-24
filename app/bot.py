"""Точка входа: запуск бота в режиме long polling."""
from __future__ import annotations

import asyncio
import base64
import logging
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message, TelegramObject

from app import keyboards as kb
from app.config import Config, load_config, reload_into
from app.database import Database
from app.handlers import business, commands, groups
from app.maintenance import run_maintenance
from app.platesh_client import CALLBACK_PREFIX, PAYLOAD_PREFIX, PlateshClient, PlateshError
from app.utils import build_connect_guide, build_connect_markup, get_bot_username

logger = logging.getLogger(__name__)

# Как часто перечитывать .env для применения изменений на лету.
ENV_RELOAD_INTERVAL = 30


async def run_env_reloader(config: Config, interval: int = ENV_RELOAD_INTERVAL) -> None:
    """Периодически перечитывает .env и применяет «горячие» поля без рестарта."""
    while True:
        await asyncio.sleep(interval)
        try:
            changed = reload_into(config)
            if changed:
                logger.info("Перечитан .env, применено: %s", ", ".join(changed))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Не удалось перечитать .env (оставляю прежние значения)")


PAYWALL_PHOTO_B64 = Path(__file__).resolve().parent / "assets" / "paywall_photo.b64"


def _load_paywall_photo() -> bytes | None:
    try:
        raw = PAYWALL_PHOTO_B64.read_text(encoding="ascii")
        return base64.b64decode(raw)
    except Exception as exc:
        logger.warning("Не удалось загрузить фото пейволла: %s", exc)
        return None


PAYWALL_TEXT = (
    "🔒 <b>Доступ по подписке</b>\n\n"
    "<b>Активируйте доступ</b>\n"
    "После оплаты бот автоматически начнёт сохранять ваши диалоги "
    "Telegram Business и защитит переписку от удалений.\n\n"
    "<blockquote><b>Что входит в подписку:</b>\n"
    "• <b>Анти-удаление</b> — копии удалённых сообщений и медиа\n"
    "• <b>История правок</b> — сравнение «было / стало»\n"
    "• <b>Исчезающие файлы</b> — сохранение при ответе\n"
    "• <b>Архив чатов</b> — поиск и выгрузка в HTML</blockquote>\n\n"
    "<i>Выберите подходящий тариф ниже:</i>"
)
BUSINESS_PAYWALL_TEXT = (
    "🔒 <b>Доступ по подписке</b>\n\n"
    "<blockquote><b>Бот уже подключён</b>\n"
    "Запись переписки начнётся автоматически сразу после активации подписки. "
    "До оплаты сообщения не сохраняются.</blockquote>\n\n"
    "<i>Выберите подходящий тариф ниже:</i>"
)
METHOD_TEXT = (
    "<blockquote><b>Выберите способ оплаты</b>\n"
    "Доступ активируется автоматически сразу после подтверждения платежа.</blockquote>"
)
COIN_TEXT = (
    "<blockquote><b>Выберите монету для оплаты</b>\n"
    "Сумма пересчитается автоматически по текущему курсу CryptoBot.</blockquote>"
)


def connect_platesh(config: Config) -> PlateshClient | None:
    """Платный доступ через Platesh, если он настроен в .env (PLATESH_URL, PLATESH_KEY, PLATESH_BOT)."""
    if not config.platesh_url:
        logger.warning("PLATESH_URL не задан — платный доступ выключен, бот бесплатный для всех.")
        return None
    try:
        platesh = PlateshClient.from_env()
    except PlateshError as exc:
        # Не запускаемся бесплатно по ошибке: лучше понятная остановка, чем открытый доступ.
        logger.error(
            "Платный доступ настроен не полностью: %s. Исправь одной командой в папке бота: "
            "sudo bash connect_platesh.sh", exc,
        )
        raise SystemExit(1) from None
    logger.info("Платный доступ через Platesh включён (%s, бот «%s»)", platesh.base_url, platesh.bot)
    return platesh


class _TrackUserMiddleware(BaseMiddleware):
    """Запоминает пользователей из личных чатов (в т.ч. до срабатывания пейволла),
    чтобы при добавлении бота в группу находить подписчиков среди её участников."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is not None and not user.is_bot:
            if isinstance(event, Message):
                chat = event.chat
            elif isinstance(event, CallbackQuery) and event.message:
                chat = event.message.chat
            else:
                chat = None
            if chat is not None and chat.type == "private":
                db: Database = data["db"]
                await db.record_known_user(user.id)
        return await handler(event, data)


def build_dispatcher(db: Database, config: Config, platesh: PlateshClient | None) -> Dispatcher:
    # db, config и platesh доступны в хендлерах как аргументы через внедрение зависимостей.
    # MemoryStorage — для FSM (состояние ввода поискового запроса).
    dp = Dispatcher(storage=MemoryStorage(), db=db, config=config, platesh=platesh)
    tracker = _TrackUserMiddleware()
    dp.message.outer_middleware(tracker)
    dp.callback_query.outer_middleware(tracker)
    if platesh is not None:
        _paid_cache_limit = 5000
        awaiting_payment: set[int] = set()
        no_access_seen: set[int] = set()

        def _mark_user(bucket: set[int], uid: int) -> None:
            if len(bucket) >= _paid_cache_limit:
                bucket.clear()
            bucket.add(uid)

        async def _send_post_payment_guide(bot: Bot, user_id: int) -> None:
            try:
                conns = await db.list_connections(user_id)
                has_active = any(bool(c["is_enabled"]) for c in conns)
            except Exception as exc:
                logger.warning("Не удалось проверить подключение для %s после оплаты: %s", user_id, exc)
                has_active = False
            if has_active:
                text = (
                    "✅ <b>Подписка активирована!</b>\n\n"
                    "Бот уже подключён к вашему аккаунту и продолжает сохранять переписку."
                )
                try:
                    await bot.send_message(user_id, text, reply_markup=kb.main_menu())
                except Exception as exc:
                    logger.warning("Не удалось отправить подтверждение оплаты пользователю %s: %s", user_id, exc)
                return
            try:
                await bot.send_message(
                    user_id,
                    "✅ <b>Подписка активирована!</b>\n\nМеню управления открыто снизу 👇",
                    reply_markup=kb.main_menu(),
                )
            except Exception as exc:
                logger.warning("Не удалось вернуть меню после оплаты пользователю %s: %s", user_id, exc)
            username = await get_bot_username(bot)
            try:
                await bot.send_message(
                    user_id,
                    build_connect_guide(username),
                    reply_markup=build_connect_markup(username),
                )
            except Exception as exc:
                logger.warning("Не удалось отправить инструкцию после оплаты пользователю %s: %s", user_id, exc)

        class _TrackPayClickMiddleware(BaseMiddleware):
            async def __call__(
                self,
                handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                event: TelegramObject,
                data: dict[str, Any],
            ) -> Any:
                if (
                    isinstance(event, CallbackQuery)
                    and event.from_user is not None
                    and (event.data or "").startswith(f"{CALLBACK_PREFIX}pay:")
                ):
                    _mark_user(awaiting_payment, event.from_user.id)
                return await handler(event, data)

        class _BeforePaywallMiddleware(BaseMiddleware):
            async def __call__(
                self,
                handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                event: TelegramObject,
                data: dict[str, Any],
            ) -> Any:
                if (
                    not isinstance(event, Message)
                    or event.chat.type != "private"
                    or event.from_user is None
                    or event.business_connection_id is not None
                ):
                    return await handler(event, data)
                uid = event.from_user.id
                sp = event.successful_payment
                if sp is not None and sp.invoice_payload.startswith(PAYLOAD_PREFIX):
                    result = await handler(event, data)
                    awaiting_payment.discard(uid)
                    no_access_seen.discard(uid)
                    await _send_post_payment_guide(data["bot"], uid)
                    return result
                data["_passed_paywall"] = False
                result = await handler(event, data)
                if not data.get("_passed_paywall"):
                    _mark_user(no_access_seen, uid)
                return result

        class _AfterPaywallMiddleware(BaseMiddleware):
            async def __call__(
                self,
                handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                event: TelegramObject,
                data: dict[str, Any],
            ) -> Any:
                if (
                    not isinstance(event, Message)
                    or event.chat.type != "private"
                    or event.from_user is None
                    or event.business_connection_id is not None
                ):
                    return await handler(event, data)
                data["_passed_paywall"] = True
                if event.successful_payment is not None:
                    return await handler(event, data)
                parts = event.text.split() if event.text else []
                cmd = parts[0].split("@")[0].lower() if parts else ""
                if cmd == "/paysupport":
                    return await handler(event, data)
                uid = event.from_user.id
                just_guided = False
                if uid in awaiting_payment and uid in no_access_seen:
                    awaiting_payment.discard(uid)
                    no_access_seen.discard(uid)
                    await _send_post_payment_guide(data["bot"], uid)
                    just_guided = True
                result = await handler(event, data)
                if cmd == "/start" and not just_guided:
                    try:
                        conns = await db.list_connections(uid)
                        if not any(bool(c["is_enabled"]) for c in conns):
                            username = await get_bot_username(data["bot"])
                            await event.answer(
                                build_connect_guide(username),
                                reply_markup=build_connect_markup(username),
                            )
                    except Exception as exc:
                        logger.warning("Не удалось отправить инструкцию в /start пользователю %s: %s", uid, exc)
                return result

        dp.callback_query.outer_middleware(_TrackPayClickMiddleware())
        dp.message.outer_middleware(_BeforePaywallMiddleware())
        # Раньше остальных роутеров: подтверждение оплат Stars и кнопки «Оплатить»/«Продлить».
        dp.include_router(platesh.router(guard=False))
        # Без оплаты: в личке — предложение оплатить, бизнес-переписка не сохраняется.
        platesh.install_paywall(
            dp,
            products=config.platesh_products or None,
            # /help не пропускаем: он показывает всё меню бота — без подписки это выглядит как открытый доступ.
            allow_commands=("paysupport",),
            exempt_users=[config.owner_id] if config.owner_id else (),
            menu_buttons=(
                kb.BTN_STATUS,
                kb.BTN_SEARCH,
                kb.BTN_CHATS,
                kb.BTN_EXPORT,
                kb.BTN_LEGACY_EXPORT_CLEAR,
                kb.BTN_HELP,
                kb.BTN_CANCEL,
            ),
            text=PAYWALL_TEXT,
            business_text=BUSINESS_PAYWALL_TEXT,
            method_text=METHOD_TEXT,
            coin_text=COIN_TEXT,
            photo_bytes=_load_paywall_photo(),
            photo_filename="paywall.jpg",
        )
        dp.message.outer_middleware(_AfterPaywallMiddleware())
    dp.include_router(commands.router)
    dp.include_router(groups.router)
    dp.include_router(business.router)
    return dp


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    config = load_config()
    platesh = connect_platesh(config)
    if config.platesh_url and config.archive_chat_id and not config.owner_id:
        logger.warning(
            "ARCHIVE_CHAT_ID задан вместе с Platesh, но OWNER_ID не указан — "
            "архивный канал отключён, чтобы чужие переписки не утекали в него."
        )
    elif not config.platesh_url and not config.owner_id:
        logger.warning(
            "OWNER_ID не задан — бот привяжется к первому подключившемуся Business-аккаунту. "
            "Для большей безопасности укажите OWNER_ID в .env."
        )

    db = Database(config.db_path)
    await db.init()

    bot_kwargs: dict[str, Any] = {
        "token": config.bot_token,
        "default": DefaultBotProperties(parse_mode=ParseMode.HTML),
    }
    if config.telegram_api_url:
        bot_kwargs["session"] = AiohttpSession(
            api=TelegramAPIServer.from_base(
                config.telegram_api_url,
                is_local=config.telegram_api_local,
            )
        )
        logger.info(
            "Используется локальный Bot API (%s, is_local=%s)",
            config.telegram_api_url,
            config.telegram_api_local,
        )

    bot = Bot(**bot_kwargs)
    background: list[asyncio.Task] = []

    try:
        dp = build_dispatcher(db, config, platesh)

        # Явно подписываемся на все используемые типы апдейтов (Business, группы, команды).
        allowed_updates = dp.resolve_used_update_types()
        logger.info("Запуск polling. allowed_updates=%s", allowed_updates)

        me = await bot.get_me()
        logger.info("Бот @%s запущен (id=%s)", me.username, me.id)

        # Фоновые задачи: авто-выгрузка при приближении БД+медиа к лимиту и
        # перечитка .env для применения изменений без перезапуска.
        background = [
            asyncio.create_task(run_maintenance(bot, db, config, platesh)),
            asyncio.create_task(run_env_reloader(config)),
        ]

        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=allowed_updates)
    finally:
        for task in background:
            task.cancel()
        for task in background:
            try:
                await task
            except asyncio.CancelledError:
                pass
        await bot.session.close()
        await db.close()
        if platesh is not None:
            await platesh.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановлено.")
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if code == 0:
            logger.info("Остановлено.")
        sys.exit(code)
