"""English words and patterns for dates and times, kept as data.

Modeled on the resource module of Microsoft Recognizers-Text (``english_date_time.py``):
every word list and pattern the grammar uses lives here, so the grammar holds only rules.
"""

from datetime import time

WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tues": 1,
    "tue": 1,
    "wednesday": 2,
    "weds": 2,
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

MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}


def alternation(words) -> str:
    """A regex alternation that tries longer words first, so "sept" wins over "sep"."""
    return "|".join(sorted(words, key=len, reverse=True))


WEEKDAY = alternation(WEEKDAYS)
MONTH = alternation(MONTHS)
ORDINAL_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
YEAR = r"(\d{4})"

UNITS = {
    "m": "minutes",
    "min": "minutes",
    "mins": "minutes",
    "minute": "minutes",
    "minutes": "minutes",
    "h": "hours",
    "hr": "hours",
    "hrs": "hours",
    "hour": "hours",
    "hours": "hours",
    "d": "days",
    "day": "days",
    "days": "days",
    "w": "weeks",
    "wk": "weeks",
    "wks": "weeks",
    "week": "weeks",
    "weeks": "weeks",
    "mo": "months",
    "month": "months",
    "months": "months",
    "y": "years",
    "yr": "years",
    "yrs": "years",
    "year": "years",
    "years": "years",
}
UNIT = alternation(UNITS)

NUMBER_WORDS = {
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
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "forty five": 45,
    "fifty": 50,
    "sixty": 60,
    "ninety": 90,
}

# Phrases rewritten before anything else, in order. Each is (pattern, replacement).
REWRITES = [
    (r"\b(?:tmrw|tmr|tmw|tomorow|tommorow|tommorrow)\b", "tomorrow"),
    (r"\btonite\b", "tonight"),
    (r"\bas soon as possible\b", "asap"),
    (r"\bfirst thing\b", "morning"),
    (r"\bin the (morning|afternoon|evening)\b", r"\1"),
    (r"\bat night\b", "night"),
    (r"\b(?:close|end) of business\b", "cob"),
    (r"\bend of (?:the )?day\b", "eod"),
    (r"\beow\b", "end of week"),
    (r"\beom\b", "end of month"),
    (r"\beoq\b", "end of quarter"),
    (r"\beoy\b", "end of year"),
    (r"\byear end\b", "end of year"),
    (r"\bmonth end\b", "end of month"),
    (r"\bweek end\b", "end of week"),
    (r"\b(?:a )?half(?: an)? hour\b", "30 minutes"),
    (r"\b(?:a )?fortnight\b", "2 weeks"),
    (r"\b(?:a )?couple(?: of)?\b", "2"),
    (r"\b(?:a )?few\b", "3"),
    (r"\bo ?clock\b", "oclock"),
    (r"\bfirst quarter\b", "q1"),
    (r"\bsecond quarter\b", "q2"),
    (r"\bthird quarter\b", "q3"),
    (r"\bfourth quarter\b", "q4"),
    (r"\b(?:coming|upcoming)\b", "this"),
    (r"\bfollowing\b", "next"),
    (r"\bright now\b", "now"),
    (r"\bmidday\b", "noon"),
    (r"\blunch ?time\b", "lunch"),
    (r"\bxmas\b", "christmas"),
    (r"\bnye\b", "new year eve"),
]

# Words dropped wherever they appear: they add nothing to the date.
FILLER_ANYWHERE = {"the", "of", "at", "on", "by", "due", "for", "please", "it", "approximately", "approx"}

# Words dropped only at the start, where they introduce the date ("before friday",
# "sometime next week"). Elsewhere they carry meaning ("2 days before friday").
FILLER_LEADING = {"before", "until", "till", "til", "around", "about", "sometime", "no later than", "not later than"}

# Whole values that mean "no particular date".
VAGUE = {
    "asap",
    "soon",
    "sometime",
    "sometime soon",
    "someday",
    "some day",
    "one day",
    "later",
    "whenever",
    "eventually",
    "no rush",
    "anytime",
    "any time",
    "when possible",
    "tbd",
    "none",
    "no deadline",
    "n/a",
}

# Repeating dates, which a task with one date can't hold (Recognizers-Text's Set type).
RECURRING = (
    r"\b(?:every|each|daily|weekly|biweekly|fortnightly|monthly|quarterly|yearly|annually|everyday|weekdays|weekends)\b"
    rf"|\b(?:{alternation(day for day in WEEKDAYS if len(day) > 3)})s\b"
)

# Parts of the day as ranges, from Recognizers-Text's TimexUtil.parse_time_of_day.
PARTS_OF_DAY = {
    "morning": (time(8, 0), time(12, 0)),
    "afternoon": (time(12, 0), time(16, 0)),
    "evening": (time(16, 0), time(20, 0)),
    "night": (time(20, 0), time(23, 59, 59)),
    "lunch": (time(12, 0), time(13, 0)),
}
PART_OF_DAY = alternation(PARTS_OF_DAY)
# Which half of the day a bare hour such as "at 7" falls in, next to each part of the day.
PART_HINTS = {"morning": "am", "afternoon": "pm", "evening": "pm", "night": "pm", "lunch": "pm"}

NAMED_TIMES = {
    "noon": time(12, 0),
    "midnight": time(23, 59, 59),
    "eod": time(23, 59, 59),
    "cob": time(17, 0),
}

# Fixed-date holidays: (month, day).
HOLIDAYS = {
    "christmas": (12, 25),
    "christmas day": (12, 25),
    "christmas eve": (12, 24),
    "new year eve": (12, 31),
    "new years eve": (12, 31),
    "new year day": (1, 1),
    "new years day": (1, 1),
    "new year": (1, 1),
    "new years": (1, 1),
    "halloween": (10, 31),
    "valentine day": (2, 14),
    "valentines day": (2, 14),
    "valentines": (2, 14),
    "independence day": (7, 4),
    "fourth july": (7, 4),
}

# Regions whose numeric dates put the month first (12/10 is December 10).
MONTH_FIRST_REGIONS = {"US", "PH", "CA", "FM"}

EXAMPLES = "friday, Dec 15, tomorrow 5pm or in 3 days"
