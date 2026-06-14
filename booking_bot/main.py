from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from .agent import GeminiAgent
from .config import get_settings
from .handlers import router
from .reminders import ReminderScheduler
from .repository import Repository
from .schedule import ScheduleImageRenderer, ScheduleService


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    logger = logging.getLogger(__name__)
    if not settings.owner_ids:
        logger.warning("OWNER_IDS is empty; owner functions will be unavailable")
    if not settings.gemini_api_key:
        logger.warning("GEMINI_API_KEY is empty; AI and voice commands are disabled")

    repository = Repository(settings.database_path, settings.tz)
    await repository.initialize()
    schedule = ScheduleService(
        repository,
        settings.tz,
        slot_step_minutes=settings.slot_step_minutes,
    )
    renderer = ScheduleImageRenderer(repository, settings.tz)
    agent = GeminiAgent(
        settings.gemini_api_key,
        settings.gemini_model,
        repository,
        schedule,
        settings.tz,
        settings.owner_ids,
    )

    bot = Bot(settings.telegram_bot_token)
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Открыть главное меню"),
            BotCommand(command="myid", description="Показать ваш Telegram ID"),
            BotCommand(command="reset", description="Очистить контекст разговора"),
        ]
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    reminders = ReminderScheduler(bot, repository, settings)
    reminder_task = asyncio.create_task(reminders.run())
    try:
        await dispatcher.start_polling(
            bot,
            repository=repository,
            schedule=schedule,
            renderer=renderer,
            agent=agent,
            settings=settings,
        )
    finally:
        reminders.stop()
        reminder_task.cancel()
        await asyncio.gather(reminder_task, return_exceptions=True)
        await bot.session.close()


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
