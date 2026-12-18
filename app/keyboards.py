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
BTN_EXPORT = "📦 Экспорт"
BTN_HELP = "ℹ️ Помощь"
BTN_CANCEL = "❌ Отмена"
# Прежнее название кнопки экспорта с очисткой (поддержка старой кэшированной клавиатуры).
BTN_LEGACY_EXPORT_CLEAR = "🧹 Экспорт и очистка"

CB_CONFIRM_EXPORT_CLEAR = "cmd:confirm_export_clear"
CB_CANCEL_EXPORT_CLEAR = "cmd:cancel_export_clear"
CB_GRP_CONFIRM_PREFIX = "grp:confirm_clear:"
CB_GRP_CANCEL_PREFIX = "grp:cancel_clear:"


def main_menu() -> ReplyKeyboardMarkup:
    """Постоянная клавиатура снизу с основными действиями."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_SEARCH)],
            [KeyboardButton(text=BTN_EXPORT), KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выберите действие…",
    )


def cancel_menu() -> ReplyKeyboardMarkup:
    """Клавиатура во время ввода поискового запроса."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
        input_field_placeholder="Введите текст для поиска…",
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
