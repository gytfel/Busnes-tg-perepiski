"""Экранные клавиатуры бота (кнопки вместо команд)."""
from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

# Тексты кнопок главного меню (по ним же ловим нажатия).
BTN_STATUS = "📊 Статус"
BTN_SEARCH = "🔍 Поиск"
BTN_CHATS = "💬 Чаты"
BTN_EXPORT = "📦 Экспорт"
BTN_HELP = "ℹ️ Помощь"
BTN_CANCEL = "❌ Отмена"
# Прежнее название кнопки экспорта с очисткой (поддержка старой кэшированной клавиатуры).
BTN_LEGACY_EXPORT_CLEAR = "🧹 Экспорт и очистка"

CB_CONFIRM_EXPORT_CLEAR = "cmd:confirm_export_clear"
CB_CONFIRM_EXPORT_BY_CHAT = "cmd:confirm_export_by_chat"
CB_CANCEL_EXPORT_CLEAR = "cmd:cancel_export_clear"
CB_GRP_CONFIRM_PREFIX = "grp:confirm_clear:"
CB_GRP_CANCEL_PREFIX = "grp:cancel_clear:"

CB_CHATS_PAGE_PREFIX = "chats:p:"
CB_CHATS_VIEW_PREFIX = "chats:v:"
CB_CHATS_ASK_CLEAR_PREFIX = "chats:c:"
CB_CHATS_CONFIRM_CLEAR_PREFIX = "chats:y:"
CB_CHATS_NOOP = "chats:noop"


def main_menu() -> ReplyKeyboardMarkup:
    """Постоянная клавиатура снизу с основными действиями."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_SEARCH)],
            [KeyboardButton(text=BTN_CHATS), KeyboardButton(text=BTN_EXPORT)],
            [KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выберите действие…",
    )


def chats_list_menu(
    chats: list[tuple[int, str, int]],
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    """Список сохранённых диалогов: (chat_id, title, msg_count) с постраничной навигацией."""
    rows: list[list[InlineKeyboardButton]] = []
    for chat_id, title, msg_count in chats:
        clean_title = " ".join(title.split()) or str(chat_id)
        if len(clean_title) > 28:
            clean_title = clean_title[:27].rstrip() + "…"
        rows.append([
            InlineKeyboardButton(
                text=f"💬 {clean_title} · {msg_count} сообщ.",
                callback_data=f"{CB_CHATS_VIEW_PREFIX}{chat_id}:{page}",
            )
        ])
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text="⬅️", callback_data=f"{CB_CHATS_PAGE_PREFIX}{page - 1}"
                )
            )
        nav.append(
            InlineKeyboardButton(
                text=f"{page + 1} / {total_pages}", callback_data=CB_CHATS_NOOP
            )
        )
        if page + 1 < total_pages:
            nav.append(
                InlineKeyboardButton(
                    text="➡️", callback_data=f"{CB_CHATS_PAGE_PREFIX}{page + 1}"
                )
            )
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chat_card_menu(chat_id: int, page: int) -> InlineKeyboardMarkup:
    """Кнопки карточки одного диалога (выгрузка с очисткой и возврат к списку)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🧹 Выгрузить и очистить чат",
                    callback_data=f"{CB_CHATS_ASK_CLEAR_PREFIX}{chat_id}:{page}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К списку",
                    callback_data=f"{CB_CHATS_PAGE_PREFIX}{page}",
                )
            ],
        ]
    )


def confirm_chat_clear_menu(chat_id: int, page: int) -> InlineKeyboardMarkup:
    """Кнопки подтверждения перед экспортом и очисткой одного диалога."""
    return confirm_export_clear_menu(
        confirm_data=f"{CB_CHATS_CONFIRM_CLEAR_PREFIX}{chat_id}",
        cancel_data=f"{CB_CHATS_VIEW_PREFIX}{chat_id}:{page}",
    )


def cancel_menu() -> ReplyKeyboardMarkup:
    """Клавиатура во время ввода поискового запроса."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
        input_field_placeholder="Введите текст для поиска…",
    )


def export_mode_menu() -> InlineKeyboardMarkup:
    """Выбор формата экспорта с очисткой: одним файлом или по файлу на чат."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📄 Одним файлом",
                    callback_data=CB_CONFIRM_EXPORT_CLEAR,
                )
            ],
            [
                InlineKeyboardButton(
                    text="🗂 По файлу на чат",
                    callback_data=CB_CONFIRM_EXPORT_BY_CHAT,
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=CB_CANCEL_EXPORT_CLEAR,
                )
            ],
        ]
    )


def confirm_export_clear_menu(
    confirm_data: str = CB_CONFIRM_EXPORT_CLEAR,
    cancel_data: str = CB_CANCEL_EXPORT_CLEAR,
) -> InlineKeyboardMarkup:
    """Кнопки подтверждения перед экспортом с удалением данных."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, экспортировать и очистить",
                    callback_data=confirm_data,
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=cancel_data,
                )
            ],
        ]
    )


def confirm_group_export_clear_menu(caller_id: int) -> InlineKeyboardMarkup:
    """Кнопки подтверждения очистки переписки группы (привязаны к инициатору)."""
    return confirm_export_clear_menu(
        confirm_data=f"{CB_GRP_CONFIRM_PREFIX}{caller_id}",
        cancel_data=f"{CB_GRP_CANCEL_PREFIX}{caller_id}",
    )
