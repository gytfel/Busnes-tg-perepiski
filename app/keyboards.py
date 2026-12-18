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
BTN_EXPORT_CLEAR = "🧹 Экспорт и очистка"
BTN_HELP = "ℹ️ Помощь"
BTN_CANCEL = "❌ Отмена"

CB_CONFIRM_EXPORT_CLEAR = "cmd:confirm_export_clear"
CB_CANCEL_EXPORT_CLEAR = "cmd:cancel_export_clear"


def main_menu() -> ReplyKeyboardMarkup:
    """Постоянная клавиатура снизу с основными действиями."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_SEARCH)],
            [KeyboardButton(text=BTN_EXPORT), KeyboardButton(text=BTN_EXPORT_CLEAR)],
            [KeyboardButton(text=BTN_HELP)],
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


def confirm_export_clear_menu() -> InlineKeyboardMarkup:
    """Кнопки подтверждения перед экспортом с удалением данных."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, экспортировать и очистить",
                    callback_data=CB_CONFIRM_EXPORT_CLEAR,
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
