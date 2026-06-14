from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import AsyncIterator, Iterable
from zoneinfo import ZoneInfo

import aiosqlite

from .domain import Appointment, BookingError, Service, WorkingHours


ACTIVE_APPOINTMENT_STATUSES = ("scheduled", "reschedule_requested")


def utc_text(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Datetime must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def from_utc_text(value: str, tz: ZoneInfo) -> datetime:
    return datetime.fromisoformat(value).astimezone(tz)


class Repository:
    def __init__(self, path: Path, tz: ZoneInfo):
        self.path = path
        self.tz = tz

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[aiosqlite.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(self.path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("PRAGMA busy_timeout = 5000")
        try:
            yield db
        finally:
            await db.close()

    async def initialize(self) -> None:
        async with self.connect() as db:
            await db.executescript(
                """
                PRAGMA journal_mode = WAL;

                CREATE TABLE IF NOT EXISTS users (
                    telegram_id INTEGER PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    username TEXT,
                    phone TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS services (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    price_cents INTEGER NOT NULL CHECK(price_cents >= 0),
                    duration_minutes INTEGER NOT NULL CHECK(duration_minutes > 0),
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS working_hours (
                    weekday INTEGER PRIMARY KEY CHECK(weekday BETWEEN 0 AND 6),
                    is_working INTEGER NOT NULL,
                    start_time TEXT,
                    end_time TEXT
                );

                CREATE TABLE IF NOT EXISTS blocked_periods (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS appointments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_id INTEGER NOT NULL REFERENCES users(telegram_id),
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    service_snapshot TEXT NOT NULL,
                    total_price_cents INTEGER NOT NULL,
                    notes TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_appointments_time
                    ON appointments(starts_at, ends_at, status);
                CREATE INDEX IF NOT EXISTS idx_appointments_client
                    ON appointments(client_id, starts_at);

                CREATE TABLE IF NOT EXISTS sent_notifications (
                    notification_key TEXT PRIMARY KEY,
                    sent_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversation_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user', 'model')),
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_conversation_messages_user
                    ON conversation_messages(user_id, id);
                """
            )
            count = await (
                await db.execute("SELECT COUNT(*) FROM working_hours")
            ).fetchone()
            if count[0] == 0:
                await db.executemany(
                    """
                    INSERT INTO working_hours
                        (weekday, is_working, start_time, end_time)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (weekday, 1 if weekday < 5 else 0, "09:00", "18:00")
                        for weekday in range(7)
                    ],
                )
            await db.commit()

    async def upsert_user(
        self,
        telegram_id: int,
        full_name: str,
        username: str | None,
        phone: str | None = None,
    ) -> None:
        now = utc_text(datetime.now(UTC))
        async with self.connect() as db:
            await db.execute(
                """
                INSERT INTO users
                    (telegram_id, full_name, username, phone, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    username = excluded.username,
                    phone = COALESCE(excluded.phone, users.phone)
                """,
                (telegram_id, full_name, username, phone, now),
            )
            await db.commit()

    async def list_services(self, include_inactive: bool = False) -> list[Service]:
        where = "" if include_inactive else "WHERE active = 1"
        async with self.connect() as db:
            rows = await (
                await db.execute(
                    f"""
                    SELECT id, name, price_cents, duration_minutes, active
                    FROM services {where}
                    ORDER BY active DESC, name COLLATE NOCASE
                    """
                )
            ).fetchall()
        return [
            Service(
                id=row["id"],
                name=row["name"],
                price_cents=row["price_cents"],
                duration_minutes=row["duration_minutes"],
                active=bool(row["active"]),
            )
            for row in rows
        ]

    async def add_service(
        self, name: str, price_cents: int, duration_minutes: int
    ) -> Service:
        name = name.strip()
        if not name:
            raise BookingError("Название услуги не может быть пустым.")
        if price_cents < 0 or duration_minutes <= 0:
            raise BookingError("Цена и длительность должны быть корректными.")
        async with self.connect() as db:
            cursor = await db.execute(
                """
                INSERT INTO services
                    (name, price_cents, duration_minutes, active, created_at)
                VALUES (?, ?, ?, 1, ?)
                """,
                (name, price_cents, duration_minutes, utc_text(datetime.now(UTC))),
            )
            await db.commit()
            service_id = cursor.lastrowid
        return Service(service_id, name, price_cents, duration_minutes)

    async def update_service(
        self,
        service_id: int,
        *,
        name: str | None = None,
        price_cents: int | None = None,
        duration_minutes: int | None = None,
        active: bool | None = None,
    ) -> Service:
        fields: list[str] = []
        values: list[object] = []
        for column, value in (
            ("name", name.strip() if name is not None else None),
            ("price_cents", price_cents),
            ("duration_minutes", duration_minutes),
            ("active", int(active) if active is not None else None),
        ):
            if value is not None:
                fields.append(f"{column} = ?")
                values.append(value)
        if not fields:
            raise BookingError("Не указано, что изменить.")
        if name is not None and not name.strip():
            raise BookingError("Название услуги не может быть пустым.")
        if price_cents is not None and price_cents < 0:
            raise BookingError("Цена не может быть отрицательной.")
        if duration_minutes is not None and duration_minutes <= 0:
            raise BookingError("Длительность должна быть больше нуля.")
        values.append(service_id)
        async with self.connect() as db:
            await db.execute(
                f"UPDATE services SET {', '.join(fields)} WHERE id = ?", values
            )
            row = await (
                await db.execute(
                    """
                    SELECT id, name, price_cents, duration_minutes, active
                    FROM services WHERE id = ?
                    """,
                    (service_id,),
                )
            ).fetchone()
            await db.commit()
        if row is None:
            raise BookingError("Услуга не найдена.")
        return Service(
            row["id"],
            row["name"],
            row["price_cents"],
            row["duration_minutes"],
            bool(row["active"]),
        )

    async def get_working_hours(self) -> list[WorkingHours]:
        async with self.connect() as db:
            rows = await (
                await db.execute(
                    """
                    SELECT weekday, is_working, start_time, end_time
                    FROM working_hours ORDER BY weekday
                    """
                )
            ).fetchall()
        return [
            WorkingHours(
                row["weekday"],
                bool(row["is_working"]),
                row["start_time"],
                row["end_time"],
            )
            for row in rows
        ]

    async def set_working_hours(
        self,
        weekday: int,
        start_time: str | None,
        end_time: str | None,
        is_working: bool,
    ) -> None:
        if weekday not in range(7):
            raise BookingError("День недели должен быть от 0 до 6.")
        if is_working:
            if not start_time or not end_time:
                raise BookingError("Для рабочего дня нужны начало и конец.")
            start = time.fromisoformat(start_time)
            end = time.fromisoformat(end_time)
            if start >= end:
                raise BookingError("Начало рабочего дня должно быть раньше конца.")
        async with self.connect() as db:
            await db.execute(
                """
                INSERT INTO working_hours
                    (weekday, is_working, start_time, end_time)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(weekday) DO UPDATE SET
                    is_working = excluded.is_working,
                    start_time = excluded.start_time,
                    end_time = excluded.end_time
                """,
                (weekday, int(is_working), start_time, end_time),
            )
            await db.commit()

    async def _service_snapshot(
        self, db: aiosqlite.Connection, service_ids: Iterable[int]
    ) -> tuple[list[dict[str, object]], int, int]:
        ids = list(dict.fromkeys(service_ids))
        if not ids:
            raise BookingError("Выберите хотя бы одну услугу.")
        placeholders = ",".join("?" for _ in ids)
        rows = await (
            await db.execute(
                f"""
                SELECT id, name, price_cents, duration_minutes
                FROM services
                WHERE active = 1 AND id IN ({placeholders})
                """,
                ids,
            )
        ).fetchall()
        if len(rows) != len(ids):
            raise BookingError("Одна из выбранных услуг недоступна.")
        by_id = {row["id"]: row for row in rows}
        snapshot = [
            {
                "id": service_id,
                "name": by_id[service_id]["name"],
                "price_cents": by_id[service_id]["price_cents"],
                "duration_minutes": by_id[service_id]["duration_minutes"],
            }
            for service_id in ids
        ]
        duration = sum(int(item["duration_minutes"]) for item in snapshot)
        price = sum(int(item["price_cents"]) for item in snapshot)
        return snapshot, duration, price

    async def _assert_slot_available(
        self,
        db: aiosqlite.Connection,
        starts_at: datetime,
        ends_at: datetime,
        exclude_appointment_id: int | None = None,
    ) -> None:
        local_start = starts_at.astimezone(self.tz)
        local_end = ends_at.astimezone(self.tz)
        if local_start.date() != local_end.date():
            raise BookingError("Запись должна помещаться в один рабочий день.")

        hours = await (
            await db.execute(
                """
                SELECT is_working, start_time, end_time
                FROM working_hours WHERE weekday = ?
                """,
                (local_start.weekday(),),
            )
        ).fetchone()
        if (
            hours is None
            or not hours["is_working"]
            or local_start.time() < time.fromisoformat(hours["start_time"])
            or local_end.time() > time.fromisoformat(hours["end_time"])
        ):
            raise BookingError("Это время находится вне рабочих часов.")

        start_text = utc_text(starts_at)
        end_text = utc_text(ends_at)
        blocked = await (
            await db.execute(
                """
                SELECT 1 FROM blocked_periods
                WHERE starts_at < ? AND ends_at > ?
                LIMIT 1
                """,
                (end_text, start_text),
            )
        ).fetchone()
        if blocked:
            raise BookingError("Это время закрыто владельцем.")

        query = """
            SELECT 1 FROM appointments
            WHERE status IN ('scheduled', 'reschedule_requested')
              AND starts_at < ? AND ends_at > ?
        """
        params: list[object] = [end_text, start_text]
        if exclude_appointment_id is not None:
            query += " AND id != ?"
            params.append(exclude_appointment_id)
        conflict = await (await db.execute(query + " LIMIT 1", params)).fetchone()
        if conflict:
            raise BookingError("Это время уже занято. Выберите другой слот.")

    async def create_appointment(
        self,
        client_id: int,
        starts_at: datetime,
        service_ids: Iterable[int],
        notes: str | None = None,
    ) -> Appointment:
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            user = await (
                await db.execute(
                    "SELECT full_name FROM users WHERE telegram_id = ?",
                    (client_id,),
                )
            ).fetchone()
            if user is None:
                raise BookingError("Сначала отправьте команду /start.")
            snapshot, duration, price = await self._service_snapshot(db, service_ids)
            ends_at = starts_at + timedelta(minutes=duration)
            await self._assert_slot_available(db, starts_at, ends_at)
            now = utc_text(datetime.now(UTC))
            cursor = await db.execute(
                """
                INSERT INTO appointments (
                    client_id, starts_at, ends_at, status, service_snapshot,
                    total_price_cents, notes, created_at, updated_at
                ) VALUES (?, ?, ?, 'scheduled', ?, ?, ?, ?, ?)
                """,
                (
                    client_id,
                    utc_text(starts_at),
                    utc_text(ends_at),
                    json.dumps(snapshot, ensure_ascii=False),
                    price,
                    notes,
                    now,
                    now,
                ),
            )
            await db.commit()
        return Appointment(
            cursor.lastrowid,
            client_id,
            user["full_name"],
            starts_at.astimezone(self.tz),
            ends_at.astimezone(self.tz),
            "scheduled",
            [int(item["id"]) for item in snapshot],
            [str(item["name"]) for item in snapshot],
            price,
            notes,
        )

    async def list_appointments(
        self,
        starts_at: datetime,
        ends_at: datetime,
        *,
        client_id: int | None = None,
        include_cancelled: bool = False,
    ) -> list[Appointment]:
        status_clause = "" if include_cancelled else (
            "AND a.status IN ('scheduled', 'reschedule_requested')"
        )
        client_clause = "AND a.client_id = ?" if client_id is not None else ""
        params: list[object] = [utc_text(ends_at), utc_text(starts_at)]
        if client_id is not None:
            params.append(client_id)
        async with self.connect() as db:
            rows = await (
                await db.execute(
                    f"""
                    SELECT a.*, u.full_name
                    FROM appointments a
                    JOIN users u ON u.telegram_id = a.client_id
                    WHERE a.starts_at < ? AND a.ends_at > ?
                    {status_clause} {client_clause}
                    ORDER BY a.starts_at
                    """,
                    params,
                )
            ).fetchall()
        return [self._row_to_appointment(row) for row in rows]

    async def get_appointment(self, appointment_id: int) -> Appointment:
        async with self.connect() as db:
            row = await (
                await db.execute(
                    """
                    SELECT a.*, u.full_name
                    FROM appointments a
                    JOIN users u ON u.telegram_id = a.client_id
                    WHERE a.id = ?
                    """,
                    (appointment_id,),
                )
            ).fetchone()
        if row is None:
            raise BookingError("Запись не найдена.")
        return self._row_to_appointment(row)

    def _row_to_appointment(self, row: aiosqlite.Row) -> Appointment:
        snapshot = json.loads(row["service_snapshot"])
        return Appointment(
            id=row["id"],
            client_id=row["client_id"],
            client_name=row["full_name"],
            starts_at=from_utc_text(row["starts_at"], self.tz),
            ends_at=from_utc_text(row["ends_at"], self.tz),
            status=row["status"],
            service_ids=[int(item["id"]) for item in snapshot],
            service_names=[item["name"] for item in snapshot],
            total_price_cents=row["total_price_cents"],
            notes=row["notes"],
        )

    async def cancel_appointment(
        self, appointment_id: int, actor_client_id: int | None = None
    ) -> Appointment:
        appointment = await self.get_appointment(appointment_id)
        if actor_client_id is not None and appointment.client_id != actor_client_id:
            raise BookingError("Можно отменять только свои записи.")
        if appointment.status == "cancelled":
            raise BookingError("Эта запись уже отменена.")
        async with self.connect() as db:
            await db.execute(
                """
                UPDATE appointments
                SET status = 'cancelled', updated_at = ?
                WHERE id = ?
                """,
                (utc_text(datetime.now(UTC)), appointment_id),
            )
            await db.commit()
        appointment.status = "cancelled"
        return appointment

    async def reschedule_appointment(
        self,
        appointment_id: int,
        new_starts_at: datetime,
        actor_client_id: int | None = None,
    ) -> Appointment:
        appointment = await self.get_appointment(appointment_id)
        if actor_client_id is not None and appointment.client_id != actor_client_id:
            raise BookingError("Можно переносить только свои записи.")
        duration = appointment.ends_at - appointment.starts_at
        new_ends_at = new_starts_at + duration
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await self._assert_slot_available(
                db, new_starts_at, new_ends_at, exclude_appointment_id=appointment_id
            )
            await db.execute(
                """
                UPDATE appointments
                SET starts_at = ?, ends_at = ?, status = 'scheduled', updated_at = ?
                WHERE id = ?
                """,
                (
                    utc_text(new_starts_at),
                    utc_text(new_ends_at),
                    utc_text(datetime.now(UTC)),
                    appointment_id,
                ),
            )
            await db.commit()
        appointment.starts_at = new_starts_at.astimezone(self.tz)
        appointment.ends_at = new_ends_at.astimezone(self.tz)
        appointment.status = "scheduled"
        return appointment

    async def add_blocked_period(
        self, starts_at: datetime, ends_at: datetime, reason: str | None
    ) -> list[Appointment]:
        if starts_at >= ends_at:
            raise BookingError("Начало блокировки должно быть раньше конца.")
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """
                INSERT INTO blocked_periods
                    (starts_at, ends_at, reason, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    utc_text(starts_at),
                    utc_text(ends_at),
                    reason,
                    utc_text(datetime.now(UTC)),
                ),
            )
            rows = await (
                await db.execute(
                    """
                    SELECT a.*, u.full_name
                    FROM appointments a
                    JOIN users u ON u.telegram_id = a.client_id
                    WHERE a.status IN ('scheduled', 'reschedule_requested')
                      AND a.starts_at < ? AND a.ends_at > ?
                    ORDER BY a.starts_at
                    """,
                    (utc_text(ends_at), utc_text(starts_at)),
                )
            ).fetchall()
            await db.execute(
                """
                UPDATE appointments
                SET status = 'reschedule_requested', updated_at = ?
                WHERE status = 'scheduled' AND starts_at < ? AND ends_at > ?
                """,
                (
                    utc_text(datetime.now(UTC)),
                    utc_text(ends_at),
                    utc_text(starts_at),
                ),
            )
            await db.commit()
        appointments = [self._row_to_appointment(row) for row in rows]
        for appointment in appointments:
            appointment.status = "reschedule_requested"
        return appointments

    async def list_blocked_periods(
        self, starts_at: datetime, ends_at: datetime
    ) -> list[tuple[datetime, datetime, str | None]]:
        async with self.connect() as db:
            rows = await (
                await db.execute(
                    """
                    SELECT starts_at, ends_at, reason
                    FROM blocked_periods
                    WHERE starts_at < ? AND ends_at > ?
                    ORDER BY starts_at
                    """,
                    (utc_text(ends_at), utc_text(starts_at)),
                )
            ).fetchall()
        return [
            (
                from_utc_text(row["starts_at"], self.tz),
                from_utc_text(row["ends_at"], self.tz),
                row["reason"],
            )
            for row in rows
        ]

    async def notification_was_sent(self, key: str) -> bool:
        async with self.connect() as db:
            row = await (
                await db.execute(
                    "SELECT 1 FROM sent_notifications WHERE notification_key = ?",
                    (key,),
                )
            ).fetchone()
        return row is not None

    async def mark_notification_sent(self, key: str) -> None:
        async with self.connect() as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO sent_notifications(notification_key, sent_at)
                VALUES (?, ?)
                """,
                (key, utc_text(datetime.now(UTC))),
            )
            await db.commit()

    async def get_conversation(
        self, user_id: int, limit: int = 12
    ) -> list[tuple[str, str]]:
        async with self.connect() as db:
            rows = await (
                await db.execute(
                    """
                    SELECT role, content
                    FROM (
                        SELECT id, role, content
                        FROM conversation_messages
                        WHERE user_id = ?
                        ORDER BY id DESC
                        LIMIT ?
                    )
                    ORDER BY id
                    """,
                    (user_id, limit),
                )
            ).fetchall()
        return [(row["role"], row["content"]) for row in rows]

    async def append_conversation(
        self,
        user_id: int,
        user_text: str,
        model_text: str,
        keep_messages: int = 20,
    ) -> None:
        now = utc_text(datetime.now(UTC))
        async with self.connect() as db:
            await db.executemany(
                """
                INSERT INTO conversation_messages(user_id, role, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (user_id, "user", user_text.strip(), now),
                    (user_id, "model", model_text.strip(), now),
                ],
            )
            await db.execute(
                """
                DELETE FROM conversation_messages
                WHERE user_id = ?
                  AND id NOT IN (
                      SELECT id
                      FROM conversation_messages
                      WHERE user_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (user_id, user_id, keep_messages),
            )
            await db.commit()

    async def clear_conversation(self, user_id: int) -> None:
        async with self.connect() as db:
            await db.execute(
                "DELETE FROM conversation_messages WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()


def local_day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=tz)
    return start, start + timedelta(days=1)
