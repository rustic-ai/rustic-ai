"""The rules that turn a normalized phrase into a span of time.

Every rule must match the whole phrase (``re.fullmatch``), as in Microsoft Recognizers-Text's
parsers, so a phrase that is only partly understood is rejected instead of guessed.
"""

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import re
from typing import Callable, Optional

from . import calendar as cal
from . import vocabulary as vocab


@dataclass(frozen=True)
class Context:
    now: datetime  # local wall clock, without a zone
    month_first: bool  # numeric dates such as 12/10: month first, or day first

    @property
    def today(self) -> date:
        return self.now.date()


@dataclass(frozen=True)
class Day:
    """A date or a run of dates, before any time is applied."""

    first: date
    last: date
    hint: Optional[str] = None  # "am" or "pm" for a bare hour on this day ("tonight at 8")
    part: Optional[tuple[time, time]] = None  # a part of the day this phrase names ("tonight")
    floating: bool = False  # the next time something comes ("friday"), not an offset from today

    @property
    def single(self) -> bool:
        return self.first == self.last

    def span(self) -> cal.Span:
        if self.part:
            return cal.Span(
                datetime.combine(self.first, self.part[0]), datetime.combine(self.last, self.part[1]), self.floating
            )
        return replace(cal.days_span(self.first, self.last), floating=self.floating)


@dataclass(frozen=True)
class Clock:
    """A time of day: a moment, a range, or an hour written without am or pm."""

    start: time
    end: time
    bare: bool = False  # an hour such as "at 6": am or pm is decided later
    hint: Optional[str] = None


@dataclass(frozen=True)
class Shift:
    """A move relative to an anchor, such as "+2 days" or "push back a week"."""

    amount: int
    unit: str


# ---------------------------------------------------------------- normalization


def _strip_leading_fillers(words: str) -> str:
    changed = True
    while changed:
        changed = False
        for filler in sorted(vocab.FILLER_LEADING, key=len, reverse=True):
            if words.startswith(filler + " "):
                words = words[len(filler) + 1 :]
                changed = True
    return words


def _hour_before(hour: int) -> int:
    return 12 if hour == 1 else hour - 1


def normalize(text: str) -> str:
    """Lowercase, spell out shorthand, turn number words into digits and drop filler words."""
    words = text.lower().strip()
    words = words.replace("’", "'").replace("‘", "'")
    words = re.sub(r"\b([ap])\.\s?m\.?", r"\1m", words)
    words = re.sub(r"(\w)'s\b", r"\1", words)  # new year's eve -> new year eve
    words = words.replace("'", "")
    words = re.sub(r"[,;!?\"()\[\]{}]", " ", words)
    words = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", words)  # keep 5.30 and 10.12.2026
    words = re.sub(r"\s+", " ", words).strip()

    for pattern, replacement in vocab.REWRITES:
        words = re.sub(pattern, replacement, words)

    for word, number in sorted(vocab.NUMBER_WORDS.items(), key=lambda item: -len(item[0])):
        words = re.sub(rf"\b{word}\b", str(number), words)
    words = re.sub(rf"\b(?:a|an)\s+(?=(?:{vocab.UNIT})\b)", "1 ", words)

    words = re.sub(r"\bhalf past (\d{1,2})\b", r"\1:30", words)
    words = re.sub(r"\bquarter past (\d{1,2})\b", r"\1:15", words)
    words = re.sub(r"\bquarter to (\d{1,2})\b", lambda m: f"{_hour_before(int(m.group(1)))}:45", words)

    words = re.sub(rf"\b(\d+) ({vocab.UNIT}) from (?:now|today)\b", r"in \1 \2", words)
    words = re.sub(r"\bwithin\b", "in", words)
    words = re.sub(r"\bafter (?=\d)", "in ", words)

    words = " ".join(word for word in words.split() if word not in vocab.FILLER_ANYWHERE)
    return _strip_leading_fillers(words)


# ---------------------------------------------------------------- days


def _single(day: date) -> Day:
    return Day(day, day)


def _special_day(words: str, ctx: Context) -> Optional[Day]:
    today = ctx.today
    night = vocab.PARTS_OF_DAY["night"]
    specials = {
        "today": _single(today),
        "tonight": Day(today, today, hint="pm", part=night),
        "now": _single(today),
        "tomorrow": _single(today + timedelta(days=1)),
        "tomorrow night": Day(today + timedelta(days=1), today + timedelta(days=1), hint="pm", part=night),
        "day after tomorrow": _single(today + timedelta(days=2)),
        "yesterday": _single(today - timedelta(days=1)),
        "day before yesterday": _single(today - timedelta(days=2)),
        "later today": Day(today, today, part=(ctx.now.time(), cal.END_OF_DAY)),
        "rest today": Day(today, today, part=(ctx.now.time(), cal.END_OF_DAY)),
    }
    for part, hours in vocab.PARTS_OF_DAY.items():
        specials[f"this {part}"] = Day(today, today, hint=vocab.PART_HINTS[part], part=hours)
    return specials.get(words)


def _weekday_day(words: str, ctx: Context) -> Optional[Day]:
    today = ctx.today
    wd = vocab.WEEKDAY

    match = re.fullmatch(rf"(this|next|last)?\s*({wd})", words)
    if match:
        qualifier, name = match.groups()
        weekday = vocab.WEEKDAYS[name]
        if qualifier == "last":
            return _single(cal.previous_weekday(today, weekday))
        # "friday" and "this friday" are the coming Friday, counting today; "next friday"
        # is the same, except that said on a Friday it means a week later.
        return _single(cal.next_weekday(today, weekday, skip_today=qualifier == "next"))

    match = re.fullmatch(rf"({wd}) (this|next|last) week|(this|next|last) week ({wd})", words)
    if match:
        name = match.group(1) or match.group(4)
        which = match.group(2) or match.group(3)
        offset = {"this": 0, "next": 7, "last": -7}[which]
        return _single(cal.week_start(today) + timedelta(days=offset + vocab.WEEKDAYS[name]))

    match = re.fullmatch(rf"({wd}) after next", words)
    if match:
        weekday = vocab.WEEKDAYS[match.group(1)]
        return _single(cal.next_weekday(today, weekday, skip_today=True) + timedelta(days=7))

    return None


def _relative_day(words: str, ctx: Context) -> Optional[Day]:
    """'a week from friday', '3 days after monday', '2 days before friday'."""
    match = re.fullmatch(rf"(\d+) ({vocab.UNIT}) (from|after|in|before) (.+)", words)
    if not match:
        return None
    amount, unit_word, direction, rest = match.groups()
    unit = vocab.UNITS[unit_word]
    if unit not in ("days", "weeks", "months", "years"):
        return None
    base = parse_day(rest, ctx)
    if base is None or not base.single:
        return None
    count = int(amount) * (-1 if direction == "before" else 1)
    return _single(_move_date(base.first, count, unit))


def _move_date(day: date, count: int, unit: str) -> date:
    if unit == "days":
        return day + timedelta(days=count)
    if unit == "weeks":
        return day + timedelta(weeks=count)
    if unit == "months":
        return cal.add_months(day, count)
    return cal.add_years(day, count)


def _holiday(words: str, ctx: Context) -> Optional[Day]:
    match = re.fullmatch(r"(.+?)(?: (\d{4}))?", words)
    if not match or match.group(1) not in vocab.HOLIDAYS:
        return None
    month, day = vocab.HOLIDAYS[match.group(1)]
    if match.group(2):
        return _single(date(int(match.group(2)), month, day))
    found = cal.next_date(ctx.today, month, day)
    return _single(found) if found else None


def _calendar_date(year: Optional[str], month: int, day: int, ctx: Context) -> Optional[Day]:
    if year:
        if not 1 <= day <= cal.last_day_of_month(int(year), month):
            return None
        return _single(date(int(year), month, day))
    if not 1 <= day <= 31:
        return None
    found = cal.next_date(ctx.today, month, day)
    return _single(found) if found else None


def _month_day(words: str, ctx: Context) -> Optional[Day]:
    """'Dec 15', 'December 15th', '15 Dec', '15th of December', 'Dec 15 2027'."""
    match = re.fullmatch(rf"({vocab.MONTH}) {vocab.ORDINAL_DAY}(?: {vocab.YEAR})?", words)
    if match:
        name, day, year = match.groups()
        return _calendar_date(year, vocab.MONTHS[name], int(day), ctx)
    match = re.fullmatch(rf"{vocab.ORDINAL_DAY} ({vocab.MONTH})(?: {vocab.YEAR})?", words)
    if match:
        day, name, year = match.groups()
        return _calendar_date(year, vocab.MONTHS[name], int(day), ctx)
    return None


def _ordinal_day(words: str, ctx: Context) -> Optional[Day]:
    """'the 15th': this month, or the next month that has that day."""
    match = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)", words)
    if not match or not 1 <= int(match.group(1)) <= 31:
        return None
    found = cal.next_month_day(ctx.today, int(match.group(1)))
    return _single(found) if found else None


def _numeric_date(words: str, ctx: Context) -> Optional[Day]:
    """'12/10', '12/10/2027', '10.12.2027'. The order follows the locale unless only one reads as a date."""
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?|(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})", words)
    if not match:
        return None
    first, second, year = (match.group(1), match.group(2), match.group(3)) if match.group(1) else match.group(4, 5, 6)
    a, b = int(first), int(second)
    if year and len(year) == 2:
        year = f"20{year}"
    if ctx.month_first:
        month, day = (a, b) if a <= 12 else (b, a)
    else:
        day, month = (a, b) if b <= 12 else (b, a)
    if not 1 <= month <= 12:
        return None
    return _calendar_date(year, month, day, ctx)


_OFFSETS = {None: 0, "this": 0, "next": 1, "last": -1}
_EARLY = ("early", "beginning", "start")
_MIDDLE = ("mid", "middle")
_END = ("end", "late")


def _period(words: str, ctx: Context) -> Optional[Day]:
    """Weeks, weekends, months, quarters and years, with early, mid, end of and rest of."""
    match = re.fullmatch(
        rf"(?:(early|beginning|start|mid|middle|late|end|rest) )?(?:(this|next|last) )?"
        rf"(week|weekend|month|quarter|year|q[1-4]|{vocab.MONTH})(?: {vocab.YEAR})?",
        words,
    )
    if not match:
        return None
    modifier, which, unit, year = match.groups()
    if year and unit in ("week", "weekend", "month", "quarter"):
        return None
    if unit == "week":
        return _week(modifier, which, ctx.today)
    if unit == "weekend":
        return _weekend(modifier, which, ctx.today)
    if unit == "month":
        anchor = cal.add_months(ctx.today.replace(day=1), _OFFSETS[which])
        return _within(*cal.month_bounds(anchor.year, anchor.month), modifier, ctx.today, clip=which in (None, "this"))
    if unit in vocab.MONTHS:
        return _named_month(modifier, which, vocab.MONTHS[unit], year, ctx.today)
    if unit == "quarter" or unit.startswith("q"):
        return _quarter(modifier, which, unit, year, ctx.today)
    return _year(modifier, which, year, ctx.today)


def _week(modifier: Optional[str], which: Optional[str], today: date) -> Day:
    monday = cal.week_start(today) + timedelta(weeks=_OFFSETS[which])
    friday, sunday = monday + timedelta(days=4), monday + timedelta(days=6)
    current = which in (None, "this")
    if modifier in _EARLY:
        return Day(monday, monday + timedelta(days=1))
    if modifier in _MIDDLE:
        return _single(monday + timedelta(days=2))
    if modifier in _END:
        # The end of the working week; once it has passed, the end of the weekend.
        return _single(friday if not current or today <= friday else sunday)
    if current:
        return Day(today, friday if today <= friday else sunday)
    return Day(monday, friday)


def _weekend(modifier: Optional[str], which: Optional[str], today: date) -> Day:
    # The Saturday of the weekend we are in, or of the coming one on a weekday.
    saturday = cal.week_start(today) + timedelta(days=5)
    if which == "next" and today.weekday() >= 5:
        saturday += timedelta(days=7)
    if which == "last":
        saturday -= timedelta(days=7)
    sunday = saturday + timedelta(days=1)
    first = max(saturday, today) if which != "last" else saturday
    if modifier in _END:
        return _single(sunday)
    if modifier in _EARLY:
        return _single(first)
    return Day(first, sunday)


def _named_month(
    modifier: Optional[str], which: Optional[str], month: int, year: Optional[str], today: date
) -> Optional[Day]:
    if which:
        return None
    if year:
        target_year = int(year)
    else:
        target_year = today.year if month >= today.month else today.year + 1
    first, last = cal.month_bounds(target_year, month)
    return _within(first, last, modifier, today, clip=not year)


def _quarter(
    modifier: Optional[str], which: Optional[str], unit: str, year: Optional[str], today: date
) -> Optional[Day]:
    if unit == "quarter":
        index = today.year * 4 + cal.quarter_of(today) - 1 + _OFFSETS[which]
        quarter_year, quarter = index // 4, index % 4 + 1
        clip = which in (None, "this")
    else:
        if which:
            return None
        quarter = int(unit[1])
        quarter_year = int(year) if year else today.year
        if not year and cal.quarter_bounds(quarter_year, quarter)[1] < today:
            quarter_year += 1
        clip = not year
    first, last = cal.quarter_bounds(quarter_year, quarter)
    return _within(first, last, modifier, today, clip=clip, months=3)


def _year(modifier: Optional[str], which: Optional[str], year: Optional[str], today: date) -> Optional[Day]:
    if year:
        target, clip = int(year), False
    else:
        target, clip = today.year + _OFFSETS[which], which in (None, "this")
    return _within(date(target, 1, 1), date(target, 12, 31), modifier, today, clip=clip, months=12)


def _within(
    first: date, last: date, modifier: Optional[str], today: date, clip: bool, months: int = 1
) -> Optional[Day]:
    """Apply early / mid / end / rest of to a month, quarter or year."""
    if modifier in _END:
        if months == 1:
            return _single(last) if modifier == "end" else Day(first.replace(day=21), last)
        return _single(last) if modifier == "end" else Day(cal.add_months(first, months - 1), last)
    if modifier in _EARLY:
        if months == 1:
            return Day(first, first.replace(day=10))
        start_last = cal.add_months(first, 1) - timedelta(days=1)
        return Day(first, start_last)
    if modifier in _MIDDLE:
        if months == 1:
            return _single(first.replace(day=15))
        middle = cal.add_months(first, months // 2)
        return Day(middle, cal.month_bounds(middle.year, middle.month)[1])
    if modifier == "rest":
        return Day(today, last) if first <= today <= last else None
    if clip and first <= today <= last:
        return Day(today, last)
    return Day(first, last)


DayRule = Callable[[str, Context], Optional[Day]]

DAY_RULES: list[tuple[str, DayRule]] = [
    ("special day", _special_day),
    ("weekday", _weekday_day),
    ("relative day", _relative_day),
    ("holiday", _holiday),
    ("month and day", _month_day),
    ("day of month", _ordinal_day),
    ("numeric date", _numeric_date),
    ("period", _period),
]


# Rules whose dates mean the next time something comes, rather than an offset from today.
FLOATING_RULES = {"weekday", "holiday", "month and day", "day of month", "numeric date"}


def parse_day(words: str, ctx: Context) -> Optional[Day]:
    for name, rule in DAY_RULES:
        found = rule(words, ctx)
        if found is not None:
            return replace(found, floating=name in FLOATING_RULES)
    return None


# ---------------------------------------------------------------- times


def _clock(hour: int, minute: int, half: Optional[str]) -> Optional[Clock]:
    if minute > 59:
        return None
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
        return Clock(time(hour, minute), time(hour, minute))
    if hour > 23:
        return None
    exact = time(hour, minute)
    return Clock(exact, exact, bare=1 <= hour <= 12)


def _plain_time(words: str) -> Optional[Clock]:
    match = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?\s?(am|pm)", words)
    if match:
        return _clock(int(match.group(1)), int(match.group(2) or 0), match.group(3))
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", words)
    if match:
        clock = _clock(int(match.group(1)), int(match.group(2)), None)
        if clock and match.group(1).startswith("0"):
            clock = replace(clock, bare=False)  # 08:30 is written as a 24-hour time
        return clock
    match = re.fullmatch(r"(\d{1,2})(?: oclock)?", words)
    if match:
        return _clock(int(match.group(1)), 0, None)
    if words in vocab.NAMED_TIMES:
        named = vocab.NAMED_TIMES[words]
        return Clock(named, named)
    if words in vocab.PARTS_OF_DAY:
        start, end = vocab.PARTS_OF_DAY[words]
        return Clock(start, end, hint=vocab.PART_HINTS[words])
    return None


def parse_clock(words: str) -> Optional[Clock]:
    """'5pm', '17:00', 'noon', 'morning', and a time with a part of the day: '8 morning', 'evening 7'."""
    plain = _plain_time(words)
    if plain:
        return plain
    match = re.fullmatch(rf"(.+) ({vocab.PART_OF_DAY})|({vocab.PART_OF_DAY}) (.+)", words)
    if not match:
        return None
    part = match.group(2) or match.group(3)
    clock = _plain_time(match.group(1) or match.group(4))
    if clock is None or clock.start != clock.end:
        return None
    return replace(clock, hint=vocab.PART_HINTS[part]) if clock.bare else clock


def place_clock(day: Day, clock: Clock, ctx: Context, explicit_day: bool) -> Optional[cal.Span]:
    """Put a time on a day, deciding am or pm for a bare hour.

    Without an explicit day, a time that has already passed today means tomorrow.
    """
    if not day.single:
        return None
    when = day.first

    if clock.start != clock.end or not clock.bare:
        span = cal.Span(datetime.combine(when, clock.start), datetime.combine(when, clock.end), day.floating)
        if not explicit_day and span.end <= ctx.now:
            span = cal.Span(span.start + timedelta(days=1), span.end + timedelta(days=1))
        return span

    hour, minute = clock.start.hour, clock.start.minute
    hint = clock.hint or day.hint
    if hint == "pm" and hour < 12:
        return cal.moment(datetime.combine(when, time(hour + 12, minute)), day.floating)
    if hint == "am":
        return cal.moment(datetime.combine(when, time(hour % 12, minute)), day.floating)

    if when == ctx.today:
        # The next time that hour comes: "at 6" at 1 PM is 6 PM; at 10 PM it is 6 AM tomorrow.
        hours = [12] if hour == 12 else [hour, hour + 12]
        candidates = [datetime.combine(when, time(h, minute)) for h in hours]
        if not explicit_day:
            candidates.append(datetime.combine(when + timedelta(days=1), time(hours[0], minute)))
        upcoming = [candidate for candidate in candidates if candidate > ctx.now]
        return cal.moment(upcoming[0] if upcoming else candidates[-1])

    # Another day: 1 to 7 is afternoon or evening, 8 to 11 is morning, 12 is noon.
    return cal.moment(datetime.combine(when, time(hour + 12 if hour <= 7 else hour, minute)), day.floating)


# ---------------------------------------------------------------- durations and shifts


def parse_duration(words: str, ctx: Context) -> Optional[cal.Span]:
    """'in 3 days', '3 days', 'in 2 hours', '2 days ago'."""
    match = re.fullmatch(rf"(?:in )?(\d+) ?({vocab.UNIT})|(\d+) ?({vocab.UNIT}) ago", words)
    if not match:
        return None
    ago = match.group(3) is not None
    amount = int(match.group(1) or match.group(3)) * (-1 if ago else 1)
    unit = vocab.UNITS[match.group(2) or match.group(4)]
    if unit in ("minutes", "hours"):
        return cal.moment(ctx.now + timedelta(**{unit: amount}))
    return cal.day_span(_move_date(ctx.today, amount, unit))


def parse_shift(words: str) -> Optional[Shift]:
    """'+2 days', '-1 day', '2 days later', 'push back a week', 'bring forward 1 day'."""
    unit = vocab.UNIT
    patterns = [
        (rf"([+-]) ?(\d+) ?({unit})", None),
        (rf"(\d+) ({unit}) (later|earlier)", None),
        (rf"(?:push back|push|postpone|delay|extend|move back|bump) (\d+) ({unit})(?: later)?", 1),
        (rf"(?:bring forward|bring|move up|move forward|pull in|pull forward) (\d+) ({unit})(?: earlier)?", -1),
    ]
    for pattern, sign in patterns:
        match = re.fullmatch(pattern, words)
        if not match:
            continue
        groups = match.groups()
        if groups[0] in ("+", "-"):
            return Shift(int(groups[1]) * (1 if groups[0] == "+" else -1), vocab.UNITS[groups[2]])
        if len(groups) == 3:
            return Shift(int(groups[0]) * (1 if groups[2] == "later" else -1), vocab.UNITS[groups[1]])
        return Shift(int(groups[0]) * (sign or 1), vocab.UNITS[groups[1]])
    return None


def apply_shift(base: datetime, shift: Shift) -> datetime:
    if shift.unit in ("minutes", "hours"):
        return base + timedelta(**{shift.unit: shift.amount})
    return datetime.combine(_move_date(base.date(), shift.amount, shift.unit), base.time())
