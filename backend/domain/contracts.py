"""Contracts for timetables, listening reports, protected silence and repair requests."""
from datetime import date
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Code = Annotated[str, Field(min_length=2, max_length=70, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]+$")]


class Heard(StrEnum):
    RING = "ring"
    QUIET = "quiet"
    LATE = "late"


class SilenceReason(StrEnum):
    EXAM = "exam"
    ACCESSIBLE = "accessible_activity"
    ASSEMBLY = "assembly"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DayInput(Input):
    code: Code
    timetable: Code
    held_on: date


class ObservationInput(Input):
    slot: Code
    heard: Heard
    witness_ref: Code


class SilenceInput(Input):
    reference: Code
    starts_minute: int = Field(ge=0, le=1439)
    ends_minute: int = Field(ge=1, le=1440)
    reason: SilenceReason

    @model_validator(mode="after")
    def order(self):
        if self.ends_minute <= self.starts_minute:
            raise ValueError("Silence block end must follow start")
        return self


class RequestInput(Input):
    reference: Code
    slot: Code
    scan_job: int = Field(gt=0)
    checked_cabinet: Code


class ApprovalInput(Input):
    change_ref: Code


class ClockCorrectionInput(Input):
    ref: Code
    offset_seconds: int = Field(ge=-43200, le=43200)
    revision: int = Field(default=1, ge=1)
    applies_from_watch: str | None = None
    arrived_at: str | None = None
    note: str = ""


class OfflineHearingInput(Input):
    hid: Code
    seq: int = Field(ge=0)
    watch_time: str = Field(min_length=4, max_length=12)
    condition: str = Field(min_length=1, max_length=16)
    raw_condition: str = ""
    note: str = ""


class OfflineSheetInput(Input):
    sheet_ref: Code
    watch_ref: Code
    hearings: list[OfflineHearingInput] = Field(min_length=1, max_length=200)
    corrections: list[ClockCorrectionInput] = Field(default_factory=list, max_length=50)


class SignAttributionInput(Input):
    # Omit to confirm the engine's suggested slot; provide a slot code to
    # manually settle a 待查/conflicted row (the duty officer's decision).
    slot: Code | None = None


class CorrectionArrivalInput(Input):
    correction: ClockCorrectionInput
