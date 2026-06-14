from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


class BookingError(ValueError):
    """Expected business-rule error that can be shown to a user."""


@dataclass(slots=True)
class Service:
    id: int
    name: str
    price_cents: int
    duration_minutes: int
    active: bool = True

    @property
    def price(self) -> str:
        return f"{self.price_cents / 100:.2f} грн"


@dataclass(slots=True)
class Appointment:
    id: int
    client_id: int
    client_name: str
    starts_at: datetime
    ends_at: datetime
    status: str
    service_ids: list[int]
    service_names: list[str]
    total_price_cents: int
    notes: str | None = None

    @property
    def services_text(self) -> str:
        return ", ".join(self.service_names)


@dataclass(slots=True)
class WorkingHours:
    weekday: int
    is_working: bool
    start_time: str | None
    end_time: str | None


@dataclass(slots=True)
class ToolEffect:
    kind: str
    chat_id: int
    text: str
    schedule_date: str | None = None


@dataclass(slots=True)
class AgentReply:
    text: str
    effects: list[ToolEffect]
