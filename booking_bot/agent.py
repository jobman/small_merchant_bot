from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from google import genai
from google.genai import types

from .domain import AgentReply, Appointment, BookingError, ToolEffect
from .repository import Repository, local_day_bounds
from .schedule import ScheduleService, WEEKDAYS_RU


def money(cents: int) -> str:
    return f"{cents / 100:.2f} грн"


def appointment_data(item: Appointment, include_client: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": item.id,
        "date": item.starts_at.strftime("%Y-%m-%d"),
        "start": item.starts_at.strftime("%H:%M"),
        "end": item.ends_at.strftime("%H:%M"),
        "services": item.service_names,
        "price": money(item.total_price_cents),
        "status": item.status,
    }
    if include_client:
        result["client_name"] = item.client_name
        result["client_telegram_id"] = item.client_id
    return result


def function(
    name: str,
    description: str,
    properties: dict[str, dict[str, Any]] | None = None,
    required: list[str] | None = None,
) -> types.FunctionDeclaration:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
    }
    if required:
        schema["required"] = required
    return types.FunctionDeclaration(
        name=name,
        description=description,
        parameters_json_schema=schema,
    )


COMMON_FUNCTIONS = [
    function("list_services", "Получить актуальный прайс-лист и ID услуг."),
    function(
        "get_available_slots",
        "Получить свободные слоты на конкретную дату для выбранных услуг.",
        {
            "date": {
                "type": "string",
                "description": "Дата в формате YYYY-MM-DD.",
            },
            "service_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "ID выбранных услуг.",
            },
        },
        ["date", "service_ids"],
    ),
    function(
        "show_schedule",
        "Отправить пользователю картинку расписания на несколько дней.",
        {
            "from_date": {
                "type": "string",
                "description": "Первая дата в формате YYYY-MM-DD.",
            },
            "days": {
                "type": "integer",
                "description": "Количество дней, от 1 до 14.",
            },
        },
        ["from_date"],
    ),
]

CLIENT_FUNCTIONS = [
    function(
        "book_appointment",
        "Создать запись текущего клиента.",
        {
            "start_at": {
                "type": "string",
                "description": "Локальные дата и время YYYY-MM-DDTHH:MM.",
            },
            "service_ids": {
                "type": "array",
                "items": {"type": "integer"},
            },
            "notes": {"type": "string"},
        },
        ["start_at", "service_ids"],
    ),
    function("list_my_appointments", "Получить будущие записи текущего клиента."),
    function(
        "cancel_my_appointment",
        "Отменить запись текущего клиента.",
        {"appointment_id": {"type": "integer"}},
        ["appointment_id"],
    ),
    function(
        "reschedule_my_appointment",
        "Перенести запись текущего клиента.",
        {
            "appointment_id": {"type": "integer"},
            "new_start_at": {
                "type": "string",
                "description": "Локальные дата и время YYYY-MM-DDTHH:MM.",
            },
        },
        ["appointment_id", "new_start_at"],
    ),
]

OWNER_FUNCTIONS = [
    function(
        "list_appointments",
        "Получить записи всех клиентов за указанный день.",
        {
            "date": {
                "type": "string",
                "description": "Дата YYYY-MM-DD.",
            }
        },
        ["date"],
    ),
    function(
        "cancel_appointment",
        "Отменить любую запись и уведомить клиента.",
        {
            "appointment_id": {"type": "integer"},
            "reason": {"type": "string"},
        },
        ["appointment_id"],
    ),
    function(
        "reschedule_appointment",
        "Перенести любую запись и уведомить клиента.",
        {
            "appointment_id": {"type": "integer"},
            "new_start_at": {
                "type": "string",
                "description": "Локальные дата и время YYYY-MM-DDTHH:MM.",
            },
        },
        ["appointment_id", "new_start_at"],
    ),
    function(
        "add_service",
        "Добавить услугу в прайс-лист.",
        {
            "name": {"type": "string"},
            "price": {
                "type": "number",
                "description": "Цена в гривнах (UAH), например 750.00.",
            },
            "duration_minutes": {"type": "integer"},
        },
        ["name", "price", "duration_minutes"],
    ),
    function(
        "update_service",
        "Изменить название, цену или длительность услуги.",
        {
            "service_id": {"type": "integer"},
            "name": {"type": "string"},
            "price": {"type": "number"},
            "duration_minutes": {"type": "integer"},
        },
        ["service_id"],
    ),
    function(
        "delete_service",
        "Убрать услугу из прайс-листа. Старые записи сохранят данные услуги.",
        {"service_id": {"type": "integer"}},
        ["service_id"],
    ),
    function(
        "set_working_hours",
        "Установить рабочие часы или выходной для дня недели.",
        {
            "weekday": {
                "type": "integer",
                "description": "0=понедельник, 6=воскресенье.",
            },
            "is_working": {"type": "boolean"},
            "start_time": {
                "type": "string",
                "description": "HH:MM, только для рабочего дня.",
            },
            "end_time": {
                "type": "string",
                "description": "HH:MM, только для рабочего дня.",
            },
        },
        ["weekday", "is_working"],
    ),
    function(
        "get_working_hours",
        "Получить текущие рабочие часы на всю неделю.",
    ),
    function(
        "block_period",
        "Закрыть период для записи. Затронутые клиенты получат просьбу выбрать другое время и картинку графика.",
        {
            "start_at": {
                "type": "string",
                "description": "Локальные дата и время YYYY-MM-DDTHH:MM.",
            },
            "end_at": {
                "type": "string",
                "description": "Локальные дата и время YYYY-MM-DDTHH:MM.",
            },
            "reason": {"type": "string"},
            "notify_clients": {"type": "boolean"},
        },
        ["start_at", "end_at"],
    ),
]


class ToolExecutor:
    def __init__(
        self,
        repository: Repository,
        schedule: ScheduleService,
        tz: ZoneInfo,
        user_id: int,
        owner_ids: frozenset[int],
        is_owner: bool,
    ):
        self.repository = repository
        self.schedule = schedule
        self.tz = tz
        self.user_id = user_id
        self.owner_ids = owner_ids
        self.is_owner = is_owner
        self.effects: list[ToolEffect] = []

    @property
    def declarations(self) -> list[types.FunctionDeclaration]:
        return COMMON_FUNCTIONS + (OWNER_FUNCTIONS if self.is_owner else CLIENT_FUNCTIONS)

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        method = getattr(self, f"tool_{name}", None)
        if method is None:
            return {"error": "Недоступная функция."}
        try:
            return {"output": await method(**args)}
        except (BookingError, ValueError, TypeError) as exc:
            return {"error": str(exc)}

    def parse_date(self, value: str) -> date:
        return date.fromisoformat(value)

    def parse_datetime(self, value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=self.tz)
        return parsed.astimezone(self.tz)

    async def tool_list_services(self) -> list[dict[str, Any]]:
        services = await self.repository.list_services()
        return [
            {
                "id": item.id,
                "name": item.name,
                "price": money(item.price_cents),
                "duration_minutes": item.duration_minutes,
            }
            for item in services
        ]

    async def tool_get_available_slots(
        self, date: str, service_ids: list[int]
    ) -> dict[str, Any]:
        day = self.parse_date(date)
        slots = await self.schedule.available_slots(day, service_ids)
        return {
            "date": date,
            "slots": [slot.strftime("%H:%M") for slot in slots],
        }

    async def tool_show_schedule(
        self, from_date: str, days: int = 7
    ) -> dict[str, Any]:
        day = self.parse_date(from_date)
        days = max(1, min(int(days), 14))
        self.effects.append(
            ToolEffect(
                kind="schedule",
                chat_id=self.user_id,
                text=f"Расписание с {day.strftime('%d.%m.%Y')}",
                schedule_date=day.isoformat(),
            )
        )
        return {"scheduled_image": True, "from_date": from_date, "days": days}

    async def tool_book_appointment(
        self, start_at: str, service_ids: list[int], notes: str | None = None
    ) -> dict[str, Any]:
        item = await self.repository.create_appointment(
            self.user_id, self.parse_datetime(start_at), service_ids, notes
        )
        for owner_id in self.owner_ids:
            self.effects.append(
                ToolEffect(
                    kind="message",
                    chat_id=owner_id,
                    text=(
                        "Новая запись!\n"
                        f"Клиент: {item.client_name}\n"
                        f"Дата и время: "
                        f"{item.starts_at.strftime('%d.%m.%Y %H:%M')}"
                        f"–{item.ends_at.strftime('%H:%M')}\n"
                        f"Услуги: {item.services_text}\n"
                        f"Стоимость: {money(item.total_price_cents)}\n"
                        f"Номер записи: {item.id}"
                    ),
                )
            )
        return appointment_data(item)

    async def tool_list_my_appointments(self) -> list[dict[str, Any]]:
        now = datetime.now(self.tz)
        items = await self.repository.list_appointments(
            now,
            now + timedelta(days=365),
            client_id=self.user_id,
        )
        return [appointment_data(item) for item in items]

    async def tool_cancel_my_appointment(self, appointment_id: int) -> dict[str, Any]:
        item = await self.repository.cancel_appointment(
            appointment_id, actor_client_id=self.user_id
        )
        for owner_id in self.owner_ids:
            self.effects.append(
                ToolEffect(
                    kind="message",
                    chat_id=owner_id,
                    text=(
                        f"Клиент {item.client_name} отменил запись "
                        f"{item.starts_at.strftime('%d.%m.%Y %H:%M')}."
                    ),
                )
            )
        return appointment_data(item)

    async def tool_reschedule_my_appointment(
        self, appointment_id: int, new_start_at: str
    ) -> dict[str, Any]:
        old = await self.repository.get_appointment(appointment_id)
        item = await self.repository.reschedule_appointment(
            appointment_id,
            self.parse_datetime(new_start_at),
            actor_client_id=self.user_id,
        )
        for owner_id in self.owner_ids:
            self.effects.append(
                ToolEffect(
                    kind="message",
                    chat_id=owner_id,
                    text=(
                        f"Клиент {item.client_name} перенёс запись с "
                        f"{old.starts_at.strftime('%d.%m.%Y %H:%M')} на "
                        f"{item.starts_at.strftime('%d.%m.%Y %H:%M')}."
                    ),
                )
            )
        return appointment_data(item)

    def _require_owner(self) -> None:
        if not self.is_owner:
            raise BookingError("Эта функция доступна только владельцу.")

    async def tool_list_appointments(self, date: str) -> list[dict[str, Any]]:
        self._require_owner()
        start, end = local_day_bounds(self.parse_date(date), self.tz)
        items = await self.repository.list_appointments(start, end)
        return [appointment_data(item, include_client=True) for item in items]

    async def tool_cancel_appointment(
        self, appointment_id: int, reason: str | None = None
    ) -> dict[str, Any]:
        self._require_owner()
        item = await self.repository.cancel_appointment(appointment_id)
        reason_text = f" Причина: {reason}." if reason else ""
        self.effects.append(
            ToolEffect(
                kind="message",
                chat_id=item.client_id,
                text=(
                    f"Ваша запись на {item.starts_at.strftime('%d.%m.%Y %H:%M')} "
                    f"отменена владельцем.{reason_text}"
                ),
            )
        )
        return appointment_data(item, include_client=True)

    async def tool_reschedule_appointment(
        self, appointment_id: int, new_start_at: str
    ) -> dict[str, Any]:
        self._require_owner()
        old = await self.repository.get_appointment(appointment_id)
        item = await self.repository.reschedule_appointment(
            appointment_id, self.parse_datetime(new_start_at)
        )
        self.effects.append(
            ToolEffect(
                kind="message",
                chat_id=item.client_id,
                text=(
                    f"Ваша запись перенесена с "
                    f"{old.starts_at.strftime('%d.%m.%Y %H:%M')} на "
                    f"{item.starts_at.strftime('%d.%m.%Y %H:%M')}."
                ),
            )
        )
        return appointment_data(item, include_client=True)

    async def tool_add_service(
        self, name: str, price: float, duration_minutes: int
    ) -> dict[str, Any]:
        self._require_owner()
        item = await self.repository.add_service(
            name, round(float(price) * 100), int(duration_minutes)
        )
        return {
            "id": item.id,
            "name": item.name,
            "price": item.price,
            "duration_minutes": item.duration_minutes,
        }

    async def tool_update_service(
        self,
        service_id: int,
        name: str | None = None,
        price: float | None = None,
        duration_minutes: int | None = None,
    ) -> dict[str, Any]:
        self._require_owner()
        item = await self.repository.update_service(
            service_id,
            name=name,
            price_cents=round(float(price) * 100) if price is not None else None,
            duration_minutes=duration_minutes,
        )
        return {
            "id": item.id,
            "name": item.name,
            "price": item.price,
            "duration_minutes": item.duration_minutes,
        }

    async def tool_delete_service(self, service_id: int) -> dict[str, Any]:
        self._require_owner()
        item = await self.repository.update_service(service_id, active=False)
        return {"id": item.id, "deleted": True}

    async def tool_set_working_hours(
        self,
        weekday: int,
        is_working: bool,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> dict[str, Any]:
        self._require_owner()
        await self.repository.set_working_hours(
            int(weekday), start_time, end_time, bool(is_working)
        )
        return {
            "weekday": WEEKDAYS_RU[int(weekday)],
            "is_working": bool(is_working),
            "start_time": start_time,
            "end_time": end_time,
        }

    async def tool_get_working_hours(self) -> list[dict[str, Any]]:
        self._require_owner()
        hours = await self.repository.get_working_hours()
        return [
            {
                "weekday": WEEKDAYS_RU[item.weekday],
                "is_working": item.is_working,
                "start_time": item.start_time,
                "end_time": item.end_time,
            }
            for item in hours
        ]

    async def tool_block_period(
        self,
        start_at: str,
        end_at: str,
        reason: str | None = None,
        notify_clients: bool = True,
    ) -> dict[str, Any]:
        self._require_owner()
        start = self.parse_datetime(start_at)
        end = self.parse_datetime(end_at)
        impacted = await self.repository.add_blocked_period(start, end, reason)
        if notify_clients:
            for item in impacted:
                reason_text = f" Причина: {reason}." if reason else ""
                self.effects.extend(
                    [
                        ToolEffect(
                            kind="message",
                            chat_id=item.client_id,
                            text=(
                                f"У вас была запись "
                                f"{item.starts_at.strftime('%d.%m.%Y в %H:%M')}, "
                                f"но владелец в это время не сможет вас принять."
                                f"{reason_text} Пожалуйста, выберите другое время."
                            ),
                        ),
                        ToolEffect(
                            kind="schedule",
                            chat_id=item.client_id,
                            text="Доступное расписание:",
                            schedule_date=start.date().isoformat(),
                        ),
                    ]
                )
        return {
            "blocked_from": start.isoformat(),
            "blocked_to": end.isoformat(),
            "impacted_appointments": [
                appointment_data(item, include_client=True) for item in impacted
            ],
            "clients_notified": bool(notify_clients),
        }


class GeminiAgent:
    def __init__(
        self,
        api_key: str,
        model: str,
        repository: Repository,
        schedule: ScheduleService,
        tz: ZoneInfo,
        owner_ids: frozenset[int],
    ):
        self.client = genai.Client(api_key=api_key) if api_key else None
        self.model = model
        self.repository = repository
        self.schedule = schedule
        self.tz = tz
        self.owner_ids = owner_ids

    async def transcribe(self, audio: bytes, mime_type: str) -> str:
        if self.client is None:
            raise BookingError("Для распознавания голоса не настроен GEMINI_API_KEY.")
        response = await self.client.aio.models.generate_content(
            model=self.model,
            contents=[
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_bytes(data=audio, mime_type=mime_type),
                        types.Part.from_text(
                            text=(
                                "Точно расшифруй это голосовое сообщение. "
                                "Верни только текст на языке говорящего, без комментариев."
                            )
                        ),
                    ],
                )
            ],
            config=types.GenerateContentConfig(temperature=0),
        )
        text = (response.text or "").strip()
        if not text:
            raise BookingError("Не удалось распознать голосовое сообщение.")
        return text

    async def respond(self, user_id: int, text: str) -> AgentReply:
        if self.client is None:
            return AgentReply(
                "Текстовые и голосовые команды требуют GEMINI_API_KEY. "
                "Пока используйте кнопки меню.",
                [],
            )
        is_owner = user_id in self.owner_ids
        executor = ToolExecutor(
            self.repository,
            self.schedule,
            self.tz,
            user_id,
            self.owner_ids,
            is_owner,
        )
        now = datetime.now(self.tz)
        system = (
            "Ты диспетчер записи небольшого бьюти-бизнеса в Telegram. "
            "Отвечай кратко и доброжелательно строго на языке текущего сообщения "
            "пользователя. Если пользователь пишет по-русски, отвечай по-русски; "
            "по-украински — по-украински; на другом языке — на этом языке. "
            "Короткие ответы вроде чисел продолжай на языке предыдущей реплики. "
            "Все цены указаны в украинских гривнах (UAH, грн). Никогда не называй "
            "их рублями, долларами или другой валютой. "
            "Никогда не выдумывай услуги, цены, записи "
            "или свободные слоты: для фактов всегда вызывай функцию. "
            "Перед записью должны быть известны услуги и точное время. "
            "Если данных недостаточно, задай один понятный уточняющий вопрос. "
            "Учитывай весь переданный диалог: не спрашивай повторно уже выбранную "
            "услугу или дату. Если после вопроса о времени пользователь отвечает "
            "коротко, например «на 14» или «в 14», трактуй это как 14:00 на "
            "ранее обсуждаемую дату, а не как число месяца. "
            "Не используй Markdown-разметку: Telegram получит обычный текст. "
            "Не сообщай внутренние ID, кроме случаев, когда владельцу нужно "
            "выбрать конкретную запись или услугу. "
            f"Роль пользователя: {'владелец' if is_owner else 'клиент'}. "
            f"Сейчас {now.isoformat()}, часовой пояс {self.tz.key}. "
            "Слова сегодня/завтра/день недели интерпретируй относительно этого времени."
        )
        tool = types.Tool(function_declarations=executor.declarations)
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.2,
            tools=[tool],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                disable=True
            ),
        )
        history = await self.repository.get_conversation(user_id)
        contents: list[types.Content] = [
            types.Content(
                role=role,
                parts=[types.Part.from_text(text=content)],
            )
            for role, content in history
        ]
        contents.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=text)],
            )
        )
        for _ in range(4):
            response = await self.client.aio.models.generate_content(
                model=self.model,
                contents=contents,
                config=config,
            )
            calls = response.function_calls or []
            if not calls:
                answer = (response.text or "Готово.").strip()
                await self.repository.append_conversation(user_id, text, answer)
                return AgentReply(answer, executor.effects)
            contents.append(response.candidates[0].content)
            response_parts: list[types.Part] = []
            for call in calls:
                result = await executor.execute(call.name, dict(call.args or {}))
                response_parts.append(
                    types.Part.from_function_response(
                        name=call.name,
                        response=json.loads(json.dumps(result, ensure_ascii=False)),
                    )
                )
            contents.append(types.Content(role="tool", parts=response_parts))
        answer = "Команда потребовала слишком много шагов. Уточните запрос короче."
        await self.repository.append_conversation(user_id, text, answer)
        return AgentReply(answer, executor.effects)
