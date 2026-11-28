"""Pydantic request models for exhibition authorization.

Dates are calendar dates (half-open intervals: the start day is counted, the
end day is not).  Citations are identified by existing publication ids.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _parse_date(value: object) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid calendar date {value!r}; use YYYY-MM-DD") from exc
    raise ValueError("dates must be YYYY-MM-DD strings")


class DateRange:
    @staticmethod
    def validate(start: date, end: date) -> None:
        if not (start < end):
            raise ValueError("the start date must be strictly before the end date")


class AuthorizationCreate(StrictModel):
    holder: str | None = Field(default=None, max_length=200)
    citation_ids: list[int] = Field(min_length=1)
    venues: list[str] = Field(min_length=1)
    valid_from: date
    valid_until: date
    quota: int = Field(gt=0)

    @field_validator("valid_from", "valid_until", mode="before")
    @classmethod
    def _dates(cls, value: object) -> date:
        return _parse_date(value)

    @field_validator("venues")
    @classmethod
    def _venues(cls, value: list[str]) -> list[str]:
        cleaned = [v.strip() for v in value]
        if any(not v for v in cleaned):
            raise ValueError("venue names must be non-empty")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("venue names must not repeat within one grant")
        return cleaned

    @field_validator("citation_ids")
    @classmethod
    def _citations_unique(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("citation ids must not repeat within one grant")
        return value

    @model_validator(mode="after")
    def _range(self) -> "AuthorizationCreate":
        DateRange.validate(self.valid_from, self.valid_until)
        return self


class ExhibitionApplicationCreate(StrictModel):
    venue: str = Field(min_length=1, max_length=200)
    start_date: date
    end_date: date
    citation_ids: list[int] = Field(min_length=1)
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def _dates(cls, value: object) -> date:
        return _parse_date(value)

    @field_validator("venue")
    @classmethod
    def _venue(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("venue must be non-empty")
        return cleaned

    @field_validator("citation_ids")
    @classmethod
    def _citations_unique(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("the same citation must not appear twice in one exhibition")
        return value

    @model_validator(mode="after")
    def _range(self) -> "ExhibitionApplicationCreate":
        DateRange.validate(self.start_date, self.end_date)
        return self
