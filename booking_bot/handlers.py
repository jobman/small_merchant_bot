from __future__ import annotations

import logging
from datetime import datetime, timedelta

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.chat_action import ChatActionSender

from .agent import GeminiAgent
from .config import Settings
from .domain import AgentReply, Appointment, BookingError, ToolEffect
from .keyboards import (
    BOOK,
    FREE_TIME,
    HELP,
    MY_APPOINTMENTS,
    OWNER_APPOINTMENTS,
    OWNER_HOURS,
    OWNER_SCHEDULE,
    OWNER_SERVICES,
    PRICE,
    appointments_keyboard,
    date_keyboard,
    main_keyboard,
    manage_services_keyboard,
    service_actions_keyboard,
    service_selection_keyboard,
    slots_keyboard,
)
from .repository import Repository, local_day_bounds
from .schedule import ScheduleImageRenderer, ScheduleService, WEEKDAYS_RU


logger = logging.getLogger(__name__)
router = Router()


class BookingStates(StatesGroup):
    selecting_services = State()
    selecting_date = State()
    selecting_slot = State()


class ServiceStates(StatesGroup):
    add_name = State()
    add_price = State()
    add_duration = State()
    edit_value = State()


def is_owner(user_id: int, settings: Settings) -> bool:
    return user_id in settings.owner_ids


def appointment_text(item: Appointment, owner_view: bool = False) -> str:
    client = f"{item.client_name}\n" if owner_view else ""
    status = (
        "\nНужно выбрать другое время."
        if item.status == "reschedule_requested"
        else ""
    )
    return (
        f"{client}{item.starts_at.strftime('%d.%m.%Y %H:%M')}"
        f"–{item.ends_at.strftime('%H:%M')}\n"
        f"{item.services_text}\n"
        f"Стоимость: {item.total_price_cents / 100:.2f} грн{status}"
    )


async def send_schedule(
    bot: Bot,
    chat_id: int,
    renderer: ScheduleImageRenderer,
    from_day,
    *,
    owner_view: bool,
    caption: str = "Свободное время выделено зелёным.",
) -> None:
    image = await renderer.render(from_day, days=7, owner_view=owner_view)
    await bot.send_photo(
        chat_id,
        BufferedInputFile(image.getvalue(), filename="schedule.png"),
        caption=caption,
    )


async def dispatch_effects(
    bot: Bot,
    effects: list[ToolEffect],
    renderer: ScheduleImageRenderer,
    settings: Settings,
) -> None:
    for effect in effects:
        try:
            if effect.kind == "message":
                await bot.send_message(effect.chat_id, effect.text)
            elif effect.kind == "schedule" and effect.schedule_date:
                await send_schedule(
                    bot,
                    effect.chat_id,
                    renderer,
                    datetime.fromisoformat(effect.schedule_date).date(),
                    owner_view=effect.chat_id in settings.owner_ids,
                    caption=effect.text,
                )
        except Exception:
            logger.exception("Could not dispatch effect to chat %s", effect.chat_id)


async def notify_owners(
    bot: Bot, settings: Settings, text: str, exclude: int | None = None
) -> None:
    for owner_id in settings.owner_ids:
        if owner_id == exclude:
            continue
        try:
            await bot.send_message(owner_id, text)
        except Exception:
            logger.exception("Could not notify owner %s", owner_id)


@router.message(CommandStart())
async def start(message: Message, repository: Repository, settings: Settings) -> None:
    if not message.from_user:
        return
    await repository.upsert_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    role = "владельца" if is_owner(message.from_user.id, settings) else "клиента"
    await message.answer(
        "Здравствуйте! Я помогу посмотреть прайс и свободное время, "
        "записаться, перенести или отменить запись.\n\n"
        "Можно пользоваться кнопками, писать обычным текстом или отправлять "
        f"голосовые сообщения. Открыто меню {role}.",
        reply_markup=main_keyboard(is_owner(message.from_user.id, settings)),
    )


@router.message(Command("myid"))
async def my_id(message: Message) -> None:
    if message.from_user:
        await message.answer(f"Ваш Telegram ID: {message.from_user.id}")


@router.message(Command("reset"))
async def reset_conversation(
    message: Message,
    repository: Repository,
) -> None:
    if not message.from_user:
        return
    await repository.clear_conversation(message.from_user.id)
    await message.answer("Контекст разговора очищен. Начнём заново.")


@router.message(F.contact)
async def save_contact(message: Message, repository: Repository) -> None:
    if not message.from_user or not message.contact:
        return
    if message.contact.user_id not in (None, message.from_user.id):
        await message.answer("Пожалуйста, отправьте собственный контакт.")
        return
    await repository.upsert_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
        message.contact.phone_number,
    )
    await message.answer("Номер телефона сохранён.")


@router.message(F.text == PRICE)
async def price_list(message: Message, repository: Repository) -> None:
    services = await repository.list_services()
    if not services:
        await message.answer("Прайс-лист пока пуст.")
        return
    lines = ["Прайс-лист (цены в гривнах):"]
    lines.extend(
        f"• {item.name} — {item.price} · {item.duration_minutes} мин."
        for item in services
    )
    await message.answer("\n".join(lines))


@router.message(F.text == FREE_TIME)
async def free_time(
    message: Message,
    renderer: ScheduleImageRenderer,
    settings: Settings,
) -> None:
    if not message.from_user:
        return
    await send_schedule(
        message.bot,
        message.chat.id,
        renderer,
        datetime.now(settings.tz).date(),
        owner_view=is_owner(message.from_user.id, settings),
    )


@router.message(F.text == BOOK)
async def booking_start(
    message: Message, state: FSMContext, repository: Repository
) -> None:
    services = await repository.list_services()
    if not services:
        await message.answer("Пока нет доступных услуг. Попробуйте позже.")
        return
    await state.set_state(BookingStates.selecting_services)
    await state.set_data({"service_ids": [], "mode": "book"})
    await message.answer(
        "Выберите одну или несколько услуг:",
        reply_markup=service_selection_keyboard(services, set()),
    )


@router.callback_query(
    BookingStates.selecting_services, F.data.startswith("pick_service:")
)
async def select_service(
    callback: CallbackQuery,
    state: FSMContext,
    repository: Repository,
) -> None:
    service_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    selected = set(data.get("service_ids", []))
    if service_id in selected:
        selected.remove(service_id)
    else:
        selected.add(service_id)
    await state.update_data(service_ids=list(selected))
    services = await repository.list_services()
    if callback.message:
        await callback.message.edit_reply_markup(
            reply_markup=service_selection_keyboard(services, selected)
        )
    await callback.answer()


@router.callback_query(
    BookingStates.selecting_services, F.data == "services_done"
)
async def services_done(
    callback: CallbackQuery,
    state: FSMContext,
    schedule: ScheduleService,
    settings: Settings,
) -> None:
    data = await state.get_data()
    service_ids = data.get("service_ids", [])
    if not service_ids:
        await callback.answer("Выберите хотя бы одну услугу.", show_alert=True)
        return
    dates = await schedule.dates_with_slots(
        datetime.now(settings.tz).date(),
        min(settings.booking_days_ahead, 30),
        service_ids,
        exclude_appointment_id=data.get("appointment_id"),
    )
    if not dates:
        await callback.answer("Свободных дат пока нет.", show_alert=True)
        return
    await state.set_state(BookingStates.selecting_date)
    if callback.message:
        await callback.message.edit_text(
            "Выберите дату:",
            reply_markup=date_keyboard(dates[:20]),
        )
    await callback.answer()


@router.callback_query(BookingStates.selecting_date, F.data.startswith("pick_date:"))
async def select_date(
    callback: CallbackQuery,
    state: FSMContext,
    schedule: ScheduleService,
) -> None:
    selected_date = callback.data.split(":", 1)[1]
    data = await state.get_data()
    slots = await schedule.available_slots(
        datetime.fromisoformat(selected_date).date(),
        data["service_ids"],
        exclude_appointment_id=data.get("appointment_id"),
    )
    if not slots:
        await callback.answer("На эту дату слотов уже нет.", show_alert=True)
        return
    await state.update_data(selected_date=selected_date)
    await state.set_state(BookingStates.selecting_slot)
    if callback.message:
        await callback.message.edit_text(
            f"Выберите время на {datetime.fromisoformat(selected_date).strftime('%d.%m')}:",
            reply_markup=slots_keyboard(slots),
        )
    await callback.answer()


@router.callback_query(BookingStates.selecting_slot, F.data.startswith("pick_slot:"))
async def select_slot(
    callback: CallbackQuery,
    state: FSMContext,
    repository: Repository,
    settings: Settings,
) -> None:
    if not callback.from_user:
        return
    data = await state.get_data()
    starts_at = datetime.strptime(
        callback.data.split(":", 1)[1], "%Y%m%dT%H%M"
    ).replace(tzinfo=settings.tz)
    try:
        if data.get("mode") == "reschedule":
            item = await repository.reschedule_appointment(
                data["appointment_id"],
                starts_at,
                actor_client_id=None
                if data.get("owner_action")
                else callback.from_user.id,
            )
            text = "Запись перенесена:\n" + appointment_text(item)
            if data.get("owner_action"):
                await callback.bot.send_message(
                    item.client_id,
                    "Владелец перенёс вашу запись:\n" + appointment_text(item),
                )
            else:
                await notify_owners(
                    callback.bot,
                    settings,
                    f"{item.client_name} перенёс(ла) запись:\n"
                    + appointment_text(item),
                )
        else:
            item = await repository.create_appointment(
                callback.from_user.id, starts_at, data["service_ids"]
            )
            text = "Вы записаны:\n" + appointment_text(item)
            await notify_owners(
                callback.bot,
                settings,
                "Новая запись!\n"
                f"{appointment_text(item, owner_view=True)}\n"
                f"Номер записи: {item.id}",
            )
    except BookingError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await state.clear()
    if callback.message:
        await callback.message.edit_text(text)
    await callback.answer("Готово")


@router.callback_query(F.data == "slots_back")
async def slots_back(
    callback: CallbackQuery,
    state: FSMContext,
    schedule: ScheduleService,
    settings: Settings,
) -> None:
    data = await state.get_data()
    dates = await schedule.dates_with_slots(
        datetime.now(settings.tz).date(),
        min(settings.booking_days_ahead, 30),
        data["service_ids"],
        exclude_appointment_id=data.get("appointment_id"),
    )
    await state.set_state(BookingStates.selecting_date)
    if callback.message:
        await callback.message.edit_text(
            "Выберите дату:", reply_markup=date_keyboard(dates[:20])
        )
    await callback.answer()


@router.callback_query(F.data == "flow_cancel")
async def flow_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if callback.message:
        await callback.message.edit_text("Действие отменено.")
    await callback.answer()


@router.message(F.text == MY_APPOINTMENTS)
async def my_appointments(
    message: Message,
    repository: Repository,
    settings: Settings,
) -> None:
    if not message.from_user:
        return
    now = datetime.now(settings.tz)
    items = await repository.list_appointments(
        now,
        now + timedelta(days=365),
        client_id=message.from_user.id,
    )
    if not items:
        await message.answer("У вас нет будущих записей.")
        return
    await message.answer(
        "Ваши записи:",
        reply_markup=appointments_keyboard(items, owner_view=False),
    )


@router.callback_query(F.data.startswith("cancel_appointment:"))
async def cancel_appointment(
    callback: CallbackQuery,
    repository: Repository,
    settings: Settings,
) -> None:
    _, mode, raw_id = callback.data.split(":")
    appointment_id = int(raw_id)
    owner_action = mode == "owner"
    if owner_action and callback.from_user.id not in settings.owner_ids:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    try:
        item = await repository.cancel_appointment(
            appointment_id,
            actor_client_id=None if owner_action else callback.from_user.id,
        )
    except BookingError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    if owner_action:
        await callback.bot.send_message(
            item.client_id,
            "Владелец отменил вашу запись:\n" + appointment_text(item),
        )
    else:
        await notify_owners(
            callback.bot,
            settings,
            f"{item.client_name} отменил(а) запись:\n"
            + appointment_text(item),
        )
    if callback.message:
        await callback.message.edit_text("Запись отменена:\n" + appointment_text(item))
    await callback.answer("Запись отменена")


@router.callback_query(F.data.startswith("reschedule:"))
async def reschedule_start(
    callback: CallbackQuery,
    state: FSMContext,
    repository: Repository,
    schedule: ScheduleService,
    settings: Settings,
) -> None:
    _, mode, raw_id = callback.data.split(":")
    owner_action = mode == "owner"
    if owner_action and callback.from_user.id not in settings.owner_ids:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    item = await repository.get_appointment(int(raw_id))
    if not owner_action and item.client_id != callback.from_user.id:
        await callback.answer("Можно переносить только свои записи.", show_alert=True)
        return
    dates = await schedule.dates_with_slots(
        datetime.now(settings.tz).date(),
        min(settings.booking_days_ahead, 30),
        item.service_ids,
        exclude_appointment_id=item.id,
    )
    await state.set_state(BookingStates.selecting_date)
    await state.set_data(
        {
            "mode": "reschedule",
            "appointment_id": item.id,
            "service_ids": item.service_ids,
            "owner_action": owner_action,
        }
    )
    if callback.message:
        await callback.message.edit_text(
            "Выберите новую дату:", reply_markup=date_keyboard(dates[:20])
        )
    await callback.answer()


@router.message(F.text == OWNER_APPOINTMENTS)
async def owner_appointments(
    message: Message,
    repository: Repository,
    settings: Settings,
) -> None:
    if not message.from_user or not is_owner(message.from_user.id, settings):
        return
    now = datetime.now(settings.tz)
    items = await repository.list_appointments(now, now + timedelta(days=30))
    if not items:
        await message.answer("На ближайшие 30 дней записей нет.")
        return
    await message.answer(
        "Ближайшие записи:",
        reply_markup=appointments_keyboard(items[:30], owner_view=True),
    )


@router.message(F.text == OWNER_SCHEDULE)
async def owner_schedule(
    message: Message,
    renderer: ScheduleImageRenderer,
    settings: Settings,
) -> None:
    if not message.from_user or not is_owner(message.from_user.id, settings):
        return
    await send_schedule(
        message.bot,
        message.chat.id,
        renderer,
        datetime.now(settings.tz).date(),
        owner_view=True,
        caption="График владельца. В занятых ячейках указаны клиенты.",
    )


async def send_service_management(
    message: Message, repository: Repository
) -> None:
    services = await repository.list_services(include_inactive=True)
    await message.answer(
        "Управление прайс-листом:",
        reply_markup=manage_services_keyboard(services),
    )


@router.message(F.text == OWNER_SERVICES)
async def owner_services(
    message: Message,
    repository: Repository,
    settings: Settings,
) -> None:
    if message.from_user and is_owner(message.from_user.id, settings):
        await send_service_management(message, repository)


@router.callback_query(F.data == "services_manage_back")
async def services_manage_back(
    callback: CallbackQuery,
    repository: Repository,
    settings: Settings,
) -> None:
    if callback.from_user.id not in settings.owner_ids:
        return
    services = await repository.list_services(include_inactive=True)
    if callback.message:
        await callback.message.edit_text(
            "Управление прайс-листом:",
            reply_markup=manage_services_keyboard(services),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("manage_service:"))
async def manage_service(
    callback: CallbackQuery,
    repository: Repository,
    settings: Settings,
) -> None:
    if callback.from_user.id not in settings.owner_ids:
        return
    service_id = int(callback.data.split(":")[-1])
    services = await repository.list_services(include_inactive=True)
    item = next((service for service in services if service.id == service_id), None)
    if item is None:
        await callback.answer("Услуга не найдена.", show_alert=True)
        return
    if callback.message:
        await callback.message.edit_text(
            f"{item.name}\nЦена: {item.price}\n"
            f"Длительность: {item.duration_minutes} мин.\n"
            f"В прайсе: {'да' if item.active else 'нет'}",
            reply_markup=service_actions_keyboard(item.id, item.active),
        )
    await callback.answer()


@router.callback_query(F.data == "add_service")
async def add_service_start(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    if callback.from_user.id not in settings.owner_ids:
        return
    await state.set_state(ServiceStates.add_name)
    if callback.message:
        await callback.message.answer("Введите название новой услуги:")
    await callback.answer()


@router.message(ServiceStates.add_name)
async def add_service_name(message: Message, state: FSMContext) -> None:
    await state.update_data(service_name=(message.text or "").strip())
    await state.set_state(ServiceStates.add_price)
    await message.answer("Введите цену в гривнах, например 750 или 750.50:")


@router.message(ServiceStates.add_price)
async def add_service_price(message: Message, state: FSMContext) -> None:
    try:
        price = float((message.text or "").replace(",", "."))
        if price < 0:
            raise ValueError
    except ValueError:
        await message.answer("Нужна неотрицательная цена числом.")
        return
    await state.update_data(service_price=price)
    await state.set_state(ServiceStates.add_duration)
    await message.answer("Введите длительность в минутах:")


@router.message(ServiceStates.add_duration)
async def add_service_duration(
    message: Message,
    state: FSMContext,
    repository: Repository,
) -> None:
    try:
        duration = int(message.text or "")
        if duration <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Длительность должна быть целым числом больше нуля.")
        return
    data = await state.get_data()
    item = await repository.add_service(
        data["service_name"],
        round(data["service_price"] * 100),
        duration,
    )
    await state.clear()
    await message.answer(
        f"Услуга добавлена: {item.name}, {item.price}, "
        f"{item.duration_minutes} мин."
    )
    await send_service_management(message, repository)


@router.callback_query(F.data.startswith("edit_service:"))
async def edit_service_start(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    if callback.from_user.id not in settings.owner_ids:
        return
    _, field, raw_id = callback.data.split(":")
    prompts = {
        "name": "Введите новое название:",
        "price": "Введите новую цену в гривнах:",
        "duration": "Введите новую длительность в минутах:",
    }
    await state.set_state(ServiceStates.edit_value)
    await state.set_data({"service_id": int(raw_id), "field": field})
    if callback.message:
        await callback.message.answer(prompts[field])
    await callback.answer()


@router.message(ServiceStates.edit_value)
async def edit_service_value(
    message: Message,
    state: FSMContext,
    repository: Repository,
) -> None:
    data = await state.get_data()
    field = data["field"]
    try:
        if field == "name":
            item = await repository.update_service(
                data["service_id"], name=(message.text or "").strip()
            )
        elif field == "price":
            price = float((message.text or "").replace(",", "."))
            item = await repository.update_service(
                data["service_id"], price_cents=round(price * 100)
            )
        else:
            item = await repository.update_service(
                data["service_id"], duration_minutes=int(message.text or "")
            )
    except (ValueError, BookingError) as exc:
        await message.answer(f"Не удалось изменить услугу: {exc}")
        return
    await state.clear()
    await message.answer(
        f"Сохранено: {item.name}, {item.price}, {item.duration_minutes} мин."
    )
    await send_service_management(message, repository)


@router.callback_query(F.data.startswith("toggle_service:"))
async def toggle_service(
    callback: CallbackQuery,
    repository: Repository,
    settings: Settings,
) -> None:
    if callback.from_user.id not in settings.owner_ids:
        return
    _, raw_id, raw_active = callback.data.split(":")
    item = await repository.update_service(
        int(raw_id), active=bool(int(raw_active))
    )
    if callback.message:
        await callback.message.edit_text(
            f"{item.name}\nЦена: {item.price}\n"
            f"Длительность: {item.duration_minutes} мин.\n"
            f"В прайсе: {'да' if item.active else 'нет'}",
            reply_markup=service_actions_keyboard(item.id, item.active),
        )
    await callback.answer("Сохранено")


@router.message(F.text == OWNER_HOURS)
async def owner_hours(
    message: Message,
    repository: Repository,
    settings: Settings,
) -> None:
    if not message.from_user or not is_owner(message.from_user.id, settings):
        return
    hours = await repository.get_working_hours()
    lines = ["Рабочие часы:"]
    for item in hours:
        value = (
            f"{item.start_time}–{item.end_time}" if item.is_working else "выходной"
        )
        lines.append(f"• {WEEKDAYS_RU[item.weekday]}: {value}")
    lines.append(
        "\nЧтобы изменить, напишите или скажите, например: "
        "«По пятницам работаю с 10 до 17» или «В воскресенье выходной»."
    )
    await message.answer("\n".join(lines))


@router.message(F.text == HELP)
async def help_message(message: Message) -> None:
    await message.answer(
        "Можно написать или сказать голосом:\n"
        "• «Покажи прайс»\n"
        "• «Когда есть два часа в пятницу?»\n"
        "• «Запиши меня на маникюр завтра в 14:00»\n"
        "• «Перенеси мою запись на субботу»\n"
        "• «Отмени мою запись»\n\n"
        "Владелец также может сказать: «В эту пятницу не работаю, "
        "уведомь записанных клиентов»."
    )


async def handle_agent_reply(
    message: Message,
    reply: AgentReply,
    renderer: ScheduleImageRenderer,
    settings: Settings,
) -> None:
    await message.answer(reply.text)
    await dispatch_effects(message.bot, reply.effects, renderer, settings)


@router.message(F.voice)
async def voice_message(
    message: Message,
    agent: GeminiAgent,
    renderer: ScheduleImageRenderer,
    settings: Settings,
) -> None:
    if not message.from_user or not message.voice:
        return
    if message.voice.duration > 180:
        await message.answer("Голосовое сообщение должно быть не длиннее 3 минут.")
        return
    async with ChatActionSender.typing(
        chat_id=message.chat.id,
        bot=message.bot,
        interval=4.0,
    ):
        try:
            audio = await message.bot.download(message.voice)
            if audio is None:
                raise BookingError("Не удалось скачать голосовое сообщение.")
            transcript = await agent.transcribe(
                audio.getvalue(),
                message.voice.mime_type or "audio/ogg",
            )
            await message.answer(f"Распознано: «{transcript}»")
            reply = await agent.respond(message.from_user.id, transcript)
            await handle_agent_reply(message, reply, renderer, settings)
        except BookingError as exc:
            await message.answer(str(exc))
        except Exception:
            logger.exception("Voice processing failed")
            await message.answer(
                "Не удалось обработать голосовое сообщение. Попробуйте текстом."
            )


@router.message(F.text)
async def natural_language(
    message: Message,
    agent: GeminiAgent,
    renderer: ScheduleImageRenderer,
    settings: Settings,
) -> None:
    if not message.from_user or not message.text:
        return
    async with ChatActionSender.typing(
        chat_id=message.chat.id,
        bot=message.bot,
        interval=4.0,
    ):
        try:
            reply = await agent.respond(message.from_user.id, message.text)
            await handle_agent_reply(message, reply, renderer, settings)
        except Exception:
            logger.exception("Agent request failed")
            await message.answer(
                "Не удалось обработать запрос. "
                "Попробуйте ещё раз или используйте кнопки."
            )


@router.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery) -> None:
    await callback.answer()
