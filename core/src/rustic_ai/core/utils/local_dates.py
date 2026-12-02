"""Turn everyday date words such as "friday" or "tomorrow 5pm" into a date and time.

Models are unreliable at date arithmetic: given today's date they still have to count
forward to "friday", and small models often get it wrong or write a placeholder. An agent
can instead let the model copy the user's words and resolve them here, in code.

Dates are worked out on the local wall clock: the system timezone, unless ``now`` carries
its own zone.
"""

from datetime import date, datetime, time, timedelta
import re
from typing import Optional

WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tues": 1,
    "tue": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thurs": 3,
    "thur": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

NUMBERS = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}

_WEEKDAY_NAMES = "|".join(sorted(WEEKDAYS, key=len, reverse=True))
_NUMBER_WORDS = "|".join(sorted(NUMBERS, key=len, reverse=True))

_WEEKDAY = re.compile(rf"\b(?:(next|this|coming)\s+)?({_WEEKDAY_NAMES})\b")
_IN_PERIOD = re.compile(rf"\bin\s+(\d+|{_NUMBER_WORDS})\s+(days?|weeks?)\b")
_CLOCK_12 = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([ap])\.?m\.?(?![a-z])")
_CLOCK_24 = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")

ACCEPTED_WORDS = "today, tomorrow, friday, next friday or in 3 days"


def _find_day(text: str, today: date) -> Optional[date]:
    if re.search(r"\bday\s+after\s+tomorrow\b", text):
        return today + timedelta(days=2)
    if re.search(r"\b(tomorrow|tmrw|tmr)\b", text):
        return today + timedelta(days=1)
    if re.search(r"\b(today|tonight|now)\b", text):
        return today
    if re.search(r"\bnext\s+week\b", text):
        return today + timedelta(days=7)

    period = _IN_PERIOD.search(text)
    if period:
        count_word, unit = period.groups()
        count = int(count_word) if count_word.isdigit() else NUMBERS[count_word]
        return today + timedelta(days=count * (7 if unit.startswith("week") else 1))

    weekday = _WEEKDAY.search(text)
    if weekday:
        qualifier, name = weekday.groups()
        days_ahead = (WEEKDAYS[name] - today.weekday()) % 7
        # "friday" on a Friday is today; "next friday" on a Friday is a week away.
        if qualifier == "next" and days_ahead == 0:
            days_ahead = 7
        return today + timedelta(days=days_ahead)

    return None


def _find_time(text: str) -> Optional[time]:
    clock = _CLOCK_12.search(text)
    if clock:
        hour_text, minute_text, half = clock.groups()
        hour = int(hour_text) % 12 + (12 if half == "p" else 0)
        return time(hour, int(minute_text or 0))
    clock = _CLOCK_24.search(text)
    if clock:
        return time(int(clock.group(1)), int(clock.group(2)))
    if re.search(r"\bnoon\b", text):
        return time(12, 0)
    if re.search(r"\bmidnight\b", text):
        return time(23, 59, 59)
    return None


def resolve_local_time(text: str, now: Optional[datetime] = None, end_of_day: bool = False) -> Optional[datetime]:
    """Resolve date words in ``text`` to a timezone-aware date and time.

    Understands today, tonight, tomorrow, day after tomorrow, weekday names ("friday",
    "fri", "this friday", "next friday"), "in 3 days", "in a week", "next week", and a
    time such as "5pm", "5:30 pm", "17:00" or "noon". The words may appear anywhere in
    the text, so "by friday" and "due tomorrow at 5pm" work.

    A weekday name means the next such day, counting today; with "next" it means the
    next such day after today. Without a time, the result is the start of the day, or
    its last second when ``end_of_day`` is true (for deadlines). "now" with no time is
    the current moment.

    Returns None when the text holds no date or time it knows.
    """
    current = now or datetime.now()
    lowered = text.lower()

    day = _find_day(lowered, current.date())
    clock = _find_time(lowered)
    if day is None and clock is None:
        return None
    if day is None:
        day = current.date()

    if clock is None:
        if re.search(r"\bnow\b", lowered) and day == current.date():
            clock = current.time().replace(microsecond=0)
        else:
            clock = time(23, 59, 59) if end_of_day else time(0, 0)

    wall_time = datetime.combine(day, clock)
    if current.tzinfo is None:
        # A naive datetime is read as system local time, with that day's daylight saving.
        return wall_time.astimezone()
    return wall_time.replace(tzinfo=current.tzinfo)
