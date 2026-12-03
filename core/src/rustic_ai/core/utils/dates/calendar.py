"""Calendar arithmetic on the local wall clock. No parsing here."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Optional

START_OF_DAY = time(0, 0)
END_OF_DAY = time(23, 59, 59)


@dataclass(frozen=True)
class Span:
    """A stretch of time. A start time takes ``start``; a deadline takes ``end``.

    A single moment, such as "5pm", has ``start == end``. ``floating`` marks a phrase that
    means the next time something comes ("friday", "Dec 15"), as opposed to a fixed offset
    from now ("tomorrow", "in 3 days"), so a caller can read it again from a later date.
    """

    start: datetime
    end: datetime
    floating: bool = False


def days_span(first: date, last: date) -> Span:
    return Span(datetime.combine(first, START_OF_DAY), datetime.combine(last, END_OF_DAY))


def day_span(day: date) -> Span:
    return days_span(day, day)


def moment(value: datetime, floating: bool = False) -> Span:
    return Span(value, value, floating)


def last_day_of_month(year: int, month: int) -> int:
    return monthrange(year, month)[1]


def add_months(day: date, months: int) -> date:
    """Move by calendar months, keeping the day where the month allows (Jan 31 + 1 month = Feb 28)."""
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(day.day, last_day_of_month(year, month)))


def add_years(day: date, years: int) -> date:
    return add_months(day, 12 * years)


def week_start(day: date) -> date:
    """The Monday of the week holding ``day``."""
    return day - timedelta(days=day.weekday())


def next_weekday(today: date, weekday: int, skip_today: bool = False) -> date:
    """The next ``weekday`` (0 = Monday), counting today unless ``skip_today``."""
    days_ahead = (weekday - today.weekday()) % 7
    if days_ahead == 0 and skip_today:
        days_ahead = 7
    return today + timedelta(days=days_ahead)


def previous_weekday(today: date, weekday: int) -> date:
    """The last ``weekday`` before today."""
    days_back = (today.weekday() - weekday) % 7 or 7
    return today - timedelta(days=days_back)


def next_date(today: date, month: int, day: int) -> Optional[date]:
    """The next ``month``/``day`` on or after today, looking ahead far enough to reach a Feb 29."""
    for year in range(today.year, today.year + 9):
        if day <= last_day_of_month(year, month) and date(year, month, day) >= today:
            return date(year, month, day)
    return None


def next_month_day(today: date, day: int) -> Optional[date]:
    """The next day ``day`` of a month on or after today ("the 15th"); skips months too short for it."""
    for months_ahead in range(0, 13):
        first = add_months(today.replace(day=1), months_ahead)
        if day <= last_day_of_month(first.year, first.month):
            candidate = first.replace(day=day)
            if candidate >= today:
                return candidate
    return None


def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, last_day_of_month(year, month))


def quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    first_month = 3 * (quarter - 1) + 1
    return date(year, first_month, 1), month_bounds(year, first_month + 2)[1]


def quarter_of(day: date) -> int:
    return (day.month - 1) // 3 + 1


def localize(wall_time: datetime, zone: Optional[tzinfo]) -> datetime:
    """Attach a timezone to a wall-clock time, with the daylight-saving offset of that day.

    Without a zone, the system's local zone is used.
    """
    if zone is None:
        return wall_time.astimezone()
    return wall_time.replace(tzinfo=zone)
