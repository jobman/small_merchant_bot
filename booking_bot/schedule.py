from __future__ import annotations

from datetime import date, datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from .domain import Appointment, BookingError, Service, WorkingHours
from .repository import Repository, local_day_bounds


WEEKDAYS_RU = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)
WEEKDAYS_SHORT_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


class ScheduleService:
    def __init__(
        self,
        repository: Repository,
        tz: ZoneInfo,
        slot_step_minutes: int = 30,
    ):
        self.repository = repository
        self.tz = tz
        self.slot_step_minutes = slot_step_minutes

    async def service_selection(
        self, service_ids: list[int]
    ) -> tuple[list[Service], int, int]:
        services = await self.repository.list_services()
        by_id = {service.id: service for service in services}
        unique_ids = list(dict.fromkeys(service_ids))
        if not unique_ids:
            raise BookingError("Выберите хотя бы одну услугу.")
        if any(service_id not in by_id for service_id in unique_ids):
            raise BookingError("Одна из выбранных услуг недоступна.")
        selected = [by_id[service_id] for service_id in unique_ids]
        return (
            selected,
            sum(service.duration_minutes for service in selected),
            sum(service.price_cents for service in selected),
        )

    async def available_slots(
        self,
        day: date,
        service_ids: list[int],
        *,
        exclude_appointment_id: int | None = None,
        now: datetime | None = None,
    ) -> list[datetime]:
        _, duration_minutes, _ = await self.service_selection(service_ids)
        hours = {
            item.weekday: item for item in await self.repository.get_working_hours()
        }
        day_hours = hours[day.weekday()]
        if (
            not day_hours.is_working
            or not day_hours.start_time
            or not day_hours.end_time
        ):
            return []

        day_start, day_end = local_day_bounds(day, self.tz)
        appointments = await self.repository.list_appointments(day_start, day_end)
        blocked = await self.repository.list_blocked_periods(day_start, day_end)
        busy = [
            (item.starts_at, item.ends_at)
            for item in appointments
            if item.id != exclude_appointment_id
        ]
        busy.extend((start, end) for start, end, _ in blocked)

        cursor = datetime.combine(
            day, time.fromisoformat(day_hours.start_time), tzinfo=self.tz
        )
        work_end = datetime.combine(
            day, time.fromisoformat(day_hours.end_time), tzinfo=self.tz
        )
        duration = timedelta(minutes=duration_minutes)
        step = timedelta(minutes=self.slot_step_minutes)
        current = now.astimezone(self.tz) if now else datetime.now(self.tz)
        slots: list[datetime] = []
        while cursor + duration <= work_end:
            slot_end = cursor + duration
            overlaps = any(start < slot_end and end > cursor for start, end in busy)
            if cursor > current and not overlaps:
                slots.append(cursor)
            cursor += step
        return slots

    async def dates_with_slots(
        self,
        from_day: date,
        days: int,
        service_ids: list[int],
        *,
        exclude_appointment_id: int | None = None,
    ) -> list[tuple[date, int]]:
        result: list[tuple[date, int]] = []
        for offset in range(days):
            day = from_day + timedelta(days=offset)
            slots = await self.available_slots(
                day,
                service_ids,
                exclude_appointment_id=exclude_appointment_id,
            )
            if slots:
                result.append((day, len(slots)))
        return result

    async def schedule_text(
        self,
        from_day: date,
        days: int,
        *,
        owner_view: bool,
    ) -> str:
        lines: list[str] = []
        for offset in range(days):
            day = from_day + timedelta(days=offset)
            start, end = local_day_bounds(day, self.tz)
            appointments = await self.repository.list_appointments(start, end)
            lines.append(
                f"{WEEKDAYS_RU[day.weekday()]}, {day.strftime('%d.%m.%Y')}"
            )
            if not appointments:
                lines.append("  записей нет")
                continue
            for item in appointments:
                details = (
                    f" — {item.client_name}: {item.services_text}"
                    if owner_view
                    else " — занято"
                )
                lines.append(
                    f"  {item.starts_at.strftime('%H:%M')}"
                    f"–{item.ends_at.strftime('%H:%M')}{details}"
                )
        return "\n".join(lines)


class ScheduleImageRenderer:
    FREE = "#DFF4E4"
    BUSY = "#F7CACA"
    CLOSED = "#E7E8EB"
    GRID = "#C7CBD1"
    TEXT = "#24262B"
    HEADER = "#EEF2FF"

    def __init__(self, repository: Repository, tz: ZoneInfo):
        self.repository = repository
        self.tz = tz
        self.font = self._load_font(18)
        self.small_font = self._load_font(14)
        self.bold_font = self._load_font(18, bold=True)

    @staticmethod
    def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
        candidates = [
            Path("C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf"),
            Path(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
                if bold
                else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
            ),
        ]
        for path in candidates:
            if path.exists():
                return ImageFont.truetype(str(path), size=size)
        return ImageFont.load_default()

    async def render(
        self,
        from_day: date,
        days: int = 7,
        *,
        owner_view: bool = False,
    ) -> BytesIO:
        dates = [from_day + timedelta(days=offset) for offset in range(days)]
        hours = {
            item.weekday: item for item in await self.repository.get_working_hours()
        }
        appointments: dict[date, list[Appointment]] = {}
        blocked: dict[date, list[tuple[datetime, datetime, str | None]]] = {}
        for day in dates:
            start, end = local_day_bounds(day, self.tz)
            appointments[day] = await self.repository.list_appointments(start, end)
            blocked[day] = await self.repository.list_blocked_periods(start, end)

        working = [
            item
            for item in hours.values()
            if item.is_working and item.start_time and item.end_time
        ]
        min_hour = min(
            (time.fromisoformat(item.start_time).hour for item in working), default=9
        )
        max_hour = max(
            (
                time.fromisoformat(item.end_time).hour
                + (1 if time.fromisoformat(item.end_time).minute else 0)
                for item in working
            ),
            default=18,
        )
        row_minutes = 30
        rows = max(1, (max_hour - min_hour) * 60 // row_minutes)
        left = 82
        top = 92
        cell_w = 150 if owner_view else 112
        cell_h = 42
        width = left + len(dates) * cell_w + 2
        height = top + rows * cell_h + 48
        image = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(image)

        draw.text(
            (18, 16),
            f"Расписание с {from_day.strftime('%d.%m.%Y')}",
            fill=self.TEXT,
            font=self.bold_font,
        )
        draw.rectangle((0, 48, width, top), fill=self.HEADER)
        for column, day in enumerate(dates):
            x = left + column * cell_w
            label = f"{WEEKDAYS_SHORT_RU[day.weekday()]}\n{day.strftime('%d.%m')}"
            draw.multiline_text(
                (x + cell_w / 2, 56),
                label,
                fill=self.TEXT,
                font=self.small_font,
                anchor="ma",
                align="center",
                spacing=4,
            )

        for row in range(rows):
            minutes = min_hour * 60 + row * row_minutes
            slot_time = time(minutes // 60, minutes % 60)
            y = top + row * cell_h
            draw.text(
                (12, y + 10),
                slot_time.strftime("%H:%M"),
                fill=self.TEXT,
                font=self.small_font,
            )
            for column, day in enumerate(dates):
                x = left + column * cell_w
                slot_start = datetime.combine(day, slot_time, tzinfo=self.tz)
                slot_end = slot_start + timedelta(minutes=row_minutes)
                fill, text_value = self._cell(
                    slot_start,
                    slot_end,
                    hours[day.weekday()],
                    appointments[day],
                    blocked[day],
                    owner_view,
                )
                draw.rectangle(
                    (x, y, x + cell_w, y + cell_h),
                    fill=fill,
                    outline=self.GRID,
                )
                if text_value:
                    draw.text(
                        (x + 5, y + 12),
                        self._truncate(draw, text_value, cell_w - 10),
                        fill=self.TEXT,
                        font=self.small_font,
                    )

        legend_y = height - 34
        self._legend(draw, 18, legend_y, self.FREE, "свободно")
        self._legend(draw, 135, legend_y, self.BUSY, "занято")
        self._legend(draw, 236, legend_y, self.CLOSED, "нерабочее время")

        output = BytesIO()
        output.name = "schedule.png"
        image.save(output, format="PNG", optimize=True)
        output.seek(0)
        return output

    def _cell(
        self,
        slot_start: datetime,
        slot_end: datetime,
        hours: WorkingHours,
        appointments: list[Appointment],
        blocked: list[tuple[datetime, datetime, str | None]],
        owner_view: bool,
    ) -> tuple[str, str]:
        if not hours.is_working or not hours.start_time or not hours.end_time:
            return self.CLOSED, ""
        work_start = datetime.combine(
            slot_start.date(), time.fromisoformat(hours.start_time), tzinfo=self.tz
        )
        work_end = datetime.combine(
            slot_start.date(), time.fromisoformat(hours.end_time), tzinfo=self.tz
        )
        if slot_start < work_start or slot_end > work_end:
            return self.CLOSED, ""
        for start, end, reason in blocked:
            if start < slot_end and end > slot_start:
                return self.CLOSED, reason or "закрыто"
        for appointment in appointments:
            if appointment.starts_at < slot_end and appointment.ends_at > slot_start:
                label = appointment.client_name if owner_view else "занято"
                return self.BUSY, label
        return self.FREE, ""

    def _truncate(self, draw: ImageDraw.ImageDraw, value: str, width: int) -> str:
        if draw.textlength(value, font=self.small_font) <= width:
            return value
        result = value
        while result and draw.textlength(result + "…", font=self.small_font) > width:
            result = result[:-1]
        return result + "…"

    def _legend(
        self, draw: ImageDraw.ImageDraw, x: int, y: int, color: str, label: str
    ) -> None:
        draw.rectangle((x, y, x + 18, y + 18), fill=color, outline=self.GRID)
        draw.text((x + 25, y), label, fill=self.TEXT, font=self.small_font)
