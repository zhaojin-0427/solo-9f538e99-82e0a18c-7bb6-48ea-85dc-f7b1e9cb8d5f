"""Pydantic request/response models."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .scheduling import WEEKDAY_NUMBER


class ShowCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    timezone: str = Field(description="IANA timezone name, e.g. America/New_York")
    first_week_start: date = Field(
        description="Any date inside the first week; normalized to that week's Monday"
    )
    num_weeks: int = Field(gt=0, le=10_000)
    weekday: Literal[
        "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday",
    ]
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)

    @property
    def weekday_number(self) -> int:
        return WEEKDAY_NUMBER[self.weekday]


class SlotUpdate(BaseModel):
    """Change the regular slot starting from ``valid_from_week`` (inclusive)."""

    valid_from_week: int = Field(ge=1)
    weekday: Literal[
        "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday",
    ]
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)

    @property
    def weekday_number(self) -> int:
        return WEEKDAY_NUMBER[self.weekday]


class OverrideUpsert(BaseModel):
    """Single-episode override. The episode number itself never changes."""

    action: Literal["reschedule", "cancel", "clear"]
    air_utc: datetime | None = Field(
        default=None,
        description="Required for reschedule; timezone-aware instant (UTC / Z)",
    )
    note: str | None = None

    @field_validator("air_utc")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("air_utc must be timezone-aware (e.g. 2026-03-15T23:00:00Z)")
        return value


class ShowOut(BaseModel):
    id: int
    name: str
    timezone: str
    first_monday: date
    num_weeks: int


class SlotRuleOut(BaseModel):
    valid_from_week: int
    weekday: int
    hour: int
    minute: int


class EpisodeOut(BaseModel):
    show_id: int
    show_name: str | None = None
    episode_no: int
    status: str
    air_utc: datetime | None
    local_date: date | None


class ScheduleRow(BaseModel):
    show_id: int
    show_name: str
    episode_no: int
    status: str
    air_utc: datetime
    local_date: date | None


# --------------------------------------------------------------------------- #
# Handover (交班)
# --------------------------------------------------------------------------- #

class HandoverOpen(BaseModel):
    """Open a shift with a UTC half-open window ``[start_utc, end_utc)``."""

    start_utc: datetime = Field(description="Shift start, inclusive (UTC)")
    end_utc: datetime = Field(description="Shift end, exclusive (UTC)")

    @field_validator("start_utc", "end_utc")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("start_utc and end_utc must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _ordered(self) -> "HandoverOpen":
        if not self.end_utc > self.start_utc:
            raise ValueError("end_utc must be strictly after start_utc")
        return self


class HandoverItemOut(BaseModel):
    show_id: int
    show_name: str
    episode_no: int
    planned_air_utc: datetime
    status_at_open: str
    original_handover_id: int | None = None
    actual_air_utc: datetime | None = None
    actual_handover_id: int | None = None


class HandoverOut(BaseModel):
    id: int
    start_utc: datetime
    end_utc: datetime
    status: str
    opened_at: datetime
    closed_at: datetime | None = None


class HandoverDetailOut(HandoverOut):
    """A handover plus its opening snapshot and current registrations."""

    items: list[HandoverItemOut]


class BroadcastRegister(BaseModel):
    """Register the actual UTC instant an episode went on air."""

    show_id: int
    episode_no: int = Field(ge=1)
    actual_air_utc: datetime = Field(description="Actual start instant (UTC)")

    @field_validator("actual_air_utc")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("actual_air_utc must be timezone-aware")
        return value


class BroadcastOut(BaseModel):
    handover_id: int
    show_id: int
    show_name: str
    episode_no: int
    actual_air_utc: datetime
    registered_at: datetime


class MissingItemOut(BaseModel):
    show_id: int
    show_name: str
    episode_no: int
    planned_air_utc: datetime
    reason: str


class HandoverCloseOut(BaseModel):
    """Final result of a closed handover."""

    id: int
    status: str
    start_utc: datetime
    end_utc: datetime
    opened_at: datetime
    closed_at: datetime
    entries: list[HandoverItemOut]
    missing: list[MissingItemOut]

