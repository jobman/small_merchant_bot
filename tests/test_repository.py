from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from booking_bot.domain import BookingError
from booking_bot.repository import Repository
from booking_bot.schedule import ScheduleImageRenderer, ScheduleService


TZ = ZoneInfo("Europe/Kyiv")


@pytest.fixture
async def repository(tmp_path):
    repo = Repository(tmp_path / "test.sqlite3", TZ)
    await repo.initialize()
    await repo.upsert_user(101, "Анна", "anna")
    await repo.upsert_user(202, "Мария", "maria")
    return repo


@pytest.mark.asyncio
async def test_prevents_overlapping_appointments(repository):
    service = await repository.add_service("Маникюр", 80000, 60)
    assert service.price == "800.00 грн"
    start = datetime(2030, 6, 17, 10, 0, tzinfo=TZ)

    first = await repository.create_appointment(101, start, [service.id])
    assert first.ends_at.hour == 11

    with pytest.raises(BookingError, match="занято"):
        await repository.create_appointment(
            202,
            start + timedelta(minutes=30),
            [service.id],
        )


@pytest.mark.asyncio
async def test_available_slots_respect_combined_service_duration(repository):
    manicure = await repository.add_service("Маникюр", 80000, 60)
    design = await repository.add_service("Дизайн", 20000, 30)
    schedule = ScheduleService(repository, TZ, slot_step_minutes=30)
    day = datetime(2030, 6, 17, tzinfo=TZ).date()

    await repository.create_appointment(
        101,
        datetime(2030, 6, 17, 11, 0, tzinfo=TZ),
        [manicure.id],
    )
    slots = await schedule.available_slots(
        day,
        [manicure.id, design.id],
        now=datetime(2030, 6, 16, 12, 0, tzinfo=TZ),
    )
    values = [slot.strftime("%H:%M") for slot in slots]

    assert "09:00" in values
    assert "09:30" in values
    assert "10:00" not in values
    assert "10:30" not in values
    assert "11:00" not in values
    assert "11:30" not in values
    assert "16:30" in values


@pytest.mark.asyncio
async def test_block_period_marks_impacted_clients_for_reschedule(repository):
    service = await repository.add_service("Педикюр", 120000, 90)
    start = datetime(2030, 6, 21, 12, 0, tzinfo=TZ)
    item = await repository.create_appointment(101, start, [service.id])

    impacted = await repository.add_blocked_period(
        datetime(2030, 6, 21, 9, 0, tzinfo=TZ),
        datetime(2030, 6, 21, 18, 0, tzinfo=TZ),
        "Личный день",
    )

    assert [appointment.id for appointment in impacted] == [item.id]
    updated = await repository.get_appointment(item.id)
    assert updated.status == "reschedule_requested"


@pytest.mark.asyncio
async def test_reschedule_rechecks_conflicts(repository):
    service = await repository.add_service("Маникюр", 80000, 60)
    first = await repository.create_appointment(
        101,
        datetime(2030, 6, 17, 10, 0, tzinfo=TZ),
        [service.id],
    )
    second = await repository.create_appointment(
        202,
        datetime(2030, 6, 17, 12, 0, tzinfo=TZ),
        [service.id],
    )

    with pytest.raises(BookingError, match="занято"):
        await repository.reschedule_appointment(
            second.id,
            first.starts_at + timedelta(minutes=30),
        )


@pytest.mark.asyncio
async def test_schedule_renderer_creates_png(repository):
    service = await repository.add_service("Маникюр", 80000, 60)
    day = datetime(2030, 6, 17, tzinfo=TZ).date()
    await repository.create_appointment(
        101,
        datetime(2030, 6, 17, 10, 0, tzinfo=TZ),
        [service.id],
    )
    renderer = ScheduleImageRenderer(repository, TZ)

    image = await renderer.render(day, days=3, owner_view=True)

    assert image.read(8) == b"\x89PNG\r\n\x1a\n"


@pytest.mark.asyncio
async def test_conversation_history_is_isolated_and_trimmed(repository):
    for index in range(6):
        await repository.append_conversation(
            101,
            f"Сообщение {index}",
            f"Ответ {index}",
            keep_messages=6,
        )
    await repository.append_conversation(202, "Другой клиент", "Другой ответ")

    first_client = await repository.get_conversation(101, limit=20)
    second_client = await repository.get_conversation(202, limit=20)

    assert len(first_client) == 6
    assert first_client[0] == ("user", "Сообщение 3")
    assert first_client[-1] == ("model", "Ответ 5")
    assert second_client == [
        ("user", "Другой клиент"),
        ("model", "Другой ответ"),
    ]

    await repository.clear_conversation(101)
    assert await repository.get_conversation(101) == []
    assert await repository.get_conversation(202) == second_client
