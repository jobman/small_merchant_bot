from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta

from aiogram import Bot

from .config import Settings
from .domain import Appointment
from .repository import Repository, local_day_bounds


logger = logging.getLogger(__name__)


class ReminderScheduler:
    def __init__(self, bot: Bot, repository: Repository, settings: Settings):
        self.bot = bot
        self.repository = repository
        self.settings = settings
        self._stopped = asyncio.Event()

    async def run(self) -> None:
        while not self._stopped.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Reminder scheduler tick failed")
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=30)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stopped.set()

    async def tick(self, now: datetime | None = None) -> None:
        now = (now or datetime.now(self.settings.tz)).astimezone(self.settings.tz)
        day_start, day_end = local_day_bounds(now.date(), self.settings.tz)
        appointments = await self.repository.list_appointments(day_start, day_end)
        await self._owner_daily_summary(now, appointments)
        await self._client_daily_reminders(now, appointments)
        await self._appointment_reminders(now, appointments)

    async def _owner_daily_summary(
        self, now: datetime, appointments: list[Appointment]
    ) -> None:
        target = time.fromisoformat(self.settings.owner_daily_summary_time)
        if now.time() < target:
            return
        key = f"owner-daily:{now.date().isoformat()}"
        if await self.repository.notification_was_sent(key):
            return
        if appointments:
            lines = [f"Клиенты на сегодня, {now.strftime('%d.%m.%Y')}:"]
            lines.extend(
                f"• {item.starts_at.strftime('%H:%M')} — "
                f"{item.client_name}: {item.services_text}"
                for item in appointments
            )
        else:
            lines = [f"На сегодня, {now.strftime('%d.%m.%Y')}, записей нет."]
        delivered = False
        for owner_id in self.settings.owner_ids:
            try:
                await self.bot.send_message(owner_id, "\n".join(lines))
                delivered = True
            except Exception:
                logger.exception("Could not send daily summary to owner %s", owner_id)
        if delivered or not self.settings.owner_ids:
            await self.repository.mark_notification_sent(key)

    async def _client_daily_reminders(
        self, now: datetime, appointments: list[Appointment]
    ) -> None:
        target = time.fromisoformat(self.settings.client_daily_reminder_time)
        if now.time() < target:
            return
        for item in appointments:
            if item.starts_at <= now:
                continue
            key = f"client-daily:{now.date().isoformat()}:{item.id}"
            if await self.repository.notification_was_sent(key):
                continue
            try:
                await self.bot.send_message(
                    item.client_id,
                    "Напоминаем: сегодня у вас запись в "
                    f"{item.starts_at.strftime('%H:%M')}.\n"
                    f"{item.services_text}.",
                )
                await self.repository.mark_notification_sent(key)
            except Exception:
                logger.exception(
                    "Could not send daily reminder for appointment %s", item.id
                )

    async def _appointment_reminders(
        self, now: datetime, appointments: list[Appointment]
    ) -> None:
        for item in appointments:
            if item.starts_at <= now:
                continue
            owner_target = item.starts_at - timedelta(
                minutes=self.settings.owner_reminder_minutes
            )
            if now >= owner_target:
                await self._send_owner_appointment_reminder(item)

            client_target = item.starts_at - timedelta(
                minutes=self.settings.client_reminder_minutes
            )
            if now >= client_target:
                await self._send_client_appointment_reminder(item)

    async def _send_owner_appointment_reminder(
        self, item: Appointment
    ) -> None:
        key = f"owner-before:{item.id}:{item.starts_at.isoformat()}"
        if await self.repository.notification_was_sent(key):
            return
        delivered = False
        for owner_id in self.settings.owner_ids:
            try:
                await self.bot.send_message(
                    owner_id,
                    f"Через {self.settings.owner_reminder_minutes} мин. клиент: "
                    f"{item.client_name}, {item.services_text}, "
                    f"начало в {item.starts_at.strftime('%H:%M')}.",
                )
                delivered = True
            except Exception:
                logger.exception(
                    "Could not remind owner %s about appointment %s",
                    owner_id,
                    item.id,
                )
        if delivered or not self.settings.owner_ids:
            await self.repository.mark_notification_sent(key)

    async def _send_client_appointment_reminder(
        self, item: Appointment
    ) -> None:
        key = f"client-before:{item.id}:{item.starts_at.isoformat()}"
        if await self.repository.notification_was_sent(key):
            return
        try:
            await self.bot.send_message(
                item.client_id,
                f"До вашей записи осталось около "
                f"{self.settings.client_reminder_minutes} мин.\n"
                f"Начало в {item.starts_at.strftime('%H:%M')}: "
                f"{item.services_text}.",
            )
            await self.repository.mark_notification_sent(key)
        except Exception:
            logger.exception(
                "Could not remind client about appointment %s", item.id
            )

