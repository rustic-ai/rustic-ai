"""Resolve everyday date phrases such as "friday", "Dec 15 3pm" or "end of month" to a span of time.

Models are unreliable at date arithmetic, so an agent can let the model copy the user's words
and resolve them here. Dates are worked out on the local wall clock: the zone of ``now`` when it
has one, otherwise the system's zone. Studio runs every agent on the user's own machine, so the
system zone is the user's.
"""

from datetime import datetime, tzinfo
import os
import re
from typing import Optional

from . import calendar as cal
from . import grammar
from . import vocabulary as vocab


class DateNotUnderstood(ValueError):
    def __init__(self, text: str):
        super().__init__(f"I couldn't read '{text}' as a date. Try {vocab.EXAMPLES}.")
        self.text = text


class RecurringDate(ValueError):
    def __init__(self, text: str):
        super().__init__(f"Repeating dates like '{text}' aren't supported yet. Give one date, like friday.")
        self.text = text


def system_month_first() -> bool:
    """Whether the system locale writes numeric dates month first (12/10 = December 10)."""
    for name in ("LC_ALL", "LC_TIME", "LANG"):
        value = os.environ.get(name, "")
        if not value or value.split(".")[0] in ("C", "POSIX"):
            continue
        language = value.split(".")[0]
        if "_" in language:
            return language.split("_")[1].upper() in vocab.MONTH_FIRST_REGIONS
        return True
    return True


def _iso(text: str) -> Optional[cal.Span]:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", text):
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if len(text) == 10:
        return cal.day_span(value.date())
    return cal.moment(value)


def _resolve_wall(words: str, ctx: grammar.Context, anchor: Optional[datetime]) -> Optional[cal.Span]:
    if words == "now":
        return cal.moment(ctx.now)

    shift = grammar.parse_shift(words)
    if shift:
        return cal.moment(grammar.apply_shift(anchor or ctx.now, shift))

    duration = grammar.parse_duration(words, ctx)
    if duration:
        return duration

    day = grammar.parse_day(words, ctx)
    if day:
        return day.span()

    clock = grammar.parse_clock(words)
    if clock:
        return grammar.place_clock(grammar.Day(ctx.today, ctx.today), clock, ctx, explicit_day=False)

    # A date and a time, in either order: "friday 5pm", "5pm friday", "tomorrow morning".
    tokens = words.split()
    for split in range(1, len(tokens)):
        left, right = " ".join(tokens[:split]), " ".join(tokens[split:])
        for day_words, clock_words in ((left, right), (right, left)):
            day = grammar.parse_day(day_words, ctx)
            clock = grammar.parse_clock(clock_words) if day else None
            if day and clock:
                placed = grammar.place_clock(day, clock, ctx, explicit_day=True)
                if placed:
                    return placed
    return None


def resolve(
    text: str,
    now: Optional[datetime] = None,
    anchor: Optional[datetime] = None,
    month_first: Optional[bool] = None,
) -> Optional[cal.Span]:
    """Resolve ``text`` to a timezone-aware span, or None when it names no particular date.

    - The whole phrase must be understood, apart from filler words such as "by" or "on";
      otherwise :class:`DateNotUnderstood` is raised.
    - Anything without a year, a bare weekday or a day of the month means the next time it comes.
    - Repeating dates ("every friday") raise :class:`RecurringDate`.
    - Vague words ("asap", "someday") return None.
    - Shifts ("+2 days", "push back a week") move ``anchor``, or now without one.

    A start time should take ``span.start`` and a deadline ``span.end``.
    """
    zone: Optional[tzinfo] = now.tzinfo if now is not None and now.tzinfo is not None else None
    current = (now or datetime.now()).replace(microsecond=0)
    if current.tzinfo is not None:
        current = current.replace(tzinfo=None)
    ctx = grammar.Context(now=current, month_first=system_month_first() if month_first is None else month_first)

    iso = _iso(text.strip())
    if iso:
        if iso.start.tzinfo is not None:
            return iso
        return cal.Span(cal.localize(iso.start, zone), cal.localize(iso.end, zone))

    words = grammar.normalize(text)
    if not words:
        raise DateNotUnderstood(text)
    if words in vocab.VAGUE:
        return None
    if re.search(vocab.RECURRING, words):
        raise RecurringDate(text.strip())

    wall_anchor = None
    if anchor is not None:
        local_anchor = anchor.astimezone(zone) if anchor.tzinfo is not None else anchor
        wall_anchor = local_anchor.replace(tzinfo=None)

    span = _resolve_wall(words, ctx, wall_anchor)
    if span is None:
        raise DateNotUnderstood(text.strip())
    return cal.Span(cal.localize(span.start, zone), cal.localize(span.end, zone), span.floating)


def is_shift(text: str) -> bool:
    """True when ``text`` moves a date ("+2 days", "push back a week") instead of naming one."""
    if not isinstance(text, str) or _iso(text.strip()):
        return False
    return grammar.parse_shift(grammar.normalize(text)) is not None
