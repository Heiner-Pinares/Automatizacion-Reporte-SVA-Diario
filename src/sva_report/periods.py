from __future__ import annotations

from dataclasses import dataclass
from calendar import monthrange
from datetime import date, timedelta


@dataclass(frozen=True)
class PeriodWindow:
    start: str
    end: str

    @property
    def label(self) -> str:
        return f"{self.start}-{self.end}"


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    shifted_year, shifted_month = divmod(index, 12)
    return shifted_year, shifted_month + 1


def seven_month_window(as_of: date) -> PeriodWindow:
    start_year, start_month = _shift_month(as_of.year, as_of.month, -6)
    return PeriodWindow(
        start=f"{start_year:04d}{start_month:02d}",
        end=f"{as_of.year:04d}{as_of.month:02d}",
    )


def is_month_end(day: date) -> bool:
    return (day + timedelta(days=1)).month != day.month


@dataclass(frozen=True)
class CutReference:
    number: int
    week_start: date
    week_end: date
    cycles: tuple[int, ...]

    @property
    def first_cycle(self) -> int | None:
        return self.cycles[0] if self.cycles else None

    @property
    def last_cycle(self) -> int | None:
        return self.cycles[-1] if self.cycles else None


def _sunday_start(day: date) -> date:
    return day - timedelta(days=(day.weekday() + 1) % 7)


def cut_reference(day: date, valid_cycles: tuple[int, ...]) -> CutReference:
    week_start = _sunday_start(day)
    week_end = week_start + timedelta(days=6)
    first_week_start = _sunday_start(day.replace(day=1))
    number = ((week_start - first_week_start).days // 7) + 1
    last_day = monthrange(day.year, day.month)[1]
    cycles = tuple(
        cycle
        for cycle in valid_cycles
        if cycle <= last_day
        and date(day.year, day.month, cycle) >= week_start
        and date(day.year, day.month, cycle) <= week_end
    )
    return CutReference(number, week_start, week_end, cycles)


def schedule_reason(day: date, weekly_iso_day: int, daily_close_days: int) -> str | None:
    last_day = monthrange(day.year, day.month)[1]
    if day.day >= last_day - daily_close_days + 1:
        return "daily_close"
    if day.isoweekday() == weekly_iso_day:
        return "weekly"
    return None

