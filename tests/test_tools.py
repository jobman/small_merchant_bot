from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from booking_bot.agent import ToolExecutor
from booking_bot.repository import Repository
from booking_bot.schedule import ScheduleService


TZ = ZoneInfo("Europe/Kyiv")


@pytest.mark.asyncio
async def test_client_tool_cannot_cancel_another_clients_appointment(tmp_path):
    repository = Repository(tmp_path / "test.sqlite3", TZ)
    await repository.initialize()
    await repository.upsert_user(1, "Клиент 1", None)
    await repository.upsert_user(2, "Клиент 2", None)
    service = await repository.add_service("Услуга", 10000, 60)
    appointment = await repository.create_appointment(
        2,
        datetime(2030, 6, 17, 10, 0, tzinfo=TZ),
        [service.id],
    )
    schedule = ScheduleService(repository, TZ)
    executor = ToolExecutor(
        repository,
        schedule,
        TZ,
        user_id=1,
        owner_ids=frozenset({99}),
        is_owner=False,
    )

    result = await executor.execute(
        "cancel_my_appointment", {"appointment_id": appointment.id}
    )

    assert "error" in result
    assert "только свои" in result["error"]


@pytest.mark.asyncio
async def test_owner_block_tool_creates_client_notification_effects(tmp_path):
    repository = Repository(tmp_path / "test.sqlite3", TZ)
    await repository.initialize()
    await repository.upsert_user(2, "Клиент", None)
    service = await repository.add_service("Услуга", 10000, 60)
    await repository.create_appointment(
        2,
        datetime(2030, 6, 17, 10, 0, tzinfo=TZ),
        [service.id],
    )
    executor = ToolExecutor(
        repository,
        ScheduleService(repository, TZ),
        TZ,
        user_id=99,
        owner_ids=frozenset({99}),
        is_owner=True,
    )

    result = await executor.execute(
        "block_period",
        {
            "start_at": "2030-06-17T09:00",
            "end_at": "2030-06-17T18:00",
            "reason": "Не работаю",
            "notify_clients": True,
        },
    )

    assert "output" in result
    assert [effect.kind for effect in executor.effects] == ["message", "schedule"]
    assert all(effect.chat_id == 2 for effect in executor.effects)


@pytest.mark.asyncio
async def test_new_booking_creates_owner_notification_effect(tmp_path):
    repository = Repository(tmp_path / "test.sqlite3", TZ)
    await repository.initialize()
    await repository.upsert_user(2, "Клиент", None)
    service = await repository.add_service("Маникюр", 50000, 60)
    executor = ToolExecutor(
        repository,
        ScheduleService(repository, TZ),
        TZ,
        user_id=2,
        owner_ids=frozenset({99}),
        is_owner=False,
    )

    result = await executor.execute(
        "book_appointment",
        {
            "start_at": "2030-06-17T10:00",
            "service_ids": [service.id],
        },
    )

    assert "output" in result
    assert len(executor.effects) == 1
    notification = executor.effects[0]
    assert notification.kind == "message"
    assert notification.chat_id == 99
    assert "Новая запись!" in notification.text
    assert "Клиент: Клиент" in notification.text
    assert "Маникюр" in notification.text
