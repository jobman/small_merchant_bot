from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str
    gemini_api_key: str = ""
    owner_ids_raw: str = Field(default="", validation_alias="OWNER_IDS")

    timezone: str = "Europe/Kyiv"
    database_path: Path = Path("data/booking.sqlite3")
    gemini_model: str = "gemini-2.5-flash"

    slot_step_minutes: int = 30
    booking_days_ahead: int = 30
    owner_daily_summary_time: str = "08:00"
    client_daily_reminder_time: str = "09:00"
    owner_reminder_minutes: int = 60
    client_reminder_minutes: int = 120

    @property
    def owner_ids(self) -> frozenset[int]:
        return frozenset(
            int(item.strip())
            for item in self.owner_ids_raw.split(",")
            if item.strip()
        )

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@lru_cache
def get_settings() -> Settings:
    return Settings()
