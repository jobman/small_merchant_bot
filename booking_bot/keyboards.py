from __future__ import annotations

from datetime import date, datetime

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .domain import Appointment, Service
from .schedule import WEEKDAYS_SHORT_RU


PRICE = "📋 Прайс"
FREE_TIME = "🗓 Свободное время"
BOOK = "✍️ Записаться"
MY_APPOINTMENTS = "📌 Мои записи"
HELP = "🎙 Как пользоваться"
OWNER_APPOINTMENTS = "👑 Записи клиентов"
OWNER_SCHEDULE = "🖼 График"
OWNER_SERVICES = "⚙️ Услуги"
OWNER_HOURS = "🕒 Рабочие часы"


def main_keyboard(is_owner: bool) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=PRICE), KeyboardButton(text=FREE_TIME)],
        [KeyboardButton(text=BOOK), KeyboardButton(text=MY_APPOINTMENTS)],
        [KeyboardButton(text=HELP)],
    ]
    if is_owner:
        rows.extend(
            [
                [
                    KeyboardButton(text=OWNER_APPOINTMENTS),
                    KeyboardButton(text=OWNER_SCHEDULE),
                ],
                [
                    KeyboardButton(text=OWNER_SERVICES),
                    KeyboardButton(text=OWNER_HOURS),
                ],
            ]
        )
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def service_selection_keyboard(
    services: list[Service], selected_ids: set[int]
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for service in services:
        selected = "✓ " if service.id in selected_ids else ""
        builder.button(
            text=f"{selected}{service.name} · {service.price}",
            callback_data=f"pick_service:{service.id}",
        )
    builder.adjust(1)
    builder.row(
        InlineKeyboardButton(text="Продолжить", callback_data="services_done"),
        InlineKeyboardButton(text="Отмена", callback_data="flow_cancel"),
    )
    return builder.as_markup()


def date_keyboard(dates: list[tuple[date, int]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for day, count in dates:
        builder.button(
            text=(
                f"{WEEKDAYS_SHORT_RU[day.weekday()]} "
                f"{day.strftime('%d.%m')} · {count}"
            ),
            callback_data=f"pick_date:{day.isoformat()}",
        )
    builder.adjust(2)
    builder.row(InlineKeyboardButton(text="Отмена", callback_data="flow_cancel"))
    return builder.as_markup()


def slots_keyboard(slots: list[datetime]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for slot in slots:
        builder.button(
            text=slot.strftime("%H:%M"),
            callback_data=f"pick_slot:{slot.strftime('%Y%m%dT%H%M')}",
        )
    builder.adjust(3)
    builder.row(InlineKeyboardButton(text="Назад к датам", callback_data="slots_back"))
    return builder.as_markup()


def appointments_keyboard(
    appointments: list[Appointment], *, owner_view: bool
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in appointments:
        prefix = f"{item.client_name} · " if owner_view else ""
        builder.row(
            InlineKeyboardButton(
                text=(
                    f"{prefix}{item.starts_at.strftime('%d.%m %H:%M')} "
                    f"· {item.services_text}"
                ),
                callback_data="noop",
            )
        )
        mode = "owner" if owner_view else "client"
        builder.row(
            InlineKeyboardButton(
                text="Перенести",
                callback_data=f"reschedule:{mode}:{item.id}",
            ),
            InlineKeyboardButton(
                text="Отменить",
                callback_data=f"cancel_appointment:{mode}:{item.id}",
            ),
        )
    return builder.as_markup()


def manage_services_keyboard(services: list[Service]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for service in services:
        status = "" if service.active else " [скрыта]"
        builder.button(
            text=f"{service.name} · {service.price}{status}",
            callback_data=f"manage_service:{service.id}",
        )
    builder.adjust(1)
    builder.row(
        InlineKeyboardButton(text="Добавить услугу", callback_data="add_service")
    )
    return builder.as_markup()


def service_actions_keyboard(service_id: int, active: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="Название", callback_data=f"edit_service:name:{service_id}"
        ),
        InlineKeyboardButton(
            text="Цена", callback_data=f"edit_service:price:{service_id}"
        ),
        InlineKeyboardButton(
            text="Длительность",
            callback_data=f"edit_service:duration:{service_id}",
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="Вернуть в прайс" if not active else "Удалить из прайса",
            callback_data=f"toggle_service:{service_id}:{int(not active)}",
        ),
        InlineKeyboardButton(text="Назад", callback_data="services_manage_back"),
    )
    return builder.as_markup()

